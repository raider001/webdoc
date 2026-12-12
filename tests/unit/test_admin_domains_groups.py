"""Unit and HTTP integration tests for dynamic User Groups, Project/Source/Folder Domain ACLs,
and delegated Domain Administrators.
"""
import gc
import hashlib
import hmac
import http.client
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import shutil
import tempfile
import threading
import unittest
import urllib.parse

import serve
import webdoc_access
import webdoc_auth
import webdoc_domains
from webdoc_index import Index


PW = "Correct-Horse-Battery-Staple-2026!"
CACHE_ROOT = Path(__file__).resolve().parents[2] / ".cache"


def _signed_header_or_cookie(cookies, name, value):
    cookies[name] = value


class _HTTPHarness:
    """Self-contained multi-project WebDocs HTTP server for domain & group tests."""

    def __init__(self, tmp: Path, extra_auth=None):
        self.tmp = tmp
        self.auth_dir = tmp / ".webdoc-auth"
        self.auth_dir.mkdir(parents=True, exist_ok=True)

        # Project Platform: Docs + Ops
        self.docs_dir = tmp / "Docs"
        self.ops_dir = tmp / "Ops"
        # Project Sandbox: Lab
        self.lab_dir = tmp / "Lab"
        for d in (
            self.docs_dir / "eng" / "sec",
            self.docs_dir / "public",
            self.ops_dir,
            self.lab_dir,
        ):
            d.mkdir(parents=True, exist_ok=True)

        (self.docs_dir / "overview.md").write_text(
            '<!--meta {"title":"Platform Overview"}-->\n# Platform Overview\n',
            encoding="utf-8",
        )
        (self.docs_dir / "public" / "intro.md").write_text(
            '<!--meta {"title":"Public Intro","next":["Docs/eng/sec/plan"]}-->\n# Public Intro\n',
            encoding="utf-8",
        )
        (self.docs_dir / "eng" / "guide.md").write_text(
            '<!--meta {"title":"Eng Guide"}-->\n# Eng Guide\n',
            encoding="utf-8",
        )
        (self.docs_dir / "eng" / "sec" / "plan.md").write_text(
            '<!--meta {"title":"Security Plan"}-->\n# Security Plan\nSecret engineering details.\n',
            encoding="utf-8",
        )
        (self.ops_dir / "runbooks.md").write_text(
            '<!--meta {"title":"Ops Runbooks"}-->\n# Ops Runbooks\n',
            encoding="utf-8",
        )
        (self.lab_dir / "notes.md").write_text(
            '<!--meta {"title":"Lab Notes"}-->\n# Lab Notes\n',
            encoding="utf-8",
        )

        auth_cfg = {
            "enabled": True,
            "publicRead": False,
            "usersFile": str(self.auth_dir / "users.json"),
            "groupsFile": str(self.auth_dir / "groups.json"),
            "domainsFile": str(self.auth_dir / "domains.json"),
            "auditFile": str(self.auth_dir / "audit.jsonl"),
            "tokensFile": str(self.auth_dir / "tokens.json"),
            "adminGroups": ["admins"],
            "defaultGroups": ["ordinary"],
            "writeGroups": ["editors"],
            "aclGroups": ["editors"],
            "groups": {
                "admins": {"label": "Administrators", "color": "#dc2626", "description": "Global ops"},
                "editors": {"label": "Editors", "color": "#2563eb", "description": "Can write docs"},
                "ordinary": {"label": "Readers", "color": "#64748b", "description": "Default readers"},
                "eng": {"label": "Engineering", "color": "#059669", "description": "Eng seed team"},
                "sec": {"label": "Security", "color": "#7c3aed", "description": "Security team"},
                "contractor": {"label": "Contractors", "color": "#d97706", "description": "External"},
            },
        }
        if extra_auth:
            auth_cfg.update(extra_auth)

        cfg_data = {
            "siteTitle": "DomainTest",
            "auth": auth_cfg,
            "mcp": {"enabled": True},
            "projects": [
                {
                    "name": "Platform",
                    "title": "Platform Docs",
                    "defaultDoc": "Docs/overview",
                    "indexDir": str(tmp / ".idx-platform"),
                    "sources": [
                        {"name": "Docs", "path": str(self.docs_dir), "component": "DOC"},
                        {"name": "Ops", "path": str(self.ops_dir), "component": "OPS"},
                    ],
                },
                {
                    "name": "Sandbox",
                    "title": "Sandbox Lab",
                    "defaultDoc": "Lab/notes",
                    "indexDir": str(tmp / ".idx-sandbox"),
                    "sources": [
                        {"name": "Lab", "path": str(self.lab_dir), "component": "LAB"},
                    ],
                },
            ],
        }
        self.cfg_path = tmp / "config.json"
        self.cfg_path.write_text(json.dumps(cfg_data), encoding="utf-8")
        self.cfg = serve.load_config(str(self.cfg_path))

        # Seed users before bringing server up
        store = webdoc_auth.UserStore(auth_cfg["usersFile"], iterations=50000)
        assert store.create("root", PW, display_name="Root Admin", admin=True, groups=["admins", "editors"])[1] is None
        assert store.create("dana", PW, display_name="Dana Domain", admin=False, groups=["ordinary", "editors", "sec", "eng"])[1] is None
        assert store.create("alice", PW, display_name="Alice Reader", admin=False, groups=["ordinary", "eng"])[1] is None
        assert store.create("bob", PW, display_name="Bob Guest", admin=False, groups=["ordinary"])[1] is None
        assert store.create("carol", PW, display_name="Carol Sec", admin=False, groups=["ordinary", "sec", "eng"])[1] is None

        self.handler_cls = serve.handler_class(read_only=False)
        self.handler_cls.config = self.cfg
        self.handler_cls.site_root = str(tmp)
        serve.setup_auth(self.cfg, self.handler_cls)

        self.indexes = {}
        try:
            for p in self.cfg["projects"]:
                pname = p["name"]
                idx = Index(
                    str(tmp),
                    p["sources"],
                    index_dir=p["indexDir"],
                    project_name=pname,
                    domain_provider=self.handler_cls.domains.domain_acl_for_project,
                )
                idx.reconcile()
                self.indexes[pname] = idx
            self.handler_cls.indexes = self.indexes
            default_proj = self.cfg.get("project") or self.cfg["projects"][0]["name"]
            self.handler_cls.index = self.indexes[default_proj]
            self.handler_cls.domain_version = self.handler_cls.domains.version_token()

            self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), self.handler_cls)
            self.port = self.httpd.server_address[1]
            self.origin = f"http://127.0.0.1:{self.port}"
            self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
            self.thread.start()
        except Exception:
            for idx in self.indexes.values():
                try:
                    idx._conn().close()
                except Exception:
                    pass
            raise

    def close(self):
        if getattr(self, "httpd", None) is not None:
            self.httpd.shutdown()
            self.httpd.server_close()
            self.httpd = None
        if getattr(self, "thread", None) is not None:
            self.thread.join(timeout=3)
            self.thread = None
        for idx in getattr(self, "indexes", {}).values():
            try:
                idx._conn().close()
            except Exception:
                pass
        if hasattr(self, "indexes"):
            self.indexes.clear()
        gc.collect()

    def raw_request(self, method, path, body=None, headers=None, cookies=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        hdrs = {"Host": f"127.0.0.1:{self.port}"}
        if headers:
            hdrs.update(headers)
        if cookies:
            hdrs["Cookie"] = "; ".join(f"{k}={v}" for k, v in cookies.items())
        payload = body
        if isinstance(body, (dict, list)):
            payload = json.dumps(body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        elif isinstance(body, str):
            payload = body.encode("utf-8")
        try:
            conn.request(method, path, body=payload, headers=hdrs)
            resp = conn.getresponse()
            raw = resp.read()
            if cookies is not None:
                for k, v in resp.getheaders():
                    if k.lower() == "set-cookie":
                        pair = v.split(";", 1)[0]
                        if "=" in pair:
                            cn, cv = pair.split("=", 1)
                            cookies[cn.strip()] = cv.strip()
            return resp.status, raw, dict(resp.getheaders())
        finally:
            conn.close()

    def request(self, method, path, body=None, cookies=None, csrf=True, origin=True, headers=None):
        hdrs = dict(headers or {})
        if origin and method not in ("GET", "HEAD"):
            hdrs.setdefault("Origin", self.origin)
        csrf_cookie = webdoc_auth.csrf_cookie_name(self.cfg["auth"].cookie_secure)
        if csrf and cookies and csrf_cookie in cookies and method not in ("GET", "HEAD"):
            hdrs.setdefault(webdoc_auth.CSRF_HEADER, cookies[csrf_cookie])
        status, raw, resp_hdrs = self.raw_request(method, path, body=body, headers=hdrs, cookies=cookies)
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception:
            data = None
        return status, data, raw, resp_hdrs

    def login(self, username, password=PW):
        cookies = {}
        self.request("GET", "/api/auth/me", cookies=cookies, csrf=False, origin=False)
        status, data, _, _ = self.request(
            "POST",
            "/api/auth/login",
            {"username": username, "password": password},
            cookies=cookies,
        )
        assert status == 200 and data and data.get("ok"), (status, data)
        self.request("GET", "/api/auth/me", cookies=cookies, csrf=False, origin=False)
        return cookies


class TestDynamicGroupsStore(unittest.TestCase):
    def setUp(self):
        CACHE_ROOT.mkdir(parents=True, exist_ok=True)
        self.tmp_obj = tempfile.TemporaryDirectory(dir=CACHE_ROOT)
        self.addCleanup(self.tmp_obj.cleanup)
        self.tmp = Path(self.tmp_obj.name)

    def test_validation_and_seed_merge_tombstone_protection(self):
        self.assertFalse(webdoc_auth.validate_group_name("../bad")[0])
        self.assertFalse(webdoc_auth.validate_group_name("bad  double")[0])
        self.assertFalse(webdoc_auth.validate_group_name("-bad-start")[0])
        self.assertFalse(webdoc_auth.validate_group_name("a")[0])
        self.assertEqual(webdoc_auth.validate_group_name("Release-Team_2"), (True, "release-team_2", ""))

        self.assertEqual(webdoc_auth.validate_hex_color("#abc"), (True, "#abc", ""))
        self.assertEqual(webdoc_auth.validate_hex_color("#0EA5E9"), (True, "#0ea5e9", ""))
        self.assertEqual(webdoc_auth.validate_hex_color(None), (True, None, ""))
        self.assertFalse(webdoc_auth.validate_hex_color("red")[0])
        self.assertFalse(webdoc_auth.validate_hex_color("#12345")[0])

        auth_cfg = webdoc_auth.AuthConfig(
            {
                "enabled": True,
                "adminGroups": ["admins"],
                "defaultGroups": ["ordinary"],
                "writeGroups": ["editors"],
                "aclGroups": ["editors"],
                "groups": {
                    "admins": {"label": "Admins", "color": "#dc2626"},
                    "ordinary": {"label": "Ordinary", "color": "#64748b"},
                    "editors": {"label": "Editors", "color": "#2563eb"},
                    "legacy-seed": {"label": "Legacy", "color": "#111111"},
                },
            },
            str(self.tmp),
        )
        protected = auth_cfg.protected_groups()
        self.assertTrue({"admins", "ordinary", "editors"}.issubset(protected))
        self.assertNotIn("legacy-seed", protected)

        gs = webdoc_auth.GroupStore(str(self.tmp / "groups.json"), auth_cfg)
        auth_cfg.group_store = gs

        # Updating a seed group overrides its label & color cleanly without editing config
        rec, err = gs.update(
            "legacy-seed",
            label="Archived Seed",
            update_label=True,
            color="#f97316",
            update_color=True,
            description="Edited",
            update_description=True,
        )
        self.assertIsNone(err)
        self.assertEqual(rec["label"], "Archived Seed")
        self.assertEqual(auth_cfg.groups["legacy-seed"]["color"], "#f97316")

        # Protected group cannot be deleted
        ok, err = gs.delete("admins")
        self.assertFalse(ok)
        self.assertIn("protected", err.lower())

        # Non-protected seed deletion leaves a deletedSeeds tombstone surviving reload
        ok, err = gs.delete("legacy-seed")
        self.assertTrue(ok, err)
        gs2 = webdoc_auth.GroupStore(str(self.tmp / "groups.json"), auth_cfg)
        self.assertNotIn("legacy-seed", gs2.merged_map())

        # Create dynamic domain-owned group and verify reload
        rec, err = gs2.create(
            "docs-sec",
            label="Docs Security",
            color="#9333ea",
            description="Folder group",
            owner_scope={"type": "folder", "project": "Platform", "source": "Docs", "path": "Docs/eng/sec"},
        )
        self.assertIsNone(err)
        self.assertEqual(rec["ownerScope"]["path"], "Docs/eng/sec")


class TestDomainsAndHierarchy(unittest.TestCase):
    def setUp(self):
        CACHE_ROOT.mkdir(parents=True, exist_ok=True)
        self.tmp_obj = tempfile.TemporaryDirectory(dir=CACHE_ROOT)
        self.addCleanup(self.tmp_obj.cleanup)
        self.tmp = Path(self.tmp_obj.name)
        self.projects_cfg = [
            {
                "name": "Platform",
                "sources": [
                    {"name": "Docs", "path": str(self.tmp / "Docs"), "component": "DOC"},
                ],
            }
        ]

    def test_scope_validation_and_case_insensitive_containment(self):
        self.assertIsNotNone(webdoc_domains.validate_scope({"type": "folder", "source": "Docs", "path": "../etc"}, self.projects_cfg)[1])
        self.assertIsNotNone(webdoc_domains.validate_scope({"type": "folder", "source": "Docs", "path": ".secret"}, self.projects_cfg)[1])
        self.assertIsNotNone(webdoc_domains.validate_scope({"type": "folder", "source": "Docs", "path": "eng/doc.md"}, self.projects_cfg)[1])
        self.assertIsNotNone(webdoc_domains.validate_scope({"type": "folder", "source": "Docs", "path": "eng\\sec"}, self.projects_cfg)[1])

        outer, err = webdoc_domains.validate_scope(
            {"type": "folder", "project": "Platform", "source": "Docs", "path": "Eng/Sec"},
            self.projects_cfg,
        )
        self.assertEqual(err, "")
        self.assertEqual(outer["path"], "Docs/Eng/Sec")

        # Case-insensitive matching on Windows-style folder scopes
        self.assertTrue(webdoc_domains.scope_contains_doc(outer, "Docs/eng/sec/plan", "Platform"))
        self.assertFalse(webdoc_domains.scope_contains_doc(outer, "Docs/eng/other", "Platform"))

    def test_cross_domain_next_cannot_widen_or_leak_and_check_not_widening(self):
        # Parent domain restricts Docs/eng/sec to `sec` and hidden=True via real cascade_domain_access
        domain_acl = webdoc_domains.cascade_domain_access(
            {
                "folder:docs/eng/sec": {
                    "access": {"read": ["sec"], "write": ["sec"], "hidden": True},
                }
            },
            ["folder:docs/eng/sec"],
        )
        # 1. Unrestricted `intro` pointing via `next` into locked `sec` domain keeps domain lock intact
        eff_unres = webdoc_access.compute_effective(
            explicit={},
            edges=[("Docs/public/intro", "Docs/eng/sec/plan")],
            doc_ids=["Docs/public/intro", "Docs/eng/sec/plan"],
            domain_acl={"Docs/eng/sec/plan": domain_acl},
        )["Docs/eng/sec/plan"]
        self.assertEqual(tuple(eff_unres["read"]), ("sec",))
        self.assertTrue(eff_unres["hidden"])
        self.assertIn("folder:docs/eng/sec", eff_unres["domainFrom"])

        # 2. Disjoint `next` (`ordinary` -> locked `sec`) intersects fail-closed (no non-admin read)
        eff_disjoint = webdoc_access.compute_effective(
            explicit={"Docs/public/intro": webdoc_access.normalize_access({"read": ["ordinary"]})},
            edges=[("Docs/public/intro", "Docs/eng/sec/plan")],
            doc_ids=["Docs/public/intro", "Docs/eng/sec/plan"],
            domain_acl={"Docs/eng/sec/plan": domain_acl},
        )["Docs/eng/sec/plan"]
        self.assertEqual(tuple(eff_disjoint["read"]), webdoc_access.UNPARSABLE)
        self.assertTrue(eff_disjoint["hidden"])

        # Domain admin cannot set inherit=false inside restricted parent domain
        err = webdoc_domains.check_not_widening(
            {"inherit": False},
            domain_acl,
            lambda u: ([], False),
        )
        self.assertIsNotNone(err)

        # Domain admin cannot add unauthorized group or user outside `sec`
        self.assertIsNotNone(
            webdoc_domains.check_not_widening(
                {"read": ["sec", "ordinary"]},
                domain_acl,
                lambda u: (["ordinary"], False),
            )
        )
        self.assertIsNotNone(
            webdoc_domains.check_not_widening(
                {"readUsers": ["outsider"]},
                domain_acl,
                lambda u: (["ordinary"], False),
            )
        )
        # User holding `sec` OR subset narrowing OR None (inherit) is allowed
        self.assertIsNone(
            webdoc_domains.check_not_widening(
                {"readUsers": ["carol"], "hidden": True},
                domain_acl,
                lambda u: (["sec"] if u == "carol" else [], False),
            )
        )
        self.assertIsNone(
            webdoc_domains.check_not_widening(None, domain_acl, lambda u: ([], False))
        )


class TestAdminDomainsAndGroupsHTTP(unittest.TestCase):
    def setUp(self):
        CACHE_ROOT.mkdir(parents=True, exist_ok=True)
        self.tmp_obj = tempfile.TemporaryDirectory(dir=CACHE_ROOT, ignore_cleanup_errors=True)
        self.addCleanup(self.tmp_obj.cleanup)
        self.h = _HTTPHarness(Path(self.tmp_obj.name))
        self.addCleanup(self.h.close)

    def test_dynamic_group_lifecycle_session_revocation_and_acl_ref_block(self):
        root = self.h.login("root")
        alice = self.h.login("alice")

        # Non-admin denied group admin endpoints
        self.assertEqual(self.h.request("GET", "/api/admin/groups", cookies=alice)[0], 403)
        self.assertEqual(
            self.h.request("POST", "/api/admin/groups/create", {"name": "rogue"}, cookies=alice)[0],
            403,
        )

        # CSRF enforced on group mutations
        st, _, _, _ = self.h.request(
            "POST", "/api/admin/groups/create", {"name": "sec-ops", "color": "#0ea5e9"}, cookies=root, csrf=False
        )
        self.assertEqual(st, 403)

        # Invalid hex color rejected
        st, data, _, _ = self.h.request(
            "POST", "/api/admin/groups/create", {"name": "sec-ops", "color": "not-hex"}, cookies=root
        )
        self.assertEqual(st, 400)

        # Create dynamic group globally
        st, data, _, _ = self.h.request(
            "POST",
            "/api/admin/groups/create",
            {"name": "sec-ops", "label": "Sec Ops", "color": "#0EA5E9", "description": "Live group"},
            cookies=root,
        )
        self.assertEqual(st, 201, data)
        self.assertEqual(data["group"]["color"], "#0ea5e9")

        # Reflected immediately in /site.json without server restart
        st, site, _, _ = self.h.request("GET", "/site.json", cookies=alice)
        self.assertEqual(st, 200)
        names = {g["name"]: g for g in site["auth"]["groups"]}
        self.assertIn("sec-ops", names)
        self.assertEqual(names["sec-ops"]["label"], "Sec Ops")

        # Assign Alice into sec-ops -> removes/updates invalidate Alice's existing session!
        st, data, _, _ = self.h.request(
            "POST", "/api/admin/groups/members", {"name": "sec-ops", "members": ["alice"]}, cookies=root
        )
        self.assertEqual(st, 200, data)
        self.assertIn("alice", data["changedUsers"])
        st, me, _, _ = self.h.request("GET", "/api/auth/me", cookies=alice)
        self.assertIsNone(me["user"])  # session immediately revoked!

        # Update group color & label live
        st, data, _, _ = self.h.request(
            "POST",
            "/api/admin/groups/update",
            {"name": "sec-ops", "label": "Security Operations", "color": "#22c55e", "description": "Updated"},
            cookies=root,
        )
        self.assertEqual(st, 200, data)
        self.assertEqual(data["group"]["label"], "Security Operations")

        # Protected config groups cannot be deleted
        st, data, _, _ = self.h.request("POST", "/api/admin/groups/delete", {"name": "admins"}, cookies=root)
        self.assertEqual(st, 400)
        self.assertIn("protected", data["error"].lower())

        # Reference sec-ops in a domain policy -> deletion must fail closed!
        st, data, _, _ = self.h.request(
            "POST",
            "/api/admin/domains/access",
            {
                "scope": {"type": "folder", "project": "Platform", "source": "Docs", "path": "Docs/eng/sec"},
                "access": {"read": ["sec-ops"]},
            },
            cookies=root,
        )
        self.assertEqual(st, 200, data)

        st, data, _, _ = self.h.request("POST", "/api/admin/groups/delete", {"name": "sec-ops"}, cookies=root)
        self.assertEqual(st, 200, data)
        self.assertEqual(data["deleted"], "sec-ops")
        self.assertIn("alice", data["removedFromUsers"])
        self.assertIn("folder:docs/eng/sec", data["referencedDomains"])

        # Re-login Alice -> sec-ops was stripped AND domain ACL remains fail-closed!
        alice2 = self.h.login("alice")
        self.assertEqual(self.h.request("GET", "/docs/Docs/eng/sec/plan.md", cookies=alice2)[0], 403)

        # Cleanup domain rule for clarity
        st, _, _, _ = self.h.request(
            "POST",
            "/api/admin/domains/access",
            {
                "scope": {"type": "folder", "project": "Platform", "source": "Docs", "path": "Docs/eng/sec"},
                "access": None,
            },
            cookies=root,
        )
        self.assertEqual(st, 200)

    def test_project_and_folder_domain_cascade_and_live_recompute(self):
        root = self.h.login("root")
        bob = self.h.login("bob")      # only ordinary
        carol = self.h.login("carol")  # ordinary + eng + sec

        # Initially bob can read Sandbox Lab/notes.md and Docs/eng/sec/plan.md
        self.assertEqual(self.h.request("GET", "/docs/Lab/notes.md", cookies=bob)[0], 200)
        self.assertEqual(self.h.request("GET", "/docs/Docs/eng/sec/plan.md", cookies=bob)[0], 200)

        # Restrict Project Sandbox to eng + hidden=True
        st, data, _, _ = self.h.request(
            "POST",
            "/api/admin/domains/access",
            {
                "scope": {"type": "project", "project": "Sandbox"},
                "access": {"read": ["eng"], "write": ["eng"], "hidden": True},
            },
            cookies=root,
        )
        self.assertEqual(st, 200, data)

        # Restrict Folder Docs/eng/sec to sec + hidden=True
        st, data, _, _ = self.h.request(
            "POST",
            "/api/admin/domains/access",
            {
                "scope": {"type": "folder", "project": "Platform", "source": "Docs", "path": "Docs/eng/sec"},
                "access": {"read": ["sec"], "write": ["sec"], "hidden": True},
            },
            cookies=root,
        )
        self.assertEqual(st, 200, data)

        # Bob is denied both Sandbox AND Docs/eng/sec, AND hidden omits them from tree/search!
        self.assertEqual(self.h.request("GET", "/docs/Lab/notes.md", cookies=bob)[0], 404)
        self.assertEqual(self.h.request("GET", "/docs/Docs/eng/sec/plan.md", cookies=bob)[0], 404)
        self.assertEqual(self.h.request("GET", "/docs/Docs/public/intro.md", cookies=bob)[0], 200)

        _, tree_eng, _, _ = self.h.request("GET", "/api/index/tree?project=Platform&path=Docs/eng", cookies=bob)
        self.assertNotIn("sec", json.dumps(tree_eng))
        _, tree_pub, _, _ = self.h.request("GET", "/api/index/tree?project=Platform&path=Docs/public", cookies=bob)
        self.assertIn("Docs/public/intro", json.dumps(tree_pub))
        _, graph_plat, _, _ = self.h.request("GET", "/api/index/graph?project=Platform", cookies=bob)
        self.assertNotIn("Docs/eng/sec/plan", json.dumps(graph_plat))

        _, srch, _, _ = self.h.request("GET", "/api/index/search?project=Platform&q=Secret", cookies=bob)
        self.assertEqual(srch["results"], [])

        # Carol (in eng + sec) can read both AND her ETag reflects domain access!
        self.assertEqual(self.h.request("GET", "/docs/Lab/notes.md", cookies=carol)[0], 200)
        self.assertEqual(self.h.request("GET", "/docs/Docs/eng/sec/plan.md", cookies=carol)[0], 200)

        # Even though Docs/public/intro has `next: ["Docs/eng/sec/plan"]`, bob CANNOT bypass!
        self.assertEqual(self.h.request("GET", "/docs/Docs/eng/sec/plan.md", cookies=bob)[0], 404)

        # Clearing Sandbox project rule restores bob's access immediately without restart!
        st, _, _, _ = self.h.request(
            "POST",
            "/api/admin/domains/access",
            {"scope": {"type": "project", "project": "Sandbox"}, "access": None},
            cookies=root,
        )
        self.assertEqual(st, 200)
        self.assertEqual(self.h.request("GET", "/docs/Lab/notes.md", cookies=bob)[0], 200)

    def test_delegated_domain_admin_isolation_no_escalation_and_mcp_scope(self):
        root = self.h.login("root")

        # Parent restriction on Docs/eng -> eng only; subfolder Docs/eng/sec -> dana delegated as Domain Admin
        self.assertEqual(
            self.h.request(
                "POST",
                "/api/admin/domains/access",
                {
                    "scope": {"type": "folder", "project": "Platform", "source": "Docs", "path": "Docs/eng"},
                    "access": {"read": ["eng"], "write": ["editors"], "hidden": True},
                },
                cookies=root,
            )[0],
            200,
        )
        st, data, _, _ = self.h.request(
            "POST",
            "/api/admin/domains/admins",
            {
                "scope": {"type": "folder", "project": "Platform", "source": "Docs", "path": "Docs/eng/sec"},
                "admins": ["dana"],
            },
            cookies=root,
        )
        self.assertEqual(st, 200, data)

        # Soft-delete a doc OUTSIDE dana's scope into Docs Trash to verify Trash scoping later
        self.assertEqual(
            self.h.request(
                "POST",
                "/api/admin/docs/delete?project=Platform",
                {"id": "Docs/public/intro"},
                cookies=root,
            )[0],
            200,
        )

        dana = self.h.login("dana")
        st, me, _, _ = self.h.request("GET", "/api/auth/me", cookies=dana)
        self.assertEqual(st, 200)
        self.assertTrue(me["user"]["domainAdmin"])
        self.assertFalse(me["user"]["admin"])
        self.assertTrue(me["canManageAdmin"])

        # 1. Domain admin sees ONLY Docs/eng/sec/* in Admin Docs for Platform
        st, adocs, _, _ = self.h.request("GET", "/api/admin/docs?project=Platform", cookies=dana)
        self.assertEqual(st, 200, adocs)
        ids = {d["id"] for d in adocs["docs"]}
        self.assertEqual(ids, {"Docs/eng/sec/plan"})
        st, sdocs, _, _ = self.h.request("GET", "/api/admin/docs?project=Sandbox", cookies=dana)
        self.assertEqual(st, 200)
        self.assertEqual(sdocs["docs"], [])
        self.assertEqual(sdocs["sources"], [])
        self.assertEqual(sdocs["domains"], [])
        self.assertEqual({p["name"] for p in sdocs["projects"]}, {"Platform"})

        # 2. Cannot access user management endpoints or delegate domain admins
        self.assertEqual(self.h.request("GET", "/api/auth/users", cookies=dana)[0], 403)
        self.assertEqual(
            self.h.request("POST", "/api/auth/users/create", {"username": "evil", "password": PW}, cookies=dana)[0],
            403,
        )
        self.assertEqual(
            self.h.request(
                "POST",
                "/api/admin/domains/admins",
                {"scope": {"type": "folder", "project": "Platform", "source": "Docs", "path": "Docs/eng/sec"}, "admins": ["bob"]},
                cookies=dana,
            )[0],
            403,
        )

        # 3. Cannot create/modify/delete docs outside scope (zero hidden-doc oracle -> 403 before existence!)
        self.assertEqual(
            self.h.request(
                "POST",
                "/api/admin/docs/create?project=Platform",
                {"source": "Docs", "path": "public/escape.md", "title": "Escape"},
                cookies=dana,
            )[0],
            403,
        )
        self.assertEqual(
            self.h.request(
                "POST",
                "/api/admin/docs/access?project=Platform",
                {"id": "Docs/public/nonexistent", "access": {"hidden": True}},
                cookies=dana,
            )[0],
            403,
        )
        self.assertEqual(
            self.h.request(
                "POST",
                "/api/admin/docs/delete?project=Sandbox",
                {"id": "Lab/notes"},
                cookies=dana,
            )[0],
            403,
        )

        # 4. Cannot widen ACL inside Docs/eng/sec beyond enclosing Docs/eng (`eng` read, `editors` write)
        self.assertEqual(
            self.h.request(
                "POST",
                "/api/admin/docs/access?project=Platform",
                {"id": "Docs/eng/sec/plan", "access": {"inherit": False}},
                cookies=dana,
            )[0],
            403,
        )
        self.assertEqual(
            self.h.request(
                "POST",
                "/api/admin/docs/access?project=Platform",
                {"id": "Docs/eng/sec/plan", "access": {"read": ["ordinary"]}},
                cookies=dana,
            )[0],
            403,
        )
        # Cannot widen subfolder domain either
        self.assertEqual(
            self.h.request(
                "POST",
                "/api/admin/domains/access",
                {
                    "scope": {"type": "folder", "project": "Platform", "source": "Docs", "path": "Docs/eng/sec/deep"},
                    "access": {"read": ["contractor"]},
                },
                cookies=dana,
            )[0],
            403,
        )

        # 5. CAN create, ACL-narrow, delete & restore inside Docs/eng/sec
        st, created, _, _ = self.h.request(
            "POST",
            "/api/admin/docs/create?project=Platform",
            {"source": "Docs", "path": "eng/sec/policy.md", "title": "Sec Policy"},
            cookies=dana,
        )
        self.assertEqual(st, 201, created)
        self.assertEqual(created["id"], "Docs/eng/sec/policy")

        # Orthogonal group outside enclosing `Docs/eng` (`eng` read) is refused!
        self.assertEqual(
            self.h.request(
                "POST",
                "/api/admin/docs/access?project=Platform",
                {"id": "Docs/eng/sec/policy", "access": {"read": ["sec"], "hidden": True}},
                cookies=dana,
            )[0],
            403,
        )
        # Subset user (`carol` is in `eng`) + matching enclosing group succeeds!
        st, acc_res, _, _ = self.h.request(
            "POST",
            "/api/admin/docs/access?project=Platform",
            {"id": "Docs/eng/sec/policy", "access": {"readUsers": ["carol"], "hidden": True}},
            cookies=dana,
        )
        self.assertEqual(st, 200, acc_res)

        st, deleted, _, _ = self.h.request(
            "POST",
            "/api/admin/docs/delete?project=Platform",
            {"id": "Docs/eng/sec/policy"},
            cookies=dana,
        )
        self.assertEqual(st, 200, deleted)

        # 6. Scoped Trash: Dana sees ONLY Docs/eng/sec/policy in Trash, NOT Docs/public/intro!
        st, trash_res, _, _ = self.h.request("GET", "/api/trash/Docs?project=Platform", cookies=dana)
        self.assertEqual(st, 200)
        trash_items = trash_res["items"]
        self.assertTrue(all(item["id"].startswith("Docs/eng/sec/") for item in trash_items), trash_items)
        self.assertTrue(any(item["id"] == "Docs/eng/sec/policy" for item in trash_items))

        # Grab out-of-scope trashId via root and confirm Dana gets 403 restoring it!
        _, root_trash_res, _, _ = self.h.request("GET", "/api/trash/Docs?project=Platform", cookies=root)
        outside = [it for it in root_trash_res["items"] if it["id"] == "Docs/public/intro"][0]
        self.assertEqual(
            self.h.request(
                "POST",
                "/api/trash/Docs/restore?project=Platform",
                {"trashId": outside["trashId"]},
                cookies=dana,
            )[0],
            403,
        )
        inside = [it for it in trash_items if it["id"] == "Docs/eng/sec/policy"][0]
        self.assertEqual(
            self.h.request(
                "POST",
                "/api/trash/Docs/restore?project=Platform",
                {"trashId": inside["trashId"]},
                cookies=dana,
            )[0],
            200,
        )

        # 7. Domain-owned group CRUD: Dana CAN create group owned by Docs/eng/sec, cannot create global or touch global/root!
        self.assertEqual(
            self.h.request(
                "POST",
                "/api/admin/groups/create",
                {"name": "global-attempt"},
                cookies=dana,
            )[0],
            403,
        )
        st, grp_res, _, _ = self.h.request(
            "POST",
            "/api/admin/groups/create",
            {
                "name": "sec-subteam",
                "label": "Sec Subteam",
                "color": "#ec4899",
                "ownerScope": {"type": "folder", "project": "Platform", "source": "Docs", "path": "Docs/eng/sec"},
            },
            cookies=dana,
        )
        self.assertEqual(st, 201, grp_res)
        # Protected/admin groups cannot have members changed by domain admin
        self.assertEqual(
            self.h.request(
                "POST",
                "/api/admin/groups/members",
                {"name": "admins", "members": ["dana"]},
                cookies=dana,
            )[0],
            403,
        )
        # Domain-group member edits involving root never revoke root's active session!
        self.assertEqual(
            self.h.request(
                "POST",
                "/api/admin/groups/members",
                {"name": "sec-subteam", "members": ["root", "carol"]},
                cookies=dana,
            )[0],
            200,
        )
        st, me_root, _, _ = self.h.request("GET", "/api/auth/me", cookies=root)
        self.assertEqual(st, 200)
        self.assertTrue(me_root["user"]["admin"])
        # Cross-domain reference blocks deletion of domain-owned group by Dana
        self.assertEqual(
            self.h.request(
                "POST",
                "/api/admin/docs/access?project=Platform",
                {"id": "Docs/eng/guide", "access": {"read": ["sec-subteam"]}},
                cookies=root,
            )[0],
            200,
        )
        self.assertEqual(
            self.h.request(
                "POST",
                "/api/admin/groups/delete",
                {"name": "sec-subteam"},
                cookies=dana,
            )[0],
            403,
        )
        # Cannot edit global `eng` group
        self.assertEqual(
            self.h.request(
                "POST",
                "/api/admin/groups/update",
                {"name": "eng", "label": "Hijacked"},
                cookies=dana,
            )[0],
            403,
        )

        # 8. Domain Admin MCP Bearer token respects domain_scopes & blocks out-of-scope ACL writes!
        # Delegated Domain Admins cannot mint global runs:execute or docs:restore tokens
        for forbidden_scope in ("runs:execute", "docs:restore"):
            self.assertEqual(
                self.h.request(
                    "POST",
                    "/api/auth/tokens",
                    {"name": "priv-" + forbidden_scope, "scopes": ["docs:read", forbidden_scope]},
                    cookies=dana,
                )[0],
                403,
            )

        st, tok_res, _, _ = self.h.request(
            "POST",
            "/api/auth/tokens",
            {
                "name": "dana-sec-token",
                "scopes": ["docs:read", "docs:write", "acl:write"],
                "projects": ["Platform"],
                "sources": ["Docs"],
                "pathPrefixes": ["Docs/eng/sec"],
            },
            cookies=dana,
        )
        self.assertEqual(st, 201, tok_res)
        bearer = tok_res["token"]

        # Delegate Alice (who has NO global aclGroups/editors) as Source Admin for Ops, mint unscoped acl:write token,
        # and confirm runtime MCP enforcement still confines ACL edits strictly to Ops!
        self.assertEqual(
            self.h.request(
                "POST",
                "/api/admin/domains/admins",
                {"scope": {"type": "source", "project": "Platform", "source": "Ops"}, "admins": ["alice"]},
                cookies=root,
            )[0],
            200,
        )
        alice_dom = self.h.login("alice")
        st, atok, _, _ = self.h.request(
            "POST",
            "/api/auth/tokens",
            {"name": "alice-ops", "scopes": ["docs:read", "acl:write"]},
            cookies=alice_dom,
        )
        self.assertEqual(st, 201, atok)
        alice_hdrs = {"Authorization": "Bearer " + atok["token"], "Accept": "application/json, text/event-stream"}

        def _mcp(hdrs, tool_name, arguments, rpc_id=1):
            st, res, _, _ = self.h.request(
                "POST",
                "/mcp",
                {"jsonrpc": "2.0", "id": rpc_id, "method": "tools/call", "params": {"name": tool_name, "arguments": arguments}},
                cookies={},
                csrf=False,
                origin=False,
                headers=hdrs,
            )
            self.assertEqual(st, 200, res)
            payload = res.get("result", {})
            txt = (payload.get("content") or [{}])[0].get("text", "{}")
            return payload.get("isError", False), json.loads(txt)

        # Out-of-scope ACL edit on Docs/overview fails 403 even with valid ETag from read_doc
        err_g, doc_ov = _mcp(alice_hdrs, "read_doc", {"project": "Platform", "id": "Docs/overview"}, 9)
        self.assertFalse(err_g, doc_ov)
        err_ao, res_ao = _mcp(
            alice_hdrs,
            "update_doc_access",
            {"project": "Platform", "id": "Docs/overview", "expectedEtag": doc_ov["etag"], "access": {"hidden": True}},
            10,
        )
        self.assertTrue(err_ao, res_ao)
        self.assertEqual(res_ao.get("status"), 403, res_ao)

        # In-scope ACL edit inside Ops succeeds without global aclGroups!
        err_r, doc_ops = _mcp(alice_hdrs, "read_doc", {"project": "Platform", "id": "Ops/runbooks"}, 11)
        self.assertFalse(err_r, doc_ops)
        err_ai, res_ai = _mcp(
            alice_hdrs,
            "update_doc_access",
            {"project": "Platform", "id": "Ops/runbooks", "expectedEtag": doc_ops["etag"], "access": {"read": ["eng"], "hidden": True}},
            12,
        )
        self.assertFalse(err_ai, res_ai)

        # Dana's path-prefixed Bearer token is confined to Docs/eng/sec
        mcp_hdrs = {"Authorization": "Bearer " + bearer, "Accept": "application/json, text/event-stream"}
        err_out, res_out = _mcp(
            mcp_hdrs,
            "update_doc_access",
            {"project": "Platform", "id": "Docs/overview", "expectedEtag": doc_ov["etag"], "access": {"hidden": True}},
            1,
        )
        self.assertTrue(err_out, res_out)
        self.assertEqual(res_out.get("status"), 403, res_out)

        err_rd, doc_plan = _mcp(mcp_hdrs, "read_doc", {"project": "Platform", "id": "Docs/eng/sec/plan"}, 2)
        self.assertFalse(err_rd, doc_plan)
        err_in, res_in = _mcp(
            mcp_hdrs,
            "update_doc_access",
            {
                "project": "Platform",
                "id": "Docs/eng/sec/plan",
                "expectedEtag": doc_plan["etag"],
                "access": {"readUsers": ["carol"], "write": ["editors"], "hidden": True},
            },
            3,
        )
        self.assertFalse(err_in, res_in)

        # 9. Audit log captured group, domain, and denied domain actions
        audit_text = (self.h.auth_dir / "audit.jsonl").read_text(encoding="utf-8")
        for expected_event in ("admin.domain.access", "admin.domain.admins", "admin.group.create", "admin.group.members"):
            self.assertIn(expected_event, audit_text)

    def test_totp_admins_policy_applies_to_delegated_domain_admins(self):
        auth_cfg = webdoc_auth.AuthConfig({"enabled": True, "totp": "admins"}, str(self.h.tmp))
        self.assertTrue(auth_cfg.totp_required_for({"admin": False}, is_domain_admin=True))
        self.assertFalse(auth_cfg.totp_required_for({"admin": False}, is_domain_admin=False))


if __name__ == "__main__":
    unittest.main()
