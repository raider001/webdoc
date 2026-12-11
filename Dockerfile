# syntax=docker/dockerfile:1

# ---- Stage 1: Build browser bundle and assemble release tree ----------------
FROM node:22-slim AS builder
WORKDIR /src

COPY package.json package-lock.json ./
RUN npm ci

COPY . .
RUN npm run build \
    && sed -i 's/\r$//' scripts/make-release.sh \
    && bash scripts/make-release.sh /release

# ---- Stage 2: Minimal Python stdlib-only runtime (no Node, no pip deps) -----
FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    WEBDOC_CONFIG=/data/config.json \
    WEBDOC_INDEX_DIR=/data/index

# Dedicated unprivileged UID/GID
RUN groupadd --gid 10001 webdoc \
    && useradd --uid 10001 --gid 10001 --home-dir /app --shell /usr/sbin/nologin --no-create-home webdoc \
    && mkdir -p /app /data/docs /data/auth /data/index \
    && chown -R webdoc:webdoc /app /data

WORKDIR /app
COPY --from=builder --chown=webdoc:webdoc /release/ /app/

# Remove bundled demo corpus & default config from image; production mounts /data/*
RUN rm -rf /app/docs /app/config.json

USER 10001:10001
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD python -B -c "import json, os, urllib.request; cfg=json.load(open(os.environ.get('WEBDOC_CONFIG', '/data/config.json'))); host=(cfg.get('allowedHosts') or ['127.0.0.1:8000'])[0]; req=urllib.request.Request('http://127.0.0.1:8000/api/auth/me', headers={'Host': host}); urllib.request.urlopen(req, timeout=3).read()"

ENTRYPOINT ["python", "-B", "/app/serve.py"]
CMD ["--config", "/data/config.json", "--host", "0.0.0.0", "--port", "8000"]
