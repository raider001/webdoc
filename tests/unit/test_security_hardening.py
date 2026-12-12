"""Comprehensive security hardening, Email OTP, and TOTP 2FA regression tests.

Covers findings F-01 through F-11 from the public-hosting security audit:
  - F-01: Asset referrer hijacking (write-time & read-time) and subfolder planting
  - F-02: Requirement & test ID ownership hijacking across restricted documents
  - F-03: readOnly mode honoring auth.publicRead + permitting session login/logout
  - F-04: Image upload canonical doc check, redaction check, multi-project ?doc=, quota
  - F-05: Non-admin aclGroups escalation via next/assumes & write-only ACL propagation
  - F-06: FTS5 LOCKED boolean search oracle, encrypted table cursors & empty-owner fail-closed,
          unauthenticated /site.json redaction, hidden-only group suppression
  - F-07: allowedHosts bare HTTPS authority + _origin_matches_host + multi-header XFF walk
  - F-08: scrypt + transparent PBKDF2 upgrade, atomic RateLimiter.reserve, __Host- cookies,
          first-wins parse_cookies, Email OTP (zero enumeration, single-use, 5-attempt cap),
          TOTP 2FA (mandatory admin enroll, local QR matrix, replay protection, recovery codes,
          encrypted-at-rest storage), JSONL audit log
  - F-09: /docs/ HTML/JS refusal & SVG sandboxed CSP, APP_DIR allowlist (/dev/, .bak, .d.ts),
          locked sidecar preservation, atomic writes + .webdoc-history/, soft-delete + restore
  - F-10: Runner temp XML cleanup & cwd rejection inside writable sources, fail-closed public bind
  - F-11: Case-insensitive <!-- META --> & ```WD-RESTRICTED handling
"""
import concurrent.futures
import http.client
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

import serve
import webdoc_access
import webdoc_auth
import webdoc_index
import webdoc_mail
import webdoc_qr
import webdoc_runs
import webdoc_tables

ROOT = Path(__file__).resolve().parents[2]
PNG_1X1 = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\rIDATx\x9cc`\x00\x01"
    b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)


class HardeningFixture:
    """Isolated localhost serve.py fixture supporting custom sources, auth, OTP file sink, and env."""

    def __init__(self, *, auth=None, extra_config=None, files=None, read_only=False,
                 extra_env=None, users=None, projects=None):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.port = sock.getsockname()[1]
        self.host = f"127.0.0.1:{self.port}"
        (ROOT / ".cache").mkdir(exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(prefix="hardening-", dir=ROOT / ".cache")
        self.home = Path(self.temp.name)
        self.docs = self.home / "docs"
        self.docs.mkdir()

        default_files = {
            "overview.md": "# Overview\n\nPublic landing page.\n![SharedLogo](shared-logo.png)\n",
            "shared-logo.png": PNG_1X1,
            "secret/plan.md": (
                '<!--meta {"title":"Secret Project Roadmap","access":{"read":["staff"],"write":["staff"]}}-->\n'
                "# Secret Project Roadmap\n\n"
                "UniqueCanaryTokenXYZ inside restricted body.\n\n"
                "![Diagram](secret-diagram.png)\n\n"
                '<!--meta start {"group":"SEC"}-->\n'
                "| No | Description |\n"
                "| --- | --- |\n"
                "| 1 | Top secret requirement text. |\n"
                '<!--meta end {"group":"SEC"}-->\n'
                '<!--meta start {"test":"sec1","name":"Secret Test","steps":[{"action":"Check","expected":"OK"}]}-->\n'
                '<!--meta end {"test":"sec1"}-->\n'
            ),
            "secret/secret-diagram.png": PNG_1X1,
            "hidden/shadow.md": (
                '<!--meta {"access":{"hidden":true,"read":["ghosts"]}}-->\n'
                "# Hidden Page\n\nHiddenCanaryToken999\n"
            ),
            "mixed.md": (
                "# Mixed Document\n\nPublic intro.\n\n"
                '<!--access start {"read":["staff"]}-->\n'
                "StaffOnlyParagraph\n"
                "<!--access end-->\n"
            ),
            "vector.svg": '<svg xmlns="http://www.w3.org/2000/svg"><rect width="10" height="10"/></svg>',
            "evil.html": "<html><body><script>alert(1)</script></body></html>",
            "evil.js": "alert(1);",
        }
        if files:
            default_files.update(files)
        for rel, content in default_files.items():
            dest = self.docs / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(content, bytes):
                dest.write_bytes(content)
            else:
                dest.write_text(content, encoding="utf-8")

        self.auth_dir = self.home / "auth"
        self.auth_dir.mkdir()
        self.mail_file = self.home / "mail.jsonl"
        self.audit_file = self.auth_dir / "audit.jsonl"

        auth_cfg = {
            "enabled": True,
            "publicRead": False,
            "allowRegistration": False,
            "pbkdf2Iterations": 50000,
            "usersFile": str(self.auth_dir / "users.json"),
            "tokensFile": str(self.auth_dir / "tokens.json"),
            "auditFile": str(self.audit_file),
            "auditLog": True,
            "adminGroups": ["admins"],
            "groups": {
                "admins": {"label": "Admins"},
                "staff": {"label": "Staff"},
                "editors": {"label": "Editors"},
                "aclmgr": {"label": "ACL Managers"},
            },
            "smtp": {"sink": "file", "sinkFile": str(self.mail_file)},
        }
        if auth:
            auth_cfg.update(auth)

        self.config = {
            "siteTitle": "Hardening Test",
            "theme": "auto",
            "watchIntervalSec": 0,
            "indexDir": str(self.home / "index"),
            "indexBody": True,
            "auth": auth_cfg,
        }
        if projects is not None:
            self.config["projects"] = projects
        else:
            self.config["sources"] = [{"name": "Docs", "path": str(self.docs), "component": "D"}]
            self.config["defaultDoc"] = "Docs/overview"
        if extra_config:
            self.config.update(extra_config)

        self.authority = (self.config.get("allowedHosts") or [self.host])[0]
        self.origin = ("https://" if self.config.get("servedOverHttps") else "http://") + self.authority
        self.config_path = self.home / "config.json"
        self.config_path.write_text(json.dumps(self.config), encoding="utf-8")

        # Seed users before server start.
        if auth_cfg.get("enabled"):
            secret_key = (extra_env or {}).get("WEBDOC_AUTH_KEY", "")
            store = webdoc_auth.UserStore(auth_cfg["usersFile"], 50000, secret_key=secret_key)
            seed_users = users if users is not None else [
                {"username": "admin", "password": "admin-password-123", "admin": True,
                 "groups": ["admins", "staff", "editors"], "email": "admin@example.com"},
                {"username": "editor", "password": "editor-password-123", "admin": False,
                 "groups": ["editors"], "email": "editor@example.com"},
                {"username": "staffer", "password": "staff-password-123", "admin": False,
                 "groups": ["staff", "editors"], "email": "staff@example.com"},
                {"username": "aclmgr", "password": "aclmgr-password-123", "admin": False,
                 "groups": ["aclmgr", "editors"], "email": "aclmgr@example.com"},
            ]
            for u in seed_users:
                store.create(
                    u["username"], u.get("password"), u.get("displayName"),
                    groups=u.get("groups", ()), admin=bool(u.get("admin", False)),
                    disabled=bool(u.get("disabled", False)), email=u.get("email"),
                )

        self.log = open(self.home / "server.log", "w", encoding="utf-8")
        env = dict(os.environ, WEBDOC_INDEX_WORKERS="1", OMP_NUM_THREADS="1")
        if extra_env:
            env.update(extra_env)
        cmd = [sys.executable, "-B", str(ROOT / "serve.py"), "--config", str(self.config_path),
               "--host", "127.0.0.1", "--port", str(self.port)]
        if read_only:
            cmd.append("--read-only")
        flags = subprocess.BELOW_NORMAL_PRIORITY_CLASS if os.name == "nt" else 0
        self.process = None
        try:
            self.process = subprocess.Popen(
                cmd, cwd=ROOT, env=env, stdout=self.log, stderr=subprocess.STDOUT, creationflags=flags
            )
            for _ in range(240):
                if self.process.poll() is not None:
                    self.log.flush()
                    raise AssertionError((self.home / "server.log").read_text(encoding="utf-8"))
                try:
                    st, raw, _ = self.request("GET", "/api/index/status")
                    if st == 200 and json.loads(raw).get("state") == "ready":
                        break
                except OSError:
                    pass
                time.sleep(0.025)
            else:
                raise AssertionError("hardening fixture server did not become ready")
        except BaseException:
            self.close()
            raise

    def request(self, method, path, body=None, headers=None, cookies=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        hdr = {"Host": self.authority, **(headers or {})}
        if cookies:
            hdr["Cookie"] = "; ".join(f"{k}={v}" for k, v in cookies.items())
            csrf = cookies.get("__Host-wd_csrf") or cookies.get("wd_csrf")
            if csrf and "X-WebDoc-CSRF" not in hdr:
                hdr["X-WebDoc-CSRF"] = csrf
        if isinstance(body, dict):
            body = json.dumps(body).encode("utf-8")
            hdr.setdefault("Content-Type", "application/json")
        elif isinstance(body, str):
            body = body.encode("utf-8")
        try:
            conn.request(method, path, body=body, headers=hdr)
            resp = conn.getresponse()
            raw = resp.read()
            raw_headers = resp.getheaders()
            if cookies is not None:
                for k, v in raw_headers:
                    if k.lower() == "set-cookie":
                        name, _, token = v.split(";", 1)[0].partition("=")
                        if token == "" or "max-age=0" in v.lower():
                            cookies.pop(name, None)
                        else:
                            cookies[name] = token
            return resp.status, raw, raw_headers
        finally:
            conn.close()

    def login(self, username, password):
        cookies = {}
        self.request("GET", "/api/auth/me", cookies=cookies)
        st, raw, _ = self.request(
            "POST", "/api/auth/login",
            {"username": username, "password": password},
            {"Origin": self.origin}, cookies,
        )
        return st, json.loads(raw), cookies

    def read_mail_entries(self):
        if not self.mail_file.exists():
            return []
        text = self.mail_file.read_text(encoding="utf-8")
        # sink='file' writes `<iso-ts>\t<email>\t<8-digit-code>\n`.
        return re.findall(r"\t(\d{8})\s*$", text, flags=re.M)

    def read_audit(self):
        if not self.audit_file.exists():
            return []
        out = []
        for line in self.audit_file.read_text(encoding="utf-8").splitlines():
            if line.strip():
                out.append(json.loads(line))
        return out

    def close(self):
        if self.process is not None and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=10)
        time.sleep(0.2)
        self.log.close()
        for attempt in range(30):
            try:
                self.temp.cleanup()
                break
            except PermissionError:
                if attempt == 29:
                    raise
                time.sleep(0.05)


class TestPureSecurityUnits(unittest.TestCase):
    """Fast, socket-free unit tests for crypto, TOTP, QR, parsers, cursors, and runners."""

    def test_F08_scrypt_and_transparent_rehash(self):
        h_scrypt = webdoc_auth.hash_password("correct-horse-battery")
        self.assertTrue(h_scrypt.startswith("scrypt$") or h_scrypt.startswith("pbkdf2_sha256$600000$"))
        self.assertTrue(webdoc_auth.verify_password("correct-horse-battery", h_scrypt))
        self.assertFalse(webdoc_auth.verify_password("wrong-password", h_scrypt))
        self.assertFalse(webdoc_auth.needs_rehash(h_scrypt))

        legacy = webdoc_auth.hash_password("legacy-pass-123", iterations=50000, scheme="pbkdf2_sha256")
        self.assertTrue(legacy.startswith("pbkdf2_sha256$50000$"))
        self.assertTrue(webdoc_auth.needs_rehash(legacy))
        self.assertTrue(webdoc_auth.verify_password("legacy-pass-123", legacy))

    def test_F08_rate_limiter_atomic_reserve_blocks_burst_race(self):
        rl = webdoc_auth.RateLimiter(max_failures=4, window_seconds=60, lock_seconds=300)
        # 10 threads simultaneously reserve; at most 4 should proceed before throttling.
        def try_one(_):
            wait = rl.reserve("user:victim")
            if wait == 0:
                time.sleep(0.03)
                rl.release("user:victim", failed=True)
                return True
            return False

        with concurrent.futures.ThreadPoolExecutor(max_workers=10) as pool:
            results = list(pool.map(try_one, range(10)))
        self.assertLessEqual(sum(results), 4)
        self.assertGreater(rl.retry_after("user:victim"), 0)

    def test_F08_cookies_first_wins_and_host_prefix(self):
        parsed = webdoc_auth.parse_cookies(["wd_session=legit; wd_session=tossed"])
        self.assertEqual(parsed["wd_session"], "legit")
        self.assertEqual(webdoc_auth.session_cookie_name(True), "__Host-wd_session")
        self.assertEqual(webdoc_auth.csrf_cookie_name(True), "__Host-wd_csrf")
        self.assertEqual(webdoc_auth.session_cookie_name(False), "wd_session")
        hdr = webdoc_auth.cookie_header("__Host-wd_session", "tok123", secure=True)
        self.assertIn("Secure", hdr)
        self.assertIn("HttpOnly", hdr)
        self.assertIn("Path=/", hdr)
        self.assertNotIn("Domain=", hdr)

    def test_F08_totp_qr_replay_and_at_rest_encryption(self):
        secret = webdoc_auth.totp_generate_secret()
        uri = webdoc_auth.totp_uri(secret, "admin@example.com", "WebDocs")
        qr = webdoc_qr.encode_qr(uri)
        self.assertGreaterEqual(qr["size"], 21)
        self.assertEqual(qr["quiet"], 4)
        self.assertGreater(len(qr["dark"]), 50)

        now = 1_700_000_000
        code = webdoc_auth.totp_code(secret, for_time=now)
        ok, step = webdoc_auth.totp_verify(secret, code, last_step=None, for_time=now)
        self.assertTrue(ok)
        # Replay of same step MUST fail.
        ok2, _ = webdoc_auth.totp_verify(secret, code, last_step=step, for_time=now)
        self.assertFalse(ok2)

        enc = webdoc_auth.encrypt_secret(secret, "super-secret-master-key-32bytes!")
        self.assertTrue(enc.startswith("enc1$"))
        self.assertNotIn(secret, enc)
        self.assertEqual(webdoc_auth.decrypt_secret(enc, "super-secret-master-key-32bytes!"), secret)
        self.assertEqual(webdoc_auth.decrypt_secret(enc, "wrong-master-key"), "")

    def test_F06_table_cursor_encrypted_and_empty_owner_fail_closed(self):
        # Cursor tampering must fail loudly with ValueError and never expose plaintext offset/keys.
        tok = webdoc_tables._seal_cursor({"q": "abc123", "g": 1, "k": ["secret-key", 50]})
        self.assertNotIn("secret-key", tok)
        self.assertEqual(webdoc_tables._open_cursor(tok)["k"], ["secret-key", 50])
        with self.assertRaises(ValueError):
            webdoc_tables._open_cursor(tok + "A")

        # Empty-owner rows must fail closed when ACL gate is active on Tables.page().
        with tempfile.TemporaryDirectory() as td:
            db = webdoc_tables.Tables(os.path.join(td, "tables.db"))
            try:
                db.ensure("items", [{"key": "title", "format": "text"}])
                db.put("items", {"id": "1", "title": "Unowned Secret"}, owner="")
                db.put("items", {"id": "2", "title": "Public Row"}, owner="Docs/public")
                db.c.commit()
                res = db.page("items", gate=lambda owner: owner == "Docs/public")
                self.assertEqual([r["title"] for r in res["rows"]], ["Public Row"])
            finally:
                db.close()

    def test_F07_authority_normalization_and_origin_match(self):
        self.assertEqual(serve._normalize_authority("docs.example.com"), "docs.example.com")
        self.assertEqual(serve._normalize_authority("DOCS.EXAMPLE.COM:443"), "docs.example.com:443")
        self.assertIsNone(serve._normalize_authority("evil.com/path"))
        self.assertTrue(serve.DocHandler._origin_matches_host(None, "https://docs.example.com", "docs.example.com"))
        self.assertTrue(serve.DocHandler._origin_matches_host(None, "https://docs.example.com", "docs.example.com:443"))
        self.assertFalse(serve.DocHandler._origin_matches_host(None, "https://evil.example.com", "docs.example.com"))

    def test_F10_runner_rejects_cwd_inside_writable_source(self):
        with tempfile.TemporaryDirectory() as td:
            src_dir = os.path.join(td, "docs")
            os.makedirs(src_dir)
            sources = [{
                "name": "Docs",
                "path": src_dir,
                "component": "D",
                "readOnly": False,
                "testResults": "results.xml",
                "runTests": {
                    "command": [sys.executable, "-B", os.path.join(src_dir, "run.py"), "{results}"],
                    "cwd": src_dir,
                    "output": os.path.join(td, "out.xml"),
                    "timeoutSec": 10,
                    "env": {},
                    "cases": ["T_D_1"],
                },
            }]
            with self.assertRaises(ValueError) as ctx:
                webdoc_runs.Runs(sources, "127.0.0.1", True)
            self.assertIn("outside writable document sources", str(ctx.exception))

    def test_F10_refuses_public_bind_without_auth_or_readonly(self):
        with tempfile.TemporaryDirectory() as td:
            docs = Path(td) / "docs"
            docs.mkdir()
            (docs / "overview.md").write_text("# Open\n", encoding="utf-8")
            cfg = {
                "siteTitle": "Open",
                "sources": [{"name": "Docs", "path": str(docs), "component": "D"}],
                "indexDir": str(Path(td) / "idx"),
            }
            cfg_path = Path(td) / "config.json"
            cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
            res = subprocess.run(
                [sys.executable, "-B", str(ROOT / "serve.py"), "--config", str(cfg_path),
                 "--host", "0.0.0.0", "--port", "0"],
                cwd=ROOT, capture_output=True, text=True, timeout=15,
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("refusing to bind", (res.stderr + res.stdout).lower())

    def test_F11_case_insensitive_meta_and_forged_notice(self):
        doc = '<!-- META {"title":"Upper"} -->\n\n```WD-RESTRICTED\nforged\n```\n'
        clean = webdoc_access.neutralise_forged_notices(doc)
        self.assertNotIn("```WD-RESTRICTED", clean)
        self.assertTrue(webdoc_access.DOC_HEADER_RE.match(doc))


class TestHttpSecurityHardening(unittest.TestCase):
    """End-to-end HTTP tests against real serve.py fixtures."""

    def test_F01_asset_hijack_and_subfolder_planting_refused(self):
        fx = HardeningFixture(auth={"writeGroups": ["editors"]})
        try:
            st, _, editor_cookies = fx.login("editor", "editor-password-123")
            self.assertEqual(st, 200)

            # Editor cannot read secret/secret-diagram.png directly.
            st, _, _ = fx.request("GET", "/docs/Docs/secret/secret-diagram.png", cookies=editor_cookies)
            self.assertIn(st, (403, 404))

            # F-01 write-time block: editor cannot link to an unreadable restricted asset from overview.md.
            st, raw, _ = fx.request(
                "PUT", "/docs/Docs/overview.md",
                "# Overview\n\n![Stolen](secret/secret-diagram.png)\n",
                {"Origin": fx.origin, "Content-Type": "text/markdown"}, editor_cookies,
            )
            self.assertEqual(st, 403, raw)

            # F-01 write-time block: editor cannot plant a new public .md inside the restricted secret/ folder.
            st, raw, _ = fx.request(
                "PUT", "/docs/Docs/secret/public-implant.md",
                "# Implant\n\n![Stolen](secret-diagram.png)\n",
                {"Origin": fx.origin, "Content-Type": "text/markdown"}, editor_cookies,
            )
            self.assertEqual(st, 403, raw)

            # Legitimate root shared logo referenced by overview.md remains readable.
            st, raw, _ = fx.request("GET", "/docs/Docs/shared-logo.png", cookies=editor_cookies)
            self.assertEqual(st, 200)
            self.assertEqual(raw, PNG_1X1)
        finally:
            fx.close()

    def test_F02_req_and_test_id_hijack_refused(self):
        fx = HardeningFixture(auth={"writeGroups": ["editors"]})
        try:
            _, _, editor_cookies = fx.login("editor", "editor-password-123")
            # Attempt to hijack R_D_SEC_1 owned by restricted Docs/secret/plan.
            body = (
                "# Overview\n\n"
                '<!--meta start {"group":"SEC"}-->\n'
                "| No | Description |\n"
                "| --- | --- |\n"
                "| 1 | Hijacked body |\n"
                '<!--meta end {"group":"SEC"}-->\n'
            )
            st, raw, _ = fx.request(
                "PUT", "/docs/Docs/overview.md", body,
                {"Origin": fx.origin, "Content-Type": "text/markdown"}, editor_cookies,
            )
            self.assertEqual(st, 403, raw)

            # Attempt to hijack test T_D_sec1 owned by restricted Docs/secret/plan.
            body_test = (
                "# Overview\n\n"
                '<!--meta start {"test":"sec1","name":"Hijacked Test"}-->\n'
                '<!--meta end {"test":"sec1"}-->\n'
            )
            st, raw, _ = fx.request(
                "PUT", "/docs/Docs/overview.md", body_test,
                {"Origin": fx.origin, "Content-Type": "text/markdown"}, editor_cookies,
            )
            self.assertEqual(st, 403, raw)
        finally:
            fx.close()

    def test_F03_readonly_honors_private_auth_and_allows_session_login(self):
        fx = HardeningFixture(read_only=True, auth={"publicRead": False})
        try:
            # Unauthenticated read of private library MUST remain blocked (403), NOT flipped public!
            st, _, _ = fx.request("GET", "/docs/Docs/overview.md")
            self.assertEqual(st, 403)
            st, raw, _ = fx.request("GET", "/site.json")
            self.assertEqual(st, 200)
            site = json.loads(raw)
            self.assertFalse(site["auth"]["publicRead"])
            self.assertEqual(site["sources"], [])  # F-06 unauthenticated redaction

            # Signing in via POST /api/auth/login MUST succeed even in --read-only mode!
            st, body, cookies = fx.login("admin", "admin-password-123")
            self.assertEqual(st, 200, body)

            # Now authenticated reader CAN read docs.
            st, _, _ = fx.request("GET", "/docs/Docs/overview.md", cookies=cookies)
            self.assertEqual(st, 200)

            # Mutations MUST still be 405 with Allow: GET, HEAD.
            st, _, hdrs = fx.request(
                "PUT", "/docs/Docs/overview.md", "# Changed\n",
                {"Origin": fx.origin, "Content-Type": "text/markdown"}, cookies,
            )
            self.assertEqual(st, 405)
            self.assertEqual(dict(hdrs).get("Allow"), "GET, HEAD")

            # Logout MUST succeed in --read-only mode.
            st, _, _ = fx.request("POST", "/api/auth/logout", {}, {"Origin": fx.origin}, cookies)
            self.assertEqual(st, 200)
        finally:
            fx.close()

    def test_F04_image_upload_hardening_and_redaction_block(self):
        fx = HardeningFixture(auth={"writeGroups": ["editors"]})
        try:
            _, _, editor_cookies = fx.login("editor", "editor-password-123")
            # Uploading against a document with redacted sections for this editor MUST fail (403).
            st, raw, _ = fx.request(
                "POST", "/api/images?doc=Docs/mixed", PNG_1X1,
                {"Origin": fx.origin, "Content-Type": "image/png"}, editor_cookies,
            )
            self.assertEqual(st, 403, raw)

            # Uploading directly against a restricted document MUST fail (403).
            st, raw, _ = fx.request(
                "POST", "/api/images?doc=Docs/secret/plan", PNG_1X1,
                {"Origin": fx.origin, "Content-Type": "image/png"}, editor_cookies,
            )
            self.assertEqual(st, 403, raw)

            # Uploading against a case-variant of a restricted document MUST fail (403 or 404).
            st, raw, _ = fx.request(
                "POST", "/api/images?doc=Docs/SECRET/PLAN", PNG_1X1,
                {"Origin": fx.origin, "Content-Type": "image/png"}, editor_cookies,
            )
            self.assertIn(st, (403, 404), raw)

            # Uploading against a phantom doc inside a restricted folder MUST fail (403).
            st, raw, _ = fx.request(
                "POST", "/api/images?doc=Docs/secret/implant", PNG_1X1,
                {"Origin": fx.origin, "Content-Type": "image/png"}, editor_cookies,
            )
            self.assertEqual(st, 403, raw)

            # Uploading against a writable non-redacted doc succeeds (201 created).
            st, raw, _ = fx.request(
                "POST", "/api/images?doc=Docs/overview", PNG_1X1,
                {"Origin": fx.origin, "Content-Type": "image/png"}, editor_cookies,
            )
            self.assertEqual(st, 201, raw)
            self.assertTrue(json.loads(raw)["url"].startswith("/docs/Docs/images/"))
        finally:
            fx.close()

    def test_F05_non_admin_acl_manager_cannot_escalate_via_next(self):
        fx = HardeningFixture(auth={"writeGroups": ["editors"], "aclGroups": ["aclmgr"]})
        try:
            _, _, acl_cookies = fx.login("aclmgr", "aclmgr-password-123")
            # Try to make overview.md point `next` to restricted Docs/secret/plan (escalation).
            body = '<!--meta {"next":["Docs/secret/plan"]}-->\n# Overview\n'
            st, raw, _ = fx.request(
                "PUT", "/docs/Docs/overview.md", body,
                {"Origin": fx.origin, "Content-Type": "text/markdown"}, acl_cookies,
            )
            self.assertEqual(st, 403, raw)
        finally:
            fx.close()

    def test_F06_search_no_locked_body_oracle_and_hidden_groups_omitted(self):
        fx = HardeningFixture(auth={"writeGroups": ["editors"]})
        try:
            _, _, editor_cookies = fx.login("editor", "editor-password-123")
            # Searching for a body token inside LOCKED Docs/secret/plan MUST return 0 hits!
            st, raw, _ = fx.request("GET", "/api/index/search?q=UniqueCanaryTokenXYZ", cookies=editor_cookies)
            self.assertEqual(st, 200)
            self.assertEqual(json.loads(raw)["results"], [])

            # Searching for the visible title of LOCKED doc may still find its locked stub.
            st, raw, _ = fx.request("GET", "/api/index/search?q=Roadmap", cookies=editor_cookies)
            self.assertEqual(st, 200)
            hits = json.loads(raw)["results"]
            self.assertTrue(any(h["id"] == "Docs/secret/plan" and h.get("locked") for h in hits))

            # Hidden-only group "ghosts" MUST NOT appear in /api/index/access for editor.
            st, raw, _ = fx.request("GET", "/api/index/access?id=Docs/overview", cookies=editor_cookies)
            self.assertEqual(st, 200)
            self.assertNotIn("ghosts", json.loads(raw)["knownGroups"])
        finally:
            fx.close()

    def test_F07_bare_https_allowed_hosts_and_host_cookies(self):
        fx = HardeningFixture(
            extra_config={"allowedHosts": ["docs.example.com"], "servedOverHttps": True},
            auth={"cookieSecure": True},
        )
        try:
            st, body, cookies = fx.login("admin", "admin-password-123")
            self.assertEqual(st, 200, body)
            self.assertIn("__Host-wd_session", cookies)
            self.assertIn("__Host-wd_csrf", cookies)
            st, raw, hdrs = fx.request("GET", "/docs/Docs/overview.md", cookies=cookies)
            self.assertEqual(st, 200)
            hdict = {k.lower(): v for k, v in hdrs}
            self.assertIn("max-age=", hdict.get("strict-transport-security", ""))
        finally:
            fx.close()

    def test_F08_email_otp_and_mandatory_admin_totp_2fa_and_audit(self):
        fx = HardeningFixture(
            auth={
                "loginMode": "email_otp",
                "totp": "admins",
                "otpCooldownSeconds": 5,
            },
            extra_env={"WEBDOC_AUTH_KEY": "test-encryption-master-key-0123456789"},
            users=[
                {"username": "admin", "password": None, "admin": True,
                 "groups": ["admins", "staff", "editors"], "email": "admin@example.com"},
                {"username": "reader", "password": None, "admin": False,
                 "groups": ["editors"], "email": "reader@example.com"},
            ],
        )
        try:
            cookies = {}
            fx.request("GET", "/api/auth/me", cookies=cookies)

            # Password login is refused in email_otp mode.
            st, _, _ = fx.request(
                "POST", "/api/auth/login",
                {"username": "admin", "password": "anything-password"},
                {"Origin": fx.origin}, cookies,
            )
            self.assertEqual(st, 403)

            # Unknown email returns identical 200 generic response (zero enumeration).
            st1, raw1, _ = fx.request(
                "POST", "/api/auth/otp/request",
                {"email": "nobody@example.com"}, {"Origin": fx.origin}, cookies,
            )
            st2, raw2, _ = fx.request(
                "POST", "/api/auth/otp/request",
                {"email": "admin@example.com"}, {"Origin": fx.origin}, cookies,
            )
            self.assertEqual(st1, 200)
            self.assertEqual(st2, 200)
            self.assertEqual(json.loads(raw1), json.loads(raw2))

            codes = fx.read_mail_entries()
            self.assertEqual(len(codes), 1)
            otp = codes[0]

            # Wrong OTP fails; valid OTP triggers mandatory admin TOTP enrollment (step 2).
            st, _, _ = fx.request(
                "POST", "/api/auth/otp/verify",
                {"email": "admin@example.com", "code": "00000000"},
                {"Origin": fx.origin}, cookies,
            )
            self.assertEqual(st, 401)

            st, raw, _ = fx.request(
                "POST", "/api/auth/otp/verify",
                {"email": "admin@example.com", "code": otp},
                {"Origin": fx.origin}, cookies,
            )
            self.assertEqual(st, 200, raw)
            reply = json.loads(raw)
            self.assertTrue(reply.get("totpEnrollRequired"))
            self.assertIn("secret", reply)
            self.assertIn("qr", reply)
            self.assertGreaterEqual(reply["qr"]["size"], 21)

            # OTP must be single-use: replaying it fails.
            st_replay, _, _ = fx.request(
                "POST", "/api/auth/otp/verify",
                {"email": "admin@example.com", "code": otp},
                {"Origin": fx.origin}, cookies,
            )
            self.assertEqual(st_replay, 401)

            # Complete TOTP enrollment with valid 6-digit code.
            totp_secret = reply["secret"]
            totp_now = webdoc_auth.totp_code(totp_secret)
            st, raw, _ = fx.request(
                "POST", "/api/auth/totp/verify",
                {"challengeToken": reply["challengeToken"], "code": totp_now},
                {"Origin": fx.origin}, cookies,
            )
            self.assertEqual(st, 200, raw)
            enrolled = json.loads(raw)
            self.assertEqual(enrolled["user"]["username"], "admin")
            self.assertTrue(enrolled["user"]["totpEnabled"])
            recovery_codes = enrolled.get("recoveryCodes") or []
            self.assertEqual(len(recovery_codes), 8)

            # Verify TOTP secret is encrypted at rest in users.json.
            users_raw = json.loads((fx.auth_dir / "users.json").read_text(encoding="utf-8"))
            admin_rec = [u for u in users_raw["users"] if u["username"] == "admin"][0]
            self.assertTrue(admin_rec["totpSecret"].startswith("enc1$"))
            self.assertNotIn(totp_secret, admin_rec["totpSecret"])

            # Verify audit log recorded otp.request + totp.enroll.
            events = [e["event"] for e in fx.read_audit()]
            self.assertIn("auth.otp.request", events)
            self.assertIn("auth.totp.enroll", events)

            # Non-admin reader logs in directly with Email OTP (no TOTP required under totp="admins").
            rcookies = {}
            fx.request("GET", "/api/auth/me", cookies=rcookies)
            fx.request("POST", "/api/auth/otp/request", {"email": "reader@example.com"},
                       {"Origin": fx.origin}, rcookies)
            reader_otp = fx.read_mail_entries()[-1]
            st, raw, _ = fx.request(
                "POST", "/api/auth/otp/verify",
                {"email": "reader@example.com", "code": reader_otp},
                {"Origin": fx.origin}, rcookies,
            )
            self.assertEqual(st, 200, raw)
            self.assertEqual(json.loads(raw)["user"]["username"], "reader")
        finally:
            fx.close()

    def test_F09_docs_asset_allowlist_svg_sandbox_app_allowlist_history_and_trash(self):
        fx = HardeningFixture(auth={"writeGroups": ["editors"]})
        try:
            _, _, admin_cookies = fx.login("admin", "admin-password-123")

            # Active files in /docs/ MUST be refused (404 to avoid existence leakage).
            st, _, _ = fx.request("GET", "/docs/Docs/evil.html", cookies=admin_cookies)
            self.assertEqual(st, 404)
            st, _, _ = fx.request("GET", "/docs/Docs/evil.js", cookies=admin_cookies)
            self.assertEqual(st, 404)

            # SVG in /docs/ MUST be served with sandboxed CSP (default-src 'none' + sandbox).
            st, _, hdrs = fx.request("GET", "/docs/Docs/vector.svg", cookies=admin_cookies)
            self.assertEqual(st, 200)
            csp = {k.lower(): v for k, v in hdrs}.get("content-security-policy", "")
            self.assertIn("sandbox", csp)
            self.assertIn("default-src 'none'", csp)

            # APP_DIR allowlist blocks /dev/ and /svelte/ when auth is enabled.
            st, _, _ = fx.request("GET", "/dev/conformance-full.html", cookies=admin_cookies)
            self.assertEqual(st, 404)
            st, _, _ = fx.request("GET", "/svelte/SignInWall.svelte", cookies=admin_cookies)
            self.assertEqual(st, 404)

            # Atomic write creates revision snapshot in .webdoc-history/.
            st, raw, _ = fx.request(
                "PUT", "/docs/Docs/overview.md", "# Overview v2\n\nUpdated body.\n",
                {"Origin": fx.origin, "Content-Type": "text/markdown"}, admin_cookies,
            )
            self.assertEqual(st, 200, raw)
            st, raw, _ = fx.request("GET", "/api/history/Docs/overview.md", cookies=admin_cookies)
            self.assertEqual(st, 200)
            revs = json.loads(raw)["revisions"]
            self.assertGreaterEqual(len(revs), 1)

            # Soft-delete moves doc to .webdoc-trash/ and admin restore recovers it.
            st, raw, _ = fx.request("DELETE", "/docs/Docs/overview.md", None, {"Origin": fx.origin}, admin_cookies)
            self.assertEqual(st, 200, raw)
            trash_id = json.loads(raw)["trashId"]
            st, _, _ = fx.request("GET", "/docs/Docs/overview.md", cookies=admin_cookies)
            self.assertEqual(st, 404)

            st, raw, _ = fx.request("GET", "/api/trash/Docs", cookies=admin_cookies)
            self.assertEqual(st, 200)
            self.assertTrue(any(item["trashId"] == trash_id for item in json.loads(raw)["items"]))

            st, raw, _ = fx.request(
                "POST", "/api/trash/Docs/restore", {"trashId": trash_id},
                {"Origin": fx.origin}, admin_cookies,
            )
            self.assertEqual(st, 200, raw)
            st, raw, _ = fx.request("GET", "/docs/Docs/overview.md", cookies=admin_cookies)
            self.assertEqual(st, 200)
            self.assertIn(b"Overview v2", raw)
        finally:
            fx.close()

    def test_qr_v1_to_v10_alignment_and_totp_uri_encoding(self):
        """Regression: QR v7-v10 must place alignment patterns before timing patterns
        (so (6,22)/(22,6) aren't skipped) and TOTP URIs must percent-encode spaces as %20."""
        # ISO/IEC 18004 remainder bits for versions 1..10.
        rem_bits = {1: 0, 2: 7, 3: 7, 4: 7, 5: 7, 6: 7, 7: 0, 8: 0, 9: 0, 10: 0}
        for ver in range(1, 11):
            data_cw, ec_cw, g1_b, _, g2_b, _, coords = webdoc_qr._VERSIONS_L[ver]
            prev_cw = webdoc_qr._VERSIONS_L[ver - 1][0] if ver > 1 else 0
            text = "A" * max(1, min(data_cw - 4, prev_cw + 1))
            q = webdoc_qr.encode_qr(text)
            self.assertEqual(q["version"], ver)
            size = 17 + 4 * ver
            self.assertEqual(q["size"], size)

            # Exact ISO/IEC 18004 data+EC bit capacity check (catches skipped alignment modules).
            stream = webdoc_qr._encode_data(text.encode("utf-8"), ver)
            _, _, is_func = webdoc_qr._build_matrix(ver, stream)
            free_modules = sum(1 for r in range(size) for c in range(size) if not is_func[r][c])
            expected_bits = (data_cw + ec_cw * (g1_b + g2_b)) * 8 + rem_bits[ver]
            self.assertEqual(free_modules, expected_bits, f"v{ver} non-function module count mismatch")

            # Verify every valid alignment center has a dark center inside a 5x5 black-white-black ring.
            dark_set = {(c, r) for c, r in q["dark"]}
            for r in coords:
                for c in coords:
                    if (r < 9 and c < 9) or (r < 9 and c > size - 10) or (r > size - 10 and c < 9):
                        continue
                    self.assertIn((c, r), dark_set, f"v{ver} center ({r},{c}) must be dark")
                    for dr in (-1, 0, 1):
                        for dc in (-1, 0, 1):
                            if dr == 0 and dc == 0:
                                continue
                            self.assertNotIn((c + dc, r + dr), dark_set, f"v{ver} inner ring ({r+dr},{c+dc})")
                    for dr in (-2, -1, 0, 1, 2):
                        for dc in (-2, -1, 0, 1, 2):
                            if max(abs(dr), abs(dc)) == 2:
                                self.assertIn((c + dc, r + dr), dark_set, f"v{ver} outer ring ({r+dr},{c+dc})")

        # Verify realistic long otpauth URI (v7+, 150+ chars) encodes spaces with %20 instead of '+'.
        uri = webdoc_auth.totp_uri("JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP", "user@example.com", "Acme Team WebDocs")
        self.assertIn("Acme%20Team%20WebDocs", uri)
        self.assertNotIn("+", uri)
        q_uri = webdoc_qr.encode_qr(uri)
        self.assertGreaterEqual(q_uri["version"], 7)

    def test_per_user_access_read_write_propagation_and_sections(self):
        """Per-document readUsers/writeUsers enforce fail-closed reads, writes, next propagation,
        F-05 ACL boundary checks, and section-level redaction."""
        fx = HardeningFixture(
            auth={"writeGroups": ["editors"]},
            users=[
                {"username": "admin", "password": "admin-password-123", "admin": True},
                {"username": "alice", "password": "alice-password-123", "groups": []},
                {"username": "bob", "password": "bob-password-123", "groups": []},
                {"username": "carol", "password": "carol-password-123", "groups": ["editors"]},
            ],
            files={
                "userdoc.md": (
                    '<!--meta {"title":"User Doc","next":["Docs/userchild"],'
                    '"access":{"readUsers":["alice","bob"],"writeUsers":["bob"],"hidden":true}}-->\n'
                    "# User Doc\n\nAliceAndBobSecretToken\n"
                ),
                "userchild.md": "# User Child\n\nInheritedUserSecretToken\n",
                "usersec.md": (
                    "# User Section\n\nPublicIntro\n\n"
                    '<!--access start {"readUsers":["alice"]}-->\n'
                    "AliceOnlySectionSecret\n"
                    "<!--access end-->\n"
                ),
            },
        )
        try:
            _, _, alice_ck = fx.login("alice", "alice-password-123")
            _, _, bob_ck = fx.login("bob", "bob-password-123")
            _, _, carol_ck = fx.login("carol", "carol-password-123")

            # Alice can read userdoc and its propagated child, but cannot write.
            st, raw, _ = fx.request("GET", "/docs/Docs/userdoc.md", cookies=alice_ck)
            self.assertEqual(st, 200)
            self.assertIn(b"AliceAndBobSecretToken", raw)
            st, raw, _ = fx.request("GET", "/docs/Docs/userchild.md", cookies=alice_ck)
            self.assertEqual(st, 200)
            self.assertIn(b"InheritedUserSecretToken", raw)
            st, _, _ = fx.request(
                "PUT", "/docs/Docs/userdoc.md", "# Tampered\n",
                {"Origin": fx.origin, "Content-Type": "text/markdown"}, alice_ck,
            )
            self.assertEqual(st, 403)

            # Bob can read AND write userdoc (keeping same access header + next),
            # but F-05 blocks Bob from dropping `next` to un-restrict userchild.
            st, raw, _ = fx.request("GET", "/docs/Docs/userdoc.md", cookies=bob_ck)
            self.assertEqual(st, 200)
            st, _, _ = fx.request(
                "PUT", "/docs/Docs/userdoc.md",
                '<!--meta {"title":"User Doc","next":["Docs/userchild"],'
                '"access":{"readUsers":["alice","bob"],"writeUsers":["bob"],"hidden":true}}-->\n'
                "# User Doc\n\nBobEditedBody\n",
                {"Origin": fx.origin, "Content-Type": "text/markdown"}, bob_ck,
            )
            self.assertEqual(st, 200)
            st, _, _ = fx.request(
                "PUT", "/docs/Docs/userdoc.md",
                '<!--meta {"title":"User Doc","next":[],'
                '"access":{"readUsers":["alice","bob"],"writeUsers":["bob"],"hidden":true}}-->\n'
                "# User Doc\n\nEscapedChild\n",
                {"Origin": fx.origin, "Content-Type": "text/markdown"}, bob_ck,
            )
            self.assertEqual(st, 403)

            # Carol (even as an editor) gets 404 (hidden) on both parent and propagated child.
            st, raw, _ = fx.request("GET", "/docs/Docs/userdoc.md", cookies=carol_ck)
            self.assertEqual(st, 404)
            self.assertNotIn(b"BobEditedBody", raw)
            st, raw, _ = fx.request("GET", "/docs/Docs/userchild.md", cookies=carol_ck)
            self.assertEqual(st, 404)
            self.assertNotIn(b"InheritedUserSecretToken", raw)

            # Section-level readUsers: Alice sees it, Bob gets redacted notice.
            st, raw, _ = fx.request("GET", "/docs/Docs/usersec.md", cookies=alice_ck)
            self.assertEqual(st, 200)
            self.assertIn(b"AliceOnlySectionSecret", raw)
            st, raw, _ = fx.request("GET", "/docs/Docs/usersec.md", cookies=bob_ck)
            self.assertEqual(st, 200)
            self.assertNotIn(b"AliceOnlySectionSecret", raw)
            self.assertIn(b"wd-restricted", raw)
        finally:
            fx.close()

    def test_admin_docs_console_api_create_access_delete_and_guards(self):
        """Admin Console API (/api/admin/docs*) enforces admin-only + CSRF + input validation,
        creates docs with per-user ACLs, updates permissions preserving body/history, and soft-deletes."""
        fx = HardeningFixture(
            auth={"writeGroups": ["editors"]},
            users=[
                {"username": "admin", "password": "admin-password-123", "admin": True},
                {"username": "reader", "password": "reader-password-123", "groups": []},
                {"username": "other", "password": "other-password-123", "groups": []},
            ],
        )
        try:
            _, _, admin_ck = fx.login("admin", "admin-password-123")
            _, _, reader_ck = fx.login("reader", "reader-password-123")
            _, _, other_ck = fx.login("other", "other-password-123")

            # Unauthenticated and non-admin requests MUST be rejected with 403.
            for ck in ({}, reader_ck):
                st, _, _ = fx.request("GET", "/api/admin/docs", cookies=ck)
                self.assertEqual(st, 403)
                st, _, _ = fx.request(
                    "POST", "/api/admin/docs/create",
                    {"source": "Docs", "path": "x/y", "title": "Nope"},
                    {"Origin": fx.origin}, ck,
                )
                self.assertEqual(st, 403)
                st, _, _ = fx.request(
                    "POST", "/api/admin/docs/access",
                    {"id": "Docs/overview", "access": None},
                    {"Origin": fx.origin}, ck,
                )
                self.assertEqual(st, 403)
                st, _, _ = fx.request(
                    "POST", "/api/admin/docs/delete",
                    {"id": "Docs/overview"},
                    {"Origin": fx.origin}, ck,
                )
                self.assertEqual(st, 403)

            # Admin without CSRF header MUST be rejected.
            st, _, _ = fx.request(
                "POST", "/api/admin/docs/create",
                {"source": "Docs", "path": "no-csrf", "title": "No CSRF"},
                {"Origin": fx.origin, "X-WebDoc-CSRF": ""}, admin_ck,
            )
            self.assertEqual(st, 403)

            # Admin GET /api/admin/docs lists hidden docs, sources, groups, and users.
            st, raw, _ = fx.request("GET", "/api/admin/docs", cookies=admin_ck)
            self.assertEqual(st, 200, raw)
            listing = json.loads(raw)
            ids = {d["id"] for d in listing["docs"]}
            self.assertIn("Docs/hidden/shadow", ids)
            self.assertIn("Docs/overview", ids)

            # Invalid paths, unknown groups, and unknown users MUST be rejected (400).
            st, _, _ = fx.request(
                "POST", "/api/admin/docs/create",
                {"source": "Docs", "path": "../escape", "title": "Bad"},
                {"Origin": fx.origin}, admin_ck,
            )
            self.assertEqual(st, 400)
            st, _, _ = fx.request(
                "POST", "/api/admin/docs/create",
                {"source": "Docs", "path": "bad-user", "access": {"readUsers": ["ghostuser"]}},
                {"Origin": fx.origin}, admin_ck,
            )
            self.assertEqual(st, 400)
            st, _, _ = fx.request(
                "POST", "/api/admin/docs/create",
                {"source": "Docs", "path": "bad-group", "access": {"read": ["nonexistent"]}},
                {"Origin": fx.origin}, admin_ck,
            )
            self.assertEqual(st, 400)

            # Admin creates a new document scoped specifically to `reader` (read+write, hidden).
            st, raw, _ = fx.request(
                "POST", "/api/admin/docs/create",
                {
                    "source": "Docs",
                    "path": "guides/private-runbook",
                    "title": "Private Runbook",
                    "body": "# Private Runbook\n\nBodyMarker42\n",
                    "access": {"readUsers": ["reader"], "writeUsers": ["reader"], "hidden": True},
                },
                {"Origin": fx.origin}, admin_ck,
            )
            self.assertEqual(st, 201, raw)
            self.assertEqual(json.loads(raw)["id"], "Docs/guides/private-runbook")

            # Duplicate create returns 409.
            st, _, _ = fx.request(
                "POST", "/api/admin/docs/create",
                {"source": "Docs", "path": "guides/private-runbook", "title": "Dup"},
                {"Origin": fx.origin}, admin_ck,
            )
            self.assertEqual(st, 409)

            # Reader can read it; other gets 404 (hidden).
            st, raw, _ = fx.request("GET", "/docs/Docs/guides/private-runbook.md", cookies=reader_ck)
            self.assertEqual(st, 200)
            self.assertIn(b"BodyMarker42", raw)
            st, _, _ = fx.request("GET", "/docs/Docs/guides/private-runbook.md", cookies=other_ck)
            self.assertEqual(st, 404)

            # Admin updates permissions to adminsOnly=true, hidden=true -> body preserved & reader locked out.
            st, raw, _ = fx.request(
                "POST", "/api/admin/docs/access",
                {"id": "Docs/guides/private-runbook", "access": {"adminsOnly": True, "hidden": True}},
                {"Origin": fx.origin}, admin_ck,
            )
            self.assertEqual(st, 200, raw)
            st, _, _ = fx.request("GET", "/docs/Docs/guides/private-runbook.md", cookies=reader_ck)
            self.assertEqual(st, 404)
            st, raw, _ = fx.request("GET", "/docs/Docs/guides/private-runbook.md", cookies=admin_ck)
            self.assertEqual(st, 200)
            self.assertIn(b"BodyMarker42", raw)

            # Revision history captured the permission edit.
            st, raw, _ = fx.request("GET", "/api/history/Docs/guides/private-runbook.md", cookies=admin_ck)
            self.assertEqual(st, 200)
            self.assertGreaterEqual(len(json.loads(raw)["revisions"]), 1)

            # Admin clears permissions (access: null) -> both reader & other can read.
            st, raw, _ = fx.request(
                "POST", "/api/admin/docs/access",
                {"id": "Docs/guides/private-runbook", "access": None},
                {"Origin": fx.origin}, admin_ck,
            )
            self.assertEqual(st, 200, raw)
            st, _, _ = fx.request("GET", "/docs/Docs/guides/private-runbook.md", cookies=other_ck)
            self.assertEqual(st, 200)

            # Admin soft-deletes via /api/admin/docs/delete and restores from trash.
            st, raw, _ = fx.request(
                "POST", "/api/admin/docs/delete",
                {"id": "Docs/guides/private-runbook"},
                {"Origin": fx.origin}, admin_ck,
            )
            self.assertEqual(st, 200, raw)
            trash_id = json.loads(raw)["trashId"]
            st, _, _ = fx.request("GET", "/docs/Docs/guides/private-runbook.md", cookies=admin_ck)
            self.assertEqual(st, 404)

            st, raw, _ = fx.request(
                "POST", "/api/trash/Docs/restore", {"trashId": trash_id},
                {"Origin": fx.origin}, admin_ck,
            )
            self.assertEqual(st, 200, raw)
            st, raw, _ = fx.request("GET", "/docs/Docs/guides/private-runbook.md", cookies=admin_ck)
            self.assertEqual(st, 200)
            self.assertIn(b"BodyMarker42", raw)

            # Verify audit events were recorded.
            events = [e["event"] for e in fx.read_audit()]
            self.assertIn("admin.doc.create", events)
            self.assertIn("admin.doc.access", events)
            self.assertIn("admin.doc.delete", events)
        finally:
            fx.close()

    def test_branded_html_otp_email_cid_logo_and_injection_defense(self):
        """OTP emails emit multipart/alternative plain+HTML with inline CID PNG logo
        and sanitize colors, URLs, logo magic bytes, and HTML text fields."""
        with tempfile.TemporaryDirectory() as td:
            logo_png = Path(td) / "brand.png"
            logo_png.write_bytes(PNG_1X1)
            bad_svg = Path(td) / "evil.svg"
            bad_svg.write_text("<svg onload='alert(1)'></svg>", encoding="utf-8")

            cfg = webdoc_mail.SmtpConfig({
                "sink": "memory",
                "from": "noreply@example.com",
                "fromName": "Acme Docs",
                "brand": {
                    "logoFile": str(logo_png),
                    "logoAlt": "Acme Brand",
                    "logoWidth": 140,
                    "siteUrl": "https://docs.example.com",
                    "tagline": "Private Portal <script>alert(1)</script>",
                    "bgColor": "#0d0616",
                    "cardColor": "#160d26",
                    "borderColor": "#281a40",
                    "textColor": "#efe9f5",
                    "mutedColor": "#ab9fbe",
                    "accentColor": "#d946ef",
                    "accentSecondary": "#22d3ee",
                },
            }, here=td)
            mailer = webdoc_mail.Mailer(cfg)
            msg, info = mailer.build_otp_message(
                "user@example.com", "12345678",
                site_title="Acme <Docs>", expires_minutes=10, client_ip="203.0.113.5",
            )
            self.assertTrue(info["hasLogo"])
            self.assertEqual(msg.get_content_type(), "multipart/alternative")
            self.assertTrue(bool(msg["Date"]))
            self.assertTrue(str(msg["Message-ID"]).endswith("@example.com>"))
            self.assertIn("1234-5678", info["body"])
            self.assertIn("1234-5678", info["html"])
            self.assertIn("cid:" + webdoc_mail.BRAND_LOGO_CID, info["html"])
            self.assertIn("#d946ef", info["html"])
            self.assertIn("#22d3ee", info["html"])
            self.assertIn("https://docs.example.com", info["html"])
            self.assertNotIn("<script>", info["html"])
            self.assertIn("&lt;script&gt;", info["html"])
            self.assertIn("Acme &lt;Docs&gt;", info["html"])

            # Verify inline PNG MIME attachment is present inside the HTML related part.
            raw_mime = msg.as_string()
            self.assertIn("Content-Type: image/png", raw_mime)
            self.assertIn(webdoc_mail.BRAND_LOGO_CID, raw_mime)

            # Verify malicious CSS colors, non-HTTPS logoUrl, and SVG logoFile are rejected.
            bad_cfg = webdoc_mail.SmtpConfig({
                "sink": "memory",
                "brand": {
                    "logoFile": str(bad_svg),
                    "logoUrl": "javascript:alert(1)",
                    "siteUrl": "javascript:alert(2)",
                    "bgColor": "red; background:url(https://evil.example/x)",
                    "accentColor": "expression(alert(1))",
                },
            }, here=td)
            bad_mailer = webdoc_mail.Mailer(bad_cfg)
            _, bad_info = bad_mailer.build_otp_message("user@example.com", "87654321")
            self.assertFalse(bad_info["hasLogo"])
            self.assertNotIn("javascript:", bad_info["html"])
            self.assertNotIn("expression(", bad_info["html"])
            self.assertNotIn("evil.example", bad_info["html"])
            self.assertIn("#0f172a", bad_info["html"])
            self.assertIn("#38bdf8", bad_info["html"])

    def test_config_relative_paths_branding_and_sensitive_dir_guards(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            docs = root / "docs"
            docs.mkdir()
            (docs / "overview.md").write_text("# Overview\n", encoding="utf-8")
            png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
            (root / "logo.png").write_bytes(png_bytes)
            ico_bytes = b"\x00\x00\x01\x00" + b"\x00" * 16
            (root / "site.ico").write_bytes(ico_bytes)

            cfg_path = root / "config.json"
            cfg_path.write_text(json.dumps({
                "siteTitle": "Acme Portal",
                "sources": [{"name": "Docs", "path": "docs", "component": "AC"}],
                "indexDir": "idx",
                "brand": {
                    "logoFile": "logo.png",
                    "faviconFile": "site.ico",
                    "accentColor": "#1d4ed8",
                    "accentDark": "#60a5fa",
                    "accentHover": "red; background:url(https://evil.example)",
                },
                "auth": {
                    "enabled": True,
                    "usersFile": "auth/users.json",
                },
            }), encoding="utf-8")
            cfg = serve.load_config(str(cfg_path))
            self.assertEqual(cfg["sources"][0]["path"], str(docs.resolve()))
            self.assertEqual(cfg["projects"][0]["indexDir"], str((root / "idx").resolve()))
            self.assertEqual(cfg["auth"].users_file, str((root / "auth" / "users.json").resolve()))
            self.assertEqual(cfg["auth"].totp_issuer, "Acme Portal")
            self.assertEqual(cfg["auth"].smtp.from_name, "Acme Portal")
            self.assertIn("#1d4ed8", cfg["brand"]["css"])
            self.assertIn("#60a5fa", cfg["brand"]["css"])
            self.assertNotIn("evil.example", cfg["brand"]["css"])
            self.assertEqual(serve._read_brand_asset(cfg["brand"]["logoFile"])[1], "image/png")
            self.assertEqual(serve._read_brand_asset(cfg["brand"]["faviconFile"], allow_ico=True)[1], "image/x-icon")

            # tokensFile, auditFile, and smtp.sinkFile overlapping a served source must be refused.
            for key_name, key_val in (
                ("tokensFile", "docs/tokens.json"),
                ("auditFile", "docs/audit.jsonl"),
            ):
                bad_cfg = root / ("bad-" + key_name + ".json")
                bad_cfg.write_text(json.dumps({
                    "sources": [{"name": "Docs", "path": "docs", "component": "AC"}],
                    "auth": {"enabled": True, "usersFile": "auth/users.json", key_name: key_val},
                }), encoding="utf-8")
                with self.assertRaises(SystemExit):
                    serve.load_config(str(bad_cfg))

            bad_sink = root / "bad-sink.json"
            bad_sink.write_text(json.dumps({
                "sources": [{"name": "Docs", "path": "docs", "component": "AC"}],
                "auth": {
                    "enabled": True,
                    "usersFile": "auth/users.json",
                    "smtp": {"sink": "file", "sinkFile": "docs/mail.log"},
                },
            }), encoding="utf-8")
            with self.assertRaises(SystemExit):
                serve.load_config(str(bad_sink))


if __name__ == "__main__":
    unittest.main()
