#!/usr/bin/env python3
"""webdoc_assets.py - stdlib-only asset validation, SVG sanitization, and chunked upload staging.

Supports path-preserving uploads for rich-media documentation assets:
  * Raster images: .png, .jpg/.jpeg, .gif, .webp (magic-byte validated)
  * Vector diagrams: .svg (XXE-blocked, DOM-sanitized to strip scripts/events/external URLs)
  * 3D models: .glb (glTF 2.0 binary header, version, byte-length & JSON chunk validated)
  * Audio: .mp3 (ID3v2 / MPEG frame sync), .ogg, .wav, .flac, .m4a
  * Documents/data: .pdf, .csv, .json, .txt

All validation of large binaries runs directly against files on disk using bounded
reads (64 KiB chunks) so 150-200 MiB assets never consume proportional server RAM.
"""
import codecs
import hashlib
import json
import os
import re
import secrets
import struct
import threading
import time
import xml.etree.ElementTree as ET


DEFAULT_ALLOWED_ASSET_EXTS = (
    ".png", ".jpg", ".jpeg", ".gif", ".webp",
    ".svg",
    ".glb",
    ".mp3", ".ogg", ".wav", ".flac", ".m4a",
    ".pdf", ".csv", ".json", ".txt",
)
HARD_ALLOWED_ASSET_EXTS = frozenset(DEFAULT_ALLOWED_ASSET_EXTS)

# Non-executable view/download-only script, shader, and config formats for AI
# skills and concept prototypes. Opt-in via `assets.codeExtensions` in
# config.json; NEVER served on `/docs/` (F-09) — only via hardened JSON
# snippet reads (`/api/snippets/file`), attachment downloads
# (`/api/assets/<src>/<rel>?download=1`), MCP `read_asset`, and folder bundles.
CURATED_CODE_EXTS = (
    ".py", ".pyi",
    ".sh", ".bash", ".zsh", ".fish", ".ps1", ".psm1", ".psd1", ".bat", ".cmd",
    ".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx", ".mts", ".cts",
    ".rs", ".go", ".rb", ".lua", ".gd", ".cs", ".java", ".kt", ".kts",
    ".c", ".h", ".cc", ".cpp", ".cxx", ".hpp", ".hh",
    ".glsl", ".vert", ".frag", ".comp", ".wgsl", ".hlsl",
    ".sql", ".graphql", ".gql", ".proto",
    ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf", ".properties",
    ".css", ".scss", ".sass", ".less", ".html", ".htm", ".xml", ".svelte", ".vue",
    ".mk", ".cmake", ".dockerfile", ".tf", ".hcl", ".nix", ".r", ".jl", ".swift", ".zig",
)
HARD_ALLOWED_CODE_EXTS = frozenset(CURATED_CODE_EXTS)
TEXT_SNIPPET_DATA_EXTS = frozenset({".txt", ".json", ".csv", ".xml", ".svg"})

CODE_LANGUAGE_MAP = {
    ".py": "python", ".pyi": "python",
    ".sh": "shell", ".bash": "bash", ".zsh": "zsh", ".fish": "shell",
    ".ps1": "powershell", ".psm1": "powershell", ".psd1": "powershell",
    ".bat": "batch", ".cmd": "batch",
    ".js": "javascript", ".mjs": "javascript", ".cjs": "javascript", ".jsx": "jsx",
    ".ts": "typescript", ".tsx": "tsx", ".mts": "typescript", ".cts": "typescript",
    ".rs": "rust", ".go": "go", ".rb": "ruby", ".lua": "lua", ".gd": "gdscript",
    ".cs": "csharp", ".java": "java", ".kt": "kotlin", ".kts": "kotlin",
    ".c": "c", ".h": "c", ".cc": "cpp", ".cpp": "cpp", ".cxx": "cpp", ".hpp": "cpp", ".hh": "cpp",
    ".glsl": "glsl", ".vert": "glsl", ".frag": "glsl", ".comp": "glsl",
    ".wgsl": "wgsl", ".hlsl": "hlsl",
    ".sql": "sql", ".graphql": "graphql", ".gql": "graphql", ".proto": "protobuf",
    ".yaml": "yaml", ".yml": "yaml", ".toml": "toml",
    ".ini": "ini", ".cfg": "ini", ".conf": "ini", ".properties": "ini",
    ".css": "css", ".scss": "scss", ".sass": "sass", ".less": "less",
    ".html": "html", ".htm": "html", ".xml": "xml", ".svg": "xml",
    ".svelte": "svelte", ".vue": "vue",
    ".mk": "makefile", ".cmake": "cmake", ".dockerfile": "dockerfile",
    ".tf": "hcl", ".hcl": "hcl", ".nix": "nix", ".r": "r", ".jl": "julia",
    ".swift": "swift", ".zig": "zig",
    ".json": "json", ".csv": "csv", ".txt": "text",
}

BINARY_EXEC_MAGICS = (
    b"\x7fELF",
    b"MZ\x90",
    b"\xfe\xed\xfa\xce",
    b"\xce\xfa\xed\xfe",
    b"\xfe\xed\xfa\xcf",
    b"\xcf\xfa\xed\xfe",
    b"\xca\xfe\xba\xbe",
    b"\x00asm",
)

DEFAULT_MAX_ASSET_BYTES = 200 * 1024 * 1024        # 200 MiB
DEFAULT_MAX_INLINE_ASSET_BYTES = 16 * 1024 * 1024  # 16 MiB decoded base64 via MCP tool
DEFAULT_MAX_CHUNK_BYTES = 16 * 1024 * 1024         # 16 MiB per chunked HTTP request
DEFAULT_MAX_SVG_BYTES = 4 * 1024 * 1024            # 4 MiB raw SVG ceiling
DEFAULT_MAX_CODE_BYTES = 1 * 1024 * 1024           # 1 MiB UTF-8 script/code ceiling
DEFAULT_MAX_BUNDLE_BYTES = 50 * 1024 * 1024        # 50 MiB uncompressed folder zip ceiling
DEFAULT_MAX_BUNDLE_FILES = 500                     # max files per folder zip bundle
UPLOAD_STAGING_DIR = ".webdoc-uploads"
UPLOAD_TTL_SECONDS = 1800                          # 30 minutes
MAX_OPEN_UPLOADS_PER_OWNER = 16
CHUNK_IO_BYTES = 65536

SVG_NS = "http://www.w3.org/2000/svg"
XLINK_NS = "http://www.w3.org/1999/xlink"

SVG_FORBIDDEN_TAGS = frozenset({
    "script", "foreignobject", "iframe", "object", "embed", "applet",
    "base", "meta", "link", "audio", "video", "handler", "listener",
    "animate", "set", "animatemotion", "animatetransform", "discard",
})
SVG_URL_ATTRS = frozenset({"href", "src", "action", "formaction", "data", "poster"})
SAFE_DATA_IMAGE_RE = re.compile(
    r"^data:image/(?:png|jpeg|jpg|gif|webp);base64,[A-Za-z0-9+/=\s]+$", re.I
)
DANGEROUS_PROTO_RE = re.compile(r"(?:javascript|vbscript|livescript|mocha)\s*:", re.I)
CSS_AT_IMPORT_RE = re.compile(r"@import\b[^;}\n]*(?:;|$)", re.I)
CSS_DANGEROUS_RE = re.compile(
    r"(?:expression\s*\(|behavior\s*:|-moz-binding\s*:|(?:javascript|vbscript)\s*:)", re.I
)
CSS_URL_RE = re.compile(r"url\(\s*(['\"]?)(.*?)\1\s*\)", re.I | re.S)
XML_PI_RE = re.compile(r"<\?([A-Za-z0-9_.:-]+)")
XML_DECL_RE = re.compile(r"^\s*<\?xml(?:\s+[^?]*)?\?>\s*", re.I)
XML_DTD_RE = re.compile(r"<!\s*(?:DOCTYPE|ENTITY|ELEMENT|ATTLIST)\b", re.I)
SHA256_RE = re.compile(r"^[a-f0-9]{64}$")


def _as_int(value, default):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def parse_assets_config(raw):
    """Parse optional top-level `assets` config block with safe, bounded defaults."""
    raw = raw if isinstance(raw, dict) else {}
    raw_exts = raw.get("allowedExtensions")
    if isinstance(raw_exts, list) and raw_exts:
        cleaned = []
        seen = set()
        for item in raw_exts:
            s = str(item or "").strip().lower()
            if not s:
                continue
            if not s.startswith("."):
                s = "." + s
            if s in HARD_ALLOWED_ASSET_EXTS and s not in seen:
                seen.add(s)
                cleaned.append(s)
        allowed = tuple(cleaned) if cleaned else DEFAULT_ALLOWED_ASSET_EXTS
    else:
        allowed = DEFAULT_ALLOWED_ASSET_EXTS

    raw_code_exts = raw.get("codeExtensions")
    if isinstance(raw_code_exts, str) and raw_code_exts.strip().lower() in ("default", "curated"):
        code_exts = CURATED_CODE_EXTS
    elif isinstance(raw_code_exts, list):
        c_clean = []
        c_seen = set()
        for item in raw_code_exts:
            s = str(item or "").strip().lower()
            if not s:
                continue
            if not s.startswith("."):
                s = "." + s
            if s in HARD_ALLOWED_CODE_EXTS and s not in c_seen:
                c_seen.add(s)
                c_clean.append(s)
        code_exts = tuple(c_clean)
    else:
        code_exts = ()

    max_asset = max(1024, min(1024 * 1024 * 1024, _as_int(raw.get("maxAssetBytes"), DEFAULT_MAX_ASSET_BYTES)))
    max_inline = max(1024, min(32 * 1024 * 1024, max_asset, _as_int(raw.get("maxInlineAssetBytes"), DEFAULT_MAX_INLINE_ASSET_BYTES)))
    max_chunk = max(65536, min(64 * 1024 * 1024, max_asset, _as_int(raw.get("maxChunkBytes"), DEFAULT_MAX_CHUNK_BYTES)))
    max_svg = max(1024, min(16 * 1024 * 1024, max_asset, _as_int(raw.get("maxSvgBytes"), DEFAULT_MAX_SVG_BYTES)))
    max_code = max(1024, min(16 * 1024 * 1024, max_asset, _as_int(raw.get("maxCodeBytes"), DEFAULT_MAX_CODE_BYTES)))
    max_bundle_bytes = max(1024 * 1024, min(200 * 1024 * 1024, _as_int(raw.get("maxBundleBytes"), DEFAULT_MAX_BUNDLE_BYTES)))
    max_bundle_files = max(10, min(5000, _as_int(raw.get("maxBundleFiles"), DEFAULT_MAX_BUNDLE_FILES)))
    allowed_set = frozenset(allowed)
    code_set = frozenset(code_exts)
    return {
        "allowedExtensions": allowed,
        "allowedExtensionsSet": allowed_set,
        "codeExtensions": code_exts,
        "codeExtensionsSet": code_set,
        "allUploadExtensionsSet": allowed_set | code_set,
        "maxAssetBytes": max_asset,
        "maxInlineAssetBytes": max_inline,
        "maxChunkBytes": max_chunk,
        "maxSvgBytes": max_svg,
        "maxCodeBytes": max_code,
        "maxBundleBytes": max_bundle_bytes,
        "maxBundleFiles": max_bundle_files,
    }


def language_for_ext(ext):
    return CODE_LANGUAGE_MAP.get(str(ext or "").lower(), "text")


def is_code_ext(ext, assets_cfg):
    e = str(ext or "").lower()
    return e in assets_cfg.get("codeExtensionsSet", frozenset())


def is_snippet_readable_ext(ext, assets_cfg):
    e = str(ext or "").lower()
    return e in assets_cfg.get("codeExtensionsSet", frozenset()) or e in TEXT_SNIPPET_DATA_EXTS


def parse_line_range(spec, total_lines):
    """Parse optional 1-based inclusive line range ('10', '1-60', '20-') -> (start, end) or None."""
    raw = str(spec or "").strip()
    if not raw:
        return (1, total_lines)
    if total_lines <= 0:
        return (1, 0)
    m = re.fullmatch(r"(\d+)(?:\s*[-:]\s*(\d*))?", raw)
    if not m:
        return None
    start = int(m.group(1))
    if m.group(2) is None:
        end = start
    elif m.group(2) == "":
        end = total_lines
    else:
        end = int(m.group(2))
    if start < 1 or end < start:
        return None
    start = min(start, total_lines)
    end = min(end, total_lines)
    return (start, end)


def validate_code_text(filepath, max_bytes):
    """Validate that a staged script/code file is bounded, non-binary UTF-8 text."""
    try:
        size = os.path.getsize(filepath)
    except OSError:
        return 400, "staged asset file unavailable", 0, ""
    if size <= 0:
        return 400, "empty asset body", 0, ""
    if size > max_bytes:
        return 413, "code/script asset exceeds maxCodeBytes (%d bytes)" % max_bytes, 0, ""
    h = hashlib.sha256()
    decoder = codecs.getincrementaldecoder("utf-8")("strict")
    first = True
    try:
        with open(filepath, "rb") as fh:
            while True:
                chunk = fh.read(CHUNK_IO_BYTES)
                if not chunk:
                    break
                if first:
                    first = False
                    for magic in BINARY_EXEC_MAGICS:
                        if chunk.startswith(magic):
                            return 415, "binary executables are not allowed", 0, ""
                if b"\x00" in chunk:
                    return 415, "script/code assets must be plain UTF-8 text (NUL byte rejected)", 0, ""
                h.update(chunk)
                decoder.decode(chunk, False)
        decoder.decode(b"", True)
    except UnicodeDecodeError:
        return 415, "script/code assets must be valid UTF-8 text", 0, ""
    except OSError:
        return 500, "could not read staged code asset", 0, ""
    return 200, None, size, h.hexdigest()


def read_utf8_snippet(filepath, max_bytes, line_spec=None):
    """Read a UTF-8 script/text asset cleanly with optional 1-based line slicing."""
    try:
        size = os.path.getsize(filepath)
    except OSError:
        return None, (404, "not found")
    if size > max_bytes:
        return None, (413, "file exceeds snippet read limit (%d bytes)" % max_bytes)
    try:
        with open(filepath, "rb") as fh:
            raw = fh.read(max_bytes + 1)
    except OSError:
        return None, (404, "not found")
    if len(raw) > max_bytes:
        return None, (413, "file exceeds snippet read limit (%d bytes)" % max_bytes)
    if b"\x00" in raw:
        return None, (415, "binary file cannot be rendered as a text snippet")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return None, (415, "file is not valid UTF-8 text")
    digest = hashlib.sha256(raw).hexdigest()
    norm = text.replace("\r\n", "\n").replace("\r", "\n")
    all_lines = norm.split("\n")
    if all_lines and all_lines[-1] == "":
        all_lines = all_lines[:-1]
    total_lines = len(all_lines)
    parsed = parse_line_range(line_spec, total_lines)
    if parsed is None:
        return None, (400, "invalid lines specification (use e.g. '1-60' or '15')")
    start_line, end_line = parsed
    if total_lines == 0:
        sliced = ""
    else:
        sliced = "\n".join(all_lines[start_line - 1:end_line])
    return {
        "size": len(raw),
        "sha256": digest,
        "totalLines": total_lines,
        "startLine": start_line,
        "endLine": end_line,
        "content": sliced,
    }, None


def sha256_file(path):
    """Stream a file in 64 KiB chunks -> (hex_digest, byte_size)."""
    h = hashlib.sha256()
    total = 0
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(CHUNK_IO_BYTES)
            if not chunk:
                break
            h.update(chunk)
            total += len(chunk)
    return h.hexdigest(), total


def normalize_sha256(raw):
    s = str(raw or "").strip().lower()
    if s.startswith("sha256:"):
        s = s[7:].strip()
    return s if SHA256_RE.match(s) else ""


def _local_name(tag):
    if not isinstance(tag, str):
        return ""
    if "}" in tag:
        return tag.rsplit("}", 1)[1].lower()
    return tag.lower()


def _sanitize_css_text(text):
    """Keep harmless SVG styling while stripping external URLs, @import, and script schemes."""
    if not text:
        return ""
    out = CSS_AT_IMPORT_RE.sub("", text)
    out = CSS_DANGEROUS_RE.sub("", out)

    def _clean_url(m):
        target = (m.group(2) or "").strip()
        if target.startswith("#") and re.fullmatch(r"#[A-Za-z0-9_.:-]+", target):
            return "url(" + target + ")"
        return "none"

    return CSS_URL_RE.sub(_clean_url, out)


def _safe_svg_url(value):
    s = str(value or "").strip()
    if not s:
        return None
    if s.startswith("#") and not DANGEROUS_PROTO_RE.search(s):
        return s
    if SAFE_DATA_IMAGE_RE.match(s):
        return s
    return None


def sanitize_svg(raw_bytes, max_svg_bytes=DEFAULT_MAX_SVG_BYTES):
    """Validate and sanitize an SVG payload -> (clean_utf8_bytes, None) or (None, error)."""
    if not raw_bytes:
        return None, "empty SVG file"
    if len(raw_bytes) > max_svg_bytes:
        return None, "SVG exceeds size limit (%d bytes)" % max_svg_bytes
    if b"\x00" in raw_bytes:
        return None, "invalid SVG (contains NUL byte)"
    try:
        text = raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError:
        return None, "SVG must be valid UTF-8"

    if XML_DTD_RE.search(text):
        return None, "SVG DOCTYPE and XML entity declarations are forbidden"

    # Strip leading <?xml ...?> declaration before checking for other processing instructions.
    body = XML_DECL_RE.sub("", text, count=1)
    for m in XML_PI_RE.finditer(body):
        return None, "XML processing instructions are forbidden in SVG"

    try:
        root = ET.fromstring(body)
    except ET.ParseError:
        return None, "malformed SVG XML"

    if _local_name(root.tag) != "svg":
        return None, "SVG root element must be <svg>"

    def _clean_elem(elem):
        # Remove forbidden child elements in place.
        for child in list(elem):
            if not isinstance(child.tag, str) or _local_name(child.tag) in SVG_FORBIDDEN_TAGS:
                elem.remove(child)
            else:
                _clean_elem(child)

        # Sanitize attributes.
        for attr_key in list(elem.attrib.keys()):
            lname = _local_name(attr_key)
            val = elem.attrib.get(attr_key, "")
            if lname.startswith("on"):
                del elem.attrib[attr_key]
                continue
            if lname in SVG_URL_ATTRS:
                safe = _safe_svg_url(val)
                if safe is None:
                    del elem.attrib[attr_key]
                else:
                    elem.attrib[attr_key] = safe
                continue
            if lname == "style":
                cleaned = _sanitize_css_text(val)
                if cleaned.strip():
                    elem.attrib[attr_key] = cleaned
                else:
                    del elem.attrib[attr_key]
                continue
            # Reject dangerous protocol/url payloads in presentation attributes (e.g. fill, clip-path).
            if DANGEROUS_PROTO_RE.search(val) or "expression(" in val.lower():
                del elem.attrib[attr_key]
                continue
            if "url(" in val.lower():
                elem.attrib[attr_key] = _sanitize_css_text(val)

        if _local_name(elem.tag) == "style" and elem.text:
            elem.text = _sanitize_css_text(elem.text)

    _clean_elem(root)
    ET.register_namespace("", SVG_NS)
    ET.register_namespace("xlink", XLINK_NS)
    cleaned_bytes = ET.tostring(root, encoding="utf-8", xml_declaration=False)
    return cleaned_bytes, None


def _validate_raster_head(ext, head):
    if ext == ".png":
        return len(head) >= 24 and head[:8] == b"\x89PNG\r\n\x1a\n" and head[12:16] == b"IHDR"
    if ext in (".jpg", ".jpeg"):
        return len(head) >= 12 and head[:3] == b"\xff\xd8\xff"
    if ext == ".gif":
        return len(head) >= 14 and head[:6] in (b"GIF87a", b"GIF89a")
    if ext == ".webp":
        return len(head) >= 16 and head[:4] == b"RIFF" and head[8:12] == b"WEBP"
    return False


def _validate_glb(path, size):
    if size < 20:
        return "invalid GLB: file too small"
    with open(path, "rb") as fh:
        head = fh.read(20)
    if len(head) < 20:
        return "invalid GLB header"
    magic, version, total_len, chunk0_len, chunk0_type = struct.unpack("<4sIII4s", head)
    if magic != b"glTF":
        return "invalid GLB magic header (expected glTF)"
    if version != 2:
        return "unsupported glTF version (version 2 required)"
    if total_len != size:
        return "invalid GLB declared length (%d != %d bytes)" % (total_len, size)
    if chunk0_type != b"JSON" or chunk0_len <= 0 or (20 + chunk0_len) > total_len:
        return "invalid GLB JSON chunk header"
    return None


def _has_mpeg_frame_sync(buf):
    n = len(buf)
    i = 0
    # Skip optional leading zero padding.
    while i < n and buf[i] == 0:
        i += 1
    limit = min(n - 3, i + 4096)
    while i <= limit:
        if buf[i] == 0xFF and (buf[i + 1] & 0xE0) == 0xE0:
            version_bits = (buf[i + 1] >> 3) & 0x03
            layer_bits = (buf[i + 1] >> 1) & 0x03
            bitrate_idx = (buf[i + 2] >> 4) & 0x0F
            sample_idx = (buf[i + 2] >> 2) & 0x03
            if version_bits != 1 and layer_bits != 0 and bitrate_idx != 0x0F and sample_idx != 3:
                return True
        i += 1
    return False


def _validate_mp3(path, size):
    if size < 4:
        return "invalid MP3: file too small"
    with open(path, "rb") as fh:
        head = fh.read(4096)
    if len(head) >= 10 and head[:3] == b"ID3":
        ver_major = head[3]
        if ver_major in (2, 3, 4) and all(b < 0x80 for b in head[6:10]):
            return None
        return "invalid MP3 ID3v2 header"
    if _has_mpeg_frame_sync(head):
        return None
    return "invalid MP3: missing ID3v2 header or MPEG audio frame sync"


def _validate_other_binary(ext, path, size):
    with open(path, "rb") as fh:
        head = fh.read(64)
    if ext == ".ogg":
        return None if head.startswith(b"OggS") else "invalid OGG header"
    if ext == ".wav":
        return None if (len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WAVE") else "invalid WAV header"
    if ext == ".flac":
        return None if head.startswith(b"fLaC") else "invalid FLAC header"
    if ext == ".m4a":
        return None if (len(head) >= 12 and head[4:8] == b"ftyp") else "invalid M4A/MP4 container header"
    if ext == ".pdf":
        return None if head.startswith(b"%PDF-") else "invalid PDF header"
    if ext in (".json", ".csv", ".txt"):
        if size > 16 * 1024 * 1024:
            return "text/data asset exceeds 16 MiB validation ceiling"
        with open(path, "rb") as fh:
            raw = fh.read()
        if b"\x00" in raw:
            return "invalid text asset (contains NUL byte)"
        try:
            decoded = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            return "text asset must be valid UTF-8"
        if ext == ".json":
            try:
                json.loads(decoded)
            except ValueError:
                return "invalid JSON asset"
        return None
    return "unsupported asset format"


def validate_and_prepare_file(ext, staged_path, assets_cfg):
    """Validate a staged asset file on disk (sanitizing SVG in place).

    Returns (status_code, error_message_or_None, final_size, final_sha256).
    """
    ext = str(ext or "").lower()
    in_media = ext in assets_cfg["allowedExtensionsSet"]
    in_code = ext in assets_cfg.get("codeExtensionsSet", frozenset())
    if not in_media and not in_code:
        allowed = ", ".join(list(assets_cfg["allowedExtensions"]) + list(assets_cfg.get("codeExtensions", ())))
        return 415, "unsupported asset extension '%s' (allowed: %s)" % (ext, allowed), 0, ""

    if in_code and not in_media:
        return validate_code_text(staged_path, assets_cfg.get("maxCodeBytes", DEFAULT_MAX_CODE_BYTES))

    try:
        size = os.path.getsize(staged_path)
    except OSError:
        return 400, "staged asset file unavailable", 0, ""

    if size <= 0:
        return 400, "empty asset body", 0, ""
    if size > assets_cfg["maxAssetBytes"]:
        return 413, "asset exceeds maxAssetBytes (%d bytes)" % assets_cfg["maxAssetBytes"], 0, ""

    if ext in (".png", ".jpg", ".jpeg", ".gif", ".webp"):
        with open(staged_path, "rb") as fh:
            head = fh.read(32)
        if not _validate_raster_head(ext, head):
            return 415, "file bytes do not match declared raster image extension '%s'" % ext, 0, ""
        digest, final_size = sha256_file(staged_path)
        return 200, None, final_size, digest

    if ext == ".svg":
        if size > assets_cfg["maxSvgBytes"]:
            return 413, "SVG exceeds maxSvgBytes (%d bytes)" % assets_cfg["maxSvgBytes"], 0, ""
        with open(staged_path, "rb") as fh:
            raw = fh.read()
        cleaned, err = sanitize_svg(raw, max_svg_bytes=assets_cfg["maxSvgBytes"])
        if err:
            return 415, err, 0, ""
        with open(staged_path, "wb") as fh:
            fh.write(cleaned)
            fh.flush()
            os.fsync(fh.fileno())
        digest = hashlib.sha256(cleaned).hexdigest()
        return 200, None, len(cleaned), digest

    if ext == ".glb":
        err = _validate_glb(staged_path, size)
        if err:
            return 415, err, 0, ""
        digest, final_size = sha256_file(staged_path)
        return 200, None, final_size, digest

    if ext == ".mp3":
        err = _validate_mp3(staged_path, size)
        if err:
            return 415, err, 0, ""
        digest, final_size = sha256_file(staged_path)
        return 200, None, final_size, digest

    err = _validate_other_binary(ext, staged_path, size)
    if err:
        return 415, err, 0, ""
    digest, final_size = sha256_file(staged_path)
    return 200, None, final_size, digest


class ChunkedUploadStore:
    """In-memory metadata + disk-backed `.part` staging for resumable large uploads."""

    def __init__(self, ttl_seconds=UPLOAD_TTL_SECONDS):
        self._lock = threading.Lock()
        self._sessions = {}
        self._ttl = max(60, int(ttl_seconds))

    def _sweep_locked(self, now):
        expired = [uid for uid, s in self._sessions.items() if now - s["updatedAt"] > self._ttl]
        for uid in expired:
            s = self._sessions.pop(uid, None)
            if s:
                self._remove_part(s["partPath"])

    @staticmethod
    def _remove_part(part_path):
        try:
            if part_path and os.path.exists(part_path):
                os.unlink(part_path)
        except OSError:
            pass

    def create_session(self, owner_key, project, source_name, source_root, rel_path, fspath, ext,
                       total_size, expected_sha256="", skip_if_identical=True, overwrite=True):
        now = time.time()
        with self._lock:
            self._sweep_locked(now)
            open_count = sum(1 for s in self._sessions.values() if s["ownerKey"] == owner_key)
            if open_count >= MAX_OPEN_UPLOADS_PER_OWNER:
                return None, (429, "too many concurrent open upload sessions")
            uid = secrets.token_hex(16)
            stage_dir = os.path.join(source_root, UPLOAD_STAGING_DIR)
            try:
                os.makedirs(stage_dir, exist_ok=True)
                part_path = os.path.join(stage_dir, uid + ".part")
                with open(part_path, "wb"):
                    pass
            except OSError:
                return None, (500, "could not initialize upload staging file")
            rec = {
                "uploadId": uid,
                "ownerKey": owner_key,
                "project": project,
                "source": source_name,
                "sourceRoot": source_root,
                "relPath": rel_path,
                "fspath": fspath,
                "ext": ext,
                "totalSize": int(total_size),
                "received": 0,
                "expectedSha256": expected_sha256,
                "skipIfIdentical": bool(skip_if_identical),
                "overwrite": bool(overwrite),
                "partPath": part_path,
                "createdAt": now,
                "updatedAt": now,
                "ioLock": threading.Lock(),
            }
            self._sessions[uid] = rec
            return rec, None

    def get(self, uid, owner_key):
        if not re.fullmatch(r"[a-f0-9]{32}", str(uid or "")):
            return None
        now = time.time()
        with self._lock:
            self._sweep_locked(now)
            rec = self._sessions.get(uid)
            if not rec or rec["ownerKey"] != owner_key:
                return None
            rec["updatedAt"] = now
            return rec

    def pop(self, uid, owner_key):
        if not re.fullmatch(r"[a-f0-9]{32}", str(uid or "")):
            return None
        with self._lock:
            rec = self._sessions.get(uid)
            if not rec or rec["ownerKey"] != owner_key:
                return None
            return self._sessions.pop(uid)

    def abort(self, uid, owner_key):
        rec = self.pop(uid, owner_key)
        if not rec:
            return False
        with rec["ioLock"]:
            self._remove_part(rec["partPath"])
        return True
