"""Unit and end-to-end tests for rich-media path-preserving assets, chunked uploads,
MCP capability discovery, Range 206 streaming, widget asset ACLs, and clean ACL serialization.
"""
import base64
import hashlib
import io
import json
import os
import struct
import tempfile
import unittest
import zipfile
from pathlib import Path

import webdoc_assets
import webdoc_index
from tests.unit.test_security_hardening import HardeningFixture, PNG_1X1


def _hdr(headers, name, default=""):
    target = name.lower()
    for k, v in (headers or ()):
        if str(k).lower() == target:
            return v
    return default


def make_valid_glb(json_obj=None, bin_payload=b""):
    """Construct a minimal spec-valid glTF 2.0 binary (.glb)."""
    jbytes = json.dumps(json_obj or {"asset": {"version": "2.0"}}).encode("utf-8")
    jpad = (-len(jbytes)) % 4
    jbytes += b" " * jpad
    chunks = struct.pack("<I4s", len(jbytes), b"JSON") + jbytes
    if bin_payload:
        bpad = (-len(bin_payload)) % 4
        bdata = bin_payload + (b"\x00" * bpad)
        chunks += struct.pack("<I4s", len(bdata), b"BIN\x00") + bdata
    total_len = 12 + len(chunks)
    return struct.pack("<4sII", b"glTF", 2, total_len) + chunks


def make_valid_mp3(body_bytes=b"\x00" * 512, *, with_id3=True):
    """Construct a minimal valid MP3 (ID3v2.3 header + MPEG1 Layer III frame header)."""
    frame = b"\xff\xfb\x90\x64" + body_bytes
    if not with_id3:
        return frame
    # ID3v2.3 header with 0-byte tag body (valid syncsafe size 0).
    return b"ID3\x03\x00\x00\x00\x00\x00\x00" + frame


class TestAssetValidatorsAndIndexing(unittest.TestCase):
    """Pure unit tests for webdoc_assets validation, SVG sanitization, and widget link indexing."""

    def test_svg_sanitizer_strips_xss_and_blocks_xxe_while_preserving_diagrams(self):
        dirty = (
            b'<?xml version="1.0" encoding="UTF-8"?>\n'
            b'<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" '
            b'viewBox="0 0 100 100" onload="alert(1)">'
            b'<defs><linearGradient id="g1"><stop offset="0%" stop-color="#fff"/></linearGradient></defs>'
            b'<style>.unit { fill: url(#g1); background: url(https://evil.example/x); } @import "https://evil.example/a.css";</style>'
            b'<script>alert("xss")</script>'
            b'<foreignObject><body><iframe src="https://evil.example"></iframe></body></foreignObject>'
            b'<a xlink:href="javascript:alert(2)"><rect x="10" y="10" width="80" height="80" '
            b'fill="url(#g1)" onclick="steal()" style="stroke:#000;behavior:url(x.htc)"/></a>'
            b'<use xlink:href="#g1"/>'
            b'</svg>'
        )
        cleaned, err = webdoc_assets.sanitize_svg(dirty)
        self.assertIsNone(err)
        text = cleaned.decode("utf-8")
        self.assertIn("<svg", text)
        self.assertIn("rect", text)
        self.assertIn("url(#g1)", text)
        self.assertIn("#g1", text)
        self.assertNotIn("script", text.lower())
        self.assertNotIn("foreignobject", text.lower())
        self.assertNotIn("onload", text.lower())
        self.assertNotIn("onclick", text.lower())
        self.assertNotIn("javascript:", text.lower())
        self.assertNotIn("evil.example", text.lower())
        self.assertNotIn("@import", text.lower())

        # XXE / DOCTYPE and xml-stylesheet processing instructions must be rejected.
        xxe = b'<!DOCTYPE svg [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><svg>&xxe;</svg>'
        out, err = webdoc_assets.sanitize_svg(xxe)
        self.assertIsNone(out)
        self.assertIn("DOCTYPE", err)

        pi = b'<?xml-stylesheet type="text/xsl" href="evil.xsl"?><svg xmlns="http://www.w3.org/2000/svg"/>'
        out, err = webdoc_assets.sanitize_svg(pi)
        self.assertIsNone(out)
        self.assertIn("processing instructions", err)

    def test_glb_mp3_and_extension_allowlist_validation(self):
        cfg = webdoc_assets.parse_assets_config({"allowedExtensions": [".glb", ".mp3", ".html", ".js", ".png"]})
        # Executable web extensions must never be accepted even if requested in config.
        self.assertNotIn(".html", cfg["allowedExtensionsSet"])
        self.assertNotIn(".js", cfg["allowedExtensionsSet"])
        self.assertIn(".glb", cfg["allowedExtensionsSet"])
        self.assertIn(".mp3", cfg["allowedExtensionsSet"])

        with tempfile.TemporaryDirectory() as td:
            good_glb = Path(td) / "unit.glb"
            good_glb.write_bytes(make_valid_glb(bin_payload=b"\x01\x02\x03\x04"))
            code, err, size, sha = webdoc_assets.validate_and_prepare_file(".glb", str(good_glb), cfg)
            self.assertEqual(code, 200)
            self.assertIsNone(err)
            self.assertEqual(size, good_glb.stat().st_size)
            self.assertEqual(len(sha), 64)

            # Truncated/mismatched length GLB rejected.
            bad_glb = Path(td) / "bad.glb"
            bad_glb.write_bytes(make_valid_glb()[:-4])
            code, err, _, _ = webdoc_assets.validate_and_prepare_file(".glb", str(bad_glb), cfg)
            self.assertEqual(code, 415)
            self.assertIn("length", err)

            # Valid ID3 and raw MPEG-sync MP3 accepted; garbage rejected.
            mp3_id3 = Path(td) / "a.mp3"
            mp3_id3.write_bytes(make_valid_mp3(with_id3=True))
            self.assertEqual(webdoc_assets.validate_and_prepare_file(".mp3", str(mp3_id3), cfg)[0], 200)

            mp3_raw = Path(td) / "b.mp3"
            mp3_raw.write_bytes(make_valid_mp3(with_id3=False))
            self.assertEqual(webdoc_assets.validate_and_prepare_file(".mp3", str(mp3_raw), cfg)[0], 200)

            bad_mp3 = Path(td) / "fake.mp3"
            bad_mp3.write_bytes(b"not an audio stream at all")
            self.assertEqual(webdoc_assets.validate_and_prepare_file(".mp3", str(bad_mp3), cfg)[0], 415)

    def test_extract_links_indexes_model_viewer_and_music_player_assets(self):
        md = (
            "# Unit Spec\n\n"
            '<!--meta start {\n'
            '  "widget": "model-viewer",\n'
            '  "lods": {\n'
            '    "LOD0": "./models/crawler/crawler_lod0.glb",\n'
            '    "LOD1": "./models/crawler/crawler_lod1.glb"\n'
            '  },\n'
            '  "textures": {\n'
            '    "teamEmissive": "./models/crawler/crawler_emissive.png"\n'
            '  }\n'
            '}-->\n'
            '<!--meta end {"widget":"model-viewer"}-->\n\n'
            '<!--meta start {\n'
            '  "widget": "music-player",\n'
            '  "tracks": [\n'
            '    {"src": "./tracks/01-theme.mp3", "title": "Theme"},\n'
            '    {"src": "https://evil.example/ext.mp3", "title": "External"}\n'
            '  ]\n'
            '}-->\n'
            '<!--meta end {"widget":"music-player"}-->\n'
        )
        links = [target for target, is_scheme in webdoc_index.extract_links(md) if not is_scheme]
        self.assertIn("./models/crawler/crawler_lod0.glb", links)
        self.assertIn("./models/crawler/crawler_lod1.glb", links)
        self.assertIn("./models/crawler/crawler_emissive.png", links)
        self.assertIn("./tracks/01-theme.mp3", links)
        self.assertFalse(any("evil.example" in x for x in links))


class TestMcpAssetsAndRangeEndToEnd(unittest.TestCase):
    """End-to-end HTTP + MCP tests for rich-media asset uploads, capabilities, Range 206, and ACLs."""

    def _make_fixture(self, *, max_inline=4096, max_chunk=2048, code_extensions=None, extra_files=None):
        assets_extra = {
            "maxAssetBytes": 10 * 1024 * 1024,
            "maxInlineAssetBytes": max_inline,
            "maxChunkBytes": max_chunk,
            "maxSvgBytes": 1024 * 1024,
        }
        if code_extensions is not None:
            assets_extra["codeExtensions"] = code_extensions
        extra = {
            "plugins": ["mermaid", "model-viewer", "music-player"],
            "assets": assets_extra,
            "mcp": {
                "enabled": True,
                "maxCallsPerMinute": 500,
                "maxWritesPerHour": 200,
                "maxAssetUploadsPerHour": 500,
                "maxDeletesPerHour": 50,
            },
        }
        files = {
            "overview.md": (
                '<!--meta {"title": "Overview"} -->\n# Overview\n\n'
                '![Symbol](symbols/unit.svg)\n\n'
                '<!--meta start {"widget": "music-player", "tracks": [{"src": "./audio/01-theme.mp3", "title": "Theme"}]}-->\n'
                '<!--meta end {"widget": "music-player"}-->\n'
            ),
            "secret/classified.md": (
                '<!--meta {"title": "Classified", "access": {"read": [], "hidden": true}} -->\n'
                '# Classified\n\n'
                '<!--meta start {"widget": "model-viewer", "lods": {"LOD0": "./models/secret.glb"}}-->\n'
                '<!--meta end {"widget": "model-viewer"}-->\n'
            ),
        }
        if extra_files:
            files.update(extra_files)
        return HardeningFixture(
            auth={"writeGroups": ["editors"], "aclGroups": ["admins"]},
            extra_config=extra,
            files=files,
        )

    def _mcp(self, fx, method, params=None, *, token=None, req_id=1):
        hdr = {"Content-Type": "application/json"}
        if token:
            hdr["Authorization"] = f"Bearer {token}"
        payload = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            payload["params"] = params
        st, raw, rh = fx.request("POST", "/mcp", payload, hdr)
        return st, (json.loads(raw) if raw else None), rh

    def _mint(self, fx, cookies, *, name, scopes, path_prefixes=None):
        body = {"name": name, "scopes": scopes, "expiresDays": 7}
        if path_prefixes:
            body["pathPrefixes"] = path_prefixes
        st, raw, _ = fx.request("POST", "/api/auth/tokens", body, {"Origin": fx.origin}, cookies)
        self.assertEqual(st, 201, raw)
        return json.loads(raw)["token"]

    def test_capabilities_path_preserving_mcp_assets_svg_sanitization_and_clean_acl(self):
        fx = self._make_fixture(max_inline=16384, max_chunk=2048)
        try:
            _, _, admin_cookies = fx.login("admin", "admin-password-123")
            _, _, editor_cookies = fx.login("editor", "editor-password-123")
            tok = self._mint(
                fx, admin_cookies, name="asset-sync",
                scopes=["docs:read", "assets:write", "assets:delete"],
            )
            ro_tok = self._mint(fx, admin_cookies, name="ro", scopes=["docs:read"])

            # 1. Capability discovery (both get_capabilities and list_projects)
            st, body, _ = self._mcp(fx, "tools/call", {"name": "get_capabilities", "arguments": {}}, token=tok)
            self.assertEqual(st, 200)
            caps = body["result"]["structuredContent"]
            self.assertEqual(caps["plugins"], ["mermaid", "model-viewer", "music-player"])
            self.assertIn(".glb", caps["assets"]["allowedExtensions"])
            self.assertIn(".svg", caps["assets"]["allowedExtensions"])
            self.assertIn(".mp3", caps["assets"]["allowedExtensions"])
            self.assertTrue(caps["assets"]["supportsRangeRequests"])
            self.assertTrue(caps["assets"]["supportsSkipIfIdentical"])
            self.assertEqual(caps["mcp"]["maxAssetUploadsPerHour"], 500)

            st, body, _ = self._mcp(fx, "tools/call", {"name": "list_projects", "arguments": {}}, token=tok)
            self.assertEqual(st, 200)
            self.assertIn("capabilities", body["result"]["structuredContent"])

            # 2. Requirement D: read_doc on hidden admins-only doc must NOT leak "\u0000unparsable"
            st, body, _ = self._mcp(fx, "tools/call", {
                "name": "read_doc", "arguments": {"id": "Docs/secret/classified"},
            }, token=tok)
            self.assertEqual(st, 200)
            eff = body["result"]["structuredContent"]["effectiveAccess"]
            self.assertEqual(eff["read"], [])
            self.assertTrue(eff["adminsOnly"])
            self.assertTrue(eff["hidden"])
            self.assertNotIn("\u0000unparsable", json.dumps(eff))

            # 3. Upload SVG (sanitized), GLB, and MP3 via path-preserving upload_asset
            dirty_svg = (
                b'<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)">'
                b'<script>evil()</script><circle cx="10" cy="10" r="8"/></svg>'
            )
            st, body, _ = self._mcp(fx, "tools/call", {
                "name": "upload_asset",
                "arguments": {
                    "path": "Docs/symbols/unit.svg",
                    "base64Data": base64.b64encode(dirty_svg).decode("ascii"),
                    "sha256": hashlib.sha256(dirty_svg).hexdigest(),
                },
            }, token=tok)
            self.assertEqual(st, 200)
            self.assertFalse(body["result"]["isError"], body)
            svg_res = body["result"]["structuredContent"]
            self.assertTrue(svg_res["created"])
            self.assertEqual(svg_res["path"], "Docs/symbols/unit.svg")

            # Verify stored SVG is sanitized and served with sandbox CSP + nosniff
            st, raw_svg, hdrs = fx.request("GET", "/docs/Docs/symbols/unit.svg", cookies=admin_cookies)
            self.assertEqual(st, 200)
            self.assertIn(b"circle", raw_svg)
            self.assertNotIn(b"<script", raw_svg.lower())
            self.assertNotIn(b"onload", raw_svg.lower())
            self.assertIn("sandbox", _hdr(hdrs, "Content-Security-Policy"))
            self.assertEqual(_hdr(hdrs, "X-Content-Type-Options"), "nosniff")

            # Re-uploading identical SVG skips write cleanly
            st, body, _ = self._mcp(fx, "tools/call", {
                "name": "upload_asset",
                "arguments": {
                    "path": "Docs/symbols/unit.svg",
                    "base64Data": base64.b64encode(dirty_svg).decode("ascii"),
                },
            }, token=tok)
            self.assertTrue(body["result"]["structuredContent"]["skipped"])
            self.assertTrue(body["result"]["structuredContent"]["unchanged"])

            # Upload GLB into classified subfolder + MP3 into public audio subfolder
            glb_bytes = make_valid_glb(bin_payload=b"MESH" * 64)
            glb_sha = hashlib.sha256(glb_bytes).hexdigest()
            st, body, _ = self._mcp(fx, "tools/call", {
                "name": "upload_asset",
                "arguments": {
                    "source": "Docs",
                    "path": "secret/models/secret.glb",
                    "base64Data": base64.b64encode(glb_bytes).decode("ascii"),
                    "sha256": glb_sha,
                },
            }, token=tok)
            self.assertFalse(body["result"]["isError"], body)

            # Probe-and-skip fast path with sha256 and no base64Data
            st, body, _ = self._mcp(fx, "tools/call", {
                "name": "upload_asset",
                "arguments": {
                    "path": "Docs/secret/models/secret.glb",
                    "sha256": glb_sha,
                    "skipIfIdentical": True,
                },
            }, token=tok)
            self.assertFalse(body["result"]["isError"], body)
            self.assertTrue(body["result"]["structuredContent"]["skipped"])

            mp3_bytes = make_valid_mp3(bytes(range(256)) * 4)
            st, body, _ = self._mcp(fx, "tools/call", {
                "name": "upload_asset",
                "arguments": {
                    "path": "Docs/audio/01-theme.mp3",
                    "base64Data": base64.b64encode(mp3_bytes).decode("ascii"),
                },
            }, token=tok)
            self.assertFalse(body["result"]["isError"], body)

            # 4. Widget asset ACL check: classified model is readable by admin, denied to editor
            st_adm, _, _ = fx.request("GET", "/docs/Docs/secret/models/secret.glb", cookies=admin_cookies)
            self.assertEqual(st_adm, 200)
            st_rdr, _, _ = fx.request("GET", "/docs/Docs/secret/models/secret.glb", cookies=editor_cookies)
            self.assertIn(st_rdr, (403, 404))
            # Public audio track is readable by signed-in editor
            st_pub, _, _ = fx.request("GET", "/docs/Docs/audio/01-theme.mp3", cookies=editor_cookies)
            self.assertEqual(st_pub, 200)

            # 5. Batch stat_asset + list_assets + delete_asset + traversal/scope guards
            st, body, _ = self._mcp(fx, "tools/call", {
                "name": "stat_asset",
                "arguments": {"paths": ["Docs/symbols/unit.svg", "Docs/audio/01-theme.mp3", "Docs/missing.glb"]},
            }, token=ro_tok)
            items = body["result"]["structuredContent"]["items"]
            self.assertEqual([i["exists"] for i in items], [True, True, False])
            self.assertEqual(items[1]["size"], len(mp3_bytes))

            st, body, _ = self._mcp(fx, "tools/call", {
                "name": "list_assets",
                "arguments": {"source": "Docs", "recursive": True, "extensions": [".glb", ".mp3"]},
            }, token=ro_tok)
            listed = [i["path"] for i in body["result"]["structuredContent"]["items"]]
            self.assertIn("Docs/audio/01-theme.mp3", listed)
            self.assertIn("Docs/secret/models/secret.glb", listed)
            self.assertNotIn("Docs/symbols/unit.svg", listed)

            # Read-only token cannot upload; traversal & .md uploads rejected
            st, body, _ = self._mcp(fx, "tools/call", {
                "name": "upload_asset",
                "arguments": {"path": "Docs/x.png", "base64Data": base64.b64encode(PNG_1X1).decode("ascii")},
            }, token=ro_tok)
            self.assertTrue(body["result"]["isError"])

            for bad_path in ("Docs/../escape.png", "Docs/.hidden/a.png", "Docs/page.md"):
                st, body, _ = self._mcp(fx, "tools/call", {
                    "name": "upload_asset",
                    "arguments": {"path": bad_path, "base64Data": base64.b64encode(PNG_1X1).decode("ascii")},
                }, token=tok)
                self.assertTrue(body["result"]["isError"], bad_path)

            # Delete asset with wrong SHA -> 409, then right SHA -> 200
            st, body, _ = self._mcp(fx, "tools/call", {
                "name": "delete_asset",
                "arguments": {"path": "Docs/symbols/unit.svg", "expectedSha256": "0" * 64},
            }, token=tok)
            self.assertTrue(body["result"]["isError"])
            st, body, _ = self._mcp(fx, "tools/call", {
                "name": "delete_asset",
                "arguments": {"path": "Docs/symbols/unit.svg", "expectedSha256": svg_res["sha256"]},
            }, token=tok)
            self.assertFalse(body["result"]["isError"], body)
            self.assertTrue(body["result"]["structuredContent"]["deleted"])
        finally:
            fx.close()

    def test_streaming_direct_upload_chunked_resumable_upload_and_range_206(self):
        fx = self._make_fixture(max_inline=4096, max_chunk=65536)
        try:
            _, _, admin_cookies = fx.login("admin", "admin-password-123")
            tok = self._mint(fx, admin_cookies, name="bulk-sync", scopes=["docs:read", "assets:write", "assets:delete"])
            ro_tok = self._mint(fx, admin_cookies, name="ro-only", scopes=["docs:read"])
            auth_hdr = {"Authorization": f"Bearer {tok}"}
            ro_hdr = {"Authorization": f"Bearer {ro_tok}"}

            # 1. Oversized inline MCP upload_asset (> maxInlineAssetBytes) guides caller to HTTP endpoints
            big_glb = make_valid_glb(bin_payload=bytes(i % 251 for i in range(150000)))
            big_sha = hashlib.sha256(big_glb).hexdigest()
            st, body, _ = self._mcp(fx, "tools/call", {
                "name": "upload_asset",
                "arguments": {
                    "path": "Docs/models/big.glb",
                    "base64Data": base64.b64encode(big_glb).decode("ascii"),
                },
            }, token=tok)
            self.assertTrue(body["result"]["isError"])
            err_obj = json.loads(body["result"]["content"][0]["text"])
            self.assertEqual(err_obj["status"], 413)
            self.assertEqual(err_obj["detail"]["directUploadUrl"], "/api/assets/Docs/models/big.glb")
            self.assertEqual(err_obj["detail"]["chunkedUploadStartUrl"], "/api/assets/uploads")

            # 2. Direct streaming PUT /api/assets/<source>/<rel> (Bearer auth, no CSRF cookie)
            st, raw, _ = fx.request(
                "PUT", "/api/assets/Docs/models/direct.glb", big_glb,
                {**auth_hdr, "Content-Type": "application/octet-stream", "X-WebDoc-Expected-SHA256": big_sha},
            )
            self.assertEqual(st, 201, raw)
            res = json.loads(raw)
            self.assertEqual(res["sha256"], big_sha)
            self.assertEqual(res["size"], len(big_glb))

            # Read-only token refused on PUT /api/assets
            st, _, _ = fx.request(
                "PUT", "/api/assets/Docs/models/denied.glb", big_glb,
                {"Authorization": f"Bearer {ro_tok}", "Content-Type": "application/octet-stream"},
            )
            self.assertEqual(st, 403)

            # GET /api/assets/<source>/<rel> returns metadata & SHA-256
            st, raw, hdrs = fx.request("GET", "/api/assets/Docs/models/direct.glb", headers=auth_hdr)
            self.assertEqual(st, 200, raw)
            self.assertEqual(json.loads(raw)["sha256"], big_sha)
            self.assertEqual(_hdr(hdrs, "X-WebDoc-SHA256"), big_sha)

            # 3. Chunked resumable upload (3 chunks <= maxChunkBytes=65536)
            st, raw, _ = fx.request(
                "POST", "/api/assets/uploads",
                {"path": "Docs/models/chunked.glb", "size": len(big_glb), "sha256": big_sha},
                {**auth_hdr, "Content-Type": "application/json"},
            )
            self.assertEqual(st, 201, raw)
            init = json.loads(raw)
            uid = init["uploadId"]
            self.assertEqual(init["maxChunkBytes"], 65536)

            # Wrong offset -> 409
            st, _, _ = fx.request(
                "PUT", f"/api/assets/uploads/{uid}?offset=100", big_glb[:100],
                {**auth_hdr, "Content-Type": "application/octet-stream"},
            )
            self.assertEqual(st, 409)

            # Stream chunks sequentially
            offset = 0
            while offset < len(big_glb):
                piece = big_glb[offset:offset + 65536]
                st, raw, _ = fx.request(
                    "PUT", f"/api/assets/uploads/{uid}?offset={offset}", piece,
                    {**auth_hdr, "Content-Type": "application/octet-stream"},
                )
                self.assertEqual(st, 200, raw)
                offset += len(piece)

            # Complete session -> validates GLB + SHA-256 + atomic commit
            st, raw, _ = fx.request(
                "POST", f"/api/assets/uploads/{uid}/complete", {},
                {**auth_hdr, "Content-Type": "application/json"},
            )
            self.assertEqual(st, 201, raw)
            comp = json.loads(raw)
            self.assertEqual(comp["sha256"], big_sha)
            self.assertTrue(comp["created"])

            # Re-initializing chunked upload with identical sha256 skips transfer immediately!
            st, raw, _ = fx.request(
                "POST", "/api/assets/uploads",
                {"path": "Docs/models/chunked.glb", "size": len(big_glb), "sha256": big_sha, "skipIfIdentical": True},
                {**auth_hdr, "Content-Type": "application/json"},
            )
            self.assertEqual(st, 200, raw)
            self.assertTrue(json.loads(raw)["skipped"])

            # Abort session deletes staging file
            st, raw, _ = fx.request(
                "POST", "/api/assets/uploads",
                {"path": "Docs/models/aborted.glb", "size": len(big_glb)},
                {**auth_hdr, "Content-Type": "application/json"},
            )
            ab_uid = json.loads(raw)["uploadId"]
            st, _, _ = fx.request("DELETE", f"/api/assets/uploads/{ab_uid}", headers=auth_hdr)
            self.assertEqual(st, 200)
            self.assertFalse((fx.docs / ".webdoc-uploads" / (ab_uid + ".part")).exists())

            # 4. HTTP Accept-Ranges & 206 Partial Content on binary media (.mp3 & .glb)
            mp3_bytes = make_valid_mp3(bytes(i % 256 for i in range(2048)))
            st, raw, _ = fx.request(
                "PUT", "/api/assets/Docs/audio/stream.mp3", mp3_bytes,
                {**auth_hdr, "Content-Type": "application/octet-stream"},
            )
            self.assertEqual(st, 201, raw)

            st, full_body, hdrs = fx.request("GET", "/docs/Docs/audio/stream.mp3", cookies=admin_cookies)
            self.assertEqual(st, 200)
            self.assertEqual(_hdr(hdrs, "Accept-Ranges"), "bytes")
            self.assertEqual(full_body, mp3_bytes)

            # Forward byte range
            st, part, hdrs = fx.request(
                "GET", "/docs/Docs/audio/stream.mp3",
                headers={"Range": "bytes=10-109"}, cookies=admin_cookies,
            )
            self.assertEqual(st, 206)
            self.assertEqual(_hdr(hdrs, "Accept-Ranges"), "bytes")
            self.assertEqual(_hdr(hdrs, "Content-Range"), f"bytes 10-109/{len(mp3_bytes)}")
            self.assertEqual(part, mp3_bytes[10:110])

            # Suffix byte range
            st, tail, hdrs = fx.request(
                "GET", "/docs/Docs/audio/stream.mp3",
                headers={"Range": "bytes=-64"}, cookies=admin_cookies,
            )
            self.assertEqual(st, 206)
            self.assertEqual(tail, mp3_bytes[-64:])

            # Unsatisfiable range -> 416
            st, _, hdrs = fx.request(
                "GET", "/docs/Docs/audio/stream.mp3",
                headers={"Range": "bytes=999999-"}, cookies=admin_cookies,
            )
            self.assertEqual(st, 416)
            self.assertEqual(_hdr(hdrs, "Content-Range"), f"bytes */{len(mp3_bytes)}")

            # Multi-range falls back safely to 200 OK full body
            st, full_again, hdrs = fx.request(
                "GET", "/docs/Docs/audio/stream.mp3",
                headers={"Range": "bytes=0-10, 20-30"}, cookies=admin_cookies,
            )
            self.assertEqual(st, 200)
            self.assertEqual(full_again, mp3_bytes)

            # 5. GET/HEAD metadata & DELETE /api/assets/<source>/<rel>
            st, raw, hdrs = fx.request("GET", "/api/assets/Docs/models/direct.glb", headers=auth_hdr)
            self.assertEqual(st, 200, raw)
            meta = json.loads(raw)
            self.assertTrue(meta["exists"])
            self.assertEqual(meta["sha256"], big_sha)
            self.assertEqual(_hdr(hdrs, "X-WebDoc-SHA256"), big_sha)

            st, _, hdrs = fx.request("HEAD", "/api/assets/Docs/models/direct.glb", headers=auth_hdr)
            self.assertEqual(st, 200)
            self.assertEqual(_hdr(hdrs, "X-WebDoc-SHA256"), big_sha)

            # Read-only token cannot DELETE assets
            st, _, _ = fx.request("DELETE", "/api/assets/Docs/models/direct.glb", headers=ro_hdr)
            self.assertEqual(st, 403)

            st, raw, _ = fx.request("DELETE", "/api/assets/Docs/models/direct.glb", headers=auth_hdr)
            self.assertEqual(st, 200, raw)
            self.assertTrue(json.loads(raw)["deleted"])
            st, _, _ = fx.request("HEAD", "/api/assets/Docs/models/direct.glb", headers=auth_hdr)
            self.assertEqual(st, 404)

            # Verify audit log recorded asset.upload and asset.delete events
            audit_rows = [
                json.loads(line)
                for line in fx.audit_file.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            events = {row.get("event") for row in audit_rows}
            self.assertIn("asset.upload", events)
            self.assertIn("asset.delete", events)
        finally:
            fx.close()

    def test_code_snippets_non_executable_f09_read_asset_and_skill_bundle_zip(self):
        # 1. Unit checks: codeExtensions opt-in, ELF/NUL rejection, and code-snippet link extraction
        cfg_default = webdoc_assets.parse_assets_config(None)
        self.assertEqual(cfg_default["codeExtensions"], ())
        cfg_code = webdoc_assets.parse_assets_config({"codeExtensions": [".py", ".sh", ".js", ".html", ".yaml"]})
        self.assertIn(".py", cfg_code["codeExtensionsSet"])

        with tempfile.TemporaryDirectory() as td:
            py_ok = Path(td) / "ok.py"
            py_ok.write_text("#!/usr/bin/env python3\nprint('hi')\n", encoding="utf-8")
            code_off, _, _, _ = webdoc_assets.validate_and_prepare_file(".py", str(py_ok), cfg_default)
            self.assertEqual(code_off, 415)
            code_on, err_on, sz, sha = webdoc_assets.validate_and_prepare_file(".py", str(py_ok), cfg_code)
            self.assertEqual(code_on, 200, err_on)
            self.assertGreater(sz, 0)
            self.assertEqual(len(sha), 64)

            elf_bad = Path(td) / "fake.py"
            elf_bad.write_bytes(b"\x7fELF\x02\x01\x01\x00" + b"\x00" * 32)
            code_elf, err_elf, _, _ = webdoc_assets.validate_and_prepare_file(".py", str(elf_bad), cfg_code)
            self.assertEqual(code_elf, 415, err_elf)

            nul_bad = Path(td) / "nul.sh"
            nul_bad.write_bytes(b"echo hi\x00evil\n")
            code_nul, _, _, _ = webdoc_assets.validate_and_prepare_file(".sh", str(nul_bad), cfg_code)
            self.assertEqual(code_nul, 415)

        skill_md = (
            '<!--meta {"title": "Mesh Audit Skill"} -->\n'
            '# Mesh Audit Skill\n\n'
            '<!--meta start {"widget": "bundle", "title": "Download Skill (.zip)"}-->\n'
            '<!--meta end {"widget": "bundle"}-->\n\n'
            '<!--meta start {"widget": "code-snippet", "src": "./scripts/audit.py", "lines": "1-4"}-->\n'
            '<!--meta end {"widget": "code-snippet"}-->\n\n'
            'See [audit rules](references/rules.yaml) for threshold settings.\n\n'
            '<!--access start {"read": ["admins"]}-->\n'
            'ADMIN_ONLY_SECRET_CLAUSE\n\n'
            '<!--meta start {"widget": "code-snippet", "src": "./scripts/admin_only.py"}-->\n'
            '<!--meta end {"widget": "code-snippet"}-->\n'
            '<!--access end-->\n'
        )
        extracted = [t for t, _ in webdoc_index.extract_links(skill_md)]
        self.assertIn("./scripts/audit.py", extracted)

        # 2. Live HTTP + MCP end-to-end test
        fx = self._make_fixture(
            max_inline=65536,
            max_chunk=65536,
            code_extensions=[".py", ".sh", ".js", ".html", ".yaml"],
            extra_files={
                "skills/mesh-audit/SKILL.md": skill_md,
                "skills/mesh-audit/internal.md": (
                    '<!--meta {"title": "Internal", "access": {"read": ["admins"], "hidden": true}} -->\n'
                    '# Internal Admin Notes\nTOP_SECRET_INTERNAL\n'
                ),
            },
        )
        try:
            _, _, admin_cookies = fx.login("admin", "admin-password-123")
            _, _, editor_cookies = fx.login("editor", "editor-password-123")
            admin_tok = self._mint(fx, admin_cookies, name="skill-admin", scopes=["docs:read", "assets:write", "assets:delete"])
            editor_tok = self._mint(fx, editor_cookies, name="skill-editor", scopes=["docs:read"])

            # Capabilities advertise codeExtensions + snippet/download/bundle endpoints
            st, cap_body, _ = self._mcp(fx, "tools/call", {"name": "get_capabilities", "arguments": {}}, token=admin_tok)
            self.assertEqual(st, 200)
            caps = cap_body["result"]["structuredContent"]
            self.assertIn(".py", caps["assets"]["codeExtensions"])
            self.assertIn(".js", caps["assets"]["codeExtensions"])
            self.assertIn("snippetEndpoint", caps["assets"])
            self.assertIn("downloadEndpoint", caps["assets"])
            self.assertIn("bundleEndpoint", caps["assets"])

            # Upload scripts & config into the AI skill folder
            audit_py = "#!/usr/bin/env python3\ndef check():\n    return 'ok'\nprint(check())\n"
            admin_py = "ADMIN_KEY = 'classified-value'\n"
            demo_js = "alert('<script>xss</script>');\n"
            poc_html = "<!doctype html><script>alert(1)</script>\n"
            rules_yaml = "max_tris: 15000\nstrict: true\n"

            for rel_p, text in (
                ("Docs/skills/mesh-audit/scripts/audit.py", audit_py),
                ("Docs/skills/mesh-audit/scripts/admin_only.py", admin_py),
                ("Docs/skills/mesh-audit/scripts/demo.js", demo_js),
                ("Docs/skills/mesh-audit/scripts/poc.html", poc_html),
                ("Docs/skills/mesh-audit/references/rules.yaml", rules_yaml),
            ):
                st, up_body, _ = self._mcp(fx, "tools/call", {
                    "name": "upload_asset",
                    "arguments": {
                        "path": rel_p,
                        "base64Data": base64.b64encode(text.encode("utf-8")).decode("ascii"),
                    },
                }, token=admin_tok)
                self.assertFalse(up_body["result"]["isError"], up_body)
                up_res = up_body["result"]["structuredContent"]
                self.assertIsNone(up_res["url"])  # NEVER served on /docs/!
                self.assertTrue(up_res["isCode"])
                self.assertIn("?download=1", up_res["downloadUrl"])

            # F-09 MUST REMAIN UNBREAKABLE: /docs/ refuses ALL script/HTML files with 404!
            for blocked_url in (
                "/docs/Docs/skills/mesh-audit/scripts/audit.py",
                "/docs/Docs/skills/mesh-audit/scripts/demo.js",
                "/docs/Docs/skills/mesh-audit/scripts/poc.html",
            ):
                st, _, _ = fx.request("GET", blocked_url, cookies=admin_cookies)
                self.assertEqual(st, 404, f"{blocked_url} must NEVER be served on /docs/")

            # Hardened JSON snippet API (/api/snippets/file) with line slicing + CSP + nosniff
            st, raw, hdrs = fx.request(
                "GET", "/api/snippets/file?src=Docs/skills/mesh-audit/scripts/audit.py&lines=2-3",
                cookies=editor_cookies,
            )
            self.assertEqual(st, 200, raw)
            self.assertIn("application/json", _hdr(hdrs, "Content-Type") or "")
            self.assertEqual(_hdr(hdrs, "X-Content-Type-Options"), "nosniff")
            self.assertIn("sandbox", _hdr(hdrs, "Content-Security-Policy") or "")
            snip = json.loads(raw)
            self.assertEqual(snip["language"], "python")
            self.assertEqual(snip["totalLines"], 4)
            self.assertEqual(snip["startLine"], 2)
            self.assertEqual(snip["endLine"], 3)
            self.assertEqual(snip["content"], "def check():\n    return 'ok'")

            # Section-ACL enforcement: editor cannot read admin_only.py via snippet, download, or MCP read_asset!
            st, _, _ = fx.request(
                "GET", "/api/snippets/file?src=Docs/skills/mesh-audit/scripts/admin_only.py",
                cookies=editor_cookies,
            )
            self.assertEqual(st, 404)
            st, _, _ = fx.request(
                "GET", "/api/assets/Docs/skills/mesh-audit/scripts/admin_only.py?download=1",
                cookies=editor_cookies,
            )
            self.assertEqual(st, 404)
            st, r_deny, _ = self._mcp(fx, "tools/call", {
                "name": "read_asset",
                "arguments": {"path": "Docs/skills/mesh-audit/scripts/admin_only.py"},
            }, token=editor_tok)
            self.assertTrue(r_deny["result"]["isError"])

            # Admin CAN read admin_only.py via snippet and MCP read_asset!
            st, r_ok, _ = self._mcp(fx, "tools/call", {
                "name": "read_asset",
                "arguments": {"path": "Docs/skills/mesh-audit/scripts/admin_only.py"},
            }, token=admin_tok)
            self.assertFalse(r_ok["result"]["isError"], r_ok)
            self.assertIn("ADMIN_KEY", r_ok["result"]["structuredContent"]["content"])
            self.assertTrue(r_ok["result"]["structuredContent"]["untrustedDocumentContent"])

            # Hardened raw file pull (?download=1) ALWAYS forces text/plain + attachment + nosniff + sandbox!
            for fname, expected_text in (("demo.js", demo_js), ("poc.html", poc_html)):
                st, raw, hdrs = fx.request(
                    "GET", f"/api/assets/Docs/skills/mesh-audit/scripts/{fname}?download=1",
                    headers={"Authorization": f"Bearer {admin_tok}"},
                )
                self.assertEqual(st, 200)
                self.assertEqual(raw.decode("utf-8"), expected_text)
                self.assertEqual(_hdr(hdrs, "Content-Type"), "text/plain; charset=utf-8")
                self.assertEqual(_hdr(hdrs, "X-Content-Type-Options"), "nosniff")
                self.assertIn("attachment;", _hdr(hdrs, "Content-Disposition") or "")
                self.assertIn(fname, _hdr(hdrs, "Content-Disposition") or "")
                self.assertEqual(_hdr(hdrs, "Content-Security-Policy"), "default-src 'none'; sandbox")

            # list_assets lists code assets cleanly with isCode=True and url=None
            st, la_body, _ = self._mcp(fx, "tools/call", {
                "name": "list_assets",
                "arguments": {"path": "Docs/skills/mesh-audit", "recursive": True},
            }, token=admin_tok)
            self.assertFalse(la_body["result"]["isError"], la_body)
            la_items = {it["path"]: it for it in la_body["result"]["structuredContent"]["items"]}
            self.assertIn("Docs/skills/mesh-audit/scripts/audit.py", la_items)
            self.assertTrue(la_items["Docs/skills/mesh-audit/scripts/audit.py"]["isCode"])
            self.assertIsNone(la_items["Docs/skills/mesh-audit/scripts/audit.py"]["url"])

            # Skill / folder .zip bundle download: admin gets everything, non-executable mode 0o644
            st, zip_admin, hdrs = fx.request(
                "GET", "/api/bundles/download?path=Docs/skills/mesh-audit",
                headers={"Authorization": f"Bearer {admin_tok}"},
            )
            self.assertEqual(st, 200)
            self.assertEqual(_hdr(hdrs, "Content-Type"), "application/zip")
            self.assertIn('attachment; filename="mesh-audit.zip"', _hdr(hdrs, "Content-Disposition") or "")
            self.assertEqual(_hdr(hdrs, "Content-Security-Policy"), "default-src 'none'; sandbox")
            with zipfile.ZipFile(io.BytesIO(zip_admin), "r") as zf:
                names = set(zf.namelist())
                self.assertIn("mesh-audit/SKILL.md", names)
                self.assertIn("mesh-audit/internal.md", names)
                self.assertIn("mesh-audit/scripts/audit.py", names)
                self.assertIn("mesh-audit/scripts/admin_only.py", names)
                self.assertIn("mesh-audit/references/rules.yaml", names)
                self.assertIn("ADMIN_ONLY_SECRET_CLAUSE", zf.read("mesh-audit/SKILL.md").decode("utf-8"))
                # Verify every entry inside zip has non-executable 0o644 mode
                for info in zf.infolist():
                    mode = (info.external_attr >> 16) & 0o777
                    self.assertEqual(mode, 0o644, f"{info.filename} mode {oct(mode)}")

            # Editor downloads SAME bundle -> restricted section redacted, hidden doc & admin script omitted!
            st, zip_ed, _ = fx.request(
                "GET", "/api/bundles/download?path=Docs/skills/mesh-audit",
                cookies=editor_cookies,
            )
            self.assertEqual(st, 200)
            with zipfile.ZipFile(io.BytesIO(zip_ed), "r") as zf:
                ed_names = set(zf.namelist())
                self.assertIn("mesh-audit/SKILL.md", ed_names)
                self.assertIn("mesh-audit/scripts/audit.py", ed_names)
                self.assertIn("mesh-audit/references/rules.yaml", ed_names)
                self.assertNotIn("mesh-audit/internal.md", ed_names)
                self.assertNotIn("mesh-audit/scripts/admin_only.py", ed_names)
                ed_skill = zf.read("mesh-audit/SKILL.md").decode("utf-8")
                self.assertNotIn("ADMIN_ONLY_SECRET_CLAUSE", ed_skill)

            # Audit log recorded bundle.download
            audit_rows = [
                json.loads(line)
                for line in fx.audit_file.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            self.assertTrue(any(r.get("event") == "bundle.download" for r in audit_rows))
        finally:
            fx.close()


if __name__ == "__main__":
    unittest.main()
