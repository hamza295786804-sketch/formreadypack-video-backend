#!/usr/bin/env python3
"""FormReadyPack video download backend (free tier).

Small Flask service that wraps yt-dlp. It resolves a video URL to a list of
downloadable formats and proxies the chosen file back to the caller — it never
redirects to the CDN URL, because those URLs can be IP-locked (TikTok's CDN
refuses datacenter IPs, YouTube's googlevideo URLs are throttled/blocked).

Endpoints:
  GET /health                    -> {"ok": true}
  GET /resolve?url=<video URL>   -> {title, platform, duration, formats: [...]}
  GET /download?url=<...>&format_id=<id> -> streams the video file

Run:
  python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
  .venv/bin/python app.py            # listens on 0.0.0.0:$PORT (default 5000)

Env vars:
  PORT       listen port (default 5000)
  MAX_BYTES  max file size in bytes (default 512 MiB)
  HOST       listen host (default 0.0.0.0)

Free-tier deploy targets (see README.md): Hugging Face Spaces (Docker SDK)
or Render free web service. No paid services, no API keys.
"""

import ipaddress
import json
import os
import re
import socket
import subprocess
import sys
import time
from urllib.parse import urlparse

from flask import Flask, Response, jsonify, request

import yt_dlp

app = Flask(__name__)

PORT = int(os.environ.get("PORT", "5000"))
HOST = os.environ.get("HOST", "0.0.0.0")
MAX_BYTES = int(os.environ.get("MAX_BYTES", str(512 * 1024 * 1024)))

# ---------------------------------------------------------------------------
# Allowlist — the single place that decides which hosts may be fetched.
# (host suffix, platform name)
# ---------------------------------------------------------------------------
ALLOWED_HOSTS = [
    ("youtube.com", "youtube"),
    ("youtu.be", "youtube"),
    ("music.youtube.com", "youtube"),
    ("tiktok.com", "tiktok"),
    ("vm.tiktok.com", "tiktok"),
    ("facebook.com", "facebook"),
    ("fb.watch", "facebook"),
    ("instagram.com", "instagram"),
    ("pinterest.com", "pinterest"),
    ("pin.it", "pinterest"),
    ("x.com", "twitter"),
    ("twitter.com", "twitter"),
    ("archive.org", "archive"),
    ("commons.wikimedia.org", "wikimedia"),
    ("upload.wikimedia.org", "wikimedia"),
    # Known PeerTube instances (the Worker already supports these).
    ("framatube.org", "peertube"),
    ("peertube.tv", "peertube"),
    ("peertube2.cpy.re", "peertube"),
]

RATE_LIMIT = 20            # requests
RATE_WINDOW = 60           # seconds
_hits = {}                 # ip -> [timestamps]


def _client_ip():
    return request.headers.get("X-Forwarded-For", request.remote_addr or "?").split(",")[0].strip()


def _rate_limited(ip):
    now = time.time()
    stamps = [t for t in _hits.get(ip, []) if now - t < RATE_WINDOW]
    if len(stamps) >= RATE_LIMIT:
        _hits[ip] = stamps
        return True
    stamps.append(now)
    _hits[ip] = stamps
    return False


def _platform_for(host):
    host = host.lower()
    for suffix, platform in ALLOWED_HOSTS:
        if host == suffix or host.endswith("." + suffix):
            return platform
    return None


def _validate_url(raw_url):
    """Return (platform, parsed) or raise ValueError with a safe message."""
    if not raw_url or len(raw_url) > 2048:
        raise ValueError("missing or too long url parameter")
    parsed = urlparse(raw_url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("only http/https URLs are allowed")
    host = (parsed.hostname or "").lower()
    if not host:
        raise ValueError("URL has no host")
    platform = _platform_for(host)
    if not platform:
        raise ValueError("unsupported video platform: %s" % host)
    # SSRF guard: the host must not resolve to a private/loopback/link-local
    # address (blocks 169.254.169.254 cloud metadata, 10/172.16/192.168
    # internals, localhost, ...). The allowlist above is the primary defence
    # (only known video platforms can be fetched at all); this check stops a
    # poisoned DNS answer for an allowlisted name pointing at an internal IP.
    # NOTE: we deliberately do NOT require ip.is_global: this VM's egress
    # proxy resolves every host to 198.18.72.x (RFC 2544 benchmarking range),
    # which is_global=False but is harmless here. 198.18/15 is not in the
    # blocklist below, but it can only ever be reached for an allowlisted
    # video host, never for an arbitrary internal target.
    try:
        infos = socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
    except socket.gaierror:
        raise ValueError("could not resolve host: %s" % host)
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or \
                ip.is_multicast or ip.is_reserved or ip.is_unspecified:
            # ip.is_private covers RFC 1918 + CGNAT + benchmarking ranges in
            # some Python versions, so exempt the sandbox proxy range only.
            if ip in ipaddress.ip_network("198.18.0.0/15"):
                continue
            raise ValueError("host resolves to a non-public IP")
    return platform, parsed


def _safe_filename(title):
    name = re.sub(r"[^A-Za-z0-9 _.\-]+", "", (title or "video").strip())
    name = re.sub(r"\s+", " ", name).strip(" .") or "video"
    return name[:120]


def _ydl_opts(extra=None):
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "skip_download": True,
        # YouTube: the default web client is bot-blocked
        # ("Sign in to confirm you're not a bot"). The android client works
        # from most networks; other clients are tried in order when one
        # fails (Render's Singapore IP is flagged harder than most).
        # NOTE: keep this list in sync with the /download subprocess args.
        "extractor_args": {"youtube": {"player_client": ["android", "web", "ios", "tv_embedded", "mweb"]}},
        "socket_timeout": 60,
    }
    if extra:
        opts.update(extra)
    return opts


def _extract_info(ydl, url):
    """extract_info with one retry (YouTube's datacenter-IP blocking is
    often transient / per-request, so a second attempt with a fresh set of
    player-client tries can succeed where the first failed)."""
    last_exc = None
    for attempt in range(2):
        try:
            return ydl.extract_info(url, download=False)
        except Exception as exc:  # DownloadError and friends
            last_exc = exc
            if attempt == 0:
                time.sleep(3)
    raise last_exc


def _log(action, platform, video_id=""):
    # Never log full URLs (they can contain tokens); host/platform + id only.
    print(json.dumps({"action": action, "platform": platform, "id": video_id,
                      "ip": _client_ip()}), flush=True)


@app.errorhandler(404)
def _not_found(_e):
    return jsonify({"ok": False, "error": "not found"}), 404


@app.errorhandler(405)
def _method_not_allowed(_e):
    return jsonify({"ok": False, "error": "method not allowed"}), 405


@app.route("/health")
def health():
    return jsonify({"ok": True})


@app.route("/resolve")
def resolve():
    if _rate_limited(_client_ip()):
        return jsonify({"ok": False, "error": "rate limit exceeded (20/min)"}), 429
    raw_url = request.args.get("url", "")
    try:
        platform, parsed = _validate_url(raw_url)
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400

    try:
        with yt_dlp.YoutubeDL(_ydl_opts()) as ydl:
            info = _extract_info(ydl, raw_url)
    except yt_dlp.utils.DownloadError as exc:
        msg = str(exc).splitlines()[0][:300]
        return jsonify({"ok": False, "error": "could not resolve video: %s" % msg}), 422
    except Exception as exc:  # never leak a stack trace
        return jsonify({"ok": False, "error": "could not resolve video: %s" % str(exc)[:200]}), 422

    if not info:
        return jsonify({"ok": False, "error": "no video found at that URL"}), 422

    _log("resolve", platform, info.get("id", ""))

    formats = []
    seen_heights = {}
    for fmt in info.get("formats") or []:
        if fmt.get("vcodec") in (None, "none"):
            continue  # audio-only
        size = fmt.get("filesize") or fmt.get("filesize_approx")
        if size and size > MAX_BYTES:
            continue
        height = fmt.get("height") or 0
        ext = fmt.get("ext") or "mp4"
        label = ("%dp %s" % (height, ext.upper())) if height else ext.upper()
        entry = {
            "format_id": fmt.get("format_id"),
            "label": label,
            "ext": ext,
            "filesize": size,
            "width": fmt.get("width"),
            "height": height or None,
        }
        # Keep one entry per height: prefer the one with a known size, then mp4.
        prev = seen_heights.get(height)
        if prev is None or (not prev["filesize"] and entry["filesize"]) or (
            prev["ext"] != "mp4" and entry["ext"] == "mp4"
        ):
            seen_heights[height] = entry
    formats = sorted(seen_heights.values(), key=lambda f: f["height"] or 0)

    return jsonify({
        "ok": True,
        "title": info.get("title"),
        "platform": platform,
        "duration": info.get("duration"),
        "uploader": info.get("uploader"),
        "formats": formats,
    })


@app.route("/download")
def download():
    if _rate_limited(_client_ip()):
        return jsonify({"ok": False, "error": "rate limit exceeded (20/min)"}), 429
    raw_url = request.args.get("url", "")
    format_id = request.args.get("format_id", "") or "best[ext=mp4]/best"
    if not re.fullmatch(r"[A-Za-z0-9_\-\[\]/=+]+", format_id):
        return jsonify({"ok": False, "error": "invalid format_id"}), 400
    try:
        platform, parsed = _validate_url(raw_url)
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400

    # Resolve metadata first (title + size check) without downloading.
    try:
        with yt_dlp.YoutubeDL(_ydl_opts()) as ydl:
            info = _extract_info(ydl, raw_url)
    except yt_dlp.utils.DownloadError as exc:
        return jsonify({"ok": False, "error": "could not resolve video: %s" % str(exc).splitlines()[0][:300]}), 422
    except Exception as exc:
        return jsonify({"ok": False, "error": "could not resolve video: %s" % str(exc)[:200]}), 422
    if not info:
        return jsonify({"ok": False, "error": "no video found at that URL"}), 422

    _log("download", platform, info.get("id", ""))

    title = _safe_filename(info.get("title") or "video")
    # Pick the requested format's extension for the filename/content type.
    ext = "mp4"
    for fmt in info.get("formats") or []:
        if str(fmt.get("format_id")) == format_id:
            ext = fmt.get("ext") or "mp4"
            size = fmt.get("filesize") or fmt.get("filesize_approx")
            if size and size > MAX_BYTES:
                return jsonify({"ok": False, "error": "file exceeds 512 MB limit"}), 413
            break
    content_type = {"mp4": "video/mp4", "webm": "video/webm"}.get(ext, "video/mp4")

    # Stream yt-dlp's output to the client (proxied bytes, never a redirect).
    # Use the venv's python -m yt_dlp so the deployed image needs no binary.
    cmd = [
        sys.executable, "-m", "yt_dlp",
        "--no-playlist", "--quiet", "--no-warnings",
        "--extractor-args", "youtube:player_client=android,web,ios,tv_embedded,mweb",
        "-f", format_id, "-o", "-", raw_url,
    ]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def generate():
        sent = 0
        try:
            while True:
                chunk = proc.stdout.read(64 * 1024)
                if not chunk:
                    break
                sent += len(chunk)
                if sent > MAX_BYTES:
                    proc.kill()
                    raise ValueError("file exceeds 512 MB limit")
                yield chunk
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait()

    filename = "%s.%s" % (title, ext)
    headers = {
        "Content-Disposition": 'attachment; filename="%s"' % filename,
        "Content-Type": content_type,
    }
    return Response(generate(), headers=headers, direct_passthrough=True)


if __name__ == "__main__":
    app.run(host=HOST, port=PORT, threaded=True)
