FROM python:3.11-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg curl ca-certificates && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py entrypoint.sh ./
# Cloudflare WARP egress (free): wgcf + wireproxy, userspace, no root.
# WARP changes the container's egress IP to Cloudflare's range, which
# YouTube flags far less than Railway/Render datacenter IPs.
RUN curl -sL -o /usr/local/bin/wgcf https://github.com/ViRb3/wgcf/releases/download/v2.2.31/wgcf_2.2.31_linux_amd64 \
 && chmod +x /usr/local/bin/wgcf \
 && curl -sL https://github.com/pufferffish/wireproxy/releases/download/v1.1.2/wireproxy_linux_amd64.tar.gz | tar xz -C /usr/local/bin wireproxy \
 && chmod +x /usr/local/bin/wireproxy
RUN chmod +x /app/entrypoint.sh
ENV PORT=7860
EXPOSE 7860
CMD ["/app/entrypoint.sh"]
