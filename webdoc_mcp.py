#!/usr/bin/env python3
"""webdoc_mcp.py - stdlib-only Streamable HTTP MCP server (POST /mcp).

Implements JSON-RPC 2.0 Model Context Protocol (2025-03-26) natively inside
WebDocs with zero third-party packages.

Security invariants:
  * Authentication is strictly `Authorization: Bearer wdt_...` (NEVER cookies).
  * Every call binds to the token owner's LIVE user record + Gate + write_lock.
  * Every tool is gated by explicit token scopes AND user permissions AND
    optional project/source/pathPrefix confinement.
  * Updates, patches, ACL edits, and deletes require `expectedEtag` (optimistic
    concurrency) and go through the exact same `_check_write_policy`, atomic
    revision history, and soft-delete trash paths as browser writes.
  * Every tool call is recorded in `audit.jsonl` with tokenId and outcome.
"""
import base64
import hashlib
import json
import os
import re
import urllib.parse

import webdoc_access
import webdoc_auth
import webdoc_index
import webdoc_tokens
from webdoc_parse_worker import ParserBusyError


PROTOCOL_VERSION = "2025-03-26"
SERVER_INFO = {"name": "webdocs-mcp", "version": "1.0.0"}
MAX_MCP_BODY = 4 * 1024 * 1024
HISTORY_DIR = ".webdoc-history"
TRASH_DIR = ".webdoc-trash"


def _doc_etag(data_bytes):
    return '"' + hashlib.sha256(data_bytes).hexdigest() + '"'


def _normalize_etag(raw):
    s = str(raw or "").strip()
    if s and not (s.startswith('"') and s.endswith('"')):
        s = '"' + s.strip('"') + '"'
    return s


def _rpc_result(req_id, result):
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _rpc_error(req_id, code, message, data=None):
    err = {"code": code, "message": str(message)}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


def _tool_ok(data):
    return {
        "content": [{"type": "text", "text": json.dumps(data, indent=2, ensure_ascii=False)}],
        "structuredContent": data,
        "isError": False,
    }


def _tool_err(message, status=400, detail=None):
    payload = {"error": str(message), "status": status}
    if detail is not None:
        payload["detail"] = detail
    return {
        "content": [{"type": "text", "text": json.dumps(payload, indent=2, ensure_ascii=False)}],
        "isError": True,
    }


def _update_meta_access(raw_text, access_obj):
    """Replace or insert the `access` field inside the leading `<!--meta {...}-->` block."""
    m = webdoc_index.META_RE.match(raw_text)
    if m:
        meta = json.loads(m.group(1).strip())
        if not isinstance(meta, dict):
            raise ValueError("document meta header is not a JSON object")
        rest = raw_text[m.end():]
    else:
        meta = {}
        rest = raw_text
    if access_obj is None:
        meta.pop("access", None)
    else:
        meta["access"] = access_obj
    header = "<!--meta\n" + json.dumps(meta, indent=2, ensure_ascii=False) + "\n-->\n\n"
    return header + rest.lstrip("\r\n")


# ---- Tool definitions ------------------------------------------------------
def _all_tool_specs():
    return [
        {
            "name": "list_projects",
            "scope": "docs:read",
            "description": "List WebDocs projects and mounted sources accessible to this token.",
            "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        },
        {
            "name": "list_tree",
            "scope": "docs:read",
            "description": "List immediate child folders and documents under a path (e.g. '' or 'Docs' or 'Docs/features').",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "project": {"type": "string"},
                    "path": {"type": "string", "default": ""},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "get_folder",
            "scope": "docs:read",
            "description": "Get a folder's overview page, sub-folders, and documents.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "project": {"type": "string"},
                    "path": {"type": "string"},
                },
                "required": ["path"],
                "additionalProperties": False,
            },
        },
        {
            "name": "search_docs",
            "scope": "docs:read",
            "description": "Full-text search across accessible documents (strictly ACL-filtered).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "project": {"type": "string"},
                    "query": {"type": "string"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 25},
                },
                "required": ["query"],
                "additionalProperties": False,
            },
        },
        {
            "name": "read_doc",
            "scope": "docs:read",
            "description": "Read one Markdown document (section-redacted for caller) with its ETag for safe edits.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "project": {"type": "string"},
                    "id": {"type": "string", "description": "Document ID like 'Docs/overview' (without .md)"},
                },
                "required": ["id"],
                "additionalProperties": False,
            },
        },
        {
            "name": "get_graph",
            "scope": "docs:read",
            "description": "Retrieve the accessible document dependency/link graph.",
            "inputSchema": {
                "type": "object",
                "properties": {"project": {"type": "string"}},
                "additionalProperties": False,
            },
        },
        {
            "name": "get_coverage",
            "scope": "docs:read",
            "description": "Retrieve accessible requirements and test traceability coverage.",
            "inputSchema": {
                "type": "object",
                "properties": {"project": {"type": "string"}},
                "additionalProperties": False,
            },
        },
        {
            "name": "list_doc_history",
            "scope": "docs:read",
            "description": "List saved pre-edit revision snapshots for a document.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "project": {"type": "string"},
                    "id": {"type": "string"},
                },
                "required": ["id"],
                "additionalProperties": False,
            },
        },
        {
            "name": "read_doc_revision",
            "scope": "docs:read",
            "description": "Read a specific historical revision snapshot of a document (section-redacted).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "project": {"type": "string"},
                    "id": {"type": "string"},
                    "revision": {"type": "string"},
                },
                "required": ["id", "revision"],
                "additionalProperties": False,
            },
        },
        {
            "name": "create_doc",
            "scope": "docs:write",
            "writable": True,
            "description": "Create a brand-new Markdown document (fails if it already exists).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "project": {"type": "string"},
                    "id": {"type": "string", "description": "New document ID like 'Docs/guides/new-page'"},
                    "content": {"type": "string", "description": "Full UTF-8 Markdown content"},
                },
                "required": ["id", "content"],
                "additionalProperties": False,
            },
        },
        {
            "name": "write_doc",
            "scope": "docs:write",
            "writable": True,
            "description": "Replace an existing document atomically (requires expectedEtag from read_doc; snapshots prior revision).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "project": {"type": "string"},
                    "id": {"type": "string"},
                    "content": {"type": "string"},
                    "expectedEtag": {"type": "string", "description": "ETag returned by read_doc to prevent blind overwrites"},
                },
                "required": ["id", "content", "expectedEtag"],
                "additionalProperties": False,
            },
        },
        {
            "name": "patch_doc",
            "scope": "docs:write",
            "writable": True,
            "description": "Apply a targeted search-and-replace edit to an existing document (requires expectedEtag).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "project": {"type": "string"},
                    "id": {"type": "string"},
                    "oldText": {"type": "string"},
                    "newText": {"type": "string"},
                    "replaceAll": {"type": "boolean", "default": False},
                    "expectedEtag": {"type": "string"},
                },
                "required": ["id", "oldText", "newText", "expectedEtag"],
                "additionalProperties": False,
            },
        },
        {
            "name": "upload_image",
            "scope": "images:write",
            "writable": True,
            "description": "Upload a base64-encoded PNG, JPEG, GIF, or WebP image beside an allowed document.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "project": {"type": "string"},
                    "doc": {"type": "string", "description": "Target document ID like 'Docs/overview'"},
                    "base64Data": {"type": "string", "description": "Base64-encoded raster image bytes"},
                },
                "required": ["doc", "base64Data"],
                "additionalProperties": False,
            },
        },
        {
            "name": "delete_doc",
            "scope": "docs:delete",
            "writable": True,
            "description": "Soft-delete a document into recoverable `.webdoc-trash/` (requires expectedEtag).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "project": {"type": "string"},
                    "id": {"type": "string"},
                    "expectedEtag": {"type": "string"},
                },
                "required": ["id", "expectedEtag"],
                "additionalProperties": False,
            },
        },
        {
            "name": "list_trash",
            "scope": "docs:restore",
            "writable": True,
            "adminOnly": True,
            "description": "List soft-deleted documents in a source's trash (admin only).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "project": {"type": "string"},
                    "source": {"type": "string"},
                },
                "required": ["source"],
                "additionalProperties": False,
            },
        },
        {
            "name": "restore_doc",
            "scope": "docs:restore",
            "writable": True,
            "adminOnly": True,
            "description": "Restore a soft-deleted document from `.webdoc-trash/` (admin only).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "project": {"type": "string"},
                    "source": {"type": "string"},
                    "trashId": {"type": "string"},
                },
                "required": ["source", "trashId"],
                "additionalProperties": False,
            },
        },
        {
            "name": "update_doc_access",
            "scope": "acl:write",
            "writable": True,
            "aclOnly": True,
            "description": "Update a document's `access` metadata block (requires acl:write scope, ACL rights, and expectedEtag).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "project": {"type": "string"},
                    "id": {"type": "string"},
                    "access": {
                        "type": ["object", "null"],
                        "description": "Access object {read, write, hidden, propagate, inherit} or null to clear",
                    },
                    "expectedEtag": {"type": "string"},
                },
                "required": ["id", "access", "expectedEtag"],
                "additionalProperties": False,
            },
        },
        {
            "name": "list_runnable_tests",
            "scope": "runs:execute",
            "writable": True,
            "runsOnly": True,
            "description": "List configured automated tests runnable by this caller in a source.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "project": {"type": "string"},
                    "source": {"type": "string"},
                },
                "required": ["source"],
                "additionalProperties": False,
            },
        },
        {
            "name": "trigger_test_run",
            "scope": "runs:execute",
            "writable": True,
            "runsOnly": True,
            "description": "Queue an automated test run for configured test IDs the caller has write permission on.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "project": {"type": "string"},
                    "source": {"type": "string"},
                    "ids": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["source", "ids"],
                "additionalProperties": False,
            },
        },
        {
            "name": "get_test_run_status",
            "scope": "runs:execute",
            "writable": True,
            "runsOnly": True,
            "description": "Inspect the status and output of a previously triggered test run.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "project": {"type": "string"},
                    "runId": {"type": "string"},
                },
                "required": ["runId"],
                "additionalProperties": False,
            },
        },
    ]


def _tool_visible(spec, handler, token):
    cfg = handler.config["auth"]
    if not token.has_scope(spec["scope"]):
        return False
    if spec.get("writable") and handler.config.get("readOnly"):
        return False
    if spec.get("adminOnly") and not handler.principal.admin:
        return False
    if spec.get("aclOnly") and not (
        webdoc_access.can_edit_acl(cfg, handler.principal) or bool(handler.principal.domain_scopes)
    ):
        return False
    if spec.get("runsOnly") and handler.runs is None:
        return False
    return True


def _select_mcp_project(handler, token, requested_project=None, source_hint=None):
    """Bind handler's project, config.sources, index, and Gate to the target project."""
    root_cfg = type(handler).config
    projects = root_cfg.get("projects") or []
    if not projects:
        return True, None
    owner = None
    if source_hint:
        owner = next((p for p in projects if any(s["name"] == source_hint for s in p["sources"])), None)
    if requested_project:
        project = next((p for p in projects if p["name"] == requested_project), None)
        if not project or (owner and owner is not project):
            return False, "unknown project or source outside project"
    elif owner is not None:
        project = owner
    else:
        # When no project is specified, prefer the first project permitted by the token.
        project = next((p for p in projects if token.allows_project(p["name"])), projects[0])
    if not token.allows_project(project["name"]):
        return False, "token is not permitted to access project '%s'" % project["name"]
    handler.project = project
    handler.config = dict(root_cfg, sources=project["sources"], defaultDoc=project.get("defaultDoc"))
    if handler.indexes is not None:
        handler.index = handler.indexes.get(project["name"])
    cfg = handler.config["auth"]
    ready = bool(handler.index) and handler.index.state == "ready"
    acl = handler.index.access_map() if (cfg.enabled and ready) else {}
    handler.gate = webdoc_access.Gate(cfg, handler.principal, acl, ready=ready or not cfg.enabled, project=project["name"])
    return True, None


def _resolve_doc_target(handler, token, raw_id, must_exist=True):
    """Validate and resolve a doc ID -> (src, rel_md, fspath, canonical_doc_id) or (None, error)."""
    from serve import safe_join, blocked_path
    clean = str(raw_id or "").strip().strip("/")
    if clean.lower().endswith(".md"):
        clean = clean[:-3]
    if not clean or "/" not in clean or "\\" in clean:
        return None, (400, "document id must be '<source>/<path>'")
    src_name, _, rel_no_ext = clean.partition("/")
    if not token.allows_path(src_name + "/" + rel_no_ext):
        return None, (403, "token path restriction denies access to '%s'" % clean)
    src = handler._source(src_name)
    if not src:
        return None, (404, "unknown source '%s'" % src_name)
    rel_md = rel_no_ext + ".md"
    if blocked_path(src, rel_md):
        return None, (404, "not found")
    fspath = safe_join(src["path"], rel_md)
    if not fspath:
        return None, (404, "not found")
    if handler._acl_blocked():
        return None, (503, "index building")
    exists = os.path.isfile(fspath)
    if must_exist and not exists:
        return None, (404, "not found")
    if exists:
        try:
            doc_id = handler._doc_id_for(src, fspath)
        except Exception:
            return None, (404, "not found")
    else:
        doc_id = src_name + "/" + os.path.relpath(fspath, src["path"]).replace("\\", "/")[:-3]
        if handler.index:
            canon = handler.index.canonical_id(doc_id)
            if canon:
                doc_id = canon
    return (src, rel_md, fspath, doc_id), None


def _read_doc_payload(handler, src, fspath, doc_id):
    vis = handler.gate.visibility(doc_id)
    if vis == webdoc_access.HIDDEN:
        return None, (404, "not found")
    if vis == webdoc_access.LOCKED:
        return None, (403, "restricted")
    try:
        with open(fspath, "rb") as fh:
            raw = fh.read()
    except OSError:
        return None, (404, "not found")
    cfg = handler.config["auth"]
    redacted_count = 0
    if cfg.enabled:
        text = raw.decode("utf-8-sig", "replace")
        text = webdoc_access.neutralise_forged_notices(text)
        proj_name = handler._project_name() if hasattr(handler, "_project_name") else None
        text, redacted_count = webdoc_access.redact_sections(
            cfg, handler.principal, text, doc_id=doc_id, project=proj_name
        )
        served_bytes = text.encode("utf-8")
    else:
        text = raw.decode("utf-8-sig", "replace")
        served_bytes = raw
    eff = handler.gate.eff(doc_id)
    can_write = (
        not handler.config.get("readOnly")
        and not src.get("readOnly")
        and handler.gate.can_write(doc_id)
        and redacted_count == 0
        and handler.principal.token.has_scope("docs:write")
    )
    return {
        "id": doc_id,
        "etag": _doc_etag(served_bytes),
        "redactedSections": redacted_count,
        "canWrite": can_write,
        "effectiveAccess": {
            "read": list(eff.get("read") or []) if eff.get("read") is not None else None,
            "write": list(eff.get("write") or []) if eff.get("write") is not None else None,
            "hidden": bool(eff.get("hidden")),
            "explicit": bool(eff.get("explicit")),
        },
        "untrustedDocumentContent": True,
        "content": text,
    }, None


def _dispatch_tool(handler, token, name, args):
    if not isinstance(args, dict):
        return _tool_err("arguments must be a JSON object", 400), "deny"

    specs = {s["name"]: s for s in _all_tool_specs()}
    spec = specs.get(name)
    if not spec:
        return _tool_err("unknown tool: " + str(name), 404), "deny"
    if not _tool_visible(spec, handler, token):
        return _tool_err("token or account lacks permission for tool '%s'" % name, 403), "deny"

    # Per-token write/delete/run rate limits (blast-radius guard).
    if name in ("create_doc", "write_doc", "patch_doc", "update_doc_access", "upload_image"):
        if handler.mcp_write_limiter is not None:
            wait = handler.mcp_write_limiter.hit_or_limit("mcpw:" + token.id)
            if wait:
                return _tool_err("MCP write rate limit exceeded; retry in %ds" % wait, 429), "deny"
    elif name == "delete_doc":
        if handler.mcp_delete_limiter is not None:
            wait = handler.mcp_delete_limiter.hit_or_limit("mcpd:" + token.id)
            if wait:
                return _tool_err("MCP delete rate limit exceeded; retry in %ds" % wait, 429), "deny"
    elif name == "trigger_test_run":
        if handler.run_limiter is not None:
            wait = handler.run_limiter.hit_or_limit("mcpr:" + token.id)
            if wait:
                return _tool_err("MCP test-run rate limit exceeded; retry in %ds" % wait, 429), "deny"

    # Resolve project context.
    src_hint = args.get("source")
    if not src_hint:
        doc_ref = args.get("id") or args.get("doc") or args.get("path") or ""
        if isinstance(doc_ref, str) and "/" in doc_ref.strip("/"):
            src_hint = doc_ref.strip("/").split("/", 1)[0]
        elif isinstance(doc_ref, str) and doc_ref.strip("/"):
            cand = doc_ref.strip("/")
            root_cfg = type(handler).config
            if any(s["name"] == cand for p in (root_cfg.get("projects") or []) for s in p["sources"]):
                src_hint = cand

    if name == "list_projects":
        root_cfg = type(handler).config
        vis_fn = getattr(handler, "_project_visible_to_caller", None)
        out = []
        for p in (root_cfg.get("projects") or []):
            if not token.allows_project(p["name"]):
                continue
            if callable(vis_fn) and not vis_fn(p):
                continue
            out.append({
                "name": p["name"],
                "title": p.get("title"),
                "description": p.get("description"),
                "defaultDoc": p.get("defaultDoc"),
                "sources": [
                    {"name": s["name"], "component": s["component"], "readOnly": bool(s.get("readOnly"))}
                    for s in p["sources"] if token.allows_source(s["name"])
                ],
            })
        return _tool_ok({"projects": out}), "allow"

    ok_proj, proj_err = _select_mcp_project(handler, token, args.get("project"), src_hint)
    if not ok_proj:
        return _tool_err(proj_err, 403), "deny"
    if handler._acl_blocked():
        return _tool_err("index building; retry shortly", 503), "error"

    idx = handler.index
    if idx is None or idx.state != "ready":
        return _tool_err("index is not ready", 503), "error"

    # ---- Read tools --------------------------------------------------------
    if name == "list_tree":
        path = str(args.get("path") or "").strip("/")
        if path and not token.allows_source(path.split("/", 1)[0]):
            return _tool_err("token does not allow this source", 403), "deny"
        data = idx.tree(path, handler.gate)
        if not path:
            data["folders"] = [f for f in data["folders"] if token.allows_source(f)]
            data["pages"] = {k: v for k, v in data["pages"].items() if token.allows_source(k)}
        else:
            data["docs"] = [d for d in data["docs"] if token.allows_path(d["id"])]
            data["folders"] = [
                f for f in data["folders"]
                if token.allows_path(path + "/" + f) or any(
                    pre.lower().startswith((path + "/" + f + "/").lower()) for pre in token.path_prefixes
                )
            ]
        return _tool_ok(data), "allow"

    if name == "get_folder":
        path = str(args.get("path") or "").strip("/")
        if not path or not token.allows_source(path.split("/", 1)[0]):
            return _tool_err("folder not accessible", 404), "deny"
        info = idx.folder(path, handler.gate)
        if not info:
            return _tool_err("folder not found", 404), "deny"
        info["docs"] = [d for d in info["docs"] if token.allows_path(d["id"])]
        info["folders"] = [
            f for f in info["folders"]
            if token.allows_path(f["path"]) or any(
                pre.lower().startswith((f["path"] + "/").lower()) for pre in token.path_prefixes
            )
        ]
        return _tool_ok(info), "allow"

    if name == "search_docs":
        q = str(args.get("query") or "")
        limit = max(1, min(100, int(args.get("limit") or 25)))
        hits = idx.search(q, limit, 0, handler.gate)
        hits = [h for h in hits if token.allows_path(h["id"])]
        return _tool_ok({"results": hits}), "allow"

    if name == "read_doc":
        resolved, err = _resolve_doc_target(handler, token, args.get("id"), must_exist=True)
        if err:
            return _tool_err(err[1], err[0]), "deny"
        src, _rel, fspath, doc_id = resolved
        payload, err = _read_doc_payload(handler, src, fspath, doc_id)
        if err:
            return _tool_err(err[1], err[0]), "deny"
        return _tool_ok(payload), "allow"

    if name == "get_graph":
        g = idx.graph(handler.gate)
        if token.sources is not None or token.path_prefixes:
            keep = [i for i, n in enumerate(g["nodes"]) if token.allows_path(n[0])]
            remap = {old: new for new, old in enumerate(keep)}
            g["nodes"] = [g["nodes"][i] for i in keep]
            g["edges"] = [[remap[a], remap[b], k] for a, b, k in g["edges"] if a in remap and b in remap]
            g["traces"] = [[remap[a], remap[b]] for a, b in g["traces"] if a in remap and b in remap]
            g["pageLinks"] = [
                [remap[a], remap[b] if b >= 0 else -1, e]
                for a, b, e in g["pageLinks"] if a in remap and (b < 0 or b in remap)
            ]
        return _tool_ok(g), "allow"

    if name == "get_coverage":
        cov = idx.coverage(handler.gate)
        cov["requirements"] = [r for r in cov["requirements"] if token.allows_path(r["docId"])]
        cov["tests"] = [t for t in cov["tests"] if token.allows_path(t["docId"])]
        return _tool_ok(cov), "allow"

    if name == "list_doc_history":
        resolved, err = _resolve_doc_target(handler, token, args.get("id"), must_exist=True)
        if err:
            return _tool_err(err[1], err[0]), "deny"
        src, _rel, fspath, doc_id = resolved
        if not handler.gate.can_read(doc_id):
            return _tool_err("restricted", 403), "deny"
        canon_rel = os.path.relpath(fspath, src["path"]).replace("\\", "/")
        stem = re.sub(r"\.md$", "", canon_rel, flags=re.I).strip("/")
        hist_dir = os.path.join(src["path"], HISTORY_DIR, *stem.split("/"))
        revs = []
        if os.path.isdir(hist_dir):
            for fn in sorted(os.listdir(hist_dir), reverse=True):
                if fn.endswith(".md"):
                    fp = os.path.join(hist_dir, fn)
                    try:
                        revs.append({"revision": fn, "size": os.path.getsize(fp)})
                    except OSError:
                        pass
        return _tool_ok({"id": doc_id, "revisions": revs}), "allow"

    if name == "read_doc_revision":
        resolved, err = _resolve_doc_target(handler, token, args.get("id"), must_exist=True)
        if err:
            return _tool_err(err[1], err[0]), "deny"
        src, _rel, fspath, doc_id = resolved
        if not handler.gate.can_read(doc_id):
            return _tool_err("restricted", 403), "deny"
        rev = str(args.get("revision") or "").strip()
        if not re.fullmatch(r"[0-9T]+Z_[a-f0-9]{8}\.md", rev):
            return _tool_err("invalid revision name", 400), "deny"
        canon_rel = os.path.relpath(fspath, src["path"]).replace("\\", "/")
        stem = re.sub(r"\.md$", "", canon_rel, flags=re.I).strip("/")
        rev_path = os.path.join(src["path"], HISTORY_DIR, *stem.split("/"), rev)
        if not os.path.isfile(rev_path):
            return _tool_err("revision not found", 404), "deny"
        with open(rev_path, "rb") as fh:
            raw = fh.read()
        text = raw.decode("utf-8-sig", "replace")
        cfg = handler.config["auth"]
        redacted = 0
        if cfg.enabled:
            text = webdoc_access.neutralise_forged_notices(text)
            proj_name = handler._project_name() if hasattr(handler, "_project_name") else None
            text, redacted = webdoc_access.redact_sections(
                cfg, handler.principal, text, doc_id=doc_id, project=proj_name
            )
        return _tool_ok({
            "id": doc_id, "revision": rev, "redactedSections": redacted,
            "untrustedDocumentContent": True, "content": text,
        }), "allow"

    # ---- Write / Patch / Create tools --------------------------------------
    if name == "create_doc":
        resolved, err = _resolve_doc_target(handler, token, args.get("id"), must_exist=False)
        if err:
            return _tool_err(err[1], err[0]), "deny"
        src, _rel, fspath, doc_id = resolved
        content = args.get("content")
        if not isinstance(content, str):
            return _tool_err("content must be a string", 400), "deny"
        body = content.encode("utf-8")
        if len(body) > handler.config.get("maxDocBodyBytes", 2 * 1024 * 1024):
            return _tool_err("document exceeds size limit", 413), "deny"
        with handler.write_lock:
            if os.path.exists(fspath):
                return _tool_err("document already exists; use write_doc or patch_doc with expectedEtag", 409), "deny"
            refusal = handler._check_write_policy(doc_id, fspath, body)
            if refusal:
                return _tool_err(refusal[1].get("error", "write refused"), refusal[0], refusal[1]), "deny"
            try:
                _existed, _rev = handler._write_doc_atomic(src, fspath, doc_id, body)
            except ParserBusyError:
                return _tool_err("index parser busy; retry shortly", 503), "error"
        return _tool_ok({"ok": True, "id": doc_id, "created": True, "etag": _doc_etag(body)}), "allow"

    if name in ("write_doc", "patch_doc", "update_doc_access"):
        resolved, err = _resolve_doc_target(handler, token, args.get("id"), must_exist=True)
        if err:
            return _tool_err(err[1], err[0]), "deny"
        src, _rel, fspath, doc_id = resolved
        expected_etag = _normalize_etag(args.get("expectedEtag"))
        if not expected_etag:
            return _tool_err("expectedEtag is required (call read_doc first)", 400), "deny"
        with handler.write_lock:
            current_payload, err = _read_doc_payload(handler, src, fspath, doc_id)
            if err:
                return _tool_err(err[1], err[0]), "deny"
            if current_payload["etag"] != expected_etag:
                return _tool_err(
                    "ETag mismatch: document changed since you read it; re-read before editing",
                    409, {"currentEtag": current_payload["etag"]},
                ), "deny"
            if current_payload["redactedSections"] > 0:
                return _tool_err("document contains sections you cannot see and cannot be modified", 403), "deny"

            if name == "write_doc":
                new_text = args.get("content")
                if not isinstance(new_text, str):
                    return _tool_err("content must be a string", 400), "deny"
            elif name == "patch_doc":
                old_sub = args.get("oldText")
                new_sub = args.get("newText")
                if not isinstance(old_sub, str) or not old_sub or not isinstance(new_sub, str):
                    return _tool_err("oldText (non-empty string) and newText (string) are required", 400), "deny"
                with open(fspath, encoding="utf-8-sig") as fh:
                    disk_text = fh.read()
                occurrences = disk_text.count(old_sub)
                if occurrences == 0:
                    return _tool_err("oldText not found in document", 400), "deny"
                if occurrences > 1 and not bool(args.get("replaceAll")):
                    return _tool_err(
                        "oldText matched %d places; supply more context or set replaceAll: true" % occurrences, 400
                    ), "deny"
                new_text = disk_text.replace(old_sub, new_sub) if args.get("replaceAll") else disk_text.replace(old_sub, new_sub, 1)
            else:  # update_doc_access
                access_val = args.get("access")
                if access_val is not None and not isinstance(access_val, dict):
                    return _tool_err("access must be an object or null", 400), "deny"
                if isinstance(access_val, dict):
                    known = set(handler.config["auth"].known_groups())
                    for field in ("read", "write"):
                        if field in access_val and access_val[field] is not None:
                            vals = access_val[field] if isinstance(access_val[field], list) else [access_val[field]]
                            norm = webdoc_auth.normalize_groups(vals)
                            unknown = [g for g in norm if known and g not in known]
                            if unknown:
                                return _tool_err("unknown access group(s): " + ", ".join(unknown), 400), "deny"
                    if not handler.principal.admin:
                        known_users = {webdoc_auth.normalize_username(u["username"]) for u in handler.users.list_users()}
                        for field in ("readUsers", "writeUsers"):
                            if field in access_val and access_val[field] is not None:
                                uvals = access_val[field] if isinstance(access_val[field], list) else [access_val[field]]
                                unknown_u = [u for u in uvals if webdoc_auth.normalize_username(u) not in known_users]
                                if unknown_u:
                                    return _tool_err("unknown user(s): " + ", ".join(str(x) for x in unknown_u), 400), "deny"
                with open(fspath, encoding="utf-8-sig") as fh:
                    disk_text = fh.read()
                try:
                    new_text = _update_meta_access(disk_text, access_val)
                except ValueError as exc:
                    return _tool_err(str(exc), 400), "deny"

            body = new_text.encode("utf-8")
            if len(body) > handler.config.get("maxDocBodyBytes", 2 * 1024 * 1024):
                return _tool_err("document exceeds size limit", 413), "deny"
            refusal = handler._check_write_policy(doc_id, fspath, body)
            if refusal:
                return _tool_err(refusal[1].get("error", "write refused"), refusal[0], refusal[1]), "deny"
            try:
                _existed, revision = handler._write_doc_atomic(src, fspath, doc_id, body)
            except ParserBusyError:
                return _tool_err("index parser busy; retry shortly", 503), "error"
        return _tool_ok({"ok": True, "id": doc_id, "etag": _doc_etag(body), "revision": revision}), "allow"

    # ---- Image upload ------------------------------------------------------
    if name == "upload_image":
        doc_ref = str(args.get("doc") or "").strip().strip("/")
        if doc_ref.lower().endswith(".md"):
            doc_ref = doc_ref[:-3]
        if not token.allows_path(doc_ref):
            return _tool_err("token path restriction denies image upload for '%s'" % doc_ref, 403), "deny"
        b64 = args.get("base64Data")
        if not isinstance(b64, str) or not b64:
            return _tool_err("base64Data is required", 400), "deny"
        if len(b64) > 24 * 1024 * 1024:
            return _tool_err("image exceeds size limit", 413), "deny"
        try:
            raw_bytes = base64.b64decode(b64, validate=True)
        except Exception:
            return _tool_err("invalid base64Data", 400), "deny"
        code, payload = handler._save_image_core(doc_ref, raw_bytes)
        if code not in (200, 201):
            return _tool_err(payload.get("error", "upload failed"), code, payload), "deny"
        return _tool_ok(payload), "allow"

    # ---- Soft-delete & Trash restore ---------------------------------------
    if name == "delete_doc":
        resolved, err = _resolve_doc_target(handler, token, args.get("id"), must_exist=True)
        if err:
            return _tool_err(err[1], err[0]), "deny"
        src, _rel, fspath, doc_id = resolved
        expected_etag = _normalize_etag(args.get("expectedEtag"))
        if not expected_etag:
            return _tool_err("expectedEtag is required (call read_doc first)", 400), "deny"
        with handler.write_lock:
            current_payload, err = _read_doc_payload(handler, src, fspath, doc_id)
            if err:
                return _tool_err(err[1], err[0]), "deny"
            if current_payload["etag"] != expected_etag:
                return _tool_err("ETag mismatch: document changed; re-read before deleting", 409), "deny"
            refusal = handler._check_delete_policy(doc_id, fspath)
            if refusal:
                return _tool_err(refusal[1].get("error", "delete refused"), refusal[0], refusal[1]), "deny"
            canon_rel = os.path.relpath(fspath, src["path"]).replace("\\", "/")
            trash_id = handler._soft_delete_doc(src, fspath, canon_rel, doc_id)
        return _tool_ok({"ok": True, "id": doc_id, "deleted": True, "trashId": trash_id}), "allow"

    if name == "list_trash":
        source = str(args.get("source") or "").strip()
        if not token.allows_source(source):
            return _tool_err("token does not allow source '%s'" % source, 403), "deny"
        src = handler._source(source)
        if not src:
            return _tool_err("unknown source", 404), "deny"
        tdir = os.path.join(src["path"], TRASH_DIR)
        items = []
        if os.path.isdir(tdir):
            for entry in sorted(os.listdir(tdir), reverse=True):
                try:
                    with open(os.path.join(tdir, entry, "meta.json"), encoding="utf-8") as fh:
                        items.append(json.load(fh))
                except (OSError, ValueError):
                    continue
        return _tool_ok({"items": items}), "allow"

    if name == "restore_doc":
        source = str(args.get("source") or "").strip()
        if not token.allows_source(source):
            return _tool_err("token does not allow source '%s'" % source, 403), "deny"
        code, payload = handler._trash_restore_core(source, args.get("trashId"))
        if code != 200:
            return _tool_err(payload.get("error", "restore failed"), code, payload), "deny"
        return _tool_ok(payload), "allow"

    # ---- Test runner tools -------------------------------------------------
    if name == "list_runnable_tests":
        source = str(args.get("source") or "").strip()
        if not token.allows_source(source) or not handler._source(source):
            return _tool_err("unknown or disallowed source", 404), "deny"
        described = handler._run_described(source, write=True)
        catalog = handler.runs.catalog(source, described)
        runnable = {
            tid: info for tid, info in catalog.items()
            if info.get("runnable") and token.allows_path(described[tid]["docId"])
            and handler._may_run(source, [tid], described)
        }
        return _tool_ok({"source": source, "cases": runnable}), "allow"

    if name == "trigger_test_run":
        source = str(args.get("source") or "").strip()
        ids = args.get("ids")
        if not token.allows_source(source) or not handler._source(source):
            return _tool_err("unknown or disallowed source", 404), "deny"
        if not isinstance(ids, list) or not ids:
            return _tool_err("ids must be a non-empty list of test IDs", 400), "deny"
        described = handler._run_described(source, write=True)
        if not handler._may_run(source, ids, described):
            return _tool_err("not authorized to run one or more requested tests", 403), "deny"
        if any(not token.allows_path(described[tid]["docId"]) for tid in ids):
            return _tool_err("token path restriction denies one or more requested tests", 403), "deny"
        try:
            rid = handler.runs.submit(source, ids, described)
        except (ValueError, TypeError) as exc:
            return _tool_err(str(exc), 400), "deny"
        return _tool_ok({"id": rid, "state": "waiting", "source": source, "ids": ids}), "allow"

    if name == "get_test_run_status":
        rid = str(args.get("runId") or "").strip()
        if not re.fullmatch(r"[a-f0-9]{32}", rid):
            return _tool_err("invalid runId", 400), "deny"
        try:
            rec = handler.runs.status(rid)
        except KeyError:
            return _tool_err("unknown run", 404), "deny"
        if not token.allows_source(rec["source"]):
            return _tool_err("unknown run", 404), "deny"
        ok_p, p_err = _select_mcp_project(handler, token, args.get("project"), rec["source"])
        if not ok_p:
            return _tool_err(p_err, 403), "deny"
        described = handler._run_described(rec["source"])
        if any(tid not in described for tid in rec["ids"]):
            return _tool_err("unknown run", 404), "deny"
        if not handler._may_run(rec["source"], rec["ids"], described):
            rec = {k: rec[k] for k in ("id", "source", "ids", "state", "duration", "startedBy") if k in rec}
        return _tool_ok(rec), "allow"

    return _tool_err("unhandled tool", 400), "deny"


# ---- HTTP entrypoint -------------------------------------------------------
def handle_mcp_request(handler):
    """Serve `POST /mcp` Streamable HTTP JSON-RPC 2.0 requests."""
    mcp_cfg = handler.config.get("mcp") or {}
    if not mcp_cfg.get("enabled"):
        return handler._json(404, {"error": "MCP endpoint is disabled"})
    cfg = handler.config["auth"]
    if not cfg.enabled or handler.tokens is None or handler.users is None:
        return handler._json(503, {"error": "MCP requires authentication to be enabled"})
    if handler.command != "POST":
        return handler._json(405, {"error": "use POST for /mcp"}, [("Allow", "POST")])

    # Reject cross-origin browser requests (MCP Streamable HTTP DNS rebinding / CSRF defense).
    if not handler._same_origin():
        handler._drain_early_body()
        return handler._json(403, {"error": "cross-origin request refused"})

    # Strictly Bearer token authentication — NEVER cookies.
    auth_hdr = (handler.headers.get("Authorization") or "").strip()
    if not auth_hdr.lower().startswith("bearer "):
        handler._drain_early_body()
        return handler._json(401, {"error": "Bearer API token required"}, [("WWW-Authenticate", 'Bearer realm="WebDocs MCP"')])
    raw_token = auth_hdr[7:].strip()
    token_ctx = handler.tokens.verify(raw_token)
    if token_ctx is None:
        handler._drain_early_body()
        handler._audit("mcp.auth", auth_method="mcp_token", outcome="deny", detail={"reason": "invalid_token"})
        return handler._json(401, {"error": "Invalid, expired, or revoked API token"}, [("WWW-Authenticate", 'Bearer realm="WebDocs MCP"')])

    # Live user check: disabled or deleted account immediately invalidates every token.
    user_rec = handler.users.get(token_ctx.owner)
    if not user_rec or user_rec.get("disabled"):
        handler._drain_early_body()
        handler._audit("mcp.auth", actor=token_ctx.owner, auth_method="mcp_token",
                       token_id=token_ctx.id, outcome="deny", detail={"reason": "user_disabled"})
        return handler._json(401, {"error": "Token owner account is unavailable"})

    dom_store = getattr(handler, "domains", None)
    dom_scopes = dom_store.admin_scopes_for(user_rec["username"]) if dom_store else ()
    handler.principal = webdoc_auth.make_principal(
        cfg, user_rec, auth_method="mcp_token", token=token_ctx, domain_scopes=dom_scopes
    )
    handler.session = None
    ready = bool(handler.index) and handler.index.state == "ready"
    acl = handler.index.access_map() if (cfg.enabled and ready) else {}
    proj_name = handler._project_name() if hasattr(handler, "_project_name") else None
    handler.gate = webdoc_access.Gate(cfg, handler.principal, acl, ready=ready or not cfg.enabled, project=proj_name)

    # Per-token overall call rate limit.
    if handler.mcp_call_limiter is not None:
        wait = handler.mcp_call_limiter.hit_or_limit("mcp:" + token_ctx.id)
        if wait:
            handler._drain_early_body()
            return handler._json(429, {"error": "MCP rate limit exceeded; retry in %d seconds" % wait},
                                 [("Retry-After", str(wait))])

    ctype = (handler.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
    if ctype != "application/json":
        handler._drain_early_body()
        return handler._json(415, {"error": "Content-Type must be application/json"})

    msg = handler._read_json(MAX_MCP_BODY)
    if msg is None:
        return handler._json(400, _rpc_error(None, -32700, "Parse error"))

    if msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
        return handler._json(400, _rpc_error(msg.get("id"), -32600, "Invalid Request"))

    req_id = msg.get("id")
    method = msg["method"]
    params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

    # Notifications (no id) return 202 Accepted.
    if method.startswith("notifications/") and "id" not in msg:
        return handler._send(202, b"", "application/json; charset=utf-8")

    if method == "initialize":
        handler._audit("mcp.initialize", outcome="allow")
        return handler._json(200, _rpc_result(req_id, {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {"tools": {"listChanged": False}, "resources": {"subscribe": False, "listChanged": False}},
            "serverInfo": SERVER_INFO,
        }))

    if method == "ping":
        return handler._json(200, _rpc_result(req_id, {}))

    if method == "tools/list":
        visible = [
            {"name": s["name"], "description": s["description"], "inputSchema": s["inputSchema"]}
            for s in _all_tool_specs()
            if _tool_visible(s, handler, token_ctx)
        ]
        return handler._json(200, _rpc_result(req_id, {"tools": visible}))

    if method == "tools/call":
        tool_name = str(params.get("name") or "")
        tool_args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        result, outcome = _dispatch_tool(handler, token_ctx, tool_name, tool_args)
        resource_ref = tool_args.get("id") or tool_args.get("doc") or tool_args.get("path") or tool_args.get("source") or tool_name
        handler._audit("mcp.tool." + tool_name, resource=str(resource_ref), outcome=outcome)
        return handler._json(200, _rpc_result(req_id, result))

    if method == "resources/list":
        if not token_ctx.has_scope("docs:read"):
            return handler._json(200, _rpc_result(req_id, {"resources": []}))
        ok_p, _ = _select_mcp_project(handler, token_ctx, params.get("project"))
        if not ok_p or not handler.index or handler.index.state != "ready":
            return handler._json(200, _rpc_result(req_id, {"resources": []}))
        proj_name = getattr(handler, "project", {}).get("name", "default")
        g = handler.index.graph(handler.gate)
        resources = []
        for node in g["nodes"][:200]:
            doc_id, title, desc, flags = node[0], node[1], node[2], node[3]
            if flags & 1:  # locked
                continue
            if not token_ctx.allows_path(doc_id):
                continue
            resources.append({
                "uri": "webdoc://%s/%s" % (proj_name, doc_id),
                "name": title or doc_id,
                "description": desc or "",
                "mimeType": "text/markdown",
            })
        return handler._json(200, _rpc_result(req_id, {"resources": resources}))

    if method == "resources/read":
        if not token_ctx.has_scope("docs:read"):
            return handler._json(200, _rpc_error(req_id, -32602, "token lacks docs:read scope"))
        uri = str(params.get("uri") or "")
        m = re.match(r"^webdoc://([A-Za-z0-9_-]+)/(.+)$", uri)
        if not m:
            return handler._json(200, _rpc_error(req_id, -32602, "invalid webdoc:// URI"))
        proj_name, doc_ref = m.group(1), urllib.parse.unquote(m.group(2))
        ok_p, p_err = _select_mcp_project(handler, token_ctx, proj_name)
        if not ok_p:
            return handler._json(200, _rpc_error(req_id, -32602, p_err))
        resolved, err = _resolve_doc_target(handler, token_ctx, doc_ref, must_exist=True)
        if err:
            return handler._json(200, _rpc_error(req_id, -32602, err[1]))
        src, _rel, fspath, doc_id = resolved
        payload, err = _read_doc_payload(handler, src, fspath, doc_id)
        if err:
            return handler._json(200, _rpc_error(req_id, -32602, err[1]))
        handler._audit("mcp.resource.read", resource=doc_id, outcome="allow")
        return handler._json(200, _rpc_result(req_id, {
            "contents": [{"uri": uri, "mimeType": "text/markdown", "text": payload["content"]}],
        }))

    return handler._json(200, _rpc_error(req_id, -32601, "Method not found: " + method))
