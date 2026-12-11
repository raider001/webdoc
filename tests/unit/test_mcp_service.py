"""End-to-end and unit tests for WebDocs Scoped API Tokens and Streamable HTTP MCP (/mcp)."""
import base64
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

import webdoc_tokens
from tests.unit.test_security_hardening import HardeningFixture, PNG_1X1, ROOT

RUNNABLE_CASE = (
    '<!--meta start {"test":"mcp1","name":"MCP Smoke","steps":[{"action":"Run","expected":"Pass"}]}-->\n'
    '<!--meta end {"test":"mcp1"}-->\n'
)


class TestTokenStoreUnits(unittest.TestCase):
    """Unit tests for webdoc_tokens.TokenStore security invariants."""

    def test_token_lifecycle_confinement_and_sha256_storage(self):
        with tempfile.TemporaryDirectory() as td:
            tfile = os.path.join(td, "tokens.json")
            store = webdoc_tokens.TokenStore(tfile)
            raw, rec = store.create(
                "alice", "CI Bot", ["docs:read", "docs:write"],
                expires_days=14, projects=["default"], sources=["Docs"], path_prefixes=["Docs/guides/"],
            )
            self.assertTrue(raw.startswith("wdt_"))
            # Raw secret must NEVER appear in tokens.json on disk.
            disk_text = Path(tfile).read_text(encoding="utf-8")
            self.assertNotIn(raw, disk_text)
            self.assertIn(rec["id"], disk_text)

            ctx = store.verify(raw)
            self.assertIsNotNone(ctx)
            self.assertEqual(ctx.owner, "alice")
            self.assertTrue(ctx.has_scope("docs:read"))
            self.assertFalse(ctx.has_scope("docs:delete"))
            self.assertTrue(ctx.allows_project("default"))
            self.assertFalse(ctx.allows_project("other"))
            self.assertTrue(ctx.allows_source("Docs"))
            self.assertFalse(ctx.allows_source("Secret"))
            self.assertTrue(ctx.allows_path("Docs/guides/intro"))
            self.assertFalse(ctx.allows_path("Docs/overview"))

            # Wrong secret or tampered prefix rejected.
            self.assertIsNone(store.verify(raw[:-2] + "xx"))
            self.assertIsNone(store.verify("not-a-token"))

            # Revocation immediately invalidates the token.
            self.assertTrue(store.revoke(rec["id"]))
            self.assertIsNone(store.verify(raw))


class TestMcpServiceEndToEnd(unittest.TestCase):
    """Full HTTP tests for POST /mcp, Bearer auth, scope gating, tools, resources, and audit log."""

    def _make_fixture(self, *, mcp_enabled=True, with_runner=False):
        extra = {
            "mcp": {"enabled": mcp_enabled, "maxCallsPerMinute": 200, "maxWritesPerHour": 100, "maxDeletesPerHour": 20},
        }
        files = {
            "overview.md": "# Overview\n\nHello MCP world.\n\n" + RUNNABLE_CASE,
            "guides/intro.md": "# Guide Intro\n\nOriginal guide line.\n",
        }
        fx = HardeningFixture(
            auth={"writeGroups": ["editors"], "aclGroups": ["admins"]},
            extra_config=extra,
            files=files,
        )
        if with_runner:
            # Close and rebuild with a runner script outside the document source.
            fx.close()
            temp_runner_dir = tempfile.TemporaryDirectory(prefix="mcp-runner-", dir=ROOT / ".cache")
            runner = Path(temp_runner_dir.name) / "run_mcp.py"
            runner.write_text(
                "import sys, xml.etree.ElementTree as E\n"
                "suite = E.Element('testsuite')\n"
                "E.SubElement(suite, 'testcase', classname='T_D_mcp1', name='test_mcp1', time='0.01')\n"
                "E.ElementTree(suite).write(sys.argv[1], encoding='utf-8')\n",
                encoding="utf-8",
            )
            docs_dir = Path(temp_runner_dir.name) / "docs"
            docs_dir.mkdir()
            (docs_dir / "overview.md").write_text("# Overview\n\n" + RUNNABLE_CASE, encoding="utf-8")
            projects = [{
                "name": "default",
                "title": "MCP Runner Test",
                "defaultDoc": "Docs/overview",
                "sources": [{
                    "name": "Docs",
                    "path": str(docs_dir),
                    "component": "D",
                    "testResults": "results.xml",
                    "runTests": {
                        "command": [sys.executable, "-B", str(runner), "{results}"],
                        "cwd": temp_runner_dir.name,
                        "output": str(Path(temp_runner_dir.name) / "out.xml"),
                        "timeoutSec": 10,
                        "env": {},
                        "cases": ["T_D_mcp1"],
                    },
                }],
            }]
            fx = HardeningFixture(
                auth={"writeGroups": ["editors"], "aclGroups": ["admins"]},
                extra_config=extra,
                projects=projects,
            )
            fx._extra_temp = temp_runner_dir
        return fx

    def _mcp(self, fx, method, params=None, *, token=None, headers=None, req_id=1, cookies=None):
        hdr = {"Content-Type": "application/json", **(headers or {})}
        if token:
            hdr["Authorization"] = f"Bearer {token}"
        payload = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            payload["params"] = params
        st, raw, rh = fx.request("POST", "/mcp", payload, hdr, cookies=cookies)
        return st, (json.loads(raw) if raw else None), rh

    def _create_token_http(self, fx, cookies, *, name, scopes, path_prefixes=None, expires_days=7):
        body = {"name": name, "scopes": scopes, "expiresDays": expires_days}
        if path_prefixes:
            body["pathPrefixes"] = path_prefixes
        st, raw, _ = fx.request("POST", "/api/auth/tokens", body, {"Origin": fx.origin}, cookies)
        self.assertEqual(st, 201, raw)
        return json.loads(raw)

    def test_mcp_auth_boundaries_and_origin_guard(self):
        fx = self._make_fixture()
        try:
            _, _, admin_cookies = fx.login("admin", "admin-password-123")
            tok = self._create_token_http(fx, admin_cookies, name="ro-bot", scopes=["docs:read"])["token"]

            # GET /mcp MUST be 405 Method Not Allowed.
            st, _, _ = fx.request("GET", "/mcp", headers={"Authorization": f"Bearer {tok}"})
            self.assertEqual(st, 405)

            # Missing Authorization MUST be 401.
            st, _, _ = self._mcp(fx, "initialize")
            self.assertEqual(st, 401)

            # Browser session cookies alone MUST NOT authenticate /mcp (no cookie auth!).
            st, _, _ = self._mcp(fx, "initialize", cookies=admin_cookies)
            self.assertEqual(st, 401)

            # Cross-origin Origin header MUST be rejected (403).
            st, _, _ = self._mcp(fx, "initialize", token=tok, headers={"Origin": "https://evil.example"})
            self.assertEqual(st, 403)

            # Valid Bearer token with no Origin (standard CLI MCP client) succeeds.
            st, resp, _ = self._mcp(fx, "initialize", token=tok)
            self.assertEqual(st, 200, resp)
            self.assertEqual(resp["result"]["protocolVersion"], "2025-03-26")

            # tools/list for read-only token MUST hide write/delete/acl/run tools!
            st, resp, _ = self._mcp(fx, "tools/list", token=tok)
            self.assertEqual(st, 200)
            names = {t["name"] for t in resp["result"]["tools"]}
            self.assertIn("read_doc", names)
            self.assertIn("search_docs", names)
            self.assertNotIn("write_doc", names)
            self.assertNotIn("delete_doc", names)
            self.assertNotIn("update_doc_access", names)

            # Attempting to call a write tool with read-only token returns tool error / 403.
            st, resp, _ = self._mcp(
                fx, "tools/call",
                {"name": "create_doc", "arguments": {"id": "Docs/blocked", "content": "# No"}},
                token=tok,
            )
            self.assertEqual(st, 200)
            self.assertTrue(resp["result"]["isError"])
        finally:
            fx.close()

    def test_mcp_full_doc_lifecycle_image_acl_trash_history_and_audit(self):
        fx = self._make_fixture()
        try:
            _, _, admin_cookies = fx.login("admin", "admin-password-123")
            tok_data = self._create_token_http(
                fx, admin_cookies, name="full-agent",
                scopes=["docs:read", "docs:write", "images:write", "docs:delete", "docs:restore", "acl:write"],
            )
            tok = tok_data["token"]

            # 1. list_projects & list_tree & resources/list
            st, r, _ = self._mcp(fx, "tools/call", {"name": "list_projects", "arguments": {}}, token=tok)
            self.assertEqual(st, 200)
            self.assertFalse(r["result"]["isError"])
            self.assertEqual(r["result"]["structuredContent"]["projects"][0]["name"], "default")

            st, r, _ = self._mcp(fx, "resources/list", token=tok)
            self.assertEqual(st, 200)
            uris = [res["uri"] for res in r["result"]["resources"]]
            self.assertTrue(any("Docs/overview" in u for u in uris))

            # 2. create_doc
            st, r, _ = self._mcp(
                fx, "tools/call",
                {"name": "create_doc", "arguments": {"id": "Docs/ai-note", "content": "# AI Note\n\nInitial line.\n"}},
                token=tok,
            )
            self.assertEqual(st, 200)
            self.assertFalse(r["result"]["isError"], r)
            etag1 = r["result"]["structuredContent"]["etag"]
            self.assertTrue(etag1)

            # 3. patch_doc fails on stale/wrong expectedEtag (409 conflict)
            st, r, _ = self._mcp(
                fx, "tools/call",
                {"name": "patch_doc", "arguments": {
                    "id": "Docs/ai-note", "oldText": "Initial line.", "newText": "Patched line.",
                    "expectedEtag": '"stale-etag"',
                }},
                token=tok,
            )
            self.assertEqual(st, 200)
            self.assertTrue(r["result"]["isError"])
            self.assertIn("409", r["result"]["content"][0]["text"])

            # 4. patch_doc succeeds with valid expectedEtag and creates revision history
            st, r, _ = self._mcp(
                fx, "tools/call",
                {"name": "patch_doc", "arguments": {
                    "id": "Docs/ai-note", "oldText": "Initial line.", "newText": "Patched line.",
                    "expectedEtag": etag1,
                }},
                token=tok,
            )
            self.assertEqual(st, 200)
            self.assertFalse(r["result"]["isError"], r)
            etag2 = r["result"]["structuredContent"]["etag"]
            self.assertNotEqual(etag1, etag2)

            # 5. list_doc_history & read_doc_revision
            st, r, _ = self._mcp(fx, "tools/call", {"name": "list_doc_history", "arguments": {"id": "Docs/ai-note"}}, token=tok)
            revs = r["result"]["structuredContent"]["revisions"]
            self.assertGreaterEqual(len(revs), 1)
            st, r, _ = self._mcp(
                fx, "tools/call",
                {"name": "read_doc_revision", "arguments": {"id": "Docs/ai-note", "revision": revs[0]["revision"]}},
                token=tok,
            )
            self.assertFalse(r["result"]["isError"])
            self.assertIn("Initial line.", r["result"]["structuredContent"]["content"])

            # 6. upload_image via base64
            st, r, _ = self._mcp(
                fx, "tools/call",
                {"name": "upload_image", "arguments": {
                    "doc": "Docs/ai-note", "base64Data": base64.b64encode(PNG_1X1).decode("ascii"),
                }},
                token=tok,
            )
            self.assertFalse(r["result"]["isError"], r)
            self.assertTrue(r["result"]["structuredContent"]["url"].startswith("/docs/Docs/images/"))

            # 7. update_doc_access (acl:write + admin)
            st, r, _ = self._mcp(
                fx, "tools/call",
                {"name": "update_doc_access", "arguments": {
                    "id": "Docs/ai-note", "access": {"read": ["staff"], "write": ["staff"]},
                    "expectedEtag": etag2,
                }},
                token=tok,
            )
            self.assertFalse(r["result"]["isError"], r)
            etag3 = r["result"]["structuredContent"]["etag"]

            # 8. delete_doc (soft-delete) -> list_trash -> restore_doc
            st, r, _ = self._mcp(
                fx, "tools/call",
                {"name": "delete_doc", "arguments": {"id": "Docs/ai-note", "expectedEtag": etag3}},
                token=tok,
            )
            self.assertFalse(r["result"]["isError"], r)
            trash_id = r["result"]["structuredContent"]["trashId"]

            st, r, _ = self._mcp(fx, "tools/call", {"name": "list_trash", "arguments": {"source": "Docs"}}, token=tok)
            self.assertTrue(any(i["trashId"] == trash_id for i in r["result"]["structuredContent"]["items"]))

            st, r, _ = self._mcp(
                fx, "tools/call",
                {"name": "restore_doc", "arguments": {"source": "Docs", "trashId": trash_id}},
                token=tok,
            )
            self.assertFalse(r["result"]["isError"], r)

            # 9. read_doc confirms restored content + ACL block intact
            st, r, _ = self._mcp(fx, "tools/call", {"name": "read_doc", "arguments": {"id": "Docs/ai-note"}}, token=tok)
            self.assertFalse(r["result"]["isError"])
            self.assertIn("Patched line.", r["result"]["structuredContent"]["content"])

            # 10. Revoking token via HTTP immediately blocks subsequent /mcp calls
            tok_id = tok_data["record"]["id"]
            st, _, _ = fx.request(
                "DELETE", f"/api/auth/tokens/{tok_id}", None, {"Origin": fx.origin}, admin_cookies,
            )
            self.assertEqual(st, 200)
            st, _, _ = self._mcp(fx, "tools/list", token=tok)
            self.assertEqual(st, 401)

            # 11. Audit log captured MCP tool calls with tokenId
            audit_events = fx.read_audit()
            self.assertTrue(any(e.get("event", "").startswith("mcp.") and e.get("tokenId") == tok_id for e in audit_events))
        finally:
            fx.close()

    def test_mcp_path_confinement_and_non_admin_boundaries(self):
        fx = self._make_fixture()
        try:
            _, _, editor_cookies = fx.login("editor", "editor-password-123")
            # Editor cannot mint privileged scopes (acl:write / docs:restore / runs:execute) at creation time!
            st_deny, _, _ = fx.request(
                "POST", "/api/auth/tokens",
                {"name": "priv-attempt", "scopes": ["docs:read", "acl:write"]},
                {"Origin": fx.origin}, editor_cookies,
            )
            self.assertEqual(st_deny, 403)

            tok = self._create_token_http(
                fx, editor_cookies, name="guides-only",
                scopes=["docs:read", "docs:write"],
                path_prefixes=["Docs/guides/"],
            )["token"]

            # Editor is NOT admin/ACL editor, so update_doc_access / restore_doc MUST NOT appear.
            st, r, _ = self._mcp(fx, "tools/list", token=tok)
            tool_names = {t["name"] for t in r["result"]["tools"]}
            self.assertNotIn("update_doc_access", tool_names)
            self.assertNotIn("restore_doc", tool_names)

            # Reading inside allowed prefix succeeds; reading outside prefix is refused!
            st, r_ok, _ = self._mcp(fx, "tools/call", {"name": "read_doc", "arguments": {"id": "Docs/guides/intro"}}, token=tok)
            self.assertFalse(r_ok["result"]["isError"], r_ok)
            st, r_deny, _ = self._mcp(fx, "tools/call", {"name": "read_doc", "arguments": {"id": "Docs/overview"}}, token=tok)
            self.assertTrue(r_deny["result"]["isError"])

            # Reading restricted doc Docs/secret/plan is refused even if no prefix restriction!
            tok_all = self._create_token_http(fx, editor_cookies, name="editor-all", scopes=["docs:read"])["token"]
            st, r_sec, _ = self._mcp(fx, "tools/call", {"name": "read_doc", "arguments": {"id": "Docs/secret/plan"}}, token=tok_all)
            self.assertTrue(r_sec["result"]["isError"])
        finally:
            fx.close()

    def test_mcp_test_run_execution_and_manage_tokens_cli(self):
        fx = self._make_fixture(with_runner=True)
        try:
            # Create an MCP token offline using manage_tokens.py CLI!
            res = subprocess.run(
                [sys.executable, "-B", str(ROOT / "manage_tokens.py"),
                 "--config", str(fx.config_path), "create",
                 "--owner", "admin", "--name", "cli-runner",
                 "--scopes", "docs:read,runs:execute", "--days", "7"],
                cwd=ROOT, capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
            tok_line = [ln.strip() for ln in res.stdout.splitlines() if "wdt_" in ln][0]
            tok = [part for part in tok_line.split() if part.startswith("wdt_")][0]

            # Server reloads tokens.json dynamically on auth -> immediately usable!
            st, r, _ = self._mcp(fx, "tools/call", {"name": "list_runnable_tests", "arguments": {"source": "Docs"}}, token=tok)
            self.assertEqual(st, 200)
            self.assertFalse(r["result"]["isError"], r)
            self.assertIn("T_D_mcp1", r["result"]["structuredContent"]["cases"])

            st, r, _ = self._mcp(
                fx, "tools/call",
                {"name": "trigger_test_run", "arguments": {"source": "Docs", "ids": ["T_D_mcp1"]}},
                token=tok,
            )
            self.assertFalse(r["result"]["isError"], r)
            run_id = r["result"]["structuredContent"]["id"]

            # Poll get_test_run_status until finished.
            final = None
            for _ in range(40):
                st, r, _ = self._mcp(
                    fx, "tools/call",
                    {"name": "get_test_run_status", "arguments": {"runId": run_id}},
                    token=tok,
                )
                self.assertFalse(r["result"]["isError"], r)
                final = r["result"]["structuredContent"]
                if final.get("state") not in ("queued", "running"):
                    break
                time.sleep(0.1)
            self.assertIsNotNone(final)
            self.assertEqual(final.get("state"), "finished", final)
            self.assertEqual(final.get("cases", {}).get("T_D_mcp1", {}).get("result"), "passed", final)
        finally:
            extra_tmp = getattr(fx, "_extra_temp", None)
            fx.close()
            if extra_tmp is not None:
                extra_tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
