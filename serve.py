#!/usr/bin/env python3
"""Web Document Tool - static server (stdlib only, zero third-party).

Reads config.json, serves the app/ folder at the web root, and mounts every
configured source folder under /docs/<name>/. Directories are returned as a
JSON listing so the browser can discover documents. There is NO build step and
the server performs NO Markdown or metadata parsing - discovery, JSON-metadata
stripping and rendering all happen in the browser.

Usage:
    python serve.py                 # uses ./config.json on 127.0.0.1:8000
    python serve.py --port 9000
    python serve.py --config other.json
"""
import argparse
import base64
import concurrent.futures
import gzip
import hashlib
import hmac
import json
import mimetypes
import os
import re
import secrets
import tempfile
import threading
import time
import urllib.parse
import zipfile
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer

import webdoc_access
import webdoc_assets
import webdoc_audit
import webdoc_auth
import webdoc_domains
import webdoc_mail
import webdoc_projects
import webdoc_qr
import webdoc_tokens

try:
    import webdoc_index
except Exception:                  # the index is optional; the ACL check is not
    webdoc_index = None

HERE = os.path.dirname(os.path.abspath(__file__))
APP_DIR = os.path.join(HERE, "app")

# Request body ceilings. Without these a single request can pin an arbitrary
# amount of memory, and the JSON APIs have no business receiving megabytes.
MAX_DOC_BODY = 2 * 1024 * 1024
MAX_IMAGE_BODY = 16 * 1024 * 1024
MAX_JSON_BODY = 1 * 1024 * 1024
MAX_AUTH_BODY = 16 * 1024
MAX_DATA_BYTES = 2 * 1024 * 1024
STREAM_THRESHOLD_BYTES = 256 * 1024

# Safe asset extensions allowed to be served from /docs/<source>/.
# Executable web types (.html, .htm, .js, .mjs, .php, etc.) are intentionally excluded.
ALLOWED_DOC_EXTS = frozenset({
    ".md", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".ico",
    ".glb", ".gltf", ".bin",
    ".mp3", ".ogg", ".wav", ".flac", ".m4a",
    ".pdf", ".csv", ".json", ".xml", ".txt",
})
SANDBOXED_ASSET_CSP = "default-src 'none'; style-src 'unsafe-inline'; img-src 'self' data:; sandbox"
DOWNLOAD_SANDBOX_CSP = "default-src 'none'; sandbox"


def _attachment_disposition(filename):
    """Build a safe RFC 6266 + RFC 5987 Content-Disposition: attachment header."""
    base = os.path.basename(str(filename or "file").replace("\\", "/"))
    base = re.sub(r'[\x00-\x1f\x7f"\\;]', "_", base).strip() or "file"
    ascii_name = re.sub(r"[^A-Za-z0-9._ -]", "_", base).strip() or "file"
    utf8_quoted = urllib.parse.quote(base, safe="")
    if ascii_name == base:
        return 'attachment; filename="%s"' % ascii_name
    return 'attachment; filename="%s"; filename*=UTF-8\'\'%s' % (ascii_name, utf8_quoted)

# Runtime static allowlist for APP_DIR: blocks dev harnesses (when auth/https/readOnly),
# TypeScript/Svelte sources, .bak files, .d.ts declarations, and dotfiles.
APP_ALLOWED_ROOT_FILES = frozenset({"index.html", "favicon.ico"})
APP_ALLOWED_DIRS = frozenset({"css", "js", "build", "icons", "assets", "data", "thirdpartyrenderer"})
APP_DENIED_EXTS = frozenset({".ts", ".svelte", ".map", ".bak", ".py", ".md"})

HOST_ENTRY_RE = re.compile(r"^(?:[A-Za-z0-9.-]+|\[[0-9A-Fa-f:]+\])(?::([0-9]{1,5}))?$")


def _normalize_authority(host_str, default_port=None):
    """Canonical lowercase host[:port], stripping default port when matched."""
    s = str(host_str or "").strip().lower()
    if not s or not HOST_ENTRY_RE.match(s):
        return None
    if s.startswith("["):
        end = s.find("]")
        if end < 0:
            return None
        host_part = s[:end + 1]
        rest = s[end + 1:]
        port = int(rest[1:]) if rest.startswith(":") else None
    elif ":" in s:
        host_part, port_s = s.rsplit(":", 1)
        port = int(port_s)
    else:
        host_part, port = s, None
    if port is not None and not (1 <= port <= 65535):
        return None
    if port is not None and default_port is not None and port == default_port:
        port = None
    return f"{host_part}:{port}" if port is not None else host_part


class _Missing(Exception):
    pass


class _Refused(Exception):
    """A policy refusal raised deep in a handler and turned into a 400 by the
    dispatcher, so guard code can bail out without threading a return value back
    through every caller."""


class _ValidationError(Exception):
    """An intentional user-facing validation message, written by this app.

    Only raise with safe explanatory text, never an underlying exception or a
    filesystem/runner diagnostic. Other exceptions remain generic on the wire.
    """

# Force correct content types. Windows' registry sometimes maps .js -> text/plain,
# which breaks ES module loading; be explicit.
CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".md": "text/markdown; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
    ".glb": "model/gltf-binary",
    ".gltf": "model/gltf+json",
    ".mp3": "audio/mpeg",
    ".ogg": "audio/ogg",
    ".wav": "audio/wav",
    ".flac": "audio/flac",
    ".m4a": "audio/mp4",
    ".txt": "text/plain; charset=utf-8",
}


def content_type(path):
    ext = os.path.splitext(path)[1].lower()
    return CONTENT_TYPES.get(ext) or mimetypes.guess_type(path)[0] or "application/octet-stream"


# Which static bodies are worth gzipping. Text-shaped payloads - JS, CSS, HTML,
# JSON, SVG, Markdown, plain text - shrink 3-5x, and the app ships ~600 kB of
# uncompressed JavaScript on a cold load, so this is the largest single win the
# server has. PNG/JPEG/GIF/WebP/ICO/WOFF2 are ALREADY compressed: re-gzipping
# them burns CPU and typically makes the body a few bytes LARGER, so they go out
# verbatim. The test is on the media type, not the extension, so anything
# mimetypes guesses is classified by the same rule.
GZIP_TYPES = {
    "application/javascript", "application/json", "application/xml",
    "image/svg+xml",
}

# Below one TCP segment the body already arrives in a single packet, so
# compressing it cannot save a round trip - meanwhile gzip's ~20 bytes of header
# and trailer plus the Content-Encoding and Vary header lines can leave the
# response LARGER than it started. 1400 is the number _json already uses (just
# under the 1460-byte payload of a 1500-byte-MTU segment): one threshold, one
# rule, nothing new to keep in sync.
GZIP_MIN_BYTES = 1400


def gzippable(ctype):
    """Whether a response of this content type benefits from compression."""
    base = (ctype or "").split(";", 1)[0].strip().lower()
    return base.startswith("text/") or base in GZIP_TYPES


def _sniff_brand_asset_mime(data, allow_ico=False):
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if allow_ico and data.startswith(b"\x00\x00\x01\x00"):
        return "image/x-icon"
    if not allow_ico:
        if data.startswith(b"\xff\xd8\xff"):
            return "image/jpeg"
        if data.startswith((b"GIF87a", b"GIF89a")):
            return "image/gif"
        if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            return "image/webp"
    return None


def _read_brand_asset(path, allow_ico=False):
    if not path:
        return None, None
    try:
        st = os.stat(path)
        if st.st_size <= 0 or st.st_size > webdoc_mail.MAX_BRAND_LOGO_BYTES:
            return None, None
        with open(path, "rb") as fh:
            data = fh.read(webdoc_mail.MAX_BRAND_LOGO_BYTES + 1)
        if len(data) > webdoc_mail.MAX_BRAND_LOGO_BYTES:
            return None, None
        ctype = _sniff_brand_asset_mime(data, allow_ico=allow_ico)
        if not ctype:
            return None, None
        return data, ctype
    except OSError:
        return None, None


def _parse_brand_config(raw, base_dir, site_title):
    brand = raw if isinstance(raw, dict) else {}
    logo_file = str(brand.get("logoFile") or "").strip()
    favicon_file = str(brand.get("faviconFile") or "").strip()
    accent = webdoc_mail._safe_hex(brand.get("accentColor"), "")
    accent_hover = webdoc_mail._safe_hex(brand.get("accentHover"), "")
    accent2 = webdoc_mail._safe_hex(brand.get("accent2"), "")
    accent_dark = webdoc_mail._safe_hex(brand.get("accentDark"), "")
    accent_dark_hover = webdoc_mail._safe_hex(brand.get("accentDarkHover"), "")
    light_rules = []
    if accent:
        light_rules.append(f"--accent:{accent};--prereq:{accent};--focus-ring:{accent};")
    if accent_hover:
        light_rules.append(f"--accent-hover:{accent_hover};")
    if accent2:
        light_rules.append(f"--accent-2:{accent2};")
    dark_rules = []
    if accent_dark or accent:
        dk = accent_dark or accent
        dark_rules.append(f"--accent:{dk};--prereq:{dk};--focus-ring:{dk};")
    if accent_dark_hover:
        dark_rules.append(f"--accent-hover:{accent_dark_hover};")
    css_parts = []
    if light_rules:
        css_parts.append(':root,:root[data-theme="light"]{' + "".join(light_rules) + '}')
    if dark_rules:
        css_parts.append(':root[data-theme="dark"]{' + "".join(dark_rules) + '}')
    return {
        "logoFile": os.path.abspath(os.path.join(base_dir, logo_file)) if logo_file else None,
        "faviconFile": os.path.abspath(os.path.join(base_dir, favicon_file)) if favicon_file else None,
        "logoAlt": webdoc_mail._safe_header(brand.get("logoAlt") or site_title, 80),
        "tagline": webdoc_mail._safe_header(brand.get("tagline") or "", 120),
        "css": "\n".join(css_parts),
    }


def load_config(path):
    with open(path, encoding="utf-8") as fh:
        cfg = json.load(fh)
    config_dir = os.path.dirname(os.path.abspath(path))
    site_title = str(cfg.get("siteTitle") or "WebDocs")
    hosts = cfg.get("allowedHosts")
    if hosts is not None and (not isinstance(hosts, list) or not hosts or any(
            not isinstance(h, str) or _normalize_authority(h) is None
            for h in hosts)):
        raise SystemExit("config error: allowedHosts must contain valid host or host:port authorities")
    projects = cfg.get("projects")
    legacy = projects is None
    if legacy:
        projects = [{"name": "default", "title": site_title,
                     "sources": cfg.get("sources", []), "defaultDoc": cfg.get("defaultDoc"),
                     "indexDir": cfg.get("indexDir")}]
    if not isinstance(projects, list) or not projects:
        raise SystemExit("config error: projects must be a non-empty list")
    projects = [dict(p) for p in projects]
    names, source_names, index_dirs = set(), set(), set()
    base_index = os.environ.get("WEBDOC_INDEX_DIR") or cfg.get("indexDir") or os.path.join(config_dir, ".webdoc-index")
    for project in projects:
        name = project.get("name", "")
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", name) or name in names:
            raise SystemExit("config error: invalid or duplicate project name: " + str(name))
        names.add(name)
        project["title"] = project.get("title") or name
        index_dir = base_index if legacy else (os.path.join(base_index, name) if os.environ.get("WEBDOC_INDEX_DIR") else project.get("indexDir") or os.path.join(base_index, name))
        project["indexDir"] = os.path.abspath(os.path.join(config_dir, index_dir))
        key = os.path.normcase(os.path.realpath(project["indexDir"]))
        if key in index_dirs:
            raise SystemExit("config error: projects must have separate index locations")
        index_dirs.add(key)
        project["sources"] = [dict(s, project=name) for s in project.get("sources", [])]
    sources = []
    for src in [s for p in projects for s in p["sources"]]:
        name = src["name"]
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", name) or name in source_names:
            raise SystemExit("config error: invalid or duplicate source name: " + str(name))
        source_names.add(name)
        folder = os.path.abspath(os.path.join(config_dir, src["path"]))
        if not os.path.isdir(folder):
            print(f"  ! source '{name}' path not found: {folder}")
        # A component id is required per source - it's the first segment of every
        # composed requirement id ({component}_{group}_{no}). Fail loudly if absent.
        component = src.get("component")
        if not component or not str(component).strip():
            raise SystemExit(
                f"config error: source '{name}' is missing a required 'component' name"
            )
        if not re.fullmatch(r"[A-Za-z0-9]+", str(component).strip()):
            raise SystemExit("config error: component must contain letters and digits only")
        # Optional per-source automated results (xUnit/JUnit). A path relative to
        # the source folder (served under /docs/<name>/) or an absolute served URL.
        sources.append({"name": name, "path": folder, "component": str(component).strip(),
                        "testResults": src.get("testResults"), "runTests": src.get("runTests"),
                        "project": src["project"], "readOnly": bool(src.get("readOnly", False)),
                        "excludeDirectories": src.get("excludeDirectories", [])})
    for project in projects:
        project["sources"] = [s for s in sources if s["project"] == project["name"]]
        default = project.get("defaultDoc")
        if default and default.split("/", 1)[0] not in {s["name"] for s in project["sources"]}:
            raise SystemExit("config error: defaultDoc must belong to its project")
    # A runner config must never sit in a browser-writable document source.
    if any(src.get("runTests") for src in sources):
        from pathlib import Path
        config_path = Path(path).resolve()
        if any(config_path.is_relative_to(Path(src["path"]).resolve()) for src in sources):
            raise SystemExit("runner configuration must be outside document sources")
    # Renderer plugins are bare file stems loaded from app/thirdpartyrenderer/.
    plugins = cfg.get("plugins", [])
    if not isinstance(plugins, list):
        raise SystemExit("config error: 'plugins' must be a list of plugin names")
    served_over_https = bool(cfg.get("servedOverHttps", False))
    # Accounts + access groups. Absent or "enabled": false means no sign-in.
    try:
        auth = webdoc_auth.AuthConfig(
            cfg.get("auth"), config_dir, served_over_https=served_over_https,
            default_totp_issuer=site_title,
        )
    except ValueError as exc:
        raise SystemExit("config error: " + str(exc))
    brand = _parse_brand_config(cfg.get("brand"), config_dir, site_title)
    # Which meta relations an access lock is inherited along. "next" (Recommended
    # next) is the default; add "assumes" to follow prerequisite edges too.
    propagate_via = cfg.get("auth", {}).get("propagateVia") if isinstance(cfg.get("auth"), dict) else None
    if not isinstance(propagate_via, list):
        propagate_via = ["next"]
    # The account files must never be reachable through a source mount, however the
    # operator has arranged their folders.
    sensitive_dirs = {
        auth.auth_dir,
        os.path.dirname(auth.groups_file),
        os.path.dirname(auth.domains_file),
        os.path.dirname(auth.projects_file),
    }
    if auth.sessions_file:
        sensitive_dirs.add(os.path.dirname(auth.sessions_file))
    for sensitive_dir in sensitive_dirs:
        if _within(sensitive_dir, APP_DIR) or _within(APP_DIR, sensitive_dir):
            raise SystemExit(
                "config error: the auth folder %s overlaps the served app folder %s; "
                "move auth files somewhere neither is served" % (sensitive_dir, APP_DIR))
        for src in sources:
            if _within(sensitive_dir, src["path"]) or _within(src["path"], sensitive_dir):
                raise SystemExit(
                    "config error: the auth folder %s overlaps the source '%s' (%s); "
                    "move auth files outside every served source" % (sensitive_dir, src["name"], src["path"]))
    # Dynamic projects root (for creating projects from the Admin Console).
    raw_projects_dir = os.environ.get("WEBDOC_PROJECTS_DIR") or cfg.get("projectsDir")
    explicit_projects_dir = bool(raw_projects_dir)
    if raw_projects_dir:
        projects_dir = os.path.abspath(os.path.join(config_dir, str(raw_projects_dir)))
    else:
        projects_dir = os.path.abspath(os.path.join(config_dir, "projects"))
    proj_dir_conflicts = (
        _within(projects_dir, APP_DIR) or _within(APP_DIR, projects_dir)
        or _within(projects_dir, auth.auth_dir) or _within(auth.auth_dir, projects_dir)
        or any(_within(projects_dir, s["path"]) or _within(s["path"], projects_dir) for s in sources)
    )
    if proj_dir_conflicts:
        if explicit_projects_dir:
            raise SystemExit(
                "config error: projectsDir %s overlaps APP_DIR, auth folder, or a configured source" % projects_dir
            )
        projects_dir = None
    for sensitive_file in [auth.tokens_file, auth.sessions_file, auth.audit_file, auth.smtp.sink_file]:
        if not sensitive_file:
            continue
        if _within(sensitive_file, APP_DIR):
            raise SystemExit(
                "config error: sensitive file %s sits inside the served app folder %s; "
                "move it outside served directories" % (sensitive_file, APP_DIR))
        for src in sources:
            if _within(sensitive_file, src["path"]):
                raise SystemExit(
                    "config error: sensitive file %s sits inside source '%s' (%s); "
                    "move it outside every served source" % (sensitive_file, src["name"], src["path"]))
    raw_mcp = cfg.get("mcp") if isinstance(cfg.get("mcp"), dict) else {}
    mcp_cfg = {
        "enabled": bool(raw_mcp.get("enabled", False)),
        "maxCallsPerMinute": max(10, min(12000, _as_int(raw_mcp.get("maxCallsPerMinute"), 120))),
        "maxWritesPerHour": max(1, min(50000, _as_int(raw_mcp.get("maxWritesPerHour"), 120))),
        "maxAssetUploadsPerHour": max(1, min(100000, _as_int(raw_mcp.get("maxAssetUploadsPerHour"), 1000))),
        "maxDeletesPerHour": max(1, min(5000, _as_int(raw_mcp.get("maxDeletesPerHour"), 20))),
    }
    assets_cfg = webdoc_assets.parse_assets_config(cfg.get("assets"))
    return {
        "readOnly": bool(cfg.get("readOnly", False)),
        "allowedHosts": cfg.get("allowedHosts"),
        "servedOverHttps": served_over_https,
        "maxDocBodyBytes": max(1, min(16 * 1024 * 1024, _as_int(cfg.get("maxDocBodyBytes"), MAX_DOC_BODY))),
        "maxImageBodyBytes": max(1024, min(32 * 1024 * 1024, _as_int(cfg.get("maxImageBodyBytes"), MAX_IMAGE_BODY))),
        "maxSourceDiskBytes": max(0, _as_int(cfg.get("maxSourceDiskBytes"), 512 * 1024 * 1024)),
        "maxRevisionsPerDoc": max(0, min(500, _as_int(cfg.get("maxRevisionsPerDoc"), 30))),
        "maxWorkers": max(4, min(256, _as_int(cfg.get("maxWorkers"), 32))),
        "maxConnectionsPerIp": max(4, min(512, _as_int(cfg.get("maxConnectionsPerIp"), 64))),
        "mcp": mcp_cfg,
        "assets": assets_cfg,
        "projects": projects,
        "staticProjects": [dict(p, sources=[dict(s) for s in p["sources"]]) for p in projects],
        "projectsDir": projects_dir,
        "baseIndexDir": os.path.abspath(os.path.join(config_dir, base_index)),
        "legacy": legacy,
        "_config_legacy": legacy,
        "siteTitle": site_title,
        "brand": brand,
        "defaultDoc": cfg.get("defaultDoc"),
        "theme": cfg.get("theme", "auto"),
        "testResults": cfg.get("testResults"),
        "plugins": [str(p) for p in plugins],
        "indexBody": bool(cfg.get("indexBody", False)),
        "indexDir": os.environ.get("WEBDOC_INDEX_DIR") or cfg.get("indexDir"),
        "watchIntervalSec": cfg.get("watchIntervalSec", 3),
        "sources": sources,
        "auth": auth,
        "propagateVia": [str(p) for p in propagate_via],
    }


# Characters and shapes Windows silently normalises away, which is what makes
# them dangerous: `page.md.` and `page.md::$DATA` both OPEN page.md, but neither
# ENDS in ".md", so a routing decision made on the URL text sends them down the
# non-Markdown branch - past document redaction and onto the looser asset rule.
# Rejecting the spellings outright is simpler and safer than trying to normalise
# them, and none of them is a filename anyone can create on Windows anyway.
_HOSTILE_CHARS = re.compile(r'[<>:"|?*\x00-\x1f]')


def long_path(path):
    """Expand Windows aliases with the filesystem, never with URL heuristics."""
    if os.name != "nt":
        return os.path.realpath(path)
    import ctypes
    from ctypes import wintypes
    fn = ctypes.WinDLL("kernel32", use_last_error=True).GetLongPathNameW
    fn.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
    fn.restype = wintypes.DWORD
    size = fn(path, None, 0)
    if not size:
        raise OSError("cannot resolve path")
    buf = ctypes.create_unicode_buffer(size)
    if not fn(path, buf, size):
        raise OSError("cannot resolve path")
    return os.path.realpath(buf.value)


def canonical_path(root, full):
    """Refuse aliases/junction escapes, including aliases in a new file's parent."""
    existing, suffix = full, []
    while not os.path.exists(existing):
        parent, leaf = os.path.split(existing)
        if parent == existing:
            return None
        suffix.append(leaf)
        existing = parent
    try:
        resolved = os.path.join(long_path(existing), *reversed(suffix))
        base = long_path(os.path.abspath(root))
        if os.path.commonpath([os.path.normcase(base), os.path.normcase(resolved)]) != os.path.normcase(base):
            return None
        # Require the source-relative spelling returned by the filesystem.
        # A configured root may have different drive/root casing; the URL may
        # not substitute a short name, symlink, junction or differently cased leaf.
        if os.path.relpath(resolved, base) != os.path.relpath(full, os.path.abspath(root)):
            return None
        return resolved
    except (OSError, ValueError):
        return None


def blocked_path(src, rel):
    from fnmatch import fnmatchcase
    patterns = [str(p).lower() for p in src.get("excludeDirectories", [])]
    return any(p.startswith(".") or any(fnmatchcase(p.lower(), pat) for pat in patterns)
               for p in rel.replace("\\", "/").split("/") if p)


def safe_join(root, rel):
    """Join rel onto root, refusing to escape root (path-traversal guard) and
    refusing any path component that a filesystem would silently rewrite."""
    rel = rel.replace("\\", "/")
    parts = [p for p in rel.split("/") if p not in ("", ".", "..")]
    for part in parts:
        if _HOSTILE_CHARS.search(part) or part != part.rstrip(" ."):
            return None
    full = os.path.abspath(os.path.join(root, *parts))
    root_abs = os.path.abspath(root)
    if full != root_abs and not full.startswith(root_abs + os.sep):
        return None
    return canonical_path(root, full)


def safe_data_path(root, rel):
    """Strict read-only data path, including symlink/junction containment."""
    if not rel or '\\' in rel or '%' in rel:
        return None
    parts = rel.split('/')
    if any(not p or p.startswith('.') or _HOSTILE_CHARS.search(p) or p != p.rstrip(' .') for p in parts):
        return None
    base = os.path.normcase(os.path.realpath(root))
    full = os.path.realpath(os.path.join(root, *parts))
    try:
        if os.path.commonpath([base, os.path.normcase(full)]) != base:
            return None
    except ValueError:
        return None
    return canonical_path(root, full)


def _as_int(value, default):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _within(inner, outer):
    """True when `inner` is `outer` or sits underneath it."""
    a, b = os.path.abspath(inner), os.path.abspath(outer)
    return a == b or a.startswith(b + os.sep)


def _inline_script_hashes(html_path):
    """CSP hashes for the inline <script> blocks in app/index.html.

    The app resolves the colour theme in an inline script so the first paint is
    never the wrong theme. Hashing it keeps 'unsafe-inline' out of the policy
    instead of trading that guarantee away.
    """
    try:
        with open(html_path, encoding="utf-8") as fh:
            html = fh.read()
    except OSError:
        return []
    out = []
    for m in re.finditer(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", html, re.S | re.I):
        digest = hashlib.sha256(m.group(1).encode("utf-8")).digest()
        out.append("'sha256-%s'" % base64.b64encode(digest).decode("ascii"))
    return out


class DocHandler(BaseHTTPRequestHandler):
    # A connection that stops talking must not pin a worker thread forever: one
    # client announcing a large body and then going silent would otherwise hold a
    # thread indefinitely, and enough of them would hold all of them.
    timeout = 30

    server_version = "WebDocs"

    def version_string(self):
        return self.server_version

    _READONLY_AUTH_POSTS = frozenset({
        "/api/auth/login",
        "/api/auth/logout",
        "/api/auth/otp/request",
        "/api/auth/otp/verify",
        "/api/auth/totp/verify",
    })

    def _default_scheme_port(self):
        return 443 if self.config.get("servedOverHttps") else 80

    def _origin_matches_host(self, origin, host, expected_scheme=None):
        if not origin or origin == "null":
            return False
        try:
            parsed = urllib.parse.urlparse(origin)
        except ValueError:
            return False
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            return False
        if expected_scheme and parsed.scheme != expected_scheme:
            return False
        scheme_default = 443 if parsed.scheme == "https" else 80
        norm_origin = _normalize_authority(parsed.netloc, default_port=scheme_default)
        norm_host = _normalize_authority(host, default_port=scheme_default)
        return bool(norm_origin and norm_host and norm_origin == norm_host)

    def parse_request(self):
        if not super().parse_request():
            return False
        hosts = self.headers.get_all("Host") or []
        port = self.server.server_port
        allowed = self.config.get("allowedHosts")
        default_port = self._default_scheme_port()
        if allowed is None:
            allowed = ["127.0.0.1:" + str(port), "localhost:" + str(port), "[::1]:" + str(port)]
            norm_allowed = {_normalize_authority(h) for h in allowed}
            norm_req = _normalize_authority(hosts[0]) if len(hosts) == 1 else None
        else:
            norm_allowed = {_normalize_authority(h, default_port=default_port) for h in allowed}
            norm_req = _normalize_authority(hosts[0], default_port=default_port) if len(hosts) == 1 else None
        if len(hosts) != 1 or not norm_req or norm_req not in norm_allowed:
            self._drain_early_body()
            self._json(403, {"error": "host refused"})
            return False
        if self.config.get("readOnly") and self.command not in ("GET", "HEAD"):
            # F-03: In read-only mode with private auth enabled, allow session
            # sign-in/out POSTs (zero content/account writes) while refusing
            # every mutation route with 405.
            req_path = urllib.parse.unquote(urllib.parse.urlparse(self.path).path)
            auth_cfg = self.config.get("auth")
            allow_ro_auth = (
                self.command == "POST"
                and bool(auth_cfg and auth_cfg.enabled)
                and req_path in self._READONLY_AUTH_POSTS
            )
            if not allow_ro_auth:
                self._drain_early_body()
                self._json(405, {"error": "read-only"}, [("Allow", "GET, HEAD")])
                return False
        return True

    def _drain_early_body(self):
        # Avoid a TCP reset discarding the refusal when the client already sent
        # a small body. Never wait for a slow upload before enforcing policy.
        if getattr(self, '_body_consumed', False):
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            self.connection.settimeout(.05)
            if 0 < length <= MAX_DOC_BODY:
                self._drain(length)
        except (ValueError, OSError):
            pass
        finally:
            self.connection.settimeout(self.timeout)

    def send_error(self, code, message=None, explain=None):
        self._json(code, {"error": "request refused"})
    protocol_version = "HTTP/1.0"   # one request per connection; no keep-alive framing to get wrong
    config = None  # attached to the class before serving
    indexes = None  # project name -> isolated Index
    index = None   # webdoc_index.Index, attached before serving (None if disabled)
    runs = None
    users = None      # webdoc_auth.UserStore  (None when auth is disabled)
    groups = None     # webdoc_auth.GroupStore (None when auth is disabled)
    domains = None    # webdoc_domains.DomainStore (None when auth is disabled)
    projects = None   # webdoc_projects.ProjectStore (None when disabled)
    projects_lock = threading.RLock()
    sessions = None   # webdoc_auth.SessionStore
    # Document writes are serialised. The window between "may they write this?"
    # and the write itself is small but real, and an interleaved pair of PUTs can
    # land a body that no check ever approved. Writes are rare; a single lock is
    # the honest fix.
    write_lock = threading.Lock()
    login_limiter = None      # strict, per IP+ACCOUNT composite
    ip_limiter = None         # loose, per SOURCE ADDRESS
    register_limiter = None
    otp_email_limiter = None
    otp_ip_limiter = None
    api_limiter = None
    upload_limiter = None
    run_limiter = None
    mcp_call_limiter = None
    mcp_write_limiter = None
    mcp_asset_limiter = None
    mcp_delete_limiter = None
    asset_uploads = None
    otps = None               # webdoc_auth.OtpStore
    challenges = None         # webdoc_auth.ChallengeStore
    mailer = None             # webdoc_mail.Mailer
    tokens = None             # webdoc_tokens.TokenStore
    audit = webdoc_audit.NullAuditLogger()
    csp = None        # the Content-Security-Policy header value, built at start-up

    def _audit(self, event, *, actor=None, auth_method=None, token_id=None,
               resource=None, outcome="allow", detail=None):
        p = getattr(self, "principal", None)
        if actor is None and p is not None and p.authenticated:
            actor = p.username
        if auth_method is None and p is not None:
            auth_method = p.auth_method
        if token_id is None and p is not None and p.token is not None:
            token_id = p.token.id
        proj = getattr(self, "project", None)
        proj_name = proj.get("name") if isinstance(proj, dict) else None
        self.audit.log(
            event, actor=actor, auth_method=auth_method or "anonymous",
            token_id=token_id, ip=self._client_ip(), project=proj_name,
            resource=resource, outcome=outcome, detail=detail,
        )

    # ---- per-request identity ---------------------------------------------
    def _begin(self):
        """Resolve who is calling, once per request, before any routing."""
        self._select_project()
        self._extra_cookies = []
        self._asset_cache = {}
        cfg = self.config["auth"]
        self.principal = webdoc_auth.anonymous_principal(cfg)
        self.session = None
        proj = getattr(self, "project", None)
        proj_name = proj.get("name") if isinstance(proj, dict) else None
        if cfg.enabled and self.sessions is not None:
            cookies = webdoc_auth.parse_cookies(self.headers.get_all("Cookie"))
            path_now = urllib.parse.urlparse(self.path).path
            is_bg = path_now.startswith("/api/index/status") or self.headers.get("X-WebDoc-Background") == "1"
            sess_cookie = webdoc_auth.session_cookie_name(cfg.cookie_secure)
            sess_tok = cookies.get(sess_cookie) or (None if cfg.cookie_secure else cookies.get(webdoc_auth.SESSION_COOKIE))
            sess = self.sessions.get(sess_tok, touch=not is_bg)
            if sess:
                rec = self.users.get(sess["username"]) if self.users else None
                if rec and not rec.get("disabled"):
                    dom_store = getattr(self, "domains", None)
                    dom_scopes = dom_store.admin_scopes_for(rec["username"]) if dom_store else ()
                    self.principal = webdoc_auth.make_principal(cfg, rec, domain_scopes=dom_scopes)
                    self.session = sess
                else:
                    self.sessions.destroy_user(sess["username"])
        # When an anonymous visitor lands without an explicit ?project= or /docs/<src>
        # on a private default project, automatically switch to the first guest-readable
        # project (if any exists) so public projects open directly.
        if (cfg.enabled and not self.principal.authenticated and not cfg.public_read
                and not getattr(self, "_explicit_project_request", False)
                and not self._project_guest_readable(proj_name)):
            root_cfg = type(self).config
            for cand in (root_cfg.get("projects") or ()):
                if self._project_guest_readable(cand["name"]):
                    self.project = cand
                    proj_name = cand["name"]
                    self.config = dict(root_cfg, sources=cand["sources"], defaultDoc=cand.get("defaultDoc"))
                    if self.indexes is not None:
                        self.index = self.indexes.get(proj_name)
                    break
        ready = bool(self.index) and self.index.state == "ready"
        acl = self.index.access_map() if (cfg.enabled and ready) else {}
        self.gate = webdoc_access.Gate(cfg, self.principal, acl, ready=ready or not cfg.enabled, project=proj_name)

    def _select_project(self):
        cfg = type(self).config
        projects = cfg.get("projects")
        if not projects:
            self._explicit_project_request = False
            return
        url = urllib.parse.urlsplit(self.path)
        qs = urllib.parse.parse_qs(url.query)
        requested = qs.get("project", [None])[0]
        path = urllib.parse.unquote(url.path)
        match = re.match(r"/(?:docs|api/(?:tests|auto|xml|results|trash|history))/([^/]+)", path)
        if not match:
            match = re.match(r"/api/assets/(?!uploads(?:/|$))([^/]+)", path)
        source = match.group(1) if match else qs.get("source", [None])[0]
        if not source:
            # Support ?doc=<source>/<path> (POST /api/images), ?src=<source>/<path>
            # (/api/data/*, /api/snippets/*), and ?path=<source>[/<dir>] (/api/bundles/*).
            ref = qs.get("doc", [None])[0] or qs.get("src", [None])[0]
            if ref and "/" in str(ref).strip("/"):
                source = str(ref).strip("/").split("/", 1)[0]
            elif path.startswith("/api/bundles/"):
                bref = (qs.get("path") or [None])[0]
                if bref:
                    source = str(bref).strip("/").split("/", 1)[0]
        self._explicit_project_request = bool(requested or source)
        owner = next((p for p in projects if any(s["name"] == source for s in p["sources"])), None)
        project = next((p for p in projects if p["name"] == requested), None) if requested else owner or projects[0]
        if not project or (owner and project is not owner):
            raise _Refused("unknown project or source outside project")
        self.project = project
        self.config = dict(cfg, sources=project["sources"], defaultDoc=project.get("defaultDoc"))
        if self.indexes is not None:
            self.index = self.indexes.get(project["name"])

    def _client_ip(self):
        """Extract client IP safely across ALL X-Forwarded-For headers (F-07)."""
        try:
            peer = self.client_address[0]
        except Exception:
            return "?"
        cfg = self.config["auth"]
        if peer in cfg.trusted_proxies:
            raw_headers = self.headers.get_all("X-Forwarded-For") or []
            hops = []
            for hdr in raw_headers:
                for part in str(hdr).split(","):
                    h = part.strip()
                    if h and len(h) <= 64:
                        hops.append(h)
            # Walk backward from the peer-facing end, skipping trusted proxy hops.
            for hop in reversed(hops):
                if hop not in cfg.trusted_proxies:
                    return hop
            if hops:
                return hops[0]
        return peer

    # -- response helpers ---------------------------------------------------
    def _security_headers(self, override_csp=None):
        cfg = self.config["auth"]
        if not cfg.security_headers:
            return
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Cross-Origin-Opener-Policy", "same-origin")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=(), payment=(), usb=()")
        if self.config.get("servedOverHttps"):
            self.send_header("Strict-Transport-Security", "max-age=31536000")
        csp_val = override_csp if override_csp is not None else self.csp
        if csp_val:
            self.send_header("Content-Security-Policy", csp_val)

    def _emit_headers(self, status, ctype, length, extra=(), override_csp=None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store, must-revalidate")
        self._security_headers(override_csp=override_csp)
        for name, value in extra:
            self.send_header(name, value)
        for cookie in getattr(self, "_extra_cookies", ()):
            self.send_header("Set-Cookie", cookie)
        self.end_headers()

    # _send / _json return True - "a response has been sent". That makes
    # `return self._json(...)` compose inside a guard: a guard can answer the
    # request AND report that it did, in one statement. Without it a guard's
    # refusal is indistinguishable from its approval (both None) and the caller
    # carries on doing the thing it just refused.
    def _send(self, status, body, ctype="application/octet-stream", extra=(), override_csp=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self._emit_headers(status, ctype, len(body), extra, override_csp=override_csp)
        if self.command != "HEAD":
            self.wfile.write(body)
        return True

    def _json(self, status, obj, extra=(), override_csp=None):
        body = json.dumps(obj, separators=(",", ":")).encode("utf-8")
        # gzip large index payloads (the whole-graph payload is multi-MB at scale)
        # when the client accepts it - stdlib gzip, no dependency.
        if len(body) > 1400 and "gzip" in (self.headers.get("Accept-Encoding") or ""):
            body = gzip.compress(body, 5)
            self._emit_headers(status, "application/json; charset=utf-8", len(body),
                               list(extra) + [("Content-Encoding", "gzip")], override_csp=override_csp)
            if self.command != "HEAD":
                self.wfile.write(body)
            return True
        return self._send(status, body, "application/json; charset=utf-8", extra, override_csp=override_csp)

    def _send_static(self, status, body, ctype, extra=()):
        """Send bytes read off disk, gzipped when that is allowed AND worthwhile.

        Only the ENCODING changes here - the bytes the client ends up holding are
        the same bytes either way.

        Vary: Accept-Encoding goes on EVERY compressible response, compressed or
        not. A cache that stored the plain copy must not hand it to a client that
        asked for gzip, and - the half that actually breaks - must not hand the
        gzipped copy to a client that never offered gzip and will render it as
        binary soup. The response is negotiated on that header, so it has to say
        so whichever branch it took. Incompressible types (PNG, WOFF2) never
        vary, so they do not carry it.
        """
        if not gzippable(ctype):
            return self._send(status, body, ctype, extra)
        extra = list(extra) + [("Vary", "Accept-Encoding")]
        # No Accept-Encoding means "identity only", not "probably fine" - the
        # same substring test _json uses, so there is one gzip rule in this file.
        if len(body) >= GZIP_MIN_BYTES and "gzip" in (self.headers.get("Accept-Encoding") or ""):
            body = gzip.compress(body, 5)
            extra.append(("Content-Encoding", "gzip"))
        # _send measures the body it is about to write, so Content-Length is the
        # COMPRESSED length for free, and HEAD (which routes through here exactly
        # like GET) still advertises what a GET would return while writing no
        # body. Range requests are not a concern: this server has never served a
        # 206 or advertised Accept-Ranges, so there is no partial response for
        # compression to misalign.
        return self._send(status, body, ctype, extra)

    def _set_cookie(self, cookie):
        self._extra_cookies.append(cookie)

    # -- standard refusals ---------------------------------------------------
    def _deny(self, eff=None, what="document"):
        """403 with the groups that WOULD open it - the map shows a locked page
        exists, so naming its groups tells the reader who to ask, and reveals
        nothing they could not already see."""
        groups = sorted((eff or {}).get("read") or ()) if eff else []
        groups = [g for g in groups if g not in webdoc_access.UNPARSABLE]
        return self._json(403, {"error": "restricted", "what": what,
                                "requiresGroups": groups,
                                "authenticated": self.principal.authenticated,
                                "signInRequired": not self.principal.authenticated})

    def _not_found(self):
        """404 for anything hidden. A hidden document must be indistinguishable
        from one that does not exist, so this is the ONLY response it ever gets."""
        return self._json(404, {"error": "not found"})

    def _not_ready(self):
        """503 while the ACL map is unknown. Serving the document anyway would be
        the bypass; pretending it is missing would be a lie the client caches."""
        status = self.index.status() if self.index else {"state": "disabled"}
        return self._json(503, {"error": "index building", "status": status},
                          extra=[("Retry-After", "2")])

    def _acl_blocked(self):
        """True when access decisions cannot be made yet and this caller is not an
        administrator."""
        return (self.config["auth"].enabled and not self.gate.ready
                and not self.principal.admin)

    def _doc_id_for(self, src, fspath):
        """The canonical index id for a file, derived from the RESOLVED filesystem
        path rather than the URL.

        Building it from the URL was a complete bypass: `/docs/Docs/./ref/cfg.md`
        and `/docs/Docs/REF/CFG.md` both open the same file, but produce ids no
        ACL is stored under - so the lookup came back "unrestricted" and the file
        was served. relpath collapses `.` and `..`, and canonical_id fixes the
        casing against what the index actually stored.
        """
        rel = os.path.relpath(fspath, src["path"]).replace("\\", "/")
        doc_id = src["name"] + "/" + re.sub(r"\.md$", "", rel, flags=re.I)
        if self.index:
            canon = self.index.canonical_id(doc_id)
            if canon:
                return canon
        if os.path.exists(fspath):
            raise _Missing()
        return doc_id

    # -- request bodies ------------------------------------------------------
    def _read_body(self, limit):
        """-> bytes, or None if the request is unacceptable.

        Rejects chunked transfer encoding and duplicated Content-Length outright:
        this server does not decode chunked bodies, so accepting the header would
        leave undrained bytes in the socket for the next parse to pick up.
        """
        self._body_consumed = True
        if self.headers.get("Transfer-Encoding"):
            return None
        lengths = self.headers.get_all("Content-Length") or []
        if len(lengths) > 1:
            return None
        try:
            length = int(lengths[0]) if lengths else 0
        except (TypeError, ValueError):
            return None
        if length < 0:
            return None
        if length > limit:
            # Drain (and discard) what the client is still sending, up to a hard
            # cap, so the refusal actually reaches them. Answering and hanging up
            # mid-upload just gives the caller a connection reset and no reason.
            self._drain(min(length, 32 * 1024 * 1024))
            return None
        if not length:
            return b""
        data = self.rfile.read(length)
        return data if len(data) == length else None

    def _drain(self, count):
        """Discard up to `count` bytes of an unwanted body, giving up on a stall.
        Bounded by the handler socket timeout, so a client that stops sending
        halfway costs one timeout, not a permanently parked thread."""
        left = count
        try:
            while left > 0:
                chunk = self.rfile.read(min(65536, left))
                if not chunk:
                    break
                left -= len(chunk)
        except OSError:
            pass

    def _stream_body_to_file(self, fh, limit):
        """Stream exact Content-Length request body to `fh` in 64 KiB chunks.

        Returns `(bytes_written, sha256_hex)` or `(None, reason)` where reason is
        'too_large' (413) or 'invalid' (400). Never allocates the full payload in RAM.
        """
        self._body_consumed = True
        if self.headers.get("Transfer-Encoding"):
            return None, "invalid"
        lengths = self.headers.get_all("Content-Length") or []
        if len(lengths) > 1:
            return None, "invalid"
        try:
            length = int(lengths[0]) if lengths else 0
        except (TypeError, ValueError):
            return None, "invalid"
        if length < 0:
            return None, "invalid"
        if length > limit:
            self._drain(min(length, 32 * 1024 * 1024))
            return None, "too_large"
        h = hashlib.sha256()
        remaining = length
        written = 0
        while remaining > 0:
            chunk = self.rfile.read(min(65536, remaining))
            if not chunk:
                return None, "invalid"
            fh.write(chunk)
            h.update(chunk)
            written += len(chunk)
            remaining -= len(chunk)
        return written, h.hexdigest()

    def _authenticate_asset_caller(self, required_scopes, target_project=None, source_hint=None, mutating=False):
        """Authenticate an `/api/assets/*` caller via Bearer API token OR browser session.

        Returns True when authorised (updating self.principal/project/gate for Bearer tokens),
        or False after sending the exact HTTP error response.
        """
        if mutating and not self._same_origin():
            self._drain_early_body()
            self._json(403, {"error": "cross-origin request refused"})
            return False
        auth_hdr = (self.headers.get("Authorization") or "").strip()
        if auth_hdr.lower().startswith("bearer "):
            if not self._same_origin():
                self._drain_early_body()
                self._json(403, {"error": "cross-origin request refused"})
                return False
            mcp_cfg = self.config.get("mcp") or {}
            if not mcp_cfg.get("enabled"):
                self._drain_early_body()
                self._json(404, {"error": "MCP / API token endpoint is disabled"})
                return False
            cfg = self.config["auth"]
            if not cfg.enabled or self.tokens is None or self.users is None:
                self._drain_early_body()
                self._json(503, {"error": "API token authentication requires auth to be enabled"})
                return False
            raw_token = auth_hdr[7:].strip()
            token_ctx = self.tokens.verify(raw_token)
            if token_ctx is None:
                self._drain_early_body()
                self._audit("asset.auth", auth_method="mcp_token", outcome="deny", detail={"reason": "invalid_token"})
                self._json(401, {"error": "Invalid, expired, or revoked API token"},
                           [("WWW-Authenticate", 'Bearer realm="WebDocs API"')])
                return False
            user_rec = self.users.get(token_ctx.owner)
            if not user_rec or user_rec.get("disabled"):
                self._drain_early_body()
                self._audit("asset.auth", actor=token_ctx.owner, auth_method="mcp_token",
                            token_id=token_ctx.id, outcome="deny", detail={"reason": "user_disabled"})
                self._json(401, {"error": "Token owner account is unavailable"})
                return False
            if required_scopes and not any(token_ctx.has_scope(sc) for sc in required_scopes):
                self._drain_early_body()
                self._json(403, {"error": "token lacks required scope (%s)" % " or ".join(required_scopes)})
                return False
            dom_store = getattr(self, "domains", None)
            dom_scopes = dom_store.admin_scopes_for(user_rec["username"]) if dom_store else ()
            self.principal = webdoc_auth.make_principal(
                cfg, user_rec, auth_method="mcp_token", token=token_ctx, domain_scopes=dom_scopes
            )
            self.session = None
            import webdoc_mcp
            ok_p, proj_err = webdoc_mcp._select_mcp_project(self, token_ctx, target_project, source_hint)
            if not ok_p:
                self._drain_early_body()
                self._json(403, {"error": proj_err})
                return False
            return True

        # Browser session fallback.
        if mutating:
            if not self._guard_mutation():
                return False
        else:
            if not self._readable_site():
                self._deny(what="asset")
                return False
        if target_project or source_hint:
            root_cfg = type(self).config
            projects = root_cfg.get("projects") or ()
            if projects:
                owner = next((p for p in projects if any(s["name"] == source_hint for s in p["sources"])), None) if source_hint else None
                if target_project:
                    proj = next((p for p in projects if p["name"] == target_project), None)
                    if not proj or (owner and owner is not proj):
                        self._drain_early_body()
                        self._json(404, {"error": "unknown project or source outside project"})
                        return False
                elif owner is not None:
                    proj = owner
                else:
                    proj = self.project
                if proj and proj is not self.project:
                    self.project = proj
                    self.config = dict(root_cfg, sources=proj["sources"], defaultDoc=proj.get("defaultDoc"))
                    if self.indexes is not None:
                        self.index = self.indexes.get(proj["name"])
                    cfg_auth = self.config["auth"]
                    ready = bool(self.index) and self.index.state == "ready"
                    acl = self.index.access_map() if (cfg_auth.enabled and ready) else {}
                    self.gate = webdoc_access.Gate(
                        cfg_auth, self.principal, acl, ready=ready or not cfg_auth.enabled, project=proj["name"]
                    )
        return True

    def _assets_get(self, rest):
        """GET/HEAD /api/assets/<source>/<rel>[?download=1] -> metadata JSON or safe attachment download."""
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        clean = rest.strip("/")
        src_name, _, rel = clean.partition("/")
        if not src_name or not rel or src_name == "uploads":
            return self._json(400, {"error": "asset path must be '<source>/<relative-path>'"})
        if not self._authenticate_asset_caller(
            ("docs:read",), target_project=(qs.get("project") or [None])[0], source_hint=src_name, mutating=False
        ):
            return
        if self._acl_blocked():
            return self._not_ready()
        if self.principal.token is not None and not self.principal.token.allows_path(src_name + "/" + rel):
            return self._json(403, {"error": "token path restriction denies access"})
        src = self._source(src_name)
        if not src or blocked_path(src, rel):
            return self._not_found()
        fspath = safe_join(src["path"], rel)
        want_download = str((qs.get("download") or qs.get("raw") or [""])[0]).strip().lower() in ("1", "true", "yes")
        if not fspath or not os.path.isfile(fspath):
            if self.command == "HEAD" or want_download:
                return self._not_found()
            return self._json(200, {"exists": False, "path": src_name + "/" + rel})
        ext = os.path.splitext(fspath)[1].lower()
        assets_cfg = self.config.get("assets") or webdoc_assets.parse_assets_config(None)
        in_docs = (ext in ALLOWED_DOC_EXTS and ext != ".md")
        in_code = webdoc_assets.is_code_ext(ext, assets_cfg)
        if ext == ".md" or (not in_docs and not in_code):
            return self._not_found()
        if not self._asset_readable(src_name, rel):
            return self._not_found()
        if ext == ".xml" and not self._can_run_source(src_name) and want_download:
            return self._not_found()
        try:
            digest, size = webdoc_assets.sha256_file(fspath)
            mtime = int(os.path.getmtime(fspath))
        except OSError:
            return self._not_found()
        quoted_rel = "/".join(urllib.parse.quote(seg) for seg in rel.split("/"))
        asset_id = src_name + "/" + rel
        extra = [("ETag", '"%s"' % digest), ("X-WebDoc-SHA256", digest)]

        if want_download:
            # Force non-executable Content-Type + attachment disposition + sandbox CSP + nosniff
            # so browsers NEVER execute downloaded scripts, HTML, CSS, or SVG in this origin.
            is_text = in_code or ext in webdoc_assets.TEXT_SNIPPET_DATA_EXTS
            dl_ctype = "text/plain; charset=utf-8" if is_text else "application/octet-stream"
            dl_extra = extra + [("Content-Disposition", _attachment_disposition(os.path.basename(fspath)))]
            try:
                fh = open(fspath, "rb")
            except OSError:
                return self._not_found()
            try:
                self._emit_headers(200, dl_ctype, size, extra=dl_extra, override_csp=DOWNLOAD_SANDBOX_CSP)
                if self.command != "HEAD":
                    while True:
                        chunk = fh.read(65536)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
            finally:
                fh.close()
            return True

        url = ("/docs/" + urllib.parse.quote(src_name) + "/" + quoted_rel) if in_docs else None
        download_url = "/api/assets/" + urllib.parse.quote(src_name) + "/" + quoted_rel + "?download=1"
        is_snippet = webdoc_assets.is_snippet_readable_ext(ext, assets_cfg)
        snippet_url = ("/api/snippets/file?src=" + urllib.parse.quote(asset_id, safe="/")) if is_snippet else None
        out_ctype = "text/plain; charset=utf-8" if (in_code and not in_docs) else content_type(fspath)
        if self.command == "HEAD":
            return self._send(200, b"", "application/json; charset=utf-8", extra=extra)
        return self._json(200, {
            "exists": True,
            "path": asset_id,
            "size": size,
            "sha256": digest,
            "mtime": mtime,
            "contentType": out_ctype,
            "url": url,
            "downloadUrl": download_url,
            **({"snippetUrl": snippet_url} if snippet_url else {}),
            "isCode": in_code,
            **({"language": webdoc_assets.language_for_ext(ext)} if is_snippet else {}),
        }, extra=extra)

    def _snippets_get(self, rest):
        """GET /api/snippets/file?src=<source>/<rel>[&lines=1-60] -> JSON read-only script/code snippet."""
        action = rest.strip("/").split("/", 1)[0]
        if action != "file":
            return self._not_found()
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        identifier = str((qs.get("src") or [""])[0]).replace("\\", "/").strip().strip("/")
        src_name, _, rel = identifier.partition("/")
        if not src_name or not rel:
            return self._json(400, {"error": "src must be '<source>/<relative-path>'"})
        if not self._authenticate_asset_caller(
            ("docs:read",), target_project=(qs.get("project") or [None])[0], source_hint=src_name, mutating=False
        ):
            return
        if self._acl_blocked():
            return self._not_ready()
        if self.principal.token is not None and not self.principal.token.allows_path(src_name + "/" + rel):
            return self._json(403, {"error": "token path restriction denies access"})
        src = self._source(src_name)
        if not src or blocked_path(src, rel):
            return self._not_found()
        fspath = safe_join(src["path"], rel)
        if not fspath or not os.path.isfile(fspath):
            return self._not_found()
        ext = os.path.splitext(fspath)[1].lower()
        assets_cfg = self.config.get("assets") or webdoc_assets.parse_assets_config(None)
        if ext == ".md" or not webdoc_assets.is_snippet_readable_ext(ext, assets_cfg):
            return self._not_found()
        if not self._asset_readable(src_name, rel):
            return self._not_found()
        if ext == ".xml" and not self._can_run_source(src_name):
            return self._not_found()
        line_spec = (qs.get("lines") or [""])[0]
        max_code = int(assets_cfg.get("maxCodeBytes", webdoc_assets.DEFAULT_MAX_CODE_BYTES))
        data, err = webdoc_assets.read_utf8_snippet(fspath, max_code, line_spec=line_spec)
        if err:
            return self._json(err[0], {"error": err[1]}, override_csp=DOWNLOAD_SANDBOX_CSP)
        etag = '"%s:%d-%d"' % (data["sha256"], data["startLine"], data["endLine"])
        if self.headers.get("If-None-Match") == etag:
            return self._send(304, b"", "application/json; charset=utf-8",
                              extra=[("ETag", etag)], override_csp=DOWNLOAD_SANDBOX_CSP)
        quoted_rel = "/".join(urllib.parse.quote(seg) for seg in rel.split("/"))
        download_url = "/api/assets/" + urllib.parse.quote(src_name) + "/" + quoted_rel + "?download=1"
        return self._json(200, {
            "path": src_name + "/" + rel,
            "filename": os.path.basename(fspath),
            "extension": ext,
            "language": webdoc_assets.language_for_ext(ext),
            "size": data["size"],
            "sha256": data["sha256"],
            "totalLines": data["totalLines"],
            "startLine": data["startLine"],
            "endLine": data["endLine"],
            "downloadUrl": download_url,
            "content": data["content"],
        }, extra=[("ETag", etag), ("X-WebDoc-SHA256", data["sha256"])], override_csp=DOWNLOAD_SANDBOX_CSP)

    def _bundles_get(self, rest):
        """GET /api/bundles/download?path=<source>[/<folder>] -> ACL-filtered .zip skill/folder bundle."""
        action = rest.strip("/").split("/", 1)[0]
        if action != "download":
            return self._not_found()
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        raw_path = str((qs.get("path") or [""])[0]).replace("\\", "/").strip().strip("/")
        if not raw_path:
            return self._json(400, {"error": "path is required (e.g. '<source>/<folder>')"})
        src_name, _, rel_dir = raw_path.partition("/")
        rel_dir = rel_dir.strip("/")
        if not src_name:
            return self._json(400, {"error": "path must start with a source name"})
        if not self._authenticate_asset_caller(
            ("docs:read",), target_project=(qs.get("project") or [None])[0], source_hint=src_name, mutating=False
        ):
            return
        if self._acl_blocked():
            return self._not_ready()
        src = self._source(src_name)
        if not src:
            return self._not_found()
        if rel_dir and blocked_path(src, rel_dir):
            return self._not_found()
        folder_fs = safe_join(src["path"], rel_dir) if rel_dir else canonical_path(src["path"], os.path.abspath(src["path"]))
        if not folder_fs or not os.path.isdir(folder_fs):
            return self._not_found()

        cfg_auth = self.config["auth"]
        assets_cfg = self.config.get("assets") or webdoc_assets.parse_assets_config(None)
        allowed_non_md = (ALLOWED_DOC_EXTS - {".md"}) | assets_cfg.get("codeExtensionsSet", frozenset())
        max_files = int(assets_cfg.get("maxBundleFiles", webdoc_assets.DEFAULT_MAX_BUNDLE_FILES))
        max_bytes = int(assets_cfg.get("maxBundleBytes", webdoc_assets.DEFAULT_MAX_BUNDLE_BYTES))
        proj_name = self._project_name()
        token = self.principal.token
        bundle_name = os.path.basename(rel_dir) if rel_dir else src_name
        safe_root = re.sub(r"[^A-Za-z0-9._-]+", "-", bundle_name).strip("-") or "bundle"

        spool = tempfile.SpooledTemporaryFile(max_size=2 * 1024 * 1024)
        file_count = 0
        total_raw = 0
        try:
            with zipfile.ZipFile(spool, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
                for dirpath, dirnames, filenames in os.walk(folder_fs, followlinks=False):
                    dirnames.sort(key=str.lower)
                    kept_dirs = []
                    for d in dirnames:
                        if d.startswith("."):
                            continue
                        sub_fs = os.path.join(dirpath, d)
                        if os.path.islink(sub_fs):
                            continue
                        sub_rel = os.path.relpath(sub_fs, src["path"]).replace("\\", "/")
                        if blocked_path(src, sub_rel) or not safe_join(src["path"], sub_rel):
                            continue
                        kept_dirs.append(d)
                    dirnames[:] = kept_dirs

                    for fn in sorted(filenames, key=str.lower):
                        if fn.startswith("."):
                            continue
                        if fn in (self.TESTS_FILE, self.AUTO_FILE):
                            continue
                        full_fs = os.path.join(dirpath, fn)
                        if os.path.islink(full_fs) or not os.path.isfile(full_fs):
                            continue
                        src_rel = os.path.relpath(full_fs, src["path"]).replace("\\", "/")
                        if blocked_path(src, src_rel) or not safe_join(src["path"], src_rel):
                            continue
                        inner_rel = os.path.relpath(full_fs, folder_fs).replace("\\", "/")
                        ext = os.path.splitext(fn)[1].lower()
                        if ext in (".sqlite", ".sqlite-wal", ".sqlite-shm"):
                            continue

                        payload_bytes = None
                        if ext == ".md":
                            doc_id = self._doc_id_for(src, full_fs)
                            if not self.gate.can_read(doc_id):
                                continue
                            if token is not None and not token.allows_path(doc_id):
                                continue
                            try:
                                with open(full_fs, "rb") as fh:
                                    raw = fh.read()
                            except OSError:
                                continue
                            if cfg_auth.enabled:
                                text = raw.decode("utf-8-sig", "replace")
                                text = webdoc_access.neutralise_forged_notices(text)
                                text, _n = webdoc_access.redact_sections(
                                    cfg_auth, self.principal, text, doc_id=doc_id, project=proj_name
                                )
                                payload_bytes = text.encode("utf-8")
                            else:
                                payload_bytes = raw
                        else:
                            if ext not in allowed_non_md:
                                continue
                            if ext == ".xml" and not self._can_run_source(src_name):
                                continue
                            if token is not None and not token.allows_path(src_name + "/" + src_rel):
                                continue
                            if not self._asset_readable(src_name, src_rel):
                                continue

                        try:
                            fsize = len(payload_bytes) if payload_bytes is not None else os.path.getsize(full_fs)
                        except OSError:
                            continue
                        file_count += 1
                        if file_count > max_files:
                            return self._json(413, {"error": "bundle exceeds maxBundleFiles (%d files)" % max_files})
                        total_raw += fsize
                        if total_raw > max_bytes:
                            return self._json(413, {"error": "bundle exceeds maxBundleBytes (%d bytes)" % max_bytes})

                        arcname = safe_root + "/" + inner_rel
                        zi = zipfile.ZipInfo(arcname)
                        try:
                            mt = time.gmtime(os.path.getmtime(full_fs))
                            zi.date_time = (max(1980, mt.tm_year), mt.tm_mon, mt.tm_mday, mt.tm_hour, mt.tm_min, mt.tm_sec)
                        except OSError:
                            zi.date_time = (1980, 1, 1, 0, 0, 0)
                        zi.compress_type = zipfile.ZIP_DEFLATED
                        # Non-executable regular file mode (0o644) inside zip archive.
                        zi.external_attr = (0o100644 & 0xFFFF) << 16
                        if payload_bytes is not None:
                            zf.writestr(zi, payload_bytes)
                        else:
                            with open(full_fs, "rb") as src_fh, zf.open(zi, "w") as dst_fh:
                                while True:
                                    chunk = src_fh.read(65536)
                                    if not chunk:
                                        break
                                    dst_fh.write(chunk)

            if file_count == 0:
                return self._not_found()

            spool.seek(0, os.SEEK_END)
            zip_size = spool.tell()
            spool.seek(0)
            self._audit("bundle.download", resource=src_name + ("/" + rel_dir if rel_dir else ""),
                        outcome="allow", detail={"files": file_count, "rawBytes": total_raw, "zipBytes": zip_size})
            extra = [
                ("Content-Disposition", _attachment_disposition(safe_root + ".zip")),
                ("X-WebDoc-Bundle-Files", str(file_count)),
            ]
            self._emit_headers(200, "application/zip", zip_size, extra=extra, override_csp=DOWNLOAD_SANDBOX_CSP)
            if self.command != "HEAD":
                while True:
                    chunk = spool.read(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
            return True
        finally:
            spool.close()

    def _read_json(self, limit=MAX_JSON_BODY):
        raw = self._read_body(limit)
        if raw is None:
            return None
        try:
            obj = json.loads(raw.decode("utf-8") or "{}")
        except (ValueError, UnicodeDecodeError):
            return None
        return obj if isinstance(obj, dict) else None

    # -- CSRF / origin -------------------------------------------------------
    def _same_origin(self):
        """Reject a state-changing request whose Origin names a different site."""
        origins = self.headers.get_all("Origin") or []
        if len(origins) > 1:
            return False
        origin = origins[0] if origins else None
        if origin == "null":
            return False
        if not origin:
            return True                       # non-browser client, or same-origin navigation
        host = (self.headers.get("Host") or "").strip()
        return self._origin_matches_host(origin, host)

    def _csrf_ok(self):
        """Double-submit: the X-WebDoc-CSRF header must match the CSRF cookie,
        and (once signed in) the token the session was issued."""
        cfg = self.config["auth"]
        if not cfg.enabled:
            return True
        sent = self.headers.get(webdoc_auth.CSRF_HEADER)
        if not sent:
            return False
        cookies = webdoc_auth.parse_cookies(self.headers.get_all("Cookie"))
        cname = webdoc_auth.csrf_cookie_name(cfg.cookie_secure)
        cookie_token = cookies.get(cname) or ("" if cfg.cookie_secure else (cookies.get(webdoc_auth.CSRF_COOKIE) or ""))
        if not cookie_token or not hmac.compare_digest(str(sent), str(cookie_token)):
            return False
        if self.session and not hmac.compare_digest(str(sent), str(self.session["csrf"])):
            return False
        return True

    def _guard_mutation(self):
        """Every unsafe method funnels through here. -> True when it may proceed."""
        if not self._same_origin():
            self._drain_early_body()
            self._json(403, {"error": "cross-origin request refused"})
            return False
        if not self._csrf_ok():
            self._drain_early_body()
            self._json(403, {"error": "missing or invalid CSRF token", "csrf": True})
            return False
        return True

    def _index_route(self, rest):
        idx = self.index
        if idx is None:
            return self._json(503, {"error": "index disabled"})
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        first = rest.strip("/").split("/", 1)[0]
        if first == "status":
            st = idx.status()
            if not self._readable_site():
                # Boot needs state/pct to show the index-build progress bar; the
                # document count is library data and waits for a sign-in.
                st = {"state": st["state"], "pct": st["pct"], "generation": st["generation"], "version": st["version"], "docs": 0}
            elif not self.gate.unrestricted:
                # Start-page cards use this count. Hidden pages must leave no
                # trace there either; count only documents visible in this gate.
                st["docs"] = max(0, st["docs"] - sum(self.gate.is_hidden(doc_id) for doc_id in self.gate.acl)) if self.gate.ready else 0
            return self._json(200, st)
        if idx.state != "ready":
            return self._json(503, {"error": "index building", "status": idx.status()})
        # Everything below returns document data, so it is behind the sign-in wall
        # whenever one is configured.
        if not self._readable_site():
            return self._deny(what="library")
        if self._acl_blocked():
            return self._not_ready()
        gate = self.gate
        if first == "search":
            q = (qs.get("q") or [""])[0]
            limit = max(0, min(200, _as_int((qs.get("limit") or ["50"])[0], 50)))
            offset = max(0, min(10000, _as_int((qs.get("offset") or ["0"])[0], 0)))
            return self._json(200, {"results": idx.search(q, limit, offset, gate)})
        if first == "tree":
            return self._json(200, idx.tree((qs.get("path") or [""])[0], gate))
        if first == "folder":    # a folder's page: its own document, sub-folders, documents
            info = idx.folder((qs.get("path") or [""])[0], gate)
            # A folder of hidden pages answers exactly like one that does not exist.
            return self._json(200, info) if info else self._not_found()
        if first == "resolve":   # batch-resolve in-body link targets -> doc ids
            paths = (qs.get("p") or [])[:100]
            return self._json(200, {"resolved": idx.resolve((qs.get("base") or [""])[0], paths, gate)})
        if first == "graph":
            # ETag keyed on index epoch/generation + caller ACL view prevents repeated
            # full-corpus serialization & gzip on unchanged graphs.
            p_key = "%s:%s:%s:%s:%s" % (
                idx.epoch, idx.generation,
                "admin" if self.principal.admin else (self.principal.username or "anon"),
                ",".join(sorted(self.principal.groups)),
                ",".join(self.principal.scope_keys()),
            )
            etag = '"' + hashlib.sha256(p_key.encode("utf-8")).hexdigest()[:24] + '"'
            if self.headers.get("If-None-Match") == etag:
                return self._send(304, b"", "application/json; charset=utf-8", [("ETag", etag)])
            return self._json(200, idx.graph(gate), extra=[("ETag", etag)])
        if first == "coverage":
            return self._json(200, idx.coverage(gate))
        if first == "access":    # effective + declared ACL for one document
            return self._access_info((qs.get("id") or [""])[0])
        return self._json(404, {"error": "unknown index endpoint"})

    def _project_name(self):
        proj = getattr(self, "project", None)
        return proj.get("name") if isinstance(proj, dict) else None

    def _visible_group_names(self):
        """Groups safe to advertise to the current caller (never leaking hidden-only domain groups)."""
        cfg = self.config["auth"]
        groups_map = cfg.groups
        if not self._readable_site():
            return set()
        principal = getattr(self, "principal", None)
        if principal is None:
            return set() if cfg.enabled else set(groups_map.keys())
        if cfg.enabled and not principal.authenticated and not cfg.public_read:
            return {webdoc_auth.GUEST_GROUP}
        if getattr(principal, "admin", False):
            return set(groups_map.keys())
        is_scope_adm = getattr(principal, "is_admin_for_scope", None)
        vis = {
            k for k, g in groups_map.items()
            if g.get("ownerScope") is None or (callable(is_scope_adm) and is_scope_adm(g["ownerScope"]))
        }
        vis.update(getattr(principal, "groups", ()) or ())
        gate = getattr(self, "gate", None)
        if self.index and gate and gate.ready:
            vis.update(self.index.access_groups(gate))
            for did, eff in gate.acl.items():
                if not gate.is_hidden(did):
                    for g in (eff.get("read") or ()):
                        if g not in webdoc_access.UNPARSABLE:
                            vis.add(g)
        return vis

    def _project_guest_readable(self, project_name):
        """True when anonymous `guest` visitors have read access to at least one doc/domain in `project_name`."""
        cfg = self.config["auth"]
        if not cfg.enabled or cfg.public_read:
            return True
        if not project_name:
            return False
        dom_store = getattr(self, "domains", None)
        if dom_store is not None and dom_store.project_has_guest_read(project_name):
            return True
        indexes = getattr(self, "indexes", None)
        idx = indexes.get(project_name) if isinstance(indexes, dict) else (self.index if project_name == self._project_name() else None)
        if idx is not None and idx.state == "ready" and idx.has_guest_readable_doc():
            return True
        return False

    def _any_guest_readable(self):
        cfg = self.config["auth"]
        if not cfg.enabled or cfg.public_read:
            return True
        root_cfg = type(self).config
        return any(self._project_guest_readable(p["name"]) for p in (root_cfg.get("projects") or ()))

    def _project_visible_to_caller(self, proj):
        """Whether `proj` should appear in `/site.json`'s project switcher for this caller."""
        cfg = self.config["auth"]
        if not cfg.enabled or self.principal.admin:
            return True
        pname = proj["name"]
        if not self.principal.authenticated:
            return self._project_guest_readable(pname)
        proj_scope = {"type": "project", "project": pname}
        if any(webdoc_domains.scopes_overlap(s, proj_scope) for s in self.principal.domain_scopes):
            return True
        dom_store = getattr(self, "domains", None)
        if dom_store is not None:
            pol = dom_store.get_policy("project:" + pname)
            if pol and isinstance(pol.get("access"), dict) and pol["access"].get("hidden"):
                spec = webdoc_access.normalize_access(pol["access"])
                if not webdoc_access.can_read(cfg, self.principal, spec):
                    indexes = getattr(self, "indexes", None) or {}
                    idx = indexes.get(pname)
                    if not idx or idx.state != "ready":
                        return False
                    acl = idx.access_map()
                    g = webdoc_access.Gate(cfg, self.principal, acl, ready=True, project=pname)
                    c = idx._conn()
                    if not any(not g.is_hidden(r["id"]) for r in c.execute("SELECT id FROM doc")):
                        return False
        return True

    def _readable_site(self):
        """Whether this caller may see ANY document data in the active project."""
        cfg = self.config["auth"]
        if (not cfg.enabled) or self.principal.authenticated or cfg.public_read:
            return True
        return self._project_guest_readable(self._project_name())

    def _access_info(self, doc_id):
        """What the editor's access panel needs: this document's declared block,
        its effective (possibly inherited) ACL, and whether this user may change it."""
        cfg = self.config["auth"]
        if not doc_id:
            return self._json(400, {"error": "id required"})
        canon = self.index.canonical_id(doc_id) if self.index else None
        # A hidden document and a nonexistent one must answer identically, or the
        # difference between 404 and 200 becomes an oracle for enumerating hidden ids.
        if not canon or self.gate.is_hidden(canon):
            return self._not_found()
        doc_id = canon
        proj_name = self._project_name()
        eff = self.gate.eff(doc_id)
        # How many sections of THIS document are withheld from this reader. A
        # document with any is read-only for them (saving it would overwrite the
        # withheld sections), so the editor needs to know before offering an Edit
        # button that could only ever fail.
        redacted = self._redacted_count(doc_id)
        return self._json(200, {
            "id": doc_id,
            "declared": self.index.declared_access(doc_id) if self.index else None,
            "redactedSections": redacted,
            "effective": {
                "read": list(eff.get("read") or []) if eff.get("read") is not None else None,
                "write": list(eff.get("write") or []) if eff.get("write") is not None else None,
                "readUsers": list(eff.get("readUsers") or []) if eff.get("readUsers") is not None else None,
                "writeUsers": list(eff.get("writeUsers") or []) if eff.get("writeUsers") is not None else None,
                "hidden": bool(eff.get("hidden")),
                "explicit": bool(eff.get("explicit")),
                "inheritedFrom": list(eff.get("inheritedFrom") or ()),
                "domainFrom": list(eff.get("domainFrom") or ()),
            },
            "canRead": self.gate.can_read(doc_id),
            "canWrite": not self.config.get("readOnly") and self.gate.can_write(doc_id) and not (self._source(doc_id.split('/', 1)[0]) or {}).get('readOnly'),
            "canEditAccess": not self.config.get("readOnly") and webdoc_access.can_edit_acl(cfg, self.principal, doc_id=doc_id, project=proj_name),
            "knownGroups": sorted(self._visible_group_names() | set(self.index.access_groups(self.gate) if self.index else [])),
        })

    def _redacted_count(self, doc_id):
        """How many sections of one document this caller would not be served."""
        cfg = self.config["auth"]
        if not cfg.enabled or self.principal.admin:
            return 0
        source, _, rel = str(doc_id).partition("/")
        src = self._source(source)
        if not src or not rel:
            return 0
        fspath = safe_join(src["path"], rel + ".md")
        if not fspath or not os.path.isfile(fspath):
            return 0
        try:
            with open(fspath, encoding="utf-8-sig") as fh:
                text = fh.read()
        except OSError:
            return 0
        return webdoc_access.redact_sections(cfg, self.principal, text, doc_id=doc_id, project=self._project_name())[1]

    # ---- authentication API ------------------------------------------------
    def _auth_route_get(self, rest):
        cfg = self.config["auth"]
        first = rest.strip("/").split("/", 1)[0]
        if first == "me":
            return self._auth_me()
        if first == "users":
            if not (cfg.enabled and self.principal.admin):
                return self._json(403, {"error": "administrators only"})
            dom_store = getattr(self, "domains", None)
            admin_dom_map = dom_store.all_user_admin_domains() if dom_store else {}
            users_out = []
            for u in self.users.list_users():
                u["adminDomains"] = admin_dom_map.get(webdoc_auth.normalize_username(u["username"]), [])
                users_out.append(u)
            return self._json(200, {"users": users_out,
                                    "groups": [cfg.groups[k] for k in sorted(cfg.groups)]})
        if first == "tokens":
            if not cfg.enabled or self.tokens is None:
                return self._json(404, {"error": "tokens unavailable"})
            if not self.principal.authenticated:
                return self._json(401, {"error": "Sign in first."})
            owner = None if self.principal.admin else self.principal.username
            root_cfg = type(self).config
            avail_projects = [
                {
                    "name": p["name"],
                    "title": p.get("title") or p["name"],
                    "sources": [s["name"] for s in p.get("sources") or ()],
                }
                for p in (root_cfg.get("projects") or ())
                if self._project_visible_to_caller(p)
            ]
            return self._json(200, {
                "tokens": self.tokens.list_tokens(owner=owner),
                "allScopes": list(webdoc_tokens.ALL_SCOPES),
                "maxDays": cfg.max_token_days,
                "mcpEnabled": bool((self.config.get("mcp") or {}).get("enabled")),
                "projects": avail_projects,
            })
        return self._json(404, {"error": "unknown auth endpoint"})

    def _auth_me(self):
        """Identity + the CSRF token this browser must echo on every write."""
        cfg = self.config["auth"]
        csrf = self.session["csrf"] if self.session else None
        if cfg.enabled and not csrf:
            # Never reflect an arbitrary caller-provided anonymous cookie back into Set-Cookie.
            # Mint a fresh token whenever there is no active session (blocks cookie-tossing Login CSRF).
            csrf = secrets.token_urlsafe(32)
        if cfg.enabled:
            cname = webdoc_auth.csrf_cookie_name(cfg.cookie_secure)
            self._set_cookie(webdoc_auth.cookie_header(
                cname, csrf, http_only=False, secure=cfg.cookie_secure,
                max_age=cfg.session_max_hours * 3600))
        include_groups = self._readable_site()
        vis_groups = self._visible_group_names() if include_groups else None
        guest_any = self._any_guest_readable()
        return self._json(200, {
            "auth": cfg.to_json(include_groups=include_groups, visible_groups=vis_groups, guest_readable=guest_any),
            "user": self.principal.to_json() if self.principal.authenticated else None,
            "csrf": csrf,
            "canWrite": not self.config.get("readOnly") and webdoc_access.can_write(cfg, self.principal, webdoc_access.UNRESTRICTED),
            "canEditAccess": not self.config.get("readOnly") and webdoc_access.can_edit_acl(cfg, self.principal),
            "canManageAdmin": not self.config.get("readOnly") and bool(self.principal.admin or self.principal.domain_scopes),
            "needsBootstrap": False,  # administrator creation is an offline CLI step
            "mcpEnabled": bool((self.config.get("mcp") or {}).get("enabled")) and self.principal.authenticated,
        })

    def _auth_route_post(self, rest):
        cfg = self.config["auth"]
        if not cfg.enabled:
            return self._json(404, {"error": "accounts are disabled on this server"})
        parts = [p for p in rest.strip("/").split("/") if p]
        first = parts[0] if parts else ""
        second = parts[1] if len(parts) > 1 else ""
        if first == "login":
            return self._auth_login()
        if first == "logout":
            return self._auth_logout()
        if first == "otp":
            if second == "request":
                return self._auth_otp_request()
            if second == "verify":
                return self._auth_otp_verify()
            return self._json(404, {"error": "unknown auth endpoint"})
        if first == "totp":
            if second == "verify":
                return self._auth_totp_verify()
            if second == "setup":
                return self._auth_totp_setup()
            if second == "confirm":
                return self._auth_totp_confirm()
            if second == "disable":
                return self._auth_totp_disable()
            return self._json(404, {"error": "unknown auth endpoint"})
        if first == "tokens":
            return self._tokens_post()
        if first == "register":
            return self._auth_register()
        if first == "password":
            return self._auth_change_password()
        if first == "users":
            return self._auth_admin_users(parts[1:])
        return self._json(404, {"error": "unknown auth endpoint"})

    def _complete_factor1_login(self, rec, method="password"):
        """After Factor 1 (password or email OTP) passes, require TOTP 2FA if enabled/mandatory."""
        cfg = self.config["auth"]
        if cfg.totp_policy != "off" and rec.get("totpEnabled"):
            ch = self.challenges.create(rec["username"], kind="verify")
            self._audit("auth.challenge", actor=rec["username"], outcome="allow",
                        detail={"method": method, "kind": "totp_verify"})
            return self._json(200, {
                "ok": True, "totpRequired": True, "challengeToken": ch,
                "message": "Enter the 6-digit code from your authenticator app (or a recovery code).",
            })
        dom_store = getattr(self, "domains", None)
        is_dom_admin = bool(dom_store.admin_scopes_for(rec["username"])) if dom_store else False
        if cfg.totp_required_for(rec, is_domain_admin=is_dom_admin):
            secret_b32 = webdoc_auth.totp_generate_secret()
            uri = webdoc_auth.totp_uri(secret_b32, rec.get("email") or rec["username"], cfg.totp_issuer)
            ch = self.challenges.create(rec["username"], kind="enroll", pending_secret=secret_b32)
            self._audit("auth.challenge", actor=rec["username"], outcome="allow",
                        detail={"method": method, "kind": "totp_enroll"})
            return self._json(200, {
                "ok": True, "totpEnrollRequired": True, "challengeToken": ch,
                "secret": secret_b32, "otpauthUri": uri, "qr": webdoc_qr.encode_qr(uri),
                "message": "Two-factor authentication is required for your account. Scan the QR code and enter the 6-digit code.",
            })
        self._audit("auth.login", actor=rec["username"], auth_method="session", outcome="allow",
                    detail={"method": method})
        return self._start_session(rec)

    def _auth_login(self):
        cfg = self.config["auth"]
        if cfg.login_mode == "email_otp":
            return self._json(403, {"error": "Password login is disabled. Sign in with a one-time email code."})
        body = self._read_json(MAX_AUTH_BODY)
        if body is None:
            return self._json(400, {"error": "invalid request"})
        username = str(body.get("username") or "")
        password = str(body.get("password") or "")
        ip = self._client_ip()
        user_key = webdoc_auth.normalize_username(username)
        # Atomic reservation BEFORE slow scrypt/PBKDF2 (closes TOCTOU burst race),
        # keyed on IP + IP:user composite so a remote attacker cannot lock out admin from another IP.
        pair_key = "pair:%s:%s" % (ip, user_key)
        ip_key = "ip:" + ip
        wait = self.login_limiter.reserve(pair_key)
        if wait:
            return self._json(429, {"error": "Too many attempts. Try again in %d seconds." % wait,
                                    "retryAfter": wait}, extra=[("Retry-After", str(wait))])
        wait_ip = self.ip_limiter.reserve(ip_key)
        if wait_ip:
            self.login_limiter.release(pair_key, failed=False)
            return self._json(429, {"error": "Too many attempts. Try again in %d seconds." % wait_ip,
                                    "retryAfter": wait_ip}, extra=[("Retry-After", str(wait_ip))])
        try:
            rec, reason = self.users.verify(username, password)
        except Exception:
            self.login_limiter.release(pair_key, failed=True)
            self.ip_limiter.release(ip_key, failed=True)
            raise
        if not rec:
            self.login_limiter.release(pair_key, failed=True)
            self.ip_limiter.release(ip_key, failed=True)
            self._audit("auth.login", actor=user_key or None, outcome="deny", detail={"reason": reason})
            if reason == "disabled":
                return self._json(403, {"error": "That account is awaiting approval or has been disabled."})
            return self._json(401, {"error": "Incorrect username or password."})
        self.login_limiter.release(pair_key, failed=False)
        self.ip_limiter.release(ip_key, failed=False)
        self.login_limiter.reset(pair_key)
        return self._complete_factor1_login(rec, method="password")

    def _auth_otp_request(self):
        """Dispatch a one-time 8-digit sign-in code via outbound-only SMTP.

        Always answers 200 with identical wording whether or not the email exists
        so an attacker cannot enumerate accounts.
        """
        cfg = self.config["auth"]
        if cfg.login_mode == "password":
            return self._json(403, {"error": "Email code login is not enabled on this server."})
        body = self._read_json(MAX_AUTH_BODY)
        if body is None:
            return self._json(400, {"error": "invalid request"})
        email = webdoc_mail.normalize_email(body.get("email") or "")
        ok, msg = webdoc_mail.validate_email(email)
        if not ok:
            return self._json(400, {"error": msg})
        ip = self._client_ip()
        wait = self.otp_ip_limiter.hit_or_limit("otpip:" + ip)
        if wait:
            return self._json(429, {"error": "Too many code requests. Try again in %d seconds." % wait,
                                    "retryAfter": wait}, extra=[("Retry-After", str(wait))])
        wait_email = self.otp_email_limiter.hit_or_limit("otpemail:" + email)
        if wait_email:
            return self._json(429, {"error": "Too many code requests. Try again in %d seconds." % wait_email,
                                    "retryAfter": wait_email}, extra=[("Retry-After", str(wait_email))])

        generic = {"ok": True, "message": "If an account exists for that email, a sign-in code has been sent."}
        rec = self.users.get_by_email(email) if self.users else None
        if not rec or rec.get("disabled"):
            self._audit("auth.otp.request", actor=email, outcome="deny", detail={"reason": "unknown_or_disabled"})
            return self._json(200, generic)

        code, cooldown = self.otps.issue(email)
        if not code:
            # Stay silent about account existence; do not leak cooldown vs unknown.
            return self._json(200, generic)
        try:
            self.mailer.send_otp(
                email, code,
                site_title=self.config.get("siteTitle", "WebDocs"),
                expires_minutes=max(1, cfg.otp_ttl_seconds // 60),
                client_ip=ip,
            )
            self._audit("auth.otp.request", actor=rec["username"], outcome="allow")
        except Exception as exc:
            self.otps.clear(email)
            print("  ! OTP email send failed:", exc)
            self._audit("auth.otp.request", actor=rec["username"], outcome="error")
            return self._json(503, {"error": "Could not send sign-in code right now. Contact an administrator."})
        return self._json(200, generic)

    def _auth_otp_verify(self):
        """Verify an 8-digit one-time email code and proceed to TOTP or session."""
        cfg = self.config["auth"]
        if cfg.login_mode == "password":
            return self._json(403, {"error": "Email code login is not enabled on this server."})
        body = self._read_json(MAX_AUTH_BODY)
        if body is None:
            return self._json(400, {"error": "invalid request"})
        email = webdoc_mail.normalize_email(body.get("email") or "")
        code = str(body.get("code") or "")
        ip = self._client_ip()
        pair_key = "otpv:%s:%s" % (ip, email)
        wait = self.login_limiter.retry_after(pair_key) or self.ip_limiter.retry_after("ip:" + ip)
        if wait:
            return self._json(429, {"error": "Too many attempts. Try again in %d seconds." % wait,
                                    "retryAfter": wait}, extra=[("Retry-After", str(wait))])
        if not self.otps.verify(email, code):
            self.login_limiter.fail(pair_key)
            self.ip_limiter.fail("ip:" + ip)
            self._audit("auth.otp.verify", actor=email, outcome="deny")
            return self._json(401, {"error": "Invalid or expired sign-in code."})
        rec = self.users.get_by_email(email)
        if not rec or rec.get("disabled"):
            self._audit("auth.otp.verify", actor=email, outcome="deny", detail={"reason": "disabled"})
            return self._json(403, {"error": "That account is awaiting approval or has been disabled."})
        self.login_limiter.reset(pair_key)
        return self._complete_factor1_login(rec, method="email_otp")

    def _auth_totp_verify(self):
        """Complete Step 2 of login: verify TOTP / recovery code or mandatory enrollment."""
        cfg = self.config["auth"]
        body = self._read_json(MAX_AUTH_BODY)
        if body is None:
            return self._json(400, {"error": "invalid request"})
        ch_token = str(body.get("challengeToken") or "")
        code = str(body.get("code") or "")
        ip = self._client_ip()
        wait = self.ip_limiter.retry_after("totp:" + ip)
        if wait:
            return self._json(429, {"error": "Too many attempts. Try again in %d seconds." % wait,
                                    "retryAfter": wait}, extra=[("Retry-After", str(wait))])
        ch = self.challenges.get(ch_token)
        if not ch:
            self.ip_limiter.fail("totp:" + ip)
            return self._json(401, {"error": "Sign-in challenge expired. Please sign in again."})
        rec = self.users.get(ch["username"])
        if not rec or rec.get("disabled"):
            self.challenges.destroy(ch_token)
            return self._json(403, {"error": "Account is unavailable."})

        if ch["kind"] == "enroll":
            secret_b32 = ch.get("pending_secret") or ""
            ok, matched_step = webdoc_auth.totp_verify(secret_b32, code)
            if not ok:
                self.ip_limiter.fail("totp:" + ip)
                left = self.challenges.consume_failure(ch_token)
                self._audit("auth.totp.enroll", actor=rec["username"], outcome="deny")
                msg = "Invalid authenticator code." if left else "Too many invalid codes. Sign in again."
                return self._json(401, {"error": msg})
            recovery = webdoc_auth.generate_recovery_codes(8)
            self.users.enable_totp(rec["username"], secret_b32, recovery, last_step=matched_step)
            self.challenges.destroy(ch_token)
            self._audit("auth.totp.enroll", actor=rec["username"], outcome="allow")
            return self._start_session(self.users.get(rec["username"]), extra_body={"recoveryCodes": recovery})

        ok, used = self.users.verify_totp_or_recovery(rec["username"], code)
        if not ok:
            self.ip_limiter.fail("totp:" + ip)
            left = self.challenges.consume_failure(ch_token)
            self._audit("auth.totp.verify", actor=rec["username"], outcome="deny")
            msg = "Invalid authenticator or recovery code." if left else "Too many invalid codes. Sign in again."
            return self._json(401, {"error": msg})
        self.challenges.destroy(ch_token)
        self._audit("auth.totp.verify", actor=rec["username"], outcome="allow", detail={"used": used})
        return self._start_session(self.users.get(rec["username"]))

    def _auth_totp_setup(self):
        """Start TOTP 2FA enrollment for the signed-in user (returns local QR matrix)."""
        cfg = self.config["auth"]
        if cfg.totp_policy == "off":
            return self._json(403, {"error": "Two-factor authentication is disabled on this server."})
        if not self.principal.authenticated:
            return self._json(401, {"error": "Sign in first."})
        rec = self.users.get(self.principal.username)
        if not rec:
            return self._json(404, {"error": "No such account."})
        secret_b32 = webdoc_auth.totp_generate_secret()
        uri = webdoc_auth.totp_uri(secret_b32, rec.get("email") or rec["username"], cfg.totp_issuer)
        return self._json(200, {
            "ok": True,
            "secret": secret_b32,
            "otpauthUri": uri,
            "qr": webdoc_qr.encode_qr(uri),
        })

    def _auth_totp_confirm(self):
        cfg = self.config["auth"]
        if cfg.totp_policy == "off":
            return self._json(403, {"error": "Two-factor authentication is disabled on this server."})
        if not self.principal.authenticated:
            return self._json(401, {"error": "Sign in first."})
        body = self._read_json(MAX_AUTH_BODY)
        if body is None:
            return self._json(400, {"error": "invalid request"})
        secret_b32 = str(body.get("secret") or "").strip().upper()
        code = str(body.get("code") or "")
        if not re.fullmatch(r"[A-Z2-7]{16,64}", secret_b32):
            return self._json(400, {"error": "invalid TOTP secret"})
        ok, matched_step = webdoc_auth.totp_verify(secret_b32, code)
        if not ok:
            return self._json(400, {"error": "That 6-digit code did not match. Check your device clock and try again."})
        recovery = webdoc_auth.generate_recovery_codes(8)
        self.users.enable_totp(self.principal.username, secret_b32, recovery, last_step=matched_step)
        self._audit("auth.totp.enable", actor=self.principal.username, outcome="allow")
        return self._json(200, {"ok": True, "recoveryCodes": recovery})

    def _auth_totp_disable(self):
        cfg = self.config["auth"]
        if not self.principal.authenticated:
            return self._json(401, {"error": "Sign in first."})
        rec = self.users.get(self.principal.username)
        if not rec:
            return self._json(404, {"error": "No such account."})
        dom_store = getattr(self, "domains", None)
        is_dom_admin = bool(dom_store.admin_scopes_for(rec["username"])) if dom_store else False
        if cfg.totp_required_for(rec, is_domain_admin=is_dom_admin):
            return self._json(403, {"error": "Two-factor authentication is mandatory for your account."})
        body = self._read_json(MAX_AUTH_BODY)
        if body is None:
            return self._json(400, {"error": "invalid request"})
        ok, _used = self.users.verify_totp_or_recovery(self.principal.username, str(body.get("code") or ""))
        if not ok:
            return self._json(403, {"error": "Enter a valid authenticator or recovery code to disable 2FA."})
        self.users.disable_totp(self.principal.username)
        self._audit("auth.totp.disable", actor=self.principal.username, outcome="allow")
        return self._json(200, {"ok": True})

    def _start_session(self, rec, extra_body=None):
        """Issue a brand-new session (and CSRF token) using __Host- cookies on HTTPS."""
        cfg = self.config["auth"]
        sname = webdoc_auth.session_cookie_name(cfg.cookie_secure)
        cname = webdoc_auth.csrf_cookie_name(cfg.cookie_secure)
        cookies = webdoc_auth.parse_cookies(self.headers.get_all("Cookie"))
        old = cookies.get(sname) or cookies.get(webdoc_auth.SESSION_COOKIE)
        if old:
            self.sessions.destroy(old)
        token, csrf = self.sessions.create(rec["username"])
        self.users.touch_login(rec["username"])
        self._set_cookie(webdoc_auth.cookie_header(
            sname, token, http_only=True, secure=cfg.cookie_secure,
            max_age=cfg.session_max_hours * 3600))
        self._set_cookie(webdoc_auth.cookie_header(
            cname, csrf, http_only=False, secure=cfg.cookie_secure,
            max_age=cfg.session_max_hours * 3600))
        dom_store = getattr(self, "domains", None)
        dom_scopes = dom_store.admin_scopes_for(rec["username"]) if dom_store else ()
        principal = webdoc_auth.make_principal(cfg, rec, domain_scopes=dom_scopes)
        payload = {"ok": True, "user": principal.to_json(), "csrf": csrf}
        if extra_body:
            payload.update(extra_body)
        return self._json(200, payload)

    def _auth_logout(self):
        cfg = self.config["auth"]
        sname = webdoc_auth.session_cookie_name(cfg.cookie_secure)
        cname = webdoc_auth.csrf_cookie_name(cfg.cookie_secure)
        cookies = webdoc_auth.parse_cookies(self.headers.get_all("Cookie"))
        token = cookies.get(sname) or cookies.get(webdoc_auth.SESSION_COOKIE)
        if token:
            self.sessions.destroy(token)
        self._set_cookie(webdoc_auth.clear_cookie_header(sname, secure=cfg.cookie_secure))
        self._set_cookie(webdoc_auth.clear_cookie_header(cname, secure=cfg.cookie_secure, http_only=False))
        self._audit("auth.logout", outcome="allow")
        return self._json(200, {"ok": True})

    def _auth_change_password(self):
        cfg = self.config["auth"]
        if not self.principal.authenticated:
            return self._json(401, {"error": "Sign in first."})
        body = self._read_json(MAX_AUTH_BODY)
        if body is None:
            return self._json(400, {"error": "invalid request"})
        current = str(body.get("currentPassword") or "")
        new = str(body.get("newPassword") or "")
        ip = self._client_ip()
        pw_key = "pw:%s:%s" % (ip, webdoc_auth.normalize_username(self.principal.username))
        wait = self.login_limiter.reserve(pw_key)
        if wait:
            return self._json(429, {"error": "Too many attempts. Try again in %d seconds." % wait})
        rec, _reason = self.users.verify(self.principal.username, current)
        if not rec:
            self.login_limiter.release(pw_key, failed=True)
            self._audit("auth.password.change", outcome="deny")
            return self._json(403, {"error": "Your current password is not correct."})
        self.login_limiter.release(pw_key, failed=False)
        self.login_limiter.reset(pw_key)
        ok, msg = webdoc_auth.validate_password(new, cfg.password_min_length)
        if not ok:
            return self._json(400, {"error": msg})
        self.users.set_password(self.principal.username, new)
        self.sessions.destroy_user(self.principal.username)
        self._audit("auth.password.change", outcome="allow")
        return self._start_session(self.users.get(self.principal.username))

    # -- administration ------------------------------------------------------
    def _auth_admin_users(self, parts):
        cfg = self.config["auth"]
        if not self.principal.admin:
            return self._json(403, {"error": "administrators only"})
        action = parts[0] if parts else ""
        body = self._read_json(MAX_AUTH_BODY)
        if body is None:
            return self._json(400, {"error": "invalid request"})
        target = str(body.get("username") or "").strip()
        if not target:
            return self._json(400, {"error": "username required"})
        rec = self.users.get(target)
        if action == "create":
            email = str(body.get("email") or "").strip()
            password = str(body.get("password") or "")
            if cfg.login_mode == "email_otp" and not password:
                ok, msg = webdoc_mail.validate_email(email)
                if not ok:
                    return self._json(400, {"error": msg})
                password = None
            else:
                ok, msg = webdoc_auth.validate_password(password, cfg.password_min_length)
                if not ok:
                    return self._json(400, {"error": msg})
            created, err = self.users.create(
                target, password, body.get("displayName"),
                groups=self._clean_groups(body.get("groups")), admin=bool(body.get("admin")),
                disabled=bool(body.get("disabled")), email=email or None)
            if err:
                return self._json(409, {"error": err})
            self._audit("admin.user.create", resource=created["username"], outcome="allow",
                        detail={"admin": created["admin"], "email": created.get("email")})
            return self._json(201, {"ok": True, "user": webdoc_auth.public_user(created)})
        if not rec:
            return self._json(404, {"error": "No such account."})
        if action == "update":
            self._guard_last_admin(rec, body)
            if "email" in body:
                _, emsg = self.users.set_email(target, body.get("email"))
                if emsg:
                    return self._json(400, {"error": emsg})
            if "groups" in body:
                self.users.set_groups(target, self._clean_groups(body.get("groups")))
            if "admin" in body:
                self.users.set_admin(target, bool(body.get("admin")))
            if "disabled" in body:
                self.users.set_disabled(target, bool(body.get("disabled")))
                if body.get("disabled") and self.tokens is not None:
                    self.tokens.revoke_user(target)
            if "displayName" in body:
                self.users.set_display_name(target, body.get("displayName"))
            self.sessions.destroy_user(target)
            self._audit("admin.user.update", resource=target, outcome="allow")
            return self._json(200, {"ok": True, "user": webdoc_auth.public_user(self.users.get(target))})
        if action == "reset-password":
            password = str(body.get("password") or "")
            ok, msg = webdoc_auth.validate_password(password, cfg.password_min_length)
            if not ok:
                return self._json(400, {"error": msg})
            self.users.set_password(target, password)
            self.sessions.destroy_user(target)
            self._audit("admin.user.reset_password", resource=target, outcome="allow")
            return self._json(200, {"ok": True})
        if action == "reset-totp":
            self.users.disable_totp(target)
            self.sessions.destroy_user(target)
            self._audit("admin.user.reset_totp", resource=target, outcome="allow")
            return self._json(200, {"ok": True})
        if action == "delete":
            if webdoc_auth.normalize_username(target) == webdoc_auth.normalize_username(self.principal.username):
                return self._json(400, {"error": "You cannot delete the account you are signed in as."})
            was_admin = bool(rec.get("admin")) or cfg.is_admin_groups(rec.get("groups") or ())
            if was_admin and self.users.admin_count(cfg.admin_groups) <= 1:
                return self._json(400, {"error": "That is the last administrator."})
            self.users.delete(target)
            if getattr(self, "domains", None) is not None:
                self.domains.remove_user_from_all_admins(target)
            self.sessions.destroy_user(target)
            if self.tokens is not None:
                self.tokens.revoke_user(target)
            self._audit("admin.user.delete", resource=target, outcome="allow")
            return self._json(200, {"ok": True})
        return self._json(404, {"error": "unknown action"})

    def _guard_last_admin(self, rec, body):
        """Refuse an edit that would leave the server with no usable administrator -
        a lockout nobody can undo without hand-editing the account file."""
        cfg = self.config["auth"]
        was_admin = bool(rec.get("admin")) or cfg.is_admin_groups(rec.get("groups") or ())
        # Losing the flag, being disabled, OR being removed from every admin group
        # all end administrator rights, so all three count as "removing".
        losing_groups = ("groups" in body and was_admin
                         and not cfg.is_admin_groups(self._clean_groups(body.get("groups")))
                         and not (body.get("admin", rec.get("admin"))))
        removing = (("admin" in body and not body.get("admin")) or
                    ("disabled" in body and body.get("disabled")) or losing_groups)
        if was_admin and removing and self.users.admin_count(cfg.admin_groups) <= 1:
            raise _ValidationError("That is the last administrator; promote another account first.")

    def _clean_groups(self, raw):
        """Only groups declared in config.json may be assigned - otherwise an admin
        typo silently creates a group nothing grants and the user loses access."""
        cfg = self.config["auth"]
        if not isinstance(raw, list):
            return []
        known = set(cfg.known_groups())
        return [g for g in webdoc_auth.normalize_groups(raw) if g in known]

    @staticmethod
    def _parse_single_byte_range(header_val, size):
        """Parse RFC 9110 single byte Range header -> (start, end) | 'unsatisfiable' | 'fallback'."""
        raw = str(header_val or "").strip()
        if not raw.lower().startswith("bytes="):
            return "fallback"
        spec = raw[6:].strip()
        if not spec or "," in spec:
            return "fallback"
        start_s, sep, end_s = spec.partition("-")
        if not sep:
            return "fallback"
        start_s, end_s = start_s.strip(), end_s.strip()
        try:
            if not start_s:
                if not end_s:
                    return "fallback"
                suffix = int(end_s)
                if suffix <= 0 or size <= 0:
                    return "unsatisfiable"
                start = max(0, size - suffix)
                end = size - 1
            else:
                start = int(start_s)
                end = (size - 1) if not end_s else min(int(end_s), size - 1)
                if start < 0 or start >= size or end < start:
                    return "unsatisfiable"
        except ValueError:
            return "fallback"
        return (start, end)

    def _file(self, fspath, sandbox=False):
        ctype = content_type(fspath)
        override_csp = SANDBOXED_ASSET_CSP if sandbox else None
        try:
            size = os.path.getsize(fspath)
        except OSError:
            return self._json(404, {"error": "not found"})
        # Binary (non-gzippable) assets advertise Accept-Ranges: bytes and serve
        # RFC 9110 single-range 206 Partial Content for audio/3D seeking and streaming.
        if not gzippable(ctype):
            range_hdr = self.headers.get("Range")
            if range_hdr:
                parsed = self._parse_single_byte_range(range_hdr, size)
                if parsed == "unsatisfiable":
                    self._emit_headers(
                        416, "text/plain; charset=utf-8", 0,
                        extra=[("Content-Range", f"bytes */{size}"), ("Accept-Ranges", "bytes")],
                        override_csp=override_csp,
                    )
                    return True
                if isinstance(parsed, tuple):
                    start, end = parsed
                    length = end - start + 1
                    try:
                        fh = open(fspath, "rb")
                    except OSError:
                        return self._json(404, {"error": "not found"})
                    try:
                        fh.seek(start)
                        self._emit_headers(
                            206, ctype, length,
                            extra=[
                                ("Content-Range", f"bytes {start}-{end}/{size}"),
                                ("Accept-Ranges", "bytes"),
                            ],
                            override_csp=override_csp,
                        )
                        if self.command != "HEAD":
                            remaining = length
                            while remaining > 0:
                                chunk = fh.read(min(65536, remaining))
                                if not chunk:
                                    break
                                self.wfile.write(chunk)
                                remaining -= len(chunk)
                    finally:
                        fh.close()
                    return True
            if size > STREAM_THRESHOLD_BYTES:
                try:
                    fh = open(fspath, "rb")
                except OSError:
                    return self._json(404, {"error": "not found"})
                try:
                    self._emit_headers(
                        200, ctype, size,
                        extra=[("Accept-Ranges", "bytes")],
                        override_csp=override_csp,
                    )
                    if self.command != "HEAD":
                        while True:
                            chunk = fh.read(65536)
                            if not chunk:
                                break
                            self.wfile.write(chunk)
                finally:
                    fh.close()
                return True
            try:
                with open(fspath, "rb") as fh:
                    data = fh.read()
            except OSError:
                return self._json(404, {"error": "not found"})
            self._emit_headers(
                200, ctype, len(data),
                extra=[("Accept-Ranges", "bytes")],
                override_csp=override_csp,
            )
            if self.command != "HEAD":
                self.wfile.write(data)
            return True
        try:
            with open(fspath, "rb") as fh:
                data = fh.read()
        except OSError:
            return self._json(404, {"error": "not found"})
        if ctype.startswith("text/html"):
            data = data.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
        if sandbox:
            extra = [("Vary", "Accept-Encoding")]
            if len(data) >= GZIP_MIN_BYTES and "gzip" in (self.headers.get("Accept-Encoding") or ""):
                data = gzip.compress(data, 5)
                extra.append(("Content-Encoding", "gzip"))
            self._emit_headers(200, ctype, len(data), extra=extra, override_csp=override_csp)
            if self.command != "HEAD":
                self.wfile.write(data)
            return True
        self._send_static(200, data, ctype)

    def _source(self, name):
        for s in self.config["sources"]:
            if s["name"] == name:
                return s
        return None

    def _listing(self, name, rel, fsdir):
        try:
            names = sorted(os.listdir(fsdir), key=str.lower)
        except OSError:
            return self._json(404, {"error": "not found"})
        filtering = not self.gate.unrestricted
        entries = []
        for n in names:
            if n.startswith("."):
                continue
            fp = os.path.join(fsdir, n)
            is_dir = os.path.isdir(fp)
            rel_child = (rel + "/" + n).strip("/")
            if blocked_path(self._source(name), rel_child) or not safe_join(self._source(name)["path"], rel_child):
                continue
            if filtering and not self._listing_visible(name, rel_child, is_dir):
                continue
            url = "/docs/" + name + "/" + urllib.parse.quote(rel_child)
            if is_dir:
                url += "/"
            entries.append({"name": n, "type": "dir" if is_dir else "file", "url": url})
        if filtering and names and not entries:
            return self._not_found()
        self._json(200, {"type": "dir", "source": name, "path": rel, "entries": entries})

    def _listing_visible(self, source, rel_child, is_dir):
        """Whether one directory-listing entry may be named to this caller.

        The listing is a second way to discover what exists, so it applies the same
        rule as the tree: a hidden document is omitted, and a folder that contains
        nothing but hidden documents is omitted with it.
        """
        base = source + "/" + rel_child
        if is_dir:
            if not self.index:
                return True
            # Exactly the rule the drawer's tree uses, so the two never disagree:
            # a folder is worth naming only if something inside it is visible.
            level = self.index.tree(base, self.gate)
            return bool(level["docs"] or level["folders"])
        if rel_child.lower().endswith(".md"):
            return not self.gate.is_hidden(base[:-3])
        return self._asset_readable(source, rel_child)

    def _asset_readable(self, source, rel_child):
        """Whether a non-Markdown file (an image, an XML report) may be served.

        Hardened multi-layer policy:
        1. Enforce site readability and direct domain policy (Project->Source->Folder)
           so assets in empty/doc-less private domains are never exposed.
        2. Determine the asset's nearest ancestor folder holding documents.
        3. If the asset has unrestricted (`public_body`) referrers:
           - Inside a restricted-only folder, cross-folder referrers are ignored
             (prevents F-01 cross-folder referrer hijacking).
           - Otherwise any readable referrer grants access.
        4. If the asset is referenced ONLY inside restricted <!--access start--> sections,
           require read permission on BOTH the owning document and every enclosing section
           spec (prevents leaking restricted-section images in public folders).
        5. Otherwise (unreferenced file), require domain read access and `all_readable`
           across the nearest document-bearing folder (and explicit guest read if anonymous).
        """
        if blocked_path(self._source(source), rel_child):
            return False
        if self.gate.unrestricted:
            return True
        if not self._readable_site():
            return False
        cfg = self.config["auth"]
        asset_path = source + "/" + rel_child
        proj_name = self._project_name()

        dom_eff = None
        dom_store = getattr(self, "domains", None)
        if dom_store is not None:
            pmap = dom_store.policies_map()
            dom_eff = webdoc_domains.cascade_domain_access(
                pmap, webdoc_domains.ancestor_keys_for_doc(proj_name, asset_path)
            )

        if not self.index:
            if dom_eff is not None:
                return webdoc_access.can_read(cfg, self.principal, dom_eff)
            return self._readable_site()

        folder = asset_path.rsplit("/", 1)[0]

        # Inspect nearest document-bearing folder (memoised per request).
        if folder not in self._asset_cache:
            probe = folder
            siblings = []
            while True:
                siblings = self.index.docs_in_folder(probe)
                if siblings or "/" not in probe:
                    break
                probe = probe.rsplit("/", 1)[0]
            any_readable = (not siblings and self._readable_site()) or any(self.gate.can_read(d) for d in siblings)
            all_readable = self._readable_site() if not siblings else all(self.gate.can_read(d) for d in siblings)
            self._asset_cache[folder] = (probe, bool(siblings), any_readable, all_readable)

        anchor_folder, has_siblings, any_readable, all_readable = self._asset_cache[folder]
        referrers = self.index.asset_referrers(asset_path)
        if referrers:
            if has_siblings and not any_readable:
                # Asset lives inside a restricted-only folder: only accept referrers
                # inside the SAME restricted folder subtree (never cross-folder links).
                prefix_lc = anchor_folder.lower() + "/"
                scoped = [d for d in referrers if d.lower().startswith(prefix_lc)]
                if any(self.gate.can_read(d) for d in scoped):
                    return True
            elif any(self.gate.can_read(d) for d in referrers):
                return True
            # Public referrers exist but none are readable by this caller: check whether
            # they are allowed via a restricted section referrer before denying.
            sec_fn = getattr(self.index, "section_asset_specs", None)
            sec_refs = sec_fn(asset_path) if callable(sec_fn) else []
            if sec_refs:
                for doc_id, specs in sec_refs:
                    if self.gate.can_read(doc_id) and all(
                        webdoc_access.can_see_section(cfg, self.principal, sp) for sp in specs
                    ):
                        return True
            return False

        sec_fn = getattr(self.index, "section_asset_specs", None)
        sec_refs = sec_fn(asset_path) if callable(sec_fn) else []
        if sec_refs:
            for doc_id, specs in sec_refs:
                if self.gate.can_read(doc_id) and all(
                    webdoc_access.can_see_section(cfg, self.principal, sp) for sp in specs
                ):
                    return True
            return False

        if dom_eff is not None and not webdoc_access.can_read(cfg, self.principal, dom_eff):
            return False
        if not self.principal.authenticated and not cfg.public_read:
            if has_siblings:
                return all_readable
            return bool(dom_eff is not None and webdoc_access.can_read(cfg, self.principal, dom_eff))
        return all_readable

    def _res_url(self, s):
        """Resolve a source's automated-results reference to a fetchable URL. A
        relative path is served from the source mount; an absolute URL passes
        through; falling back to a site-wide `testResults` if the source has none."""
        tr = s.get("testResults") or self.config.get("testResults")
        if not tr:
            return None
        if tr.startswith("/") or "://" in tr:
            return tr
        return "/api/results/" + s["name"]

    def _results_get(self, name):
        src = self._source(name)
        if not src or not self._readable_site():
            return self._not_found()
        if self._acl_blocked():
            return self._not_ready()
        rel = src.get("testResults") or self.config.get("testResults")
        if not isinstance(rel, str) or rel.startswith("/") or "://" in rel:
            return self._not_found()
        # Only the exact configured feed may use a dot filename through this
        # API. Dot directories and excluded components remain inaccessible.
        parent, leaf = os.path.split(rel.replace("\\", "/"))
        from fnmatch import fnmatchcase
        excluded = any(fnmatchcase(leaf.lower(), str(p).lower()) for p in src.get('excludeDirectories', []))
        if not leaf or blocked_path(src, parent) or excluded:
            return self._not_found()
        path = safe_join(src["path"], rel)
        if not path or not os.path.isfile(path):
            return self._not_found()
        if self._can_run_source(name):
            return self._file(path)
        return self._reader_xml(path, name)

    def _brand_public(self):
        b = self.config.get("brand") or {}
        has_logo = bool(b.get("logoFile") and _read_brand_asset(b.get("logoFile"))[0])
        has_favicon = bool(b.get("faviconFile") and _read_brand_asset(b.get("faviconFile"), allow_ico=True)[0])
        return {
            "logoUrl": "/brand/logo" if has_logo else None,
            "logoAlt": b.get("logoAlt") or self.config.get("siteTitle") or "WebDocs",
            "tagline": b.get("tagline") or "",
            "hasCss": bool(b.get("css")),
            "hasFavicon": has_favicon,
        }

    def _site_json(self):
        cfg = self.config
        readable = self._readable_site()
        guest_any = self._any_guest_readable()
        brand_pub = self._brand_public()
        if not readable:
            # F-06: On a private site before sign-in, expose ONLY the minimal policy
            # needed to render the sign-in screen - never internal projects, sources,
            # component IDs, plugin lists, or access group names.
            return self._json(200, {
                "readOnly": bool(cfg.get("readOnly", False)),
                "siteTitle": cfg["siteTitle"],
                "brand": brand_pub,
                "defaultDoc": None,
                "legacy": cfg.get("legacy", False),
                "project": None,
                "projects": [],
                "theme": cfg["theme"],
                "plugins": [],
                "auth": cfg["auth"].to_json(include_groups=False, guest_readable=guest_any),
                "sources": [],
            })
        include_groups = self._readable_site()
        vis_groups = self._visible_group_names() if include_groups else None
        vis_projects = [
            p for p in (cfg.get("projects") or ())
            if self._project_visible_to_caller(p)
        ]
        self._json(200, {
            "readOnly": bool(cfg.get("readOnly", False)),
            "siteTitle": cfg["siteTitle"],
            "brand": brand_pub,
            "defaultDoc": cfg["defaultDoc"],
            "legacy": cfg.get("legacy", False),
            "project": getattr(self, "project", {}).get("name"),
            "projects": [{"name": p["name"], "title": p["title"],
                          "description": p.get("description"), "defaultDoc": p.get("defaultDoc"),
                          "sources": [s["name"] for s in p["sources"]]} for p in vis_projects],
            "theme": cfg["theme"],
            "plugins": cfg.get("plugins", []),
            "auth": cfg["auth"].to_json(include_groups=include_groups, visible_groups=vis_groups, guest_readable=guest_any),
            "sources": [
                {"name": s["name"], "url": "/docs/" + s["name"] + "/",
                 "component": s["component"], "testResults": self._res_url(s)}
                for s in cfg["sources"]
            ],
        })

    # -- routing ------------------------------------------------------------
    def do_GET(self):
        self._dispatch(self.route)

    def do_HEAD(self):
        self._dispatch(self.route)

    def do_POST(self):
        self._dispatch(self._post)

    def _dispatch(self, fn):
        """Every verb enters here: resolve the caller once, run the route, and turn
        a policy refusal into a clean 400 instead of a stack trace."""
        if self.config.get("readOnly") and self.command not in ("GET", "HEAD"):
            req_path = urllib.parse.unquote(urllib.parse.urlparse(self.path).path)
            auth_cfg = self.config.get("auth")
            allow_ro_auth = (
                self.command == "POST"
                and bool(auth_cfg and auth_cfg.enabled)
                and req_path in self._READONLY_AUTH_POSTS
            )
            if not allow_ro_auth:
                return self._json(405, {"error": "read-only"}, [("Allow", "GET, HEAD")])
        try:
            self._begin()
        except _Refused:
            return self._json(404, {"error": "request failed"})
        except Exception:
            return self._json(500, {"error": "service unavailable"})
        try:
            fn()
        except _Missing:
            self._not_found()
        except _ValidationError as exc:
            self._json(400, {"error": str(exc)})
        except _Refused:
            self._json(400, {"error": "request refused"})
        except Exception as exc:
            print("  ! request failed:", exc)
            self._json(500, {"error": "request failed"})

    def _run_described(self, source, write=False):
        if not self.index or self.index.state != "ready":
            raise ValueError("test index is not ready")
        tests = self.index.coverage(self.gate)["tests"]
        return {t["id"]: t for t in tests if t["docId"].split("/", 1)[0] == source
                and (not write or self.gate.can_write(t["docId"]))}

    def _can_run_source(self, source):
        if self.config.get("readOnly") or self.runs is None or source not in self.runs.specs:
            return False
        described = self._run_described(source)
        configured = self.runs.specs[source]['cases']
        return self._may_run(source, list(configured), described)

    def _may_run(self, source, ids, described=None):
        if not self._can_write_source(source):
            return False
        described = described if described is not None else self._run_described(source)
        return all(tid in described and self.gate.can_write(described[tid]["docId"]) for tid in ids)


    def _runs_get(self, path):
        if not self._readable_site(): return self._deny(what="test runs")
        try:
            if self.runs is None: raise ValueError("test running unavailable")
            if path == "/api/runs":
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                source = qs.get("source", [""])[0]
                if not self._source(source): raise ValueError("unknown source")
                described = self._run_described(source)
                catalog = self.runs.catalog(source, described)
                for tid, item in catalog.items():
                    if not self._may_run(source, [tid], described):
                        for key in list(item):
                            if key not in ("automated", "runnable", "result", "lastRun", "duration", "startedBy"):
                                del item[key]
                    item["runnable"] = item["runnable"] and self._can_write_source(source) and self.gate.can_write(described[tid]["docId"])
                return self._json(200, {"cases": catalog})
            rid = path[len("/api/runs/"):]
            if not re.fullmatch(r"[a-f0-9]{32}", rid): raise KeyError("unknown run")
            rec = self.runs.status(rid)
            if not self._source(rec['source']): return self._not_found()
            described = self._run_described(rec["source"])
            # Output may mention any selected case: refuse the whole status if one is hidden.
            if any(tid not in described for tid in rec["ids"]): return self._not_found()
            if not self._may_run(rec["source"], rec["ids"], described):
                rec = {k: rec[k] for k in ("id", "source", "ids", "state", "duration", "startedBy") if k in rec}
            return self._json(200, rec)
        except KeyError: return self._not_found()
        except (ValueError, OSError) as exc: return self._json(400, {"error": "request failed"})

    def _require_any_admin(self):
        cfg = self.config["auth"]
        return bool(cfg.enabled and (self.principal.admin or self.principal.domain_scopes))

    def _admin_directory_users(self):
        """Full public_user list (with adminDomains) for global admins; minimal directory for domain admins."""
        dom_store = getattr(self, "domains", None)
        if self.principal.admin:
            admin_dom_map = dom_store.all_user_admin_domains() if dom_store else {}
            out = []
            for u in self.users.list_users():
                u["adminDomains"] = admin_dom_map.get(webdoc_auth.normalize_username(u["username"]), [])
                out.append(u)
            return out
        return [
            {"username": u["username"], "displayName": u["displayName"], "disabled": u["disabled"]}
            for u in self.users.list_users()
        ]

    @staticmethod
    def _serialize_eff(eff):
        if not eff:
            return None
        return {
            "read": list(eff.get("read") or []) if eff.get("read") is not None else None,
            "write": list(eff.get("write") or []) if eff.get("write") is not None else None,
            "readUsers": list(eff.get("readUsers") or []) if eff.get("readUsers") is not None else None,
            "writeUsers": list(eff.get("writeUsers") or []) if eff.get("writeUsers") is not None else None,
            "hidden": bool(eff.get("hidden")),
            "explicit": bool(eff.get("explicit")),
            "domainFrom": list(eff.get("domainFrom") or ()),
        }

    def _admin_projects_summary(self):
        root_cfg = type(self).config
        all_projects = root_cfg.get("projects") or ()
        out = []
        for p in all_projects:
            proj_scope = {"type": "project", "project": p["name"]}
            if self.principal.admin or any(
                webdoc_domains.scopes_overlap(s, proj_scope) for s in self.principal.domain_scopes
            ):
                out.append({
                    "name": p["name"],
                    "title": p.get("title") or p["name"],
                    "description": p.get("description") or "",
                    "sources": [s["name"] for s in p.get("sources") or ()],
                })
        return out

    def _admin_docs_get(self):
        cfg = self.config["auth"]
        if not self._require_any_admin():
            return self._json(403, {"error": "administrators only"})
        if not self.index or self.index.state != "ready":
            return self._json(503, {"error": "index building"})
        proj_name = self._project_name()
        is_global = bool(self.principal.admin)
        vis_groups = self._visible_group_names()
        sources_out = []
        for s in self.config["sources"]:
            src_scope = {"type": "source", "project": proj_name, "source": s["name"]}
            can_root = is_global or self.principal.is_admin_for_scope(src_scope)
            prefixes = []
            if not can_root:
                prefixes = sorted({
                    sc["path"] for sc in self.principal.domain_scopes
                    if sc["type"] == "folder" and sc["source"] == s["name"]
                    and (proj_name is None or sc["project"] == proj_name)
                })
            if not can_root and not prefixes:
                continue
            sources_out.append({
                "name": s["name"],
                "component": s.get("component") or "",
                "readOnly": bool(s.get("readOnly") or self.config.get("readOnly")),
                "canCreateAtRoot": can_root,
                "scopedPrefixes": prefixes,
            })
        docs = (
            self.index.admin_list_docs()
            if is_global else
            self.index.admin_list_docs(filter_fn=lambda did: self.principal.is_admin_for_doc(did, proj_name))
        )
        dom_store = getattr(self, "domains", None)
        pmap = dom_store.policies_map() if dom_store else {}
        domains_out = []
        for pol in sorted(pmap.values(), key=lambda r: r["key"]):
            sc = pol["scope"]
            if sc.get("project") != proj_name:
                continue
            if is_global or self.principal.is_admin_for_scope(sc) or any(
                webdoc_domains.scope_contains(sc, own) for own in self.principal.domain_scopes
            ):
                eff = webdoc_domains.cascade_domain_access(pmap, webdoc_domains.ancestor_keys_for_scope(sc))
                domains_out.append({
                    "key": pol["key"],
                    "scope": sc,
                    "declared": pol.get("access"),
                    "effective": self._serialize_eff(eff),
                })
        return self._json(200, {
            "project": proj_name,
            "projects": self._admin_projects_summary(),
            "sources": sources_out,
            "groups": [cfg.groups[k] for k in sorted(cfg.groups) if k in vis_groups],
            "users": self._admin_directory_users(),
            "docs": docs,
            "domains": domains_out,
            "readOnly": bool(self.config.get("readOnly")),
            "isGlobalAdmin": is_global,
            "adminDomains": [dict(s) for s in self.principal.domain_scopes],
        })

    def _admin_groups_get(self):
        cfg = self.config["auth"]
        if not self._require_any_admin():
            return self._json(403, {"error": "administrators only"})
        is_global = bool(self.principal.admin)
        groups_map = cfg.groups
        all_users = self.users.list_users()
        members_by_group = {}
        for u in all_users:
            for g in (u.get("groups") or ()):
                members_by_group.setdefault(g, []).append(u["username"])
        indexes = getattr(self, "indexes", None) or ({"default": self.index} if self.index else {})
        dom_store = getattr(self, "domains", None)
        pmap = dom_store.policies_map() if dom_store else {}
        visible_names = self._visible_group_names()

        out_groups = []
        for k in sorted(groups_map):
            if k not in visible_names:
                continue
            g = groups_map[k]
            owner_scope = g.get("ownerScope")
            editable = is_global or (owner_scope is not None and self.principal.is_admin_for_scope(owner_scope))

            doc_count = 0
            has_ext_doc_ref = False
            for pname, idx in indexes.items():
                if not idx or idx.state != "ready":
                    continue
                for did in idx.docs_referencing_group(k):
                    if is_global or self.principal.is_admin_for_doc(did, pname):
                        doc_count += 1
                    else:
                        has_ext_doc_ref = True

            dom_count = 0
            has_ext_dom_ref = False
            if dom_store:
                for dkey in dom_store.domains_referencing_group(k):
                    pol = pmap.get(dkey)
                    if pol and (is_global or self.principal.is_admin_for_scope(pol["scope"])):
                        dom_count += 1
                    else:
                        has_ext_dom_ref = True

            out_groups.append({
                "name": g["name"],
                "label": g["label"],
                "description": g["description"],
                "color": g["color"],
                "ownerScope": owner_scope,
                "isSeed": bool(g.get("isSeed")),
                "protected": bool(g.get("protected")),
                "readOnly": bool(g.get("readOnly")),
                "editable": bool(editable and not self.config.get("readOnly")),
                "deletable": bool(
                    editable and not g.get("protected")
                    and not has_ext_doc_ref and not has_ext_dom_ref
                    and not self.config.get("readOnly")
                ),
                "members": sorted(members_by_group.get(k, [])) if editable else [],
                "memberCount": len(members_by_group.get(k, [])),
                "docCount": doc_count,
                "domainCount": dom_count,
            })

        return self._json(200, {
            "groups": out_groups,
            "protectedGroups": sorted(cfg.protected_groups()),
            "users": self._admin_directory_users(),
            "projects": self._admin_projects_summary(),
            "isGlobalAdmin": is_global,
            "adminDomains": [dict(s) for s in self.principal.domain_scopes],
            "readOnly": bool(self.config.get("readOnly")),
        })

    def _admin_domains_get(self):
        cfg = self.config["auth"]
        if not self._require_any_admin():
            return self._json(403, {"error": "administrators only"})
        is_global = bool(self.principal.admin)
        ro_global = bool(self.config.get("readOnly"))
        dom_store = getattr(self, "domains", None)
        pmap = dom_store.policies_map() if dom_store else {}
        root_cfg = type(self).config
        all_projects = root_cfg.get("projects") or ()
        caller_scopes = () if is_global else self.principal.domain_scopes

        def build_node(scope, *, extra=None):
            key = webdoc_domains.scope_key(scope)
            pol = pmap.get(key)
            can_manage = is_global or self.principal.is_admin_for_scope(scope)
            eff = webdoc_domains.cascade_domain_access(pmap, webdoc_domains.ancestor_keys_for_scope(scope))
            enc = None if is_global else webdoc_domains.enclosing_boundary_for_scope(pmap, scope, caller_scopes)
            node = {
                "key": key,
                "scope": scope,
                "declared": pol.get("access") if pol else None,
                "effective": self._serialize_eff(eff),
                "enclosing": self._serialize_eff(enc),
                "admins": list(pol["admins"]) if (pol and can_manage) else [],
                "canEditAccess": bool(not ro_global and can_manage),
                "canEditAdmins": bool(not ro_global and is_global),
            }
            if extra:
                node.update(extra)
            return node

        projects_out = []
        for p in all_projects:
            proj_scope = {"type": "project", "project": p["name"]}
            proj_overlaps = is_global or any(
                webdoc_domains.scopes_overlap(s, proj_scope) for s in self.principal.domain_scopes
            )
            if not proj_overlaps:
                continue
            sources_out = []
            for s in p.get("sources") or ():
                src_scope = {"type": "source", "project": p["name"], "source": s["name"]}
                src_overlaps = is_global or any(
                    webdoc_domains.scopes_overlap(sc, src_scope) for sc in self.principal.domain_scopes
                )
                if not src_overlaps:
                    continue
                can_src = is_global or self.principal.is_admin_for_scope(src_scope)
                prefixes = sorted({
                    sc["path"] for sc in self.principal.domain_scopes
                    if sc["type"] == "folder" and sc["source"] == s["name"] and sc["project"] == p["name"]
                }) if not can_src else []
                sources_out.append(build_node(src_scope, extra={
                    "name": s["name"],
                    "component": s.get("component") or "",
                    "readOnly": bool(s.get("readOnly") or ro_global),
                    "canCreateFolder": bool(not ro_global and (can_src or prefixes)),
                    "scopedPrefixes": prefixes,
                }))
            projects_out.append(build_node(proj_scope, extra={
                "name": p["name"],
                "title": p.get("title") or p["name"],
                "description": p.get("description") or "",
                "defaultDoc": p.get("defaultDoc") or "",
                "dynamic": bool(p.get("dynamic")),
                "sources": sources_out,
            }))

        folder_policies = []
        for pol in sorted(pmap.values(), key=lambda r: r["key"]):
            sc = pol["scope"]
            if sc["type"] != "folder":
                continue
            if is_global or self.principal.is_admin_for_scope(sc) or any(
                webdoc_domains.scope_contains(sc, own) for own in self.principal.domain_scopes
            ):
                folder_policies.append(build_node(sc))

        vis_groups = self._visible_group_names()
        proj_store = getattr(self, "projects", None)
        return self._json(200, {
            "projects": projects_out,
            "folderPolicies": folder_policies,
            "groups": [cfg.groups[k] for k in sorted(cfg.groups) if k in vis_groups],
            "users": self._admin_directory_users(),
            "isGlobalAdmin": is_global,
            "canCreateProject": bool(is_global and not ro_global and proj_store is not None and proj_store.is_writable()),
            "adminDomains": [dict(s) for s in self.principal.domain_scopes],
            "readOnly": ro_global,
        })

    def _post(self):
        path = urllib.parse.unquote(urllib.parse.urlparse(self.path).path)
        if path == "/mcp":
            import webdoc_mcp
            return webdoc_mcp.handle_mcp_request(self)
        if path == "/api/runs":
            return self._runs_post()
        if path == "/api/images":
            return self._images_post()
        if path == "/api/assets/uploads":
            if hasattr(self, "_asset_upload_init"):
                return self._asset_upload_init()
            return self._json(403, {"error": "server is read-only"})
        if path.startswith("/api/assets/uploads/") and path.endswith("/complete"):
            if hasattr(self, "_asset_upload_complete"):
                uid = path[len("/api/assets/uploads/"):-len("/complete")].strip("/")
                return self._asset_upload_complete(uid)
            return self._json(403, {"error": "server is read-only"})
        if path.startswith("/api/admin/docs/"):
            if not self._guard_mutation():
                return
            if hasattr(self, "_admin_docs_post"):
                return self._admin_docs_post(path[len("/api/admin/docs/"):].strip("/"))
            return self._json(403, {"error": "server is read-only"})
        if path.startswith("/api/admin/groups/"):
            if not self._guard_mutation():
                return
            if hasattr(self, "_admin_groups_post"):
                return self._admin_groups_post(path[len("/api/admin/groups/"):].strip("/"))
            return self._json(403, {"error": "server is read-only"})
        if path.startswith("/api/admin/domains/"):
            if not self._guard_mutation():
                return
            if hasattr(self, "_admin_domains_post"):
                return self._admin_domains_post(path[len("/api/admin/domains/"):].strip("/"))
            return self._json(403, {"error": "server is read-only"})
        if path.startswith("/api/admin/projects/"):
            if not self._guard_mutation():
                return
            if hasattr(self, "_admin_projects_post"):
                return self._admin_projects_post(path[len("/api/admin/projects/"):].strip("/"))
            return self._json(403, {"error": "server is read-only"})
        if path.startswith("/api/trash/") and path.endswith("/restore"):
            src_name = path[len("/api/trash/"):-len("/restore")].strip("/")
            return self._trash_restore_post(src_name)
        if not path.startswith("/api/auth/"):
            return self._json(405, {"error": "unsupported"})
        # Sign-in and registration change server state, so they are CSRF-guarded
        # like any other write; /api/auth/me hands the browser the token first.
        if not self._guard_mutation():
            return
        return self._auth_route_post(path[len("/api/auth/"):])

    def _history_get(self, rest):
        if not self._readable_site():
            return self._deny(what="history")
        if self._acl_blocked():
            return self._not_ready()
        rest = rest.strip("/")
        name, _, rel = rest.partition("/")
        src = self._source(name)
        if not src or not rel or blocked_path(src, rel) or not rel.lower().endswith(".md"):
            return self._not_found()
        fspath = safe_join(src["path"], rel)
        if not fspath or not os.path.isfile(fspath):
            return self._not_found()
        doc_id = self._doc_id_for(src, fspath)
        if not self.gate.can_read(doc_id):
            return self._not_found() if self.gate.is_hidden(doc_id) else self._deny(self.gate.eff(doc_id))
        canon_rel = os.path.relpath(fspath, src["path"]).replace("\\", "/")
        stem = re.sub(r"\.md$", "", canon_rel, flags=re.I).strip("/")
        hist_dir = os.path.join(src["path"], ".webdoc-history", *stem.split("/"))
        revs = []
        if os.path.isdir(hist_dir):
            for fn in sorted(os.listdir(hist_dir), reverse=True):
                if fn.endswith(".md"):
                    try:
                        revs.append({"revision": fn, "size": os.path.getsize(os.path.join(hist_dir, fn))})
                    except OSError:
                        pass
        return self._json(200, {"id": doc_id, "revisions": revs})

    def _app_path_allowed(self, rel_path):
        """Restrict APP_DIR static serving to compiled runtime assets (F-09)."""
        clean = rel_path.replace("\\", "/").lstrip("/")
        if not clean:
            return False
        parts = clean.split("/")
        if any(not p or p.startswith(".") for p in parts):
            return False
        leaf_lc = parts[-1].lower()
        if leaf_lc.endswith(".d.ts") or ".bak" in leaf_lc:
            return False
        ext = os.path.splitext(leaf_lc)[1]
        if ext in APP_DENIED_EXTS:
            return False
        if len(parts) == 1:
            return leaf_lc in APP_ALLOWED_ROOT_FILES
        top = parts[0].lower()
        if top in APP_ALLOWED_DIRS:
            return True
        # Allow /dev/ conformance harnesses ONLY on local unauthenticated dev checkouts.
        if top == "dev" and not self.config["auth"].enabled and not self.config.get("servedOverHttps") and not self.config.get("readOnly"):
            return True
        return False

    def route(self):
        path = urllib.parse.unquote(urllib.parse.urlparse(self.path).path)
        if path == "/mcp":
            return self._json(405, {"error": "use POST for /mcp"}, [("Allow", "POST")])
        if path == "/api/runs" or path.startswith("/api/runs/"):
            return self._runs_get(path)
        if path == "/site.json":
            return self._site_json()
        if path == "/brand.css":
            css = (self.config.get("brand") or {}).get("css") or ""
            return self._send(200, css.encode("utf-8"), "text/css; charset=utf-8", [("Cache-Control", "no-cache")])
        if path == "/brand/logo":
            logo_file = (self.config.get("brand") or {}).get("logoFile")
            data, ctype = _read_brand_asset(logo_file)
            if not data:
                return self._json(404, {"error": "not found"})
            return self._send(200, data, ctype, [("Cache-Control", "public, max-age=300")])
        if path == "/favicon.ico":
            fav_file = (self.config.get("brand") or {}).get("faviconFile")
            data, ctype = _read_brand_asset(fav_file, allow_ico=True)
            if data:
                return self._send(200, data, ctype, [("Cache-Control", "public, max-age=300")])
        if path == "/api/admin/docs":
            return self._admin_docs_get()
        if path == "/api/admin/groups":
            return self._admin_groups_get()
        if path == "/api/admin/domains":
            return self._admin_domains_get()
        if path.startswith("/api/auth/"):
            return self._auth_route_get(path[len("/api/auth/"):])
        if path.startswith("/api/index/"):
            if self.api_limiter is not None and not path.startswith("/api/index/status"):
                wait = self.api_limiter.hit_or_limit("api:" + self._client_ip())
                if wait:
                    return self._json(429, {"error": "Too many requests"}, [("Retry-After", str(wait))])
            return self._index_route(path[len("/api/index/"):])
        if path.startswith("/api/data/"):
            return self._data_get(path[len("/api/data/"):])
        if path.startswith("/api/snippets/"):
            return self._snippets_get(path[len("/api/snippets/"):])
        if path.startswith("/api/bundles/"):
            return self._bundles_get(path[len("/api/bundles/"):])
        if path.startswith("/api/assets/"):
            return self._assets_get(path[len("/api/assets/"):])
        if path.startswith("/api/history/"):
            return self._history_get(path[len("/api/history/"):])
        if path.startswith("/api/trash/"):
            if hasattr(self, "_trash_list"):
                return self._trash_list(path[len("/api/trash/"):])
            return self._json(404, {"error": "not found"})
        if path.startswith("/api/tests/"):
            return self._tests_get(path[len("/api/tests/"):])
        if path.startswith("/api/auto/"):
            return self._auto_get(path[len("/api/auto/"):])
        if path.startswith("/api/xml/"):
            return self._xml_list(path[len("/api/xml/"):])
        if path.startswith("/api/results/"):
            return self._results_get(path[len("/api/results/"):])
        if path.startswith("/docs/"):
            return self.route_docs(path[len("/docs/"):])
        if path in ("", "/"):
            path = "/index.html"
        rel_app = path.lstrip("/")
        if not self._app_path_allowed(rel_app):
            return self._json(404, {"error": "not found"})
        fspath = safe_join(APP_DIR, rel_app)
        if fspath and os.path.isfile(fspath):
            return self._file(fspath)
        return self._json(404, {"error": "not found", "path": path})

    def _data_folder_visible(self, source, rel, kind):
        """Also discover data-only directories without naming unreadable files."""
        if self.gate.unrestricted or self._listing_visible(source['name'], rel, True):
            return True
        pending, visited, budget = [(rel, 0)], set(), 1000
        while pending and budget:
            current, depth = pending.pop()
            folder = safe_data_path(source['path'], current) if current else os.path.realpath(source['path'])
            if not folder or folder in visited or depth > 16:
                continue
            visited.add(folder)
            try:
                with os.scandir(folder) as entries:
                    for entry in entries:
                        budget -= 1
                        child = (current + '/' + entry.name).strip('/')
                        full = safe_data_path(source['path'], child) if not blocked_path(source, child) else None
                        if full and os.path.isdir(full):
                            pending.append((child, depth + 1))
                        elif full and entry.name.lower().endswith('.' + kind) and self._asset_readable(source['name'], child):
                            return True
                        if not budget:
                            break
            except OSError:
                continue
        return False

    def _data_get(self, action):
        """CSV/JSON GET/HEAD only; borrow the existing asset access policy."""
        if not self._readable_site():
            return self._deny(what="data")
        if self._acl_blocked():
            return self._not_ready()
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        if action == 'page':
            return self._table_page(qs)
        if action == 'tree':
            path = (qs.get('path') or [''])[0]
            kind = (qs.get('format') or [''])[0]
            if kind not in ('csv', 'json'):
                return self._json(400, {'error': 'format must be csv or json'})
            if not path:
                return self._json(200, {'folders': [s['name'] for s in self.config['sources']
                    if self._data_folder_visible(s, '', kind)], 'files': []})
            name, _, rel = path.partition('/')
            source = self._source(name)
            folder = safe_data_path(source['path'], rel) if source and rel and not blocked_path(source, rel) else (source['path'] if source and not rel else None)
            if not folder or not os.path.isdir(folder):
                return self._not_found()
            folders, files = [], []
            try:
                names = sorted(os.listdir(folder))
            except OSError:
                return self._not_found()
            for entry in names:
                child = (rel + '/' + entry).strip('/')
                full = safe_data_path(source['path'], child) if not blocked_path(source, child) else None
                if not full:
                    continue
                if os.path.isdir(full):
                    if self._data_folder_visible(source, child, kind):
                        folders.append(entry)
                elif entry.lower().endswith('.' + kind) and self._asset_readable(name, child):
                    files.append({'id': name + '/' + child, 'title': entry})
                if len(folders) + len(files) >= 1000:
                    break
            return self._json(200, {'folders': folders, 'files': files})
        if action != 'file':
            return self._not_found()
        identifier = (qs.get('src') or [''])[0]
        name, _, rel = identifier.partition('/')
        source = self._source(name)
        full = safe_data_path(source['path'], rel) if source and not blocked_path(source, rel) else None
        if not full or not rel.lower().endswith(('.csv', '.json')) or not os.path.isfile(full):
            return self._not_found()
        # Match the raw-asset endpoint: never name a refused data file.
        if not self._asset_readable(name, rel):
            return self._not_found()
        try:
            with open(full, 'rb') as stream:
                data = stream.read(MAX_DATA_BYTES + 1)
        except OSError:
            return self._not_found()
        if len(data) > MAX_DATA_BYTES:
            return self._json(413, {'error': 'Data source exceeds 2 MiB'})
        etag = '"' + hashlib.sha256(data).hexdigest() + '"'
        if self.headers.get('If-None-Match') == etag:
            return self._send(304, b'', content_type(full), [('ETag', etag)])
        return self._send_static(200, data, 'text/csv; charset=utf-8' if rel.lower().endswith('.csv') else 'application/json; charset=utf-8', [('ETag', etag)])

    def _table_page(self, qs):
        # Same source resolution, traversal guard, sign-in/ACL wall and asset
        # visibility as _data_get. The database itself is never sent to a client.
        from webdoc_tables import Tables
        identifier = (qs.get('src') or [''])[0]
        name, _, rel = identifier.partition('/')
        source = self._source(name)
        full = safe_data_path(source['path'], rel) if source and not blocked_path(source, rel) else None
        if not full or not rel.lower().endswith('.json') or not self._asset_readable(name,rel):
            return self._not_found()
        tables = None
        try:
            with open(full, encoding='utf-8-sig') as stream:
                raw = stream.read(65537)
            if len(raw)>65536: raise ValueError('not a bounded table descriptor')
            spec = json.loads(raw)
            if spec.get('webdocTable') != 1: raise ValueError('not an indexed table descriptor')
            database = spec['database']
            if not isinstance(database,str) or not re.fullmatch(r'[A-Za-z0-9_.-]+\.sqlite',database) or database in ('.','..'):
                raise ValueError('invalid table database')
            db_rel = (rel.rsplit('/',1)[0]+'/' if '/' in rel else '')+database
            db_path = safe_data_path(source['path'],db_rel)
            if not db_path or not self._asset_readable(name,db_rel): return self._not_found()
            filter_text=(qs.get('filters') or ['[]'])[0]; sort_text=(qs.get('sort') or ['[]'])[0]
            if len(filter_text)+len(sort_text)>16384: raise ValueError('settings too large')
            limit=int((qs.get('limit') or ['100'])[0])
            tables=Tables(db_path,readonly=True)
            # Do not return records belonging to restricted sections: generated
            # assets cannot reproduce per-section redaction safely.
            visible=lambda owner: self.gate.can_read(owner) and not self._redacted_count(owner)
            result=tables.page(spec['dataset'],json.loads(filter_text),json.loads(sort_text),
                (qs.get('cursor') or [None])[0],limit,(qs.get('search') or [''])[0],
                None if self.gate.unrestricted else visible)
            # The stored subsection string remains the filter key. Present its
            # companion document link only after server-side filtering/paging.
            if spec['dataset'] == 'questions':
                for row in result['rows']:
                    if isinstance(row.get('subsection'),str) and isinstance(row.get('link'),str):
                        row['subsection']={'label':row['subsection'],'href':'#/'+row['link']}
            return self._json(200,result)
        except (ValueError,KeyError,TypeError,IndexError) as error:
            return self._json(400,{'error':'invalid request'})
        except OSError:
            return self._not_found()
        except Exception:
            return self._json(503,{'error':'table unavailable; retry or refine the filter'})
        finally:
            if tables: tables.close()

    def route_docs(self, rest):
        rest = rest.strip("/")
        if not rest:
            return self._json(404, {"error": "no source"})
        name, _, rel = rest.partition("/")
        src = self._source(name)
        if src and blocked_path(src, rel):
            return self._not_found()
        if not src:
            return self._json(404, {"error": f"unknown source '{name}'"})
        fspath = safe_join(src["path"], rel)
        if not fspath or not os.path.exists(fspath):
            return self._json(404, {"error": "not found"})
        if self._acl_blocked():
            return self._not_ready()
        if os.path.isdir(fspath):
            if not self._readable_site():
                return self._deny(what="library")
            return self._listing(name, rel, fspath)
        if rel.lower().endswith(".md"):
            return self._doc_file(src, fspath)
        if rel.lower().endswith(('.sqlite','.sqlite-wal','.sqlite-shm')):
            return self._not_found()
        # F-09: Enforce safe extension allowlist for files served under /docs/ so
        # executable web files (.html, .js, .mjs, etc.) are never served same-origin.
        ext = os.path.splitext(fspath)[1].lower()
        if ext not in ALLOWED_DOC_EXTS:
            return self._not_found()
        if os.path.basename(fspath) in (self.TESTS_FILE, self.AUTO_FILE):
            if not self._can_write_source(name):
                return self._not_found()
        if not self._asset_readable(name, rel):
            folder = (name + "/" + rel).rsplit("/", 1)[0]
            level = self.index.tree(folder, self.gate) if self.index else None
            visible = bool(level and (level["docs"] or level["folders"]))
            if visible and self._readable_site():
                return self._deny(what="file")
            return self._not_found()
        if rel.lower().endswith(".xml") and not self._can_run_source(name):
            return self._reader_xml(fspath, name)
        return self._file(fspath, sandbox=True)

    def _reader_xml(self, path, source):
        import xml.etree.ElementTree as ET
        try:
            with open(path, "rb") as stream:
                raw = stream.read(16 * 1024 * 1024 + 1)
            if len(raw) > 16 * 1024 * 1024 or b"<!DOCTYPE" in raw.upper() or b"<!ENTITY" in raw.upper():
                return self._not_found()
            text = raw.decode("utf-8-sig")
            if "<!DOCTYPE" in text.upper() or "<!ENTITY" in text.upper():
                return self._not_found()
            original = ET.fromstring(text)
            suite = ET.Element("testsuite")
            owners = self.index.result_key_owner() if self.index else {}
            for case in original.iter("testcase"):
                # IDs are necessary for coverage matching; never echo arbitrary
                # names that could themselves be paths or runner output.
                identity = case.get("classname", "")
                name = case.get("name", "")
                ids = set(re.findall(r"[TR]_[A-Za-z0-9]+_[A-Za-z0-9_.-]+", identity + ' ' + name))
                for prop in case.findall('./properties/property'):
                    if prop.get('name') in ('requirement', 'test', 'testId', 'webdoc.id'):
                        ids.add(prop.get('value', ''))
                if not self.gate.unrestricted and not any(
                        owners.get(tid, '').startswith(source + '/') and self.gate.can_read(owners[tid])
                        and not self._redacted_count(owners[tid]) for tid in ids if tid in owners):
                    continue
                strict = re.compile(r"[A-Za-z0-9_.-]{1,200}")
                clean = ET.SubElement(suite, "testcase", classname=identity if strict.fullmatch(identity) else "case",
                                      name=name if strict.fullmatch(name) else "case")
                # Keep coverage ownership without retaining arbitrary runner
                # properties, stdout, failure messages or path-shaped names.
                for prop in case.findall('./properties/property'):
                    value = prop.get('value', '')
                    if prop.get('name') == 'requirement' and re.fullmatch(r'[TR]_[A-Za-z0-9]+_[A-Za-z0-9_.-]+', value):
                        if self.gate.unrestricted or value in owners and self.gate.can_read(owners[value]):
                            props = clean.find('properties')
                            if props is None:
                                props = ET.SubElement(clean, 'properties')
                            ET.SubElement(props, 'property', name='requirement', value=value)
                duration = case.get("time", "0")
                clean.set("time", duration if re.fullmatch(r"[0-9.]{1,30}", duration) else "0")
                for state in ("failure", "error", "skipped"):
                    if case.find(state) is not None:
                        ET.SubElement(clean, state)
            return self._send(200, ET.tostring(suite), "application/xml; charset=utf-8")
        except (OSError, ET.ParseError, UnicodeError):
            return self._not_found()

    def _doc_file(self, src, fspath):
        """Serve one document, section-redacted for this reader.

        The browser gets the file verbatim, so this is the ONLY place a restricted
        section can be withheld - filtering it client-side would be decoration.
        """
        doc_id = self._doc_id_for(src, fspath)
        vis = self.gate.visibility(doc_id)
        if vis == webdoc_access.HIDDEN:
            return self._not_found()
        if vis == webdoc_access.LOCKED:
            return self._deny(self.gate.eff(doc_id))
        try:
            with open(fspath, "rb") as fh:
                data = fh.read()
        except OSError:
            return self._not_found()
        cfg = self.config["auth"]
        if cfg.enabled:
            text = data.decode("utf-8-sig", "replace")
            # Neutralise any ```wd-restricted fence the AUTHOR wrote before adding
            # the server's own. Otherwise a document could forge the redaction
            # notice, and - the part that actually matters - wrap real content in a
            # fake one so a cleared reader never sees it.
            text = webdoc_access.neutralise_forged_notices(text)
            redacted, n = webdoc_access.redact_sections(cfg, self.principal, text, doc_id=doc_id, project=self._project_name())
            data = redacted.encode("utf-8")
        # Same read-a-file-and-send path as _file, so it gets the same encoding
        # treatment - documents are Markdown, and Markdown compresses well.
        # Validate only AFTER access checks and section redaction. The validator
        # describes exactly the bytes this session may see, including ACL edits.
        etag = '"' + hashlib.sha256(data).hexdigest() + '"'
        if self.headers.get('If-None-Match') == etag:
            return self._send(304, b'', content_type(fspath), [('ETag', etag)])
        self._send_static(200, data, content_type(fspath), [('ETag', etag)])

    # -- writing (authoring) ------------------------------------------------
    # Per-source hidden sidecars INSIDE each source folder (dotfiles, omitted from
    # listings): manual/run results, and automated-test connections + remembered
    # xUnit URLs.
    TESTS_FILE = ".webdoc-tests.json"
    AUTO_FILE = ".webdoc-auto.json"

    def _sidecar_path(self, name, filename):
        src = self._source(name.strip("/"))
        if not src:
            return None
        return canonical_path(src["path"], os.path.join(src["path"], filename))

    def _sidecar_get(self, name, filename):
        fp = self._sidecar_path(name, filename)
        if fp is None:
            return self._json(404, {"error": "unknown source"})
        if not self._readable_site():
            return self._deny(what="results")
        try:
            with open(fp, encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            data = {}
        return self._json(200, self._filter_results(data))

    def _filter_results(self, data):
        """Drop stored results whose requirement or test lives in a document this
        reader cannot open - a pass/fail keyed by `T_WD_deploy` would otherwise
        confirm that a restricted test exists, and name it."""
        if self.gate.unrestricted or not isinstance(data, dict) or not self.index:
            return data
        owner = self.index.result_key_owner()
        out = {}
        for key, value in data.items():
            doc_id = owner.get(key)
            if doc_id is None:
                # No owner in the index: either stale, or - the case that matters -
                # a test declared inside a restricted section, which is deliberately
                # not indexed. Withhold it rather than guess.
                continue
            if not self.gate.can_read(doc_id):
                continue
            out[key] = value
        return out


    def _can_write_source(self, name):
        """Whether this caller may write a source's shared sidecar. Modelled on an
        unrestricted document in that source: if they could not edit an ordinary
        page, they cannot record results either."""
        src = self._source(str(name).strip("/"))
        if self.config.get("readOnly") or not src or src.get("readOnly"):
            return False
        cfg = self.config["auth"]
        if not cfg.enabled:
            return True
        if not self._source(str(name).strip("/")):
            return False
        return webdoc_access.can_write(cfg, self.principal, webdoc_access.UNRESTRICTED)

    def _tests_get(self, name):
        return self._sidecar_get(name, self.TESTS_FILE)

    def _tests_put(self, name):
        return self._sidecar_put(name, self.TESTS_FILE)

    def _auto_get(self, name):
        return self._sidecar_get(name, self.AUTO_FILE)

    def _auto_put(self, name):
        return self._sidecar_put(name, self.AUTO_FILE)

    # Every .xml file under a source folder (recursive), as served URLs, so the
    # browser can scan them for xUnit test cases.
    def _xml_list(self, name):
        src = self._source(name.strip("/"))
        if not src:
            return self._json(404, {"error": "unknown source"})
        if not self._readable_site():
            return self._deny(what="reports")
        out = []
        for root, _dirs, files in os.walk(src["path"]):
            _dirs[:] = [d for d in _dirs if not blocked_path(src, os.path.relpath(os.path.join(root, d), src["path"]))]
            for f in files:
                if f.lower().endswith(".xml"):
                    rel = os.path.relpath(os.path.join(root, f), src["path"]).replace("\\", "/")
                    if blocked_path(src, rel) or not safe_join(src["path"], rel) or not self._asset_readable(src["name"], rel):
                        continue
                    out.append("/docs/" + src["name"] + "/" + urllib.parse.quote(rel))
        out.sort()
        return self._json(200, out)


    def do_PUT(self):
        self._dispatch(self._put)



    def do_DELETE(self):
        self._dispatch(self._delete)


    def log_message(self, fmt, *args):
        print("  %s - %s" % (self.address_string(), fmt % args))


def watch_loop(idx, interval):
    """Background thread: periodically re-scan the source folders so .md files
    added/edited/removed OUTSIDE the app (not via PUT/DELETE) get picked up
    without a restart. idx.reconcile() is the same incremental, mtime/size-gated
    scan used for the cold build, so an idle poll is cheap - it does real work
    only when a file has actually changed."""
    while True:
        time.sleep(interval)
        try:
            idx.reconcile()
        except Exception as e:
            print("  ! index watch reconcile failed:", e)


def session_sweeper(sessions, interval=300):
    while True:
        time.sleep(interval)
        try:
            sessions.sweep()
        except Exception as e:
            print("  ! session sweep failed:", e)


class PooledHTTPServer(HTTPServer):
    """Bounded thread-pool HTTPServer with per-IP concurrency limit (F-10).

    Replaces unbounded ThreadingHTTPServer thread spawning to resist slowloris
    and connection-flood DoS while staying 100% Python standard library.
    """
    allow_reuse_address = True
    request_queue_size = 128

    def __init__(self, server_address, RequestHandlerClass, max_workers=32, max_per_ip=64):
        super().__init__(server_address, RequestHandlerClass)
        self._pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=max(4, int(max_workers)), thread_name_prefix="webdoc-http"
        )
        self._max_per_ip = max(4, int(max_per_ip))
        self._ip_lock = threading.Lock()
        self._ip_active = {}

    def process_request(self, request, client_address):
        ip = client_address[0] if client_address else "?"
        with self._ip_lock:
            cur = self._ip_active.get(ip, 0)
            if cur >= self._max_per_ip:
                self.shutdown_request(request)
                return
            self._ip_active[ip] = cur + 1
        try:
            self._pool.submit(self._run_worker, request, client_address, ip)
        except RuntimeError:
            with self._ip_lock:
                self._ip_active[ip] = max(0, self._ip_active.get(ip, 1) - 1)
            self.shutdown_request(request)

    def _run_worker(self, request, client_address, ip):
        try:
            self.finish_request(request, client_address)
        except Exception:
            self.handle_error(request, client_address)
        finally:
            self.shutdown_request(request)
            with self._ip_lock:
                cur = self._ip_active.get(ip, 1) - 1
                if cur <= 0:
                    self._ip_active.pop(ip, None)
                else:
                    self._ip_active[ip] = cur

    def server_close(self):
        try:
            self._pool.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass
        super().server_close()


def sync_dynamic_projects(cfg, handler_cls=DocHandler):
    """Merge persisted dynamic projects into `cfg` and sync DomainStore + Index registry."""
    proj_store = getattr(handler_cls, "projects", None)
    with handler_cls.projects_lock:
        static_projs = [dict(p, sources=[dict(s) for s in p.get("sources") or ()])
                        for p in (cfg.get("staticProjects") or cfg.get("projects") or ())]
        dyn_projs = proj_store.dynamic_projects() if proj_store is not None else []
        merged = static_projs + dyn_projs
        cfg["projects"] = merged
        cfg["sources"] = [s for p in merged for s in p.get("sources") or ()]
        cfg["legacy"] = bool(cfg.get("_config_legacy", cfg.get("legacy", False)) and len(merged) <= 1 and not dyn_projs)
        dom_store = getattr(handler_cls, "domains", None)
        if dom_store is not None:
            dom_store.set_projects_cfg(merged)
        return merged


def setup_auth(cfg, host):
    """Attach account, session, OTP, TOTP, token, audit, and rate-limit stores."""
    auth = cfg["auth"]
    mcp_cfg = cfg.get("mcp") or {}
    DocHandler.csp = build_csp(auth, cfg.get("plugins", []))
    if DocHandler.csp and inline_style_plugins(cfg.get("plugins", [])):
        print("  csp: inline styles allowed for the %s plugin; scripts stay hash-only"
              % ", ".join(inline_style_plugins(cfg.get("plugins", []))))
    DocHandler.api_limiter = webdoc_auth.RateLimiter(300, 60, 15)
    DocHandler.upload_limiter = webdoc_auth.RateLimiter(60, 300, 60)
    DocHandler.run_limiter = webdoc_auth.RateLimiter(15, 3600, 300)
    DocHandler.asset_uploads = webdoc_assets.ChunkedUploadStore()
    if not auth.enabled:
        DocHandler.projects = None
        DocHandler.audit = webdoc_audit.NullAuditLogger()
        print("  auth: DISABLED - " + ("global read-only mode" if cfg.get("readOnly") else "anyone who can reach this server can read AND edit every document"))
        if host not in ("127.0.0.1", "localhost", "::1"):
            print("        (bound to %s, so that means anyone on the network)" % host)
        return
    DocHandler.users = webdoc_auth.UserStore(auth.users_file, auth.pbkdf2_iterations, secret_key=auth.secret_key())
    DocHandler.groups = webdoc_auth.GroupStore(auth.groups_file, auth)
    auth.group_store = DocHandler.groups
    static_projs = cfg.get("staticProjects") or cfg.get("projects") or ()
    base_idx = cfg.get("baseIndexDir") or os.path.join(HERE, ".webdoc-index")
    DocHandler.projects = webdoc_projects.ProjectStore(
        auth.projects_file, cfg.get("projectsDir"), base_idx, static_projects=static_projs
    )
    sync_dynamic_projects(cfg, DocHandler)
    DocHandler.domains = webdoc_domains.DomainStore(auth.domains_file, cfg["projects"])
    DocHandler.sessions = webdoc_auth.SessionStore(
        idle_seconds=auth.session_idle_minutes * 60,
        absolute_seconds=auth.session_max_hours * 3600,
        path=auth.sessions_file,
    )
    DocHandler.otps = webdoc_auth.OtpStore(
        ttl_seconds=auth.otp_ttl_seconds, cooldown_seconds=auth.otp_cooldown_seconds, digits=auth.otp_digits)
    DocHandler.challenges = webdoc_auth.ChallengeStore()
    DocHandler.mailer = webdoc_mail.Mailer(auth.smtp)
    DocHandler.tokens = webdoc_tokens.TokenStore(auth.tokens_file, max_days=auth.max_token_days)
    DocHandler.audit = webdoc_audit.AuditLogger(auth.audit_file, enabled=auth.audit_enabled)
    DocHandler.login_limiter = webdoc_auth.RateLimiter(auth.max_login_failures, 300, auth.lockout_seconds)
    DocHandler.ip_limiter = webdoc_auth.RateLimiter(auth.max_login_failures * 6, 300, auth.lockout_seconds)
    DocHandler.register_limiter = webdoc_auth.RateLimiter(max(3, auth.max_login_failures // 2), 3600, 900)
    DocHandler.otp_email_limiter = webdoc_auth.RateLimiter(3, 900, 300)
    DocHandler.otp_ip_limiter = webdoc_auth.RateLimiter(20, 900, 300)
    DocHandler.mcp_call_limiter = webdoc_auth.RateLimiter(mcp_cfg.get("maxCallsPerMinute", 120), 60, 30)
    DocHandler.mcp_write_limiter = webdoc_auth.RateLimiter(mcp_cfg.get("maxWritesPerHour", 120), 3600, 300)
    DocHandler.mcp_asset_limiter = webdoc_auth.RateLimiter(mcp_cfg.get("maxAssetUploadsPerHour", 1000), 3600, 60)
    DocHandler.mcp_delete_limiter = webdoc_auth.RateLimiter(mcp_cfg.get("maxDeletesPerHour", 20), 3600, 600)
    threading.Thread(target=session_sweeper, args=(DocHandler.sessions,), daemon=True).start()
    n = DocHandler.users.count()
    print("  auth: ENABLED - %d account(s), mode=%s, totp=%s, %s" % (
        n, auth.login_mode, auth.totp_policy,
        "registration open" if auth.allow_registration else "registration closed"))
    print("        accounts: %s" % auth.users_file)
    idle_desc = ("%dm idle / " % auth.session_idle_minutes) if auth.session_idle_minutes > 0 else "no idle timeout, "
    print("        sessions: %s%dh lifetime (%s)" % (
        idle_desc, auth.session_max_hours,
        ("persisted: " + auth.sessions_file) if auth.sessions_file else "in-memory"))
    print("        groups:   %s" % (", ".join(auth.known_groups()) or "(none declared)"))
    if mcp_cfg.get("enabled"):
        print("  mcp:  ENABLED at POST /mcp (Bearer API tokens only)")
    if auth.public_read:
        print("        publicRead is ON: unrestricted documents are readable without signing in")
    if n == 0 and auth.allow_registration:
        print("        create the first administrator with bootstrap_admin.py")
    if n == 0 and not auth.allow_registration:
        print("        ! no accounts exist and registration is closed - nobody can sign in")
    if host not in ("127.0.0.1", "localhost", "::1") and not auth.cookie_secure:
        print("        ! bound to %s over plain HTTP: credentials and session cookies travel in the clear."
              % host)
        print("          Put this behind HTTPS and set servedOverHttps: true and auth.cookieSecure: true.")
    if auth.totp_policy != "off" and not auth.secret_key():
        print("        ! TOTP is enabled without %s: TOTP secrets are stored unencrypted in users.json."
              % (auth.auth_key_env or "WEBDOC_AUTH_KEY"))
    if auth.login_mode in ("email_otp", "both") and auth.smtp.sink == "smtp" and auth.smtp.host:
        if auth.smtp.from_addr.lower().endswith("@localhost"):
            print("        ! auth.smtp.from is %s: set a real sender domain for external SMTP relays."
                  % auth.smtp.from_addr)


# Renderer plugins whose bring-your-own library styles itself inline. The
# Software Designer embed build injects its components' CSS as <style> elements
# at run time and its editor writes style attributes (software-design.ts adds a
# <style> for its theme tokens too), so under style-src 'self' a design renders
# unstyled. Enabling such a plugin restores the pre-154E style policy, for
# styles only: script-src stays hash-only. Drop the entry once the library ships
# its CSS as a file and no inline style attributes.
INLINE_STYLE_PLUGINS = frozenset({"software-design"})


def inline_style_plugins(plugins):
    """The configured plugins that need inline styles (see INLINE_STYLE_PLUGINS)."""
    return sorted(INLINE_STYLE_PLUGINS.intersection(plugins or ()))


def build_csp(auth, plugins=()):
    """The Content-Security-Policy sent with every response.

    Everything this app needs is same-origin, so the policy is simply 'self' plus
    a hash for the theme-resolving inline script - no 'unsafe-inline', so a
    sanitizer escape does not become script execution. `plugins` are the
    configured renderer plugins (see INLINE_STYLE_PLUGINS).
    """
    if not auth.security_headers:
        return None
    script_src = ["'self'"] + _inline_script_hashes(os.path.join(APP_DIR, "index.html"))
    baseline = [
        "default-src 'self'",
        "script-src " + " ".join(script_src),
        "style-src 'self'" + (" 'unsafe-inline'" if inline_style_plugins(plugins) else ""),   # see INLINE_STYLE_PLUGINS
        "img-src 'self' data: blob:",
        "font-src 'self'",
        "connect-src 'self'",
        "object-src 'none'",
        "base-uri 'none'",
        "form-action 'none'",                            # the app never submits a form
        "frame-ancestors 'none'",
    ]
    required = {line.split()[0]: line for line in baseline}
    override = auth.content_security_policy
    if isinstance(override, str):
        for directive in override.split(";"):
            parts = directive.strip().split()
            if not parts:
                continue
            key = parts[0].lower()
            if key in required:
                if " ".join(parts) != required[key]:
                    raise ValueError("CSP override conflicts with required directive: " + key)
            elif key in ("script-src-elem", "script-src-attr", "style-src-elem", "style-src-attr"):
                if parts[1:] != ["'none'"]:
                    raise ValueError("CSP override would weaken required policy")
                required[key] = " ".join(parts)
            else:
                if any("\r" in p or "\n" in p for p in parts):
                    raise ValueError("invalid CSP directive")
                required[key] = " ".join(parts)
    return "; ".join(required.values())


def handler_class(read_only=False):
    if read_only:
        return type("ReadOnlyHandler", (DocHandler,), {})
    from webdoc_mutations import MutationHandler
    return type("InteractiveHandler", (MutationHandler, DocHandler), {})


def main():
    # When launched as a script, avoid importing a second copy from the mixin.
    import sys
    sys.modules.setdefault("serve", sys.modules[__name__])
    ap = argparse.ArgumentParser(description="Web Document Tool static server")
    ap.add_argument("--config", default=os.environ.get("WEBDOC_CONFIG") or os.path.join(HERE, "config.json"))
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--read-only", action="store_true")
    ap.add_argument("--unsafe-allow-unauthenticated", action="store_true",
                    help="Explicitly allow binding a non-loopback host without auth or --read-only")
    args = ap.parse_args()

    cfg = load_config(args.config)
    cfg["readOnly"] = cfg["readOnly"] or args.read_only
    if cfg["readOnly"]:
        cfg["auth"].allow_registration = False
        # F-03: Never silently flip public_read=True! Honor configured auth.publicRead.
    # F-08: Fail closed when binding publicly without auth or read-only mode.
    if (args.host not in ("127.0.0.1", "localhost", "::1")
            and not cfg["auth"].enabled and not cfg["readOnly"]
            and not args.unsafe_allow_unauthenticated):
        raise SystemExit(
            "config error: refusing to bind %s with auth disabled and writes enabled; "
            "enable auth, pass --read-only, bind 127.0.0.1, or pass --unsafe-allow-unauthenticated" % args.host
        )
    DocHandler.config = cfg
    handler = handler_class(cfg["readOnly"])
    if not cfg["readOnly"]:
        import webdoc_runs
        handler.runs = webdoc_runs.Runs(cfg["sources"], args.host, cfg["auth"].enabled)
    setup_auth(cfg, args.host)

    # Separate databases and resolvers make references project-local by construction.
    from webdoc_index import Index
    domain_provider = DocHandler.domains.domain_acl_for_project if DocHandler.domains else None
    DocHandler.indexes = {
        p["name"]: Index(HERE, p["sources"], index_body=cfg.get("indexBody", False),
                         index_dir=p["indexDir"], propagate_via=cfg.get("propagateVia", ("next",)),
                         project_name=p["name"], domain_provider=domain_provider)
        for p in cfg["projects"]
    }
    DocHandler.index = DocHandler.indexes[cfg["projects"][0]["name"]]
    last_dom_ver = [DocHandler.domains.version_token() if DocHandler.domains else 0]
    def reconcile_projects():
        dom_changed = False
        if DocHandler.domains is not None:
            cur_dom_ver = DocHandler.domains.version_token()
            if cur_dom_ver != last_dom_ver[0]:
                last_dom_ver[0] = cur_dom_ver
                dom_changed = True
        for idx in list(DocHandler.indexes.values()):
            try:
                idx.reconcile()
                if dom_changed:
                    idx.recompute_access()
            except Exception as exc:
                print("  ! project index reconcile failed:", exc)
    threading.Thread(target=reconcile_projects, daemon=True).start()
    interval = cfg.get("watchIntervalSec", 3)
    if interval:
        def watch_projects():
            while True:
                time.sleep(max(1, float(interval)))
                reconcile_projects()
        threading.Thread(target=watch_projects, daemon=True).start()

    httpd = PooledHTTPServer(
        (args.host, args.port), handler,
        max_workers=cfg.get("maxWorkers", 32),
        max_per_ip=cfg.get("maxConnectionsPerIp", 64),
    )
    print(f"Web Document Tool  -  http://{args.host}:{args.port}")
    print(f"  site: {cfg['siteTitle']}")
    for s in cfg["sources"]:
        print(f"  mount /docs/{s['name']}/  ->  {s['path']}")
    print("  Ctrl+C to stop")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped")
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()

