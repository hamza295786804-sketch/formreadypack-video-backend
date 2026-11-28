# FormReadyPack video download backend

Small Flask service that wraps **yt-dlp**. It lets the FormReadyPack video
downloader serve YouTube / TikTok / Facebook / Instagram — platforms the
Cloudflare Worker cannot handle, because a Worker cannot run yt-dlp.

The service **proxies the bytes** through the server. It never redirects the
visitor to the CDN/googlevideo URL: those URLs are IP-locked (TikTok's CDN
refuses datacenter IPs) or throttled, so a redirect fails for real visitors.

Free only: no paid services, no API keys. The deploy targets below are both
free tiers.

## Run locally

```bash
cd backend
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python app.py        # listens on 0.0.0.0:5000
```

Requires Python 3.11+ and ffmpeg on PATH (yt-dlp uses it for merging
separate audio/video formats; the combined mp4 formats used here play
without it, but install it anyway). The venv installs Flask + yt-dlp.

## Endpoints

| Method | Path | Description |
|---|---|---|
| GET | `/health` | `{"ok": true}` |
| GET | `/resolve?url=<video URL>` | JSON: `title`, `platform`, `duration` (seconds), `uploader`, `formats[]`. Each format: `format_id`, `label` (e.g. `"720p MP4"`), `ext`, `filesize` (bytes, may be null), `width`, `height`. |
| GET | `/download?url=<video URL>&format_id=<id>` | Streams the video file: `Content-Disposition: attachment; filename="<safe title>.mp4"`, `Content-Type: video/mp4` (or `video/webm`). |

Errors are always clean JSON, never a stack trace:
`{"ok": false, "error": "..."}` with HTTP 400 (bad/unsupported URL),
422 (video unresolvable), 413 (file over the size cap), 429 (rate limit).

### YouTube note

The default YouTube web client is bot-blocked ("Sign in to confirm you're
not a bot"). The service uses
`--extractor-args youtube:player_client=android,web` — the android client
works, web is the fallback. YouTube downloads can be slow/throttled
(observed 11 s for a 614 KB clip; an earlier standalone test took ~80 s),
so clients should allow long timeouts on `/download`.

## Environment variables

| Var | Default | Meaning |
|---|---|---|
| `PORT` | `5000` | Listen port |
| `HOST` | `0.0.0.0` | Listen host |
| `MAX_BYTES` | `536870912` (512 MiB) | Max file size; larger files are refused (413) |

## Safety / abuse basics

- Only `http`/`https` URLs; the host must be on the allowlist in `app.py`
  (`ALLOWED_HOSTS` — youtube.com, youtu.be, tiktok.com, facebook.com,
  fb.watch, instagram.com, archive.org, commons.wikimedia.org,
  framatube.org, peertube.tv, peertube2.cpy.re). Anything else → 400.
- SSRF guard: the host must not resolve to a private/loopback/link-local
  address (blocks `169.254.169.254` cloud metadata, `10/172.16/192.168`,
  localhost). The allowlist is the primary defence; the DNS check stops a
  poisoned answer for an allowlisted name.
- Per-IP rate limit: 20 requests/minute per IP across `/resolve` +
  `/download` (429 beyond).
- No full URLs are logged — only platform + video id + client IP.
- Files over 512 MB are refused. The server never stores videos on disk;
  bytes stream straight through.

## Local test results (29 Nov 2026, this VM)

Server started with `.venv/bin/python app.py`; all timings wall-clock.

| Test | Result |
|---|---|
| `GET /health` | `{"ok": true}` — 200 |
| `GET /resolve` TikTok `https://www.tiktok.com/@tiktok/video/7710348513128828191` | 200 in **2.2 s**. Title "one TikTok DM sent @Chef Moe…", duration 95 s, platform `tiktok`. Formats: 1024p MP4 5,810,447 B; 1280p MP4 12,884,340 B; 1920p MP4 13,491,979 B |
| `GET /resolve` YouTube `https://www.youtube.com/watch?v=jNQXAC9IVRw` | 200 in **5.4 s**. "Me at the zoo", 19 s, platform `youtube`. Format: 240p MP4, format_id `18`, 635,110 B |
| `GET /download` TikTok, format `h264_720p_1075184-0` | 200 in **15.3 s**. **12,884,340 bytes**, `file` → `ISO Media, MP4 Base Media v1`, ffprobe duration 95.87 s. Headers: `Content-Disposition: attachment; filename="one TikTok DM sent Chef Moe to the grocery store with 5 and gave hi.mp4"`, `Content-Type: video/mp4` |
| `GET /download` YouTube, format `18` | 200 in **11.2 s**. **629,172 bytes**, `file` → `ISO Media, MP4 v2` |
| `GET /resolve?url=https://example.com/not-a-video` | 400 `{"ok": false, "error": "unsupported video platform: example.com"}` |
| `GET /resolve` `http://169.254.169.254/...`, `http://127.0.0.1/...`, `ftp://...`, `https://vimeo.com/...` | All 400, clean JSON errors, no stack traces |
| SSRF DNS check (unit test with mocked DNS) | Metadata IP `169.254.169.254` → rejected; RFC1918 `10.0.0.5` → rejected; sandbox proxy range `198.18.72.x` → allowed (this VM resolves every host there; see note in `app.py`) |
| Rate limit: 25 rapid `/resolve` calls from one IP | 11× 400 then **14× 429** — limit enforced |

## Deploy (not done — pick one)

### Option A — Hugging Face Spaces (recommended)

- Create a Space with the **Docker SDK**, Python 3.11 base image.
- Add a `Dockerfile` in the Space that installs ffmpeg
  (`apt-get install -y ffmpeg`), copies this folder, runs
  `pip install -r requirements.txt`, and starts
  `python app.py` (Spaces sets `$PORT`; the app reads it).
- Free tier: CPU Basic (2 vCPU, 16 GB RAM) is free; **the Space sleeps
  after inactivity** (a few hours without traffic) and takes ~30–60 s to
  wake on the next request. That is fine for a downloader used a few times
  a day, but the first request after sleep will be slow.
- No card required for a free Space.

### Option B — Render free web service

- New Web Service → Python runtime → point it at this repo/folder,
  build command `pip install -r requirements.txt`, start command
  `python app.py` (Render sets `$PORT`).
- Free tier: 512 MB RAM, shared CPU; **sleeps after 15 minutes of
  inactivity** and takes ~30–60 s to wake. 750 free instance-hours/month
  (one service fits easily). No card required.
- Downside vs Spaces: 512 MB RAM is tight if several large downloads run
  at once (the app streams, so memory stays low, but concurrent
  downloads each hold a yt-dlp process).

**Recommendation: Hugging Face Spaces (Docker SDK).** More RAM, and the
sleep behaviour is the same class of problem on both free tiers — but
Spaces gives 16 GB vs Render's 512 MB, which matters if two visitors
download at once. Either way the Blogger tool / Worker should call this
backend with a generous timeout (120 s+) and show "waking up, please
wait" if the first request is slow.

## Wiring it up (next step, not done here)

1. Deploy to the chosen host, note the public base URL.
2. In the Cloudflare video Worker (`~/workspace/video-tools/worker.mjs`),
   add a `backend` provider path: for YouTube/TikTok/Facebook/Instagram
   URLs, call `<backend>/resolve?url=...` and use `<backend>/download?...`
   as the download link instead of refusing. Keep the existing
   archive/commons/peertube providers in the Worker (they are fast and
   free); only route the yt-dlp platforms to the backend.
3. Re-run the Blogger-tool live test (TikTok + YouTube links) after wiring.
