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

DEFAULT_MAX_ASSET_BYTES = 200 * 1024 * 1024        # 200 MiB
DEFAULT_MAX_INLINE_ASSET_BYTES = 16 * 1024 * 1024  # 16 MiB decoded base64 via MCP tool
DEFAULT_MAX_CHUNK_BYTES = 16 * 1024 * 1024         # 16 MiB per chunked HTTP request
DEFAULT_MAX_SVG_BYTES = 4 * 1024 * 1024            # 4 MiB raw SVG ceiling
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

    max_asset = max(1024, min(1024 * 1024 * 1024, _as_int(raw.get("maxAssetBytes"), DEFAULT_MAX_ASSET_BYTES)))
    max_inline = max(1024, min(32 * 1024 * 1024, max_asset, _as_int(raw.get("maxInlineAssetBytes"), DEFAULT_MAX_INLINE_ASSET_BYTES)))
    max_chunk = max(65536, min(64 * 1024 * 1024, max_asset, _as_int(raw.get("maxChunkBytes"), DEFAULT_MAX_CHUNK_BYTES)))
    max_svg = max(1024, min(16 * 1024 * 1024, max_asset, _as_int(raw.get("maxSvgBytes"), DEFAULT_MAX_SVG_BYTES)))
    return {
        "allowedExtensions": allowed,
        "allowedExtensionsSet": frozenset(allowed),
        "maxAssetBytes": max_asset,
        "maxInlineAssetBytes": max_inline,
        "maxChunkBytes": max_chunk,
        "maxSvgBytes": max_svg,
    }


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
    if ext not in assets_cfg["allowedExtensionsSet"]:
        allowed = ", ".join(assets_cfg["allowedExtensions"])
        return 415, "unsupported asset extension '%s' (allowed: %s)" % (ext, allowed), 0, ""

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
