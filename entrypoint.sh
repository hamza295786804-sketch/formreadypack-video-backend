#!/bin/sh
# Entrypoint: start Cloudflare WARP (free egress) if available, then the app.
# WARP runs wgcf + wireproxy in userspace (no root, no kernel module).
# If WARP cannot start (UDP blocked, registration fails), the app still
# starts and yt-dlp runs direct (no proxy) — WARP is best-effort.
set -e
cd /app

# Register a WARP account once (persisted in the container's writable layer;
# Railway/Render redeploys start fresh, so registration runs on each deploy).
if [ ! -f /app/wgcf-profile.conf ]; then
  echo "[entrypoint] registering WARP account..."
  if /usr/local/bin/wgcf register --accept-tos >/tmp/wgcf-register.log 2>&1; then
    /usr/local/bin/wgcf generate >/tmp/wgcf-generate.log 2>&1 || true
    # SOCKS5 proxy for yt-dlp (and an HTTP proxy on 25345, unused by the app).
    {
      echo ""
      echo "[Socks5]"
      echo "BindAddress = 127.0.0.1:25344"
      echo ""
      echo "[HttpProxy]"
      echo "BindAddress = 127.0.0.1:25345"
    } >> /app/wgcf-profile.conf
    echo "[entrypoint] WARP profile generated"
  else
    echo "[entrypoint] WARP registration FAILED (see /tmp/wgcf-register.log) — continuing without WARP"
  fi
fi

# Start wireproxy (SOCKS5 on 127.0.0.1:25344) in the background if we have a profile.
if [ -f /app/wgcf-profile.conf ]; then
  echo "[entrypoint] starting wireproxy..."
  /usr/local/bin/wireproxy -c /app/wgcf-profile.conf >/tmp/wireproxy.log 2>&1 &
  WIREPROXY_PID=$!
  # Wait up to 20s for the SOCKS port to answer.
  for i in $(seq 1 20); do
    if (echo > /dev/tcp/127.0.0.1/25344) 2>/dev/null; then
      echo "[entrypoint] wireproxy SOCKS up on 127.0.0.1:25344"
      export WARP_PROXY="socks5://127.0.0.1:25344"
      break
    fi
    sleep 1
  done
  if [ -z "$WARP_PROXY" ]; then
    echo "[entrypoint] wireproxy did NOT come up in 20s — continuing without WARP (see /tmp/wireproxy.log)"
    kill $WIREPROXY_PID 2>/dev/null || true
  fi
fi

echo "[entrypoint] starting app (WARP_PROXY=${WARP_PROXY:-none})"
exec python app.py
