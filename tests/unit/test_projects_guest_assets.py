#!/usr/bin/env python3
"""Unit & HTTP tests for:
  1. Dynamic project creation, update, and deletion from Admin Console (private by default)
  2. Built-in strictly read-only `guest` group (public read for anonymous + signed-in, never writable)
  3. Hardened image & attachment guards (empty private domain folders + restricted-section images)
"""
import gc
import http.client
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import serve
import webdoc_access
import webdoc_auth
import webdoc_domains
import webdoc_index
import webdoc_projects

PNG_1X1 = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
    b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)


class TestProjectsGuestAndHardenedAssets(unittest.TestCase):
    def setUp(self):
        cache_dir = os.path.join(ROOT, ".cache")
        os.makedirs(cache_dir, exist_ok=True)
        self.tmp = tempfile.mkdtemp(dir=cache_dir)
        self.docs_dir = os.path.join(self.tmp, "docs")
        self.projects_dir = os.path.join(self.tmp, "projects")
        self.auth_dir = os.path.join(self.tmp, ".webdoc-auth")
        self.index_dir = os.path.join(self.tmp, ".webdoc-index")
        os.makedirs(self.docs_dir)
        os.makedirs(self.projects_dir)
        os.makedirs(self.auth_dir)
        os.makedirs(self.index_dir)

        # Starter doc in the base private project
        with open(os.path.join(self.docs_dir, "overview.md"), "w", encoding="utf-8") as fh:
            fh.write('<!--meta {"title": "Private Overview"}-->\n\n# Private Overview\n\nInternal content.\n')
        with open(os.path.join(self.docs_dir, "internal.png"), "wb") as fh:
            fh.write(PNG_1X1)

        cfg_path = os.path.join(self.tmp, "config.json")
        raw_cfg = {
            "siteTitle": "Test Portal",
            "indexDir": self.index_dir,
            "projectsDir": self.projects_dir,
            "sources": [{"name": "Docs", "path": self.docs_dir, "component": "DOC"}],
            "defaultDoc": "Docs/overview",
            "mcp": {"enabled": True},
            "auth": {
                "enabled": True,
                "publicRead": False,
                "allowRegistration": False,
                "loginMode": "password",
                "totp": "off",
                "usersFile": os.path.join(self.auth_dir, "users.json"),
                "groupsFile": os.path.join(self.auth_dir, "groups.json"),
                "domainsFile": os.path.join(self.auth_dir, "domains.json"),
                "projectsFile": os.path.join(self.auth_dir, "projects.json"),
                "groups": {
                    "admins": {"label": "Admins"},
                    "editors": {"label": "Editors"},
                },
                "adminGroups": ["admins"],
            },
        }
        with open(cfg_path, "w", encoding="utf-8") as fh:
            json.dump(raw_cfg, fh)

        self.cfg = serve.load_config(cfg_path)
        self._saved_attrs = {
            k: getattr(serve.DocHandler, k)
            for k in ("config", "indexes", "index", "users", "groups", "domains", "projects",
                      "sessions", "otps", "challenges", "mailer", "tokens", "audit",
                      "login_limiter", "ip_limiter", "register_limiter", "api_limiter",
                      "upload_limiter", "run_limiter", "mcp_call_limiter", "mcp_write_limiter",
                      "mcp_delete_limiter", "csp")
        }
        serve.DocHandler.config = self.cfg
        self.handler_cls = serve.handler_class(read_only=False)
        serve.setup_auth(self.cfg, "127.0.0.1")

        # Create accounts: admin, regular editor, and guest-only user
        serve.DocHandler.users.create("admin", "AdminPass!1234", "Admin", groups=["admins"], admin=True)
        serve.DocHandler.users.create("alice", "AlicePass!1234", "Alice", groups=["editors"], admin=False)
        serve.DocHandler.users.create("bobguest", "BobGuest!12345", "Bob Guest", groups=["guest"], admin=False)

        domain_provider = serve.DocHandler.domains.domain_acl_for_project
        serve.DocHandler.indexes = {
            p["name"]: webdoc_index.Index(
                serve.HERE, p["sources"], index_dir=p["indexDir"],
                project_name=p["name"], domain_provider=domain_provider,
            )
            for p in self.cfg["projects"]
        }
        for idx in serve.DocHandler.indexes.values():
            idx.reconcile()
        serve.DocHandler.index = serve.DocHandler.indexes[self.cfg["projects"][0]["name"]]

        self.server = serve.PooledHTTPServer(("127.0.0.1", 0), self.handler_cls, max_workers=8)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        for k, v in self._saved_attrs.items():
            setattr(serve.DocHandler, k, v)
        gc.collect()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _req(self, method, path, body=None, cookies=None, csrf=None, origin=True):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = {"Host": f"127.0.0.1:{self.port}"}
        if origin and method not in ("GET", "HEAD"):
            headers["Origin"] = f"http://127.0.0.1:{self.port}"
        if cookies:
            headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in cookies.items())
        if csrf:
            headers[webdoc_auth.CSRF_HEADER] = csrf
        payload = None
        if body is not None:
            if isinstance(body, (dict, list)):
                payload = json.dumps(body).encode("utf-8")
                headers["Content-Type"] = "application/json"
            elif isinstance(body, str):
                payload = body.encode("utf-8")
            else:
                payload = body
        conn.request(method, path, body=payload, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        resp_headers = dict(resp.getheaders())
        set_cookies = {}
        for k, v in resp.getheaders():
            if k.lower() == "set-cookie":
                pair = v.split(";", 1)[0]
                if "=" in pair:
                    ck, cv = pair.split("=", 1)
                    set_cookies[ck.strip()] = cv.strip()
        conn.close()
        return resp.status, raw, resp_headers, set_cookies

    def _login(self, username, password):
        st, raw, _, sc = self._req("GET", "/api/auth/me")
        self.assertEqual(st, 200)
        csrf = json.loads(raw)["csrf"]
        st, raw, _, sc2 = self._req(
            "POST", "/api/auth/login",
            body={"username": username, "password": password},
            cookies=sc, csrf=csrf,
        )
        self.assertEqual(st, 200, raw.decode("utf-8", "replace"))
        cookies = {**sc, **sc2}
        return cookies, json.loads(raw)["csrf"]

    def test_guest_is_builtin_protected_and_never_writable(self):
        cfg = self.cfg["auth"]
        self.assertIn("guest", cfg.groups)
        self.assertTrue(cfg.groups["guest"]["protected"])
        self.assertTrue(cfg.groups["guest"]["readOnly"])

        # Even if someone constructs AuthConfig putting guest in admin/write/acl groups, it is stripped.
        bad_cfg = webdoc_auth.AuthConfig({
            "enabled": True,
            "adminGroups": ["guest", "admins"],
            "writeGroups": ["guest", "editors"],
            "aclGroups": ["guest"],
        }, self.tmp)
        self.assertNotIn("guest", bad_cfg.admin_groups)
        self.assertNotIn("guest", bad_cfg.write_groups)
        self.assertNotIn("guest", bad_cfg.acl_groups)

        # Signed-in guest-only user (bobguest) can NEVER write, even when cfg.write_groups is None.
        bob_cookies, bob_csrf = self._login("bobguest", "BobGuest!12345")
        st, raw, _, _ = self._req(
            "PUT", "/docs/Docs/overview.md",
            body="Attempted edit",
            cookies=bob_cookies, csrf=bob_csrf,
        )
        self.assertEqual(st, 403)

        # Admin cannot delete `guest` group or grant `guest` write access in domain or doc ACLs.
        adm_cookies, adm_csrf = self._login("admin", "AdminPass!1234")
        st, raw, _, _ = self._req(
            "POST", "/api/admin/groups/delete",
            body={"name": "guest"},
            cookies=adm_cookies, csrf=adm_csrf,
        )
        self.assertEqual(st, 400)

        st, raw, _, _ = self._req(
            "POST", "/api/admin/domains/access",
            body={"scope": {"type": "project", "project": "default"}, "access": {"read": ["guest"], "write": ["guest"]}},
            cookies=adm_cookies, csrf=adm_csrf,
        )
        self.assertEqual(st, 400)
        self.assertIn("read-only", raw.decode("utf-8").lower())

        st, raw, _, _ = self._req(
            "POST", "/api/admin/docs/access",
            body={"id": "Docs/overview", "access": {"read": ["guest"], "write": ["guest"]}},
            cookies=adm_cookies, csrf=adm_csrf,
        )
        self.assertEqual(st, 400)

        st, raw, _, _ = self._req(
            "PUT", "/docs/Docs/overview.md",
            body='<!--meta {"title": "Overview", "access": {"read": ["guest"], "write": ["guest"]}}-->\n\nHi\n',
            cookies=adm_cookies, csrf=adm_csrf,
        )
        self.assertEqual(st, 400)

    def test_create_project_private_by_default_then_publish_to_guest_and_guard_assets(self):
        # Initially no project grants guest read -> anonymous sees sign-in wall (/site.json empty).
        st, raw, _, _ = self._req("GET", "/site.json")
        self.assertEqual(st, 200)
        site0 = json.loads(raw)
        self.assertEqual(site0["projects"], [])
        self.assertFalse(site0["auth"]["guestReadable"])

        # Non-admin cannot create a project.
        alice_cookies, alice_csrf = self._login("alice", "AlicePass!1234")
        st, _, _, _ = self._req(
            "POST", "/api/admin/projects/create",
            body={"name": "nope", "title": "Nope"},
            cookies=alice_cookies, csrf=alice_csrf,
        )
        self.assertEqual(st, 403)

        # Global admin creates two projects: `secret-ops` (stays private) and `public-guides` (opened to guest).
        adm_cookies, adm_csrf = self._login("admin", "AdminPass!1234")
        st, raw, _, _ = self._req(
            "POST", "/api/admin/projects/create",
            body={"name": "secret-ops", "title": "Secret Ops", "description": "Internal runbooks"},
            cookies=adm_cookies, csrf=adm_csrf,
        )
        self.assertEqual(st, 201, raw.decode("utf-8", "replace"))

        st, raw, _, _ = self._req(
            "POST", "/api/admin/projects/create",
            body={"name": "public-guides", "title": "Public Guides", "description": "Open documentation"},
            cookies=adm_cookies, csrf=adm_csrf,
        )
        self.assertEqual(st, 201, raw.decode("utf-8", "replace"))

        # Both start private & hidden from Alice and anonymous!
        st, raw, _, _ = self._req("GET", "/site.json", cookies=alice_cookies)
        alice_proj_names = [p["name"] for p in json.loads(raw)["projects"]]
        self.assertNotIn("secret-ops", alice_proj_names)
        self.assertNotIn("public-guides", alice_proj_names)

        st, _, _, _ = self._req("GET", "/docs/secret-ops/overview.md")
        self.assertIn(st, (403, 404))

        # Plant an asset inside an empty/doc-less subfolder of private `secret-ops`.
        empty_priv_dir = os.path.join(self.projects_dir, "secret-ops", "vault")
        os.makedirs(empty_priv_dir, exist_ok=True)
        with open(os.path.join(empty_priv_dir, "diagram.png"), "wb") as fh:
            fh.write(PNG_1X1)

        # Grant `guest` read-only access to `public-guides`.
        st, raw, _, _ = self._req(
            "POST", "/api/admin/domains/access",
            body={"scope": {"type": "project", "project": "public-guides"}, "access": {"read": ["guest"]}},
            cookies=adm_cookies, csrf=adm_csrf,
        )
        self.assertEqual(st, 200, raw.decode("utf-8", "replace"))

        # Add a public image and a restricted-section-only image inside `public-guides`.
        pub_dir = os.path.join(self.projects_dir, "public-guides")
        with open(os.path.join(pub_dir, "public-pic.png"), "wb") as fh:
            fh.write(PNG_1X1)
        with open(os.path.join(pub_dir, "admin-only-pic.png"), "wb") as fh:
            fh.write(PNG_1X1)

        st, raw, _, _ = self._req(
            "PUT", "/docs/public-guides/overview.md",
            body=(
                '<!--meta {"title": "Public Guides"}-->\n\n'
                "# Welcome\n\n"
                "Public banner: ![banner](public-pic.png)\n\n"
                '<!--access start {"read": ["admins"], "label": "Ops only"}-->\n'
                "Secret diagram: ![secret](admin-only-pic.png)\n"
                "<!--access end-->\n"
            ),
            cookies=adm_cookies, csrf=adm_csrf,
        )
        self.assertEqual(st, 200, raw.decode("utf-8", "replace"))

        # Anonymous visitor landing on /site.json automatically resolves to `public-guides`,
        # sees guestReadable=True, and NEVER sees private projects `default` or `secret-ops`!
        st, raw, _, _ = self._req("GET", "/site.json")
        self.assertEqual(st, 200)
        anon_site = json.loads(raw)
        self.assertTrue(anon_site["auth"]["guestReadable"])
        self.assertEqual(anon_site["project"], "public-guides")
        self.assertEqual([p["name"] for p in anon_site["projects"]], ["public-guides"])
        # Internal group names are not leaked to anonymous visitors.
        self.assertEqual([g["name"] for g in anon_site["auth"]["groups"]], ["guest"])

        # Anonymous can read public doc (with restricted section redacted!) and public image.
        st, raw, hdrs, _ = self._req("GET", "/docs/public-guides/overview.md")
        self.assertEqual(st, 200)
        body_txt = raw.decode("utf-8")
        self.assertIn("Public banner", body_txt)
        self.assertNotIn("admin-only-pic.png", body_txt)
        self.assertIn("wd-restricted", body_txt)

        st, raw, hdrs, _ = self._req("GET", "/docs/public-guides/public-pic.png")
        self.assertEqual(st, 200)
        self.assertEqual(hdrs.get("Cache-Control"), "no-store, must-revalidate")
        self.assertEqual(hdrs.get("Cross-Origin-Resource-Policy"), "same-origin")
        self.assertIn("sandbox", hdrs.get("Content-Security-Policy", ""))

        # CRITICAL SECURITY CHECK 1: Image referenced ONLY inside the restricted section
        # of the public page MUST be denied to anonymous AND non-admin Alice, allowed to Admin!
        st, _, _, _ = self._req("GET", "/docs/public-guides/admin-only-pic.png")
        self.assertIn(st, (403, 404))
        st, _, _, _ = self._req("GET", "/docs/public-guides/admin-only-pic.png", cookies=alice_cookies)
        self.assertIn(st, (403, 404))
        st, _, _, _ = self._req("GET", "/docs/public-guides/admin-only-pic.png", cookies=adm_cookies)
        self.assertEqual(st, 200)

        # CRITICAL SECURITY CHECK 2: Asset in empty subfolder of private project MUST be denied!
        st, _, _, _ = self._req("GET", "/docs/secret-ops/vault/diagram.png")
        self.assertIn(st, (403, 404))
        st, _, _, _ = self._req("GET", "/docs/secret-ops/vault/diagram.png", cookies=alice_cookies)
        self.assertIn(st, (403, 404))
        st, _, _, _ = self._req("GET", "/docs/secret-ops/vault/diagram.png", cookies=adm_cookies)
        self.assertEqual(st, 200)

        # Signed-in non-admin Alice also sees `public-guides` without needing to log out!
        st, raw, _, _ = self._req("GET", "/docs/public-guides/overview.md", cookies=alice_cookies)
        self.assertEqual(st, 200)

        # Anonymous can NEVER write to `public-guides`.
        st_me, raw_me, _, anon_sc = self._req("GET", "/api/auth/me")
        anon_csrf = json.loads(raw_me)["csrf"]
        st, _, _, _ = self._req(
            "PUT", "/docs/public-guides/overview.md",
            body="vandalism", cookies=anon_sc, csrf=anon_csrf,
        )
        self.assertEqual(st, 403)

        # Project update & confirmed delete
        st, raw, _, _ = self._req(
            "POST", "/api/admin/projects/update",
            body={"name": "secret-ops", "title": "Secret Ops v2", "description": "Updated"},
            cookies=adm_cookies, csrf=adm_csrf,
        )
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(raw)["project"]["title"], "Secret Ops v2")

        st, _, _, _ = self._req(
            "POST", "/api/admin/projects/delete",
            body={"name": "secret-ops", "confirmName": "wrong"},
            cookies=adm_cookies, csrf=adm_csrf,
        )
        self.assertEqual(st, 400)

        st, raw, _, _ = self._req(
            "POST", "/api/admin/projects/delete",
            body={"name": "secret-ops", "confirmName": "secret-ops"},
            cookies=adm_cookies, csrf=adm_csrf,
        )
        self.assertEqual(st, 200)
        self.assertFalse(os.path.exists(os.path.join(self.projects_dir, "secret-ops")))
        self.assertTrue(os.path.isdir(os.path.join(self.projects_dir, ".webdoc-deleted-projects")))

    def test_project_scoped_mcp_tokens(self):
        adm_cookies, adm_csrf = self._login("admin", "AdminPass!1234")
        alice_cookies, alice_csrf = self._login("alice", "AlicePass!1234")

        # Create one public dynamic project and one private hidden dynamic project.
        for slug, title in (("public-guides", "Public Guides"), ("secret-ops", "Secret Ops")):
            st, raw, _, _ = self._req(
                "POST", "/api/admin/projects/create",
                body={"name": slug, "title": title},
                cookies=adm_cookies, csrf=adm_csrf,
            )
            self.assertEqual(st, 201, raw.decode("utf-8", "replace"))
        st, _, _, _ = self._req(
            "POST", "/api/admin/domains/access",
            body={"scope": {"type": "project", "project": "public-guides"}, "access": {"read": ["guest"], "hidden": False}},
            cookies=adm_cookies, csrf=adm_csrf,
        )
        self.assertEqual(st, 200)

        # GET /api/auth/tokens only lists projects visible to the caller.
        st, raw, _, _ = self._req("GET", "/api/auth/tokens", cookies=alice_cookies)
        self.assertEqual(st, 200)
        alice_projs = {p["name"] for p in json.loads(raw)["projects"]}
        self.assertIn("public-guides", alice_projs)
        self.assertNotIn("secret-ops", alice_projs)

        # Alice cannot mint a token scoped to an inaccessible private project.
        st, raw, _, _ = self._req(
            "POST", "/api/auth/tokens",
            body={"name": "Probe", "scopes": ["docs:read"], "projects": ["secret-ops"]},
            cookies=alice_cookies, csrf=alice_csrf,
        )
        self.assertEqual(st, 400)

        # Admin mints a token confined strictly to `public-guides`.
        st, raw, _, _ = self._req(
            "POST", "/api/auth/tokens",
            body={"name": "Guides Agent", "scopes": ["docs:read", "docs:write"], "projects": ["public-guides"]},
            cookies=adm_cookies, csrf=adm_csrf,
        )
        self.assertEqual(st, 201, raw.decode("utf-8", "replace"))
        created = json.loads(raw)
        bearer = created["token"]
        self.assertEqual(created["record"]["projects"], ["public-guides"])

        def mcp_call(tool_name, arguments=None):
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
            try:
                conn.request(
                    "POST", "/mcp",
                    body=json.dumps({
                        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                        "params": {"name": tool_name, "arguments": arguments or {}},
                    }).encode("utf-8"),
                    headers={
                        "Authorization": "Bearer " + bearer,
                        "Content-Type": "application/json",
                    },
                )
                resp = conn.getresponse()
                return resp.status, json.loads(resp.read().decode("utf-8"))["result"]
            finally:
                conn.close()

        # list_projects reveals ONLY `public-guides` (never `default` or `secret-ops`).
        st, res = mcp_call("list_projects")
        self.assertEqual(st, 200)
        self.assertFalse(res.get("isError"))
        self.assertEqual([p["name"] for p in res["structuredContent"]["projects"]], ["public-guides"])

        # Omitting `project` defaults cleanly to the token's permitted project (`public-guides`).
        st, res = mcp_call("list_tree", {"path": ""})
        self.assertEqual(st, 200)
        self.assertFalse(res.get("isError"), res)
        self.assertIn("public-guides", res["structuredContent"]["folders"])

        # Reading `public-guides/overview` succeeds; reading other projects is blocked (403).
        st, res = mcp_call("read_doc", {"id": "public-guides/overview"})
        self.assertEqual(st, 200)
        self.assertFalse(res.get("isError"), res)

        for forbidden_id in ("Docs/overview", "secret-ops/overview"):
            st, res = mcp_call("read_doc", {"id": forbidden_id})
            self.assertEqual(st, 200)
            self.assertTrue(res.get("isError"), f"expected denial for {forbidden_id}")
            self.assertEqual(json.loads(res["content"][0]["text"])["status"], 403)

    def test_configurable_persistent_sessions(self):
        # 1. Defaults: no idle timeout, 168h (7 day) lifetime, persisted in auth_dir/sessions.json.
        cfg_default = webdoc_auth.AuthConfig({"enabled": True}, self.tmp)
        self.assertEqual(cfg_default.session_idle_minutes, 0)
        self.assertEqual(cfg_default.session_max_hours, 168)
        self.assertEqual(cfg_default.sessions_file, os.path.join(cfg_default.auth_dir, "sessions.json"))

        # Explicit opt-out of persistence and explicit idle timeout still work.
        cfg_ephemeral = webdoc_auth.AuthConfig({
            "enabled": True, "sessionIdleMinutes": 30, "sessionMaxHours": 48, "sessionsFile": False,
        }, self.tmp)
        self.assertEqual(cfg_ephemeral.session_idle_minutes, 30)
        self.assertEqual(cfg_ephemeral.session_max_hours, 48)
        self.assertIsNone(cfg_ephemeral.sessions_file)

        # 2. With idle_seconds=0, a session survives long idle gaps and persists across restarts
        #    without ever writing raw cookie tokens to disk.
        sess_path = os.path.join(self.auth_dir, "test-sessions.json")
        store1 = webdoc_auth.SessionStore(idle_seconds=0, absolute_seconds=168 * 3600, path=sess_path)
        tok, csrf = store1.create("admin")
        self.assertTrue(os.path.isfile(sess_path))
        with open(sess_path, encoding="utf-8") as fh:
            raw_disk = fh.read()
        self.assertNotIn(tok, raw_disk)
        self.assertIn(webdoc_auth.SessionStore._digest(tok), raw_disk)

        # Simulate 50 hours of idle time (still well within 168h absolute lifetime).
        digest = webdoc_auth.SessionStore._digest(tok)
        store1._by_digest[digest]["seen"] -= 50 * 3600
        store1._by_digest[digest]["created"] -= 50 * 3600
        store1._save_locked()

        # Simulate server restart: fresh SessionStore reloads the active session.
        store2 = webdoc_auth.SessionStore(idle_seconds=0, absolute_seconds=168 * 3600, path=sess_path)
        loaded = store2.get(tok)
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded["username"], "admin")
        self.assertEqual(loaded["csrf"], csrf)

        # Once created age exceeds 168h, session expires and is evicted from disk.
        store2._by_digest[digest]["created"] -= 120 * 3600
        self.assertIsNone(store2.get(tok))
        store3 = webdoc_auth.SessionStore(idle_seconds=0, absolute_seconds=168 * 3600, path=sess_path)
        self.assertIsNone(store3.get(tok))

        # Logout / destroy_user removes sessions from disk immediately.
        tok_a, _ = store3.create("alice")
        store3.destroy_user("alice")
        store4 = webdoc_auth.SessionStore(idle_seconds=0, absolute_seconds=168 * 3600, path=sess_path)
        self.assertIsNone(store4.get(tok_a))

        # 3. Explicit positive idle_seconds still expires idle sessions.
        idle_store = webdoc_auth.SessionStore(idle_seconds=600, absolute_seconds=168 * 3600)
        tok_i, _ = idle_store.create("alice")
        idle_store._by_digest[webdoc_auth.SessionStore._digest(tok_i)]["seen"] -= 700
        self.assertIsNone(idle_store.get(tok_i))

        # 4. load_config refuses sessionsFile placed inside a served source.
        bad_cfg_path = os.path.join(self.tmp, "bad-sessions-config.json")
        with open(bad_cfg_path, "w", encoding="utf-8") as fh:
            json.dump({
                "sources": [{"name": "Docs", "path": self.docs_dir, "component": "DOC"}],
                "auth": {
                    "enabled": True,
                    "usersFile": os.path.join(self.auth_dir, "users.json"),
                    "sessionsFile": os.path.join(self.docs_dir, "sessions.json"),
                },
            }, fh)
        with self.assertRaises(SystemExit):
            serve.load_config(bad_cfg_path)


if __name__ == "__main__":
    unittest.main()
