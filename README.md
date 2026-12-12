# WebDocs

Self-hosted Markdown documentation portal with live WYSIWYG editing, interactive dependency/knowledge maps, requirements and test-coverage traceability, multi-project isolation, role/group/domain access control, passwordless Email OTP + TOTP 2FA, and an integrated Streamable HTTP MCP server.

- **Runtime:** Python 3 standard library only (`serve.py`, zero third-party Python packages, SQLite-backed search/graph index).
- **Frontend:** TypeScript + Svelte 5 islands compiled at build time (strict `style-src 'self'` CSP, zero runtime CDN calls).

---

## Quick Start

### Option 1: Docker Compose (Recommended for Production / Self-Hosting)

```bash
mkdir -p deploy/data/docs deploy/data/auth deploy/data/index
cp deploy/config.production.example.json deploy/data/config.json
cp deploy/.env.example deploy/.env
chmod 600 deploy/.env
# Edit deploy/data/config.json (allowedHosts, auth.smtp, trustedProxies, branding)
# and set WEBDOC_AUTH_KEY (openssl rand -hex 32) in deploy/.env

# Ensure persistent volumes are writable by container UID/GID 10001
sudo chown -R 10001:10001 deploy/data/docs deploy/data/auth deploy/data/index

docker compose -f deploy/docker-compose.yml up -d --build
```

Create the first administrator offline (never over HTTP):

```bash
docker exec -it webdoc python -B /app/bootstrap_admin.py \
  --config /data/config.json --username admin --email you@example.com --passwordless
```

Reverse-proxy templates are included in [deploy/Caddyfile.example](deploy/Caddyfile.example) and [deploy/nginx.conf.example](deploy/nginx.conf.example).

### Option 2: Prebuilt Release Archive (Python 3 Only, No Node.js)

Download the latest `webdoc-v*.tar.gz` or `.zip` from GitHub Releases, unpack it, and run:

```bash
python3 serve.py
```

Open `http://127.0.0.1:8000`.

### Option 3: Build from Source

Requires Node.js 20.19+ / 22.12+ / 24+ (build-time only) and Python 3.10+:

```bash
npm ci
npm run build
python3 serve.py
```

Run checks and tests:

```bash
npm run check
npm run lint
npm test
python3 -m unittest discover -s tests/unit -p 'test_*.py'
```

---

## Configuration & Documentation

- **[SETUP.md](SETUP.md)** — Complete setup, configuration, multi-project, accounts, test-runner, and production deployment guide.
- **[docs/reference/config.md](docs/reference/config.md)** — Full `config.json` key reference (sources, branding, auth, Email OTP, TOTP 2FA, dynamic groups, domain admins, MCP, security headers, limits).
- **[deploy/config.production.example.json](deploy/config.production.example.json)** — Hardened production configuration template.
- **[deploy/.env.example](deploy/.env.example)** — Environment variables template (`WEBDOC_AUTH_KEY`, `WEBDOC_SMTP_PASSWORD`, `WEBDOC_CONFIG`, `WEBDOC_INDEX_DIR`).

## License

MIT — see [LICENSE](LICENSE).
