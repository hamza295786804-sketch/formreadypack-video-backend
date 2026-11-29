#!/usr/bin/env python3
"""FormReadyPack video download backend (free tier).

Small Flask service that wraps yt-dlp. It resolves a video URL to a list of
downloadable formats and proxies the chosen file back to the caller — it never
redirects to the CDN URL, because those URLs can be IP-locked (TikTok's CDN
refuses datacenter IPs, YouTube's googlevideo URLs are throttled/blocked).

YouTube is special: Render's datacenter IPs are bot-blocked by YouTube, so
yt-dlp cannot resolve YouTube there at all. For YouTube the backend resolves
through a public Invidious instance instead (format ids start with "iv-"),
downloads the separate video + audio streams and muxes them into one MP4
with ffmpeg. If the YOUTUBE_COOKIES env var is set (Netscape-format
cookies.txt content from the tool's own YouTube account), yt-dlp uses it
for YouTube and the Invidious route is skipped — this is how other
downloader sites do it: the service runs its own account session, the
visitor never provides one. No API key.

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
  YOUTUBE_COOKIES  Netscape-format cookies.txt content (the tool's own
                   YouTube account). Written once to a 0600 temp file and
                   passed to yt-dlp for YouTube only; cookies are
                   domain-scoped, so they never go to other sites.

Free-tier deploy targets (see README.md): Hugging Face Spaces (Docker SDK)
or Render free web service. No paid services, no API keys.
"""

import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from urllib.parse import urlparse

from flask import Flask, Response, jsonify, request

import yt_dlp

app = Flask(__name__)

PORT = int(os.environ.get("PORT", "5000"))
HOST = os.environ.get("HOST", "0.0.0.0")
MAX_BYTES = int(os.environ.get("MAX_BYTES", str(512 * 1024 * 1024)))

# PO Token provider (bgutil) base URL for YouTube: an HTTP service that
# generates Proof-of-Origin tokens so yt-dlp can bypass YouTube's
# "Sign in to confirm you're not a bot" wall from flagged datacenter IPs.
# Set on Railway to the provider service URL; empty = no PO token provider.
POT_PROVIDER_URL = (os.environ.get("POT_PROVIDER_URL") or "").strip()
# Cloudflare WARP egress (free): when the entrypoint starts wireproxy it
# sets WARP_PROXY=socks5://127.0.0.1:25344. Routing yt-dlp through WARP
# changes the egress IP to Cloudflare's range, which YouTube flags far
# less than Railway/Render datacenter IPs. If unset, yt-dlp runs direct.
WARP_PROXY = (os.environ.get("WARP_PROXY") or "").strip()
# Cloudflare Worker fetch proxy: the backends' datacenter IPs are blocked
# by YouTube, so Invidious googlevideo downloads are routed through the
# video Worker's /fetch endpoint (Cloudflare IPs are allowed). The Worker
# only proxies googlevideo.com URLs. Empty = fetch googlevideo directly.
FETCH_PROXY_URL = (os.environ.get("FETCH_PROXY_URL") or
                   "https://formreadypack-video.hamza295786804.workers.dev/fetch").strip()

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
  ("dailymotion.com", "dailymotion"),
  ("dai.ly", "dailymotion"),
  ("rumble.com", "rumble"),
    ("archive.org", "archive"),
    ("commons.wikimedia.org", "wikimedia"),
    ("upload.wikimedia.org", "wikimedia"),
    ("framatube.org", "peertube"),
  
    ("peertube.tv", "peertube"),
    ("peertube2.cpy.re", "peertube"),
]

RATE_LIMIT = 20
RATE_WINDOW = 60
_hits = {}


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
    try:
        infos = socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
    except socket.gaierror:
        raise ValueError("could not resolve host: %s" % host)
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or \
                ip.is_multicast or ip.is_reserved or ip.is_unspecified:
            if ip in ipaddress.ip_network("198.18.0.0/15"):
                continue
            raise ValueError("host resolves to a non-public IP")
    return platform, parsed


def _safe_filename(title):
    name = re.sub(r"[^A-Za-z0-9 _.\-]+", "", (title or "video").strip())
    name = re.sub(r"\s+", " ", name).strip(" .") or "video"
    return name[:120]


_COOKIES_PATH = None
_COOKIES_CHECKED = False


def _cookies_path():
    """Path to the YouTube cookies file, or None.

    The tool's own YouTube account session, supplied as Netscape-format
    cookies.txt content in the YOUTUBE_COOKIES env var. Written once to a
    0600 temp file. This is the standard way downloader services work: the
    service runs its own account, the visitor never provides one."""
    global _COOKIES_PATH, _COOKIES_CHECKED
    if _COOKIES_CHECKED:
        return _COOKIES_PATH
    _COOKIES_CHECKED = True
    content = (os.environ.get("YOUTUBE_COOKIES") or "").strip()
    if not content:
        return None
    path = "/tmp/youtube_cookies.txt"
    try:
        with open(path, "w") as fh:
            fh.write(content if content.endswith("\n") else content + "\n")
        os.chmod(path, 0o600)
        _COOKIES_PATH = path
    except Exception:
        _COOKIES_PATH = None
    return _COOKIES_PATH


def _ydl_opts(extra=None, player_client=None):
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "skip_download": True,
        "extractor_args": {"youtube": {"player_client": player_client or ["android", "web", "ios", "tv_embedded", "mweb"], "fetch_pot": ["always"]}},
        "socket_timeout": 60,
    }
    # WARP egress: route yt-dlp through the Cloudflare WARP SOCKS proxy
    # when it is up (entrypoint sets WARP_PROXY). Without it, YouTube
    # bot-blocks the host's datacenter IP.
    if WARP_PROXY:
        opts["proxy"] = WARP_PROXY
        opts["force_ipv4"] = True
    # PO Token provider: when POT_PROVIDER_URL is set, yt-dlp fetches a
    # Proof-of-Origin token from it so YouTube's bot wall is bypassed.
    if POT_PROVIDER_URL:
        opts["extractor_args"]["youtubepot-bgutilhttp"] = {"base_url": [POT_PROVIDER_URL]}
    cookies = _cookies_path()
    if cookies:
        opts["cookiefile"] = cookies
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
        except Exception as exc:
            last_exc = exc
            if attempt == 0:
                time.sleep(3)
    raise last_exc


def _log(action, platform, video_id=""):
    print(json.dumps({"action": action, "platform": platform, "id": video_id,
                      "ip": _client_ip()}), flush=True)


def _cleanup_tmp(tmp_dir):
    """Remove a download temp directory and everything in it (best effort)."""
    if tmp_dir:
        shutil.rmtree(tmp_dir, ignore_errors=True)


INVIDIOUS_INSTANCES = [
    "https://yt.chocolatemoo53.com",
  "https://invidious.slipfox.xyz",
    "https://inv.nadeko.net",
    "https://invidious.nerdvpn.de",
    "https://invidious.private.coffee",
]
_INVIDIOUS_TIMEOUT = 15


def _youtube_id(raw_url):
    """Extract the 11-char YouTube video id from a watch/shorts/live/embed
    or youtu.be URL, or None."""
    m = re.search(r"[?&]v=([A-Za-z0-9_-]{11})", raw_url)
    if m:
        return m.group(1)
    m = re.search(r"(?:youtu\.be/|/(?:shorts|live|embed)/)([A-Za-z0-9_-]{11})", raw_url)
    return m.group(1) if m else None


def _invidious_info(video_id):
    """Fetch video info from a public Invidious instance. Returns the parsed
    JSON dict, or None when every instance fails."""
    for base in INVIDIOUS_INSTANCES:
        try:
            req = urllib.request.Request(
                base + "/api/v1/videos/" + video_id,
                headers={"User-Agent": "FormReadyPack-video-backend/1.0"},
            )
            with urllib.request.urlopen(req, timeout=_INVIDIOUS_TIMEOUT) as resp:
                if resp.status != 200:
                    continue
                data = json.load(resp)
            if data.get("adaptiveFormats"):
                return data
        except Exception:
            continue
    return None


def _invidious_formats(info):
    """Build our format list from Invidious adaptiveFormats. Each entry pairs
    one MP4 video stream with the best m4a audio stream (itag 140); the
    download step muxes them into a single MP4."""
    audio = None
    for fmt in info.get("adaptiveFormats") or []:
        if fmt.get("type", "").startswith("audio") and fmt.get("container") == "m4a":
            if str(fmt.get("itag")) == "140":
                audio = fmt
                break
    if audio is None:
        for fmt in info.get("adaptiveFormats") or []:
            if fmt.get("type", "").startswith("audio") and fmt.get("container") == "m4a":
                audio = fmt
                break
    seen = {}
    for fmt in info.get("adaptiveFormats") or []:
        if not fmt.get("type", "").startswith("video"):
            continue
        if fmt.get("container") != "mp4":
            continue
        height = 0
        size = fmt.get("size") or ""
        if "x" in str(size):
            try:
                height = int(str(size).split("x")[1])
            except ValueError:
                height = 0
        if not height:
            m = re.search(r"(\d+)p", fmt.get("qualityLabel") or "")
            height = int(m.group(1)) if m else 0
        if height <= 0:
            continue
        width = 0
        if "x" in str(size):
            try:
                width = int(str(size).split("x")[0])
            except ValueError:
                width = 0
        fid = "iv-%s+%s" % (fmt.get("itag"), audio.get("itag") if audio else "none")
        entry = {
            "format_id": fid,
            "label": "%dp MP4" % height,
            "ext": "mp4",
            "filesize": None,
            "width": width or None,
            "height": height,
        }
        if height not in seen:
            seen[height] = entry
    formats = sorted(seen.values(), key=lambda f: f["height"] or 0)
    return formats, audio


def _fetch_to_file(url, dest, limit):
    """Download a URL to a file, enforcing a byte limit. Returns bytes written.
    googlevideo URLs go through the Cloudflare Worker fetch proxy (the
    backends' datacenter IPs are blocked by YouTube; Cloudflare's are not)."""
    fetch_url = url
    if FETCH_PROXY_URL and ".googlevideo.com" in url:
        fetch_url = FETCH_PROXY_URL + "?u=" + urllib.parse.quote(url, safe="")
    req = urllib.request.Request(fetch_url, headers={
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                      "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36",
    })
    written = 0
    with urllib.request.urlopen(req, timeout=600) as resp, open(dest, "wb") as fh:
        while True:
            chunk = resp.read(256 * 1024)
            if not chunk:
                break
            written += len(chunk)
            if written > limit:
                raise ValueError("file exceeds limit")
            fh.write(chunk)
    return written


def _download_invidious(raw_url, format_id):
    """Download a YouTube video via Invidious stream URLs (video + audio
    muxed into one MP4 with ffmpeg). format_id looks like iv-<video>+<audio>."""
    video_id = _youtube_id(raw_url)
    if not video_id:
        return jsonify({"ok": False, "error": "could not read YouTube video id"}), 400
    parts = format_id[3:].split("+")
    video_itag = parts[0]
    audio_itag = parts[1] if len(parts) > 1 else "none"
    info = _invidious_info(video_id)
    if not info:
        return jsonify({"ok": False, "error": "YouTube lookup failed (all mirrors down)"}), 502
    video_url = None
    audio_url = None
    for fmt in info.get("adaptiveFormats") or []:
        if str(fmt.get("itag")) == video_itag and fmt.get("type", "").startswith("video"):
            video_url = fmt.get("url")
        if audio_itag != "none" and str(fmt.get("itag")) == audio_itag and fmt.get("type", "").startswith("audio"):
            audio_url = fmt.get("url")
    if not video_url:
        return jsonify({"ok": False, "error": "that quality is no longer available"}), 422
    title = _safe_filename(info.get("title") or "video")
    tmp_dir = tempfile.mkdtemp(prefix="frp-")
    video_path = os.path.join(tmp_dir, "video.mp4")
    audio_path = os.path.join(tmp_dir, "audio.m4a")
    out_path = os.path.join(tmp_dir, "video-out.mp4")
    try:
        _fetch_to_file(video_url, video_path, MAX_BYTES)
        if audio_url:
            _fetch_to_file(audio_url, audio_path, MAX_BYTES)
        if audio_url and os.path.getsize(audio_path) > 0:
            cmd = ["ffmpeg", "-y", "-i", video_path, "-i", audio_path,
                   "-c", "copy", "-movflags", "+faststart", out_path]
            proc = subprocess.run(cmd, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, timeout=300)
            if proc.returncode != 0 or not os.path.exists(out_path):
                _cleanup_tmp(tmp_dir)
                return jsonify({"ok": False, "error": "could not combine video and audio"}), 422
            final_path = out_path
        else:
            final_path = video_path
        file_size = os.path.getsize(final_path)
        if file_size <= 0 or file_size > MAX_BYTES:
            _cleanup_tmp(tmp_dir)
            return jsonify({"ok": False, "error": "file exceeds 512 MB limit"}), 413

        def generate():
            try:
                with open(final_path, "rb") as fh:
                    while True:
                        chunk = fh.read(256 * 1024)
                        if not chunk:
                            break
                        yield chunk
            finally:
                _cleanup_tmp(tmp_dir)

        filename = "%s.mp4" % title
        headers = {
            "Content-Disposition": 'attachment; filename="%s"' % filename,
            "Content-Type": "video/mp4",
            "Content-Length": str(file_size),
        }
        return Response(generate(), headers=headers, direct_passthrough=True)
    except ValueError:
        _cleanup_tmp(tmp_dir)
        return jsonify({"ok": False, "error": "file exceeds 512 MB limit"}), 413
    except Exception as exc:
        _cleanup_tmp(tmp_dir)
        return jsonify({"ok": False, "error": "YouTube download failed: %s" % str(exc)[:200]}), 502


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

    # YouTube: yt-dlp is bot-blocked on datacenter IPs (Railway/Render),
    # so try the Invidious mirrors FIRST — they return the full adaptive
    # format list including 720p/1080p (video-only) paired with m4a audio,
    # and their googlevideo URLs download fine from any IP. Only fall
    # through to yt-dlp if every Invidious mirror fails. (Cookies, when
    # set, still use yt-dlp first — the tool's own account session.)
    if platform == "youtube" and not _cookies_path():
        video_id = _youtube_id(raw_url)
        if video_id:
            info = _invidious_info(video_id)
            if info:
                formats, _audio = _invidious_formats(info)
                if formats:
                    _log("resolve", platform, video_id)
                    return jsonify({
                        "ok": True,
                        "title": info.get("title"),
                        "platform": platform,
                        "duration": info.get("lengthSeconds"),
                        "uploader": info.get("author") or "",
                        "formats": formats,
                    })

    # YouTube: try yt-dlp's default clients + mweb first (the PO-token
    # guide's recommended combination; mweb is the client the token is
    # minted for). Through WARP egress this returns the full DASH list
    # (720p/1080p/4K). If it is blocked, fall back to the Android client
    # (360p muxed) instead of failing outright.
    # NOTE: the TV client was tried and made YouTube fail entirely
    # (bot-wall on all clients), so it is NOT in the chain.
    info = None
    last_err = None
    for clients in (["default", "mweb"], ["android"]):
        try:
            with yt_dlp.YoutubeDL(_ydl_opts(player_client=clients)) as ydl:
                info = _extract_info(ydl, raw_url)
            break
        except Exception as exc:
            last_err = exc
            continue
    if info is None:
        msg = str(last_err).splitlines()[0][:300] if last_err else "no video found"
        return jsonify({"ok": False, "error": "could not resolve video: %s" % msg}), 422

    _log("resolve", platform, info.get("id", ""))

    formats = []
    seen_heights = {}
    # Best audio-only stream, for pairing with DASH video-only formats so
    # HD downloads include sound (yt-dlp merges video+audio with ffmpeg).
    # Prefer m4a (format 140), else the highest-bitrate audio stream.
    audio_fmt = None
    for fmt in info.get("formats") or []:
        if fmt.get("vcodec") in (None, "none") and fmt.get("acodec") not in (None, "none"):
            if audio_fmt is None or fmt.get("format_id") == "140" or (
                (fmt.get("abr") or 0) > (audio_fmt.get("abr") or 0)
                and audio_fmt.get("format_id") != "140"
            ):
                audio_fmt = fmt
    audio_id = audio_fmt.get("format_id") if audio_fmt else None
    audio_size = (audio_fmt.get("filesize") or audio_fmt.get("filesize_approx")) if audio_fmt else None
    for fmt in info.get("formats") or []:
        if fmt.get("vcodec") in (None, "none"):
            continue  # audio-only
        size = fmt.get("filesize") or fmt.get("filesize_approx")
        # Video-only (DASH) streams carry no sound; pair with the best audio
        # so the download is a complete video (yt-dlp merges them).
        fmt_id = fmt.get("format_id")
        if fmt.get("acodec") in (None, "none") and audio_id:
            fmt_id = "%s+%s" % (fmt_id, audio_id)
            if size and audio_size:
                size = size + audio_size
        if size and size > MAX_BYTES:
            continue
        height = fmt.get("height") or 0
        ext = fmt.get("ext") or "mp4"
        label = ("%dp %s" % (height, ext.upper())) if height else ext.upper()
        vcodec = (fmt.get("vcodec") or "").lower()
        # Browser-playable check: the in-browser cutter (<video> element) can
        # only decode H.264 (avc1). HEVC/H.265 (TikTok's bytevc1) loads metadata
        # but reports no dimensions, so the editor rejects it as "unavailable".
        # Prefer H.264 per height so the cutter's default quality always plays.
        browser_ok = vcodec.startswith("avc") or vcodec == "h264"
        entry = {
            "format_id": fmt_id,
            "label": label,
            "ext": ext,
            "filesize": size,
            "width": fmt.get("width"),
            "height": height or None,
            "vcodec": fmt.get("vcodec"),
            "browser_ok": browser_ok,
        }
        # Keep one entry per height: prefer a browser-playable (H.264) codec,
        # then a known size, then mp4.
        prev = seen_heights.get(height)
        if prev is None or (browser_ok and not prev.get("browser_ok")) or (
            prev.get("browser_ok") == browser_ok
            and ((not prev["filesize"] and entry["filesize"])
                 or (prev["ext"] != "mp4" and entry["ext"] == "mp4"))
        ):
            seen_heights[height] = entry
    # Browser-playable (H.264) first, then HEVC, each by height ascending, so
    # the cutter editor's default quality is one the browser can actually play.
    formats = sorted(
        seen_heights.values(),
        key=lambda f: (not f.get("browser_ok", True), f["height"] or 0),
    )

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
    except Valu+eError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400

    # YouTube via Invidious (format ids start with "iv-"): the video and
    # audio streams come from Invidious mirror URLs and are muxed into one
    # MP4 with ffmpeg — no yt-dlp metadata step needed.
    if format_id.startswith("iv-"):
        return _download_invidious(raw_url, format_id)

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
    ext = "mp4"
    for fmt in info.get("formats") or []:
        if str(fmt.get("format_id")) == format_id:
            ext = fmt.get("ext") or "mp4"
            size = fmt.get("filesize") or fmt.get("filesize_approx")
            if size and size > MAX_BYTES:
                return jsonify({"ok": False, "error": "file exceeds 512 MB limit"}), 413
            break
    content_type = {"mp4": "video/mp4", "webm": "video/webm"}.get(ext, "video/mp4")

    tmp_dir = tempfile.mkdtemp(prefix="frp-")
    tmp_path = os.path.join(tmp_dir, "video.mp4")
    cmd = [
        sys.executable, "-m", "yt_dlp",
        "--no-playlist", "--quiet", "--no-warnings",
        "--remux-video", "mp4",
        "--extractor-args", "youtube:player_client=default,mweb;fetch_pot=always",
        "-f", format_id, "-o", tmp_path, raw_url,
    ]
    # WARP egress (same as _ydl_opts): route the download through the
    # Cloudflare WARP SOCKS proxy when it is up.
    if WARP_PROXY:
        _fi = cmd.index("-f")
        cmd[_fi:_fi] = ["--proxy", WARP_PROXY, "--force-ipv4"]
    # PO Token provider (same as _ydl_opts): lets yt-dlp bypass YouTube's
    # bot wall when POT_PROVIDER_URL points at a running provider service.
    if POT_PROVIDER_URL:
        _fi = cmd.index("-f")
        cmd[_fi:_fi] = ["--extractor-args",
                        "youtubepot-bgutilhttp:base_url=%s" % POT_PROVIDER_URL]
    cookies = _cookies_path()
    if cookies:
        cmd[1:1] = ["--cookies", cookies]
    try:
        proc = subprocess.run(cmd, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, timeout=600)
    except subprocess.TimeoutExpired:
        _cleanup_tmp(tmp_dir)
        return jsonify({"ok": False, "error": "download timed out (video too large or source too slow)"}), 504
    if proc.returncode != 0 or not os.path.exists(tmp_path):
        _cleanup_tmp(tmp_dir)
        err = (proc.stderr or b"").decode("utf-8", "replace").strip().splitlines()
        msg = err[-1][:200] if err else "download failed"
        return jsonify({"ok": False, "error": "could not download video: %s" % msg}), 422
    file_size = os.path.getsize(tmp_path)
    if file_size <= 0 or file_size > MAX_BYTES:
        _cleanup_tmp(tmp_dir)
        return jsonify({"ok": False, "error": "file exceeds 512 MB limit"}), 413

    # Range support: the cutter editor (and <video> elements) fetch the
    # file with Range requests — first bytes=0-0 to learn the size, then
    # the slices it needs. Without a 206 + Content-Range answer the editor
    # reports the video as unavailable. Serve the requested slice.
    range_header = (request.headers.get("Range") or "").strip()
    start, end, status = 0, file_size - 1, 200
    if range_header:
        m = re.fullmatch(r"bytes=(\d*)-(\d*)", range_header)
        if not m:
            _cleanup_tmp(tmp_dir)
            return Response("invalid range", status=416,
                            headers={"Content-Range": "bytes */%d" % file_size})
        s, e = m.group(1), m.group(2)
        if s and e:
            start, end = int(s), int(e)
        elif s:
            start, end = int(s), file_size - 1
        elif e:
            start, end = max(0, file_size - int(e)), file_size - 1
        else:
            start, end = 0, file_size - 1
        if start >= file_size or end >= file_size or start > end:
            _cleanup_tmp(tmp_dir)
            return Response("range not satisfiable", status=416,
                            headers={"Content-Range": "bytes */%d" % file_size})
        status = 206
    length = end - start + 1

    def generate():
        try:
            with open(tmp_path, "rb") as fh:
                fh.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = fh.read(min(256 * 1024, remaining))
                    if not chunk:
                        break
                    remaining -= len(chunk)
                    yield chunk
        finally:
            _cleanup_tmp(tmp_dir)

    filename = "%s.%s" % (title, ext)
    headers = {
        "Content-Disposition": 'attachment; filename="%s"' % filename,
        "Content-Type": content_type,
        "Content-Length": str(length),
        "Accept-Ranges": "bytes",
    }
    if status == 206:
        headers["Content-Range"] = "bytes %d-%d/%d" % (start, end, file_size)
    return Response(generate(), status=status, headers=headers,
                    direct_passthrough=True)


if __name__ == "__main__":
    app.run(host=HOST, port=PORT, threaded=True)
