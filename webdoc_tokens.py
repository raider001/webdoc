#!/usr/bin/env python3
"""webdoc_tokens.py - stdlib-only scoped, revocable Bearer API tokens for MCP.

Tokens are bound to a live user account (inheriting their current groups,
admin flag, and disabled state) and narrowed by explicit scopes, mandatory
expiration, and optional project/source/path-prefix confinement.

Only the SHA-256 hash of each secret is stored on disk (0600 atomic writes);
the raw secret is returned once at creation time.
"""
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time

import webdoc_auth


TOKEN_PREFIX = "wdt_"
TOKEN_FULL_RE = re.compile(r"^wdt_([a-f0-9]{12})_([A-Za-z0-9_-]{32,128})$")

ALL_SCOPES = (
    "docs:read",
    "docs:write",
    "images:write",
    "assets:write",
    "assets:delete",
    "docs:delete",
    "docs:restore",
    "acl:write",
    "runs:execute",
)
ALL_SCOPES_SET = frozenset(ALL_SCOPES)
ADMIN_ONLY_SCOPES = frozenset({"docs:restore"})
ACL_REQUIRED_SCOPES = frozenset({"acl:write"})
_UNSET = object()


def _sha256_hex(text):
    return hashlib.sha256(str(text or "").encode("utf-8")).hexdigest()


def _clean_scopes(scopes):
    if not isinstance(scopes, (list, tuple, set, frozenset)):
        return []
    out = []
    seen = set()
    for s in scopes:
        key = str(s or "").strip().lower()
        if key in ALL_SCOPES_SET and key not in seen:
            seen.add(key)
            out.append(key)
    return out


def _clean_prefixes(prefixes):
    if not prefixes:
        return []
    if not isinstance(prefixes, (list, tuple)):
        return []
    out = []
    for raw in prefixes[:64]:
        p = str(raw or "").replace("\\", "/").strip().strip("/")
        if not p or ".." in p.split("/") or any(seg.startswith(".") for seg in p.split("/")):
            continue
        if p not in out:
            out.append(p)
    return out


def _clean_names(names):
    if not names:
        return []
    if not isinstance(names, (list, tuple)):
        return []
    out = []
    for raw in names[:64]:
        n = str(raw or "").strip()
        if n and re.fullmatch(r"[A-Za-z0-9_-]+", n) and n not in out:
            out.append(n)
    return out


class TokenContext:
    """Verified token metadata attached to an authenticated MCP request."""

    __slots__ = ("id", "name", "owner", "scopes", "projects", "sources", "path_prefixes", "expires_at")

    def __init__(self, rec):
        self.id = rec["id"]
        self.name = rec["name"]
        self.owner = rec["owner"]
        self.scopes = frozenset(rec.get("scopes") or ())
        self.projects = frozenset(rec.get("projects") or ()) or None
        self.sources = frozenset(rec.get("sources") or ()) or None
        self.path_prefixes = tuple(rec.get("pathPrefixes") or ())
        self.expires_at = float(rec.get("expiresAt") or 0)

    def has_scope(self, scope):
        return scope in self.scopes

    def allows_project(self, project_name):
        if self.projects is None:
            return True
        return project_name in self.projects

    def allows_source(self, source_name):
        if self.sources is None:
            return True
        return source_name in self.sources

    def allows_path(self, doc_or_rel_path):
        """Check whether `<source>/<rel>` falls within configured pathPrefixes."""
        clean = str(doc_or_rel_path or "").replace("\\", "/").strip("/")
        if self.sources is not None:
            src = clean.split("/", 1)[0]
            if src not in self.sources:
                return False
        if not self.path_prefixes:
            return True
        clean_lc = clean.lower()
        for pre in self.path_prefixes:
            pre_lc = pre.lower()
            if clean_lc == pre_lc or clean_lc.startswith(pre_lc + "/"):
                return True
        return False


def public_token(rec):
    """Metadata safe to return to browsers/CLIs (never the secret hash)."""
    now = time.time()
    exp = float(rec.get("expiresAt") or 0)
    return {
        "id": rec.get("id"),
        "name": rec.get("name"),
        "owner": rec.get("owner"),
        "scopes": list(rec.get("scopes") or []),
        "projects": list(rec.get("projects") or []),
        "sources": list(rec.get("sources") or []),
        "pathPrefixes": list(rec.get("pathPrefixes") or []),
        "createdAt": rec.get("createdAt") or "",
        "createdBy": rec.get("createdBy") or "",
        "updatedAt": rec.get("updatedAt") or "",
        "updatedBy": rec.get("updatedBy") or "",
        "expiresAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(exp)) if exp else "",
        "expired": bool(exp and now >= exp),
        "revoked": bool(rec.get("revoked")),
        "lastUsedAt": rec.get("lastUsedAt") or "",
    }


class TokenStore:
    """JSON-backed API token registry stored alongside users.json."""

    def __init__(self, path, max_days=90, max_tokens_per_user=25):
        self.path = os.path.abspath(path)
        self.max_days = max(1, min(365, int(max_days)))
        self.max_tokens_per_user = max(1, int(max_tokens_per_user))
        self._lock = threading.RLock()
        self._tokens = {}  # id -> record
        self._last_touch = {}  # id -> monotonic timestamp
        self._stat_sig = None
        try:
            os.makedirs(os.path.dirname(self.path) or ".", mode=0o700, exist_ok=True)
        except OSError:
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        self._load()

    def _file_sig(self):
        try:
            st = os.stat(self.path)
            return (st.st_mtime_ns, st.st_size)
        except OSError:
            return None

    def _maybe_reload(self):
        """Reload tokens.json if modified externally (e.g., via manage_tokens.py CLI)."""
        with self._lock:
            sig = self._file_sig()
            if sig != self._stat_sig:
                self._load()

    def _load(self):
        with self._lock:
            try:
                with open(self.path, encoding="utf-8") as fh:
                    data = json.load(fh)
            except FileNotFoundError:
                self._tokens = {}
                self._stat_sig = None
                return
            except (OSError, ValueError) as e:
                raise RuntimeError("could not read token store %s: %s" % (self.path, e))
            loaded = {}
            for rec in (data.get("tokens") or []):
                tid = str(rec.get("id") or "").strip()
                if not tid:
                    continue
                loaded[tid] = {
                    "id": tid,
                    "name": webdoc_auth.clean_display_name(rec.get("name"), tid)[:64],
                    "owner": str(rec.get("owner") or "").strip(),
                    "ownerLc": webdoc_auth.normalize_username(rec.get("owner")),
                    "secretHash": str(rec.get("secretHash") or ""),
                    "scopes": _clean_scopes(rec.get("scopes")),
                    "projects": _clean_names(rec.get("projects")),
                    "sources": _clean_names(rec.get("sources")),
                    "pathPrefixes": _clean_prefixes(rec.get("pathPrefixes")),
                    "createdAt": str(rec.get("createdAt") or ""),
                    "createdBy": str(rec.get("createdBy") or ""),
                    "updatedAt": str(rec.get("updatedAt") or ""),
                    "updatedBy": str(rec.get("updatedBy") or ""),
                    "expiresAt": float(rec.get("expiresAt") or 0),
                    "revoked": bool(rec.get("revoked")),
                    "lastUsedAt": str(rec.get("lastUsedAt") or ""),
                }
            self._tokens = loaded
            self._stat_sig = self._file_sig()

    def _save(self):
        with self._lock:
            payload = {"version": 1, "tokens": [self._tokens[k] for k in sorted(self._tokens)]}
            tmp = self.path + ".tmp"
            try:
                fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                handle = os.fdopen(fd, "w", encoding="utf-8")
            except OSError:
                handle = open(tmp, "w", encoding="utf-8")
            with handle as fh:
                json.dump(payload, fh, indent=2)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.path)
            self._stat_sig = self._file_sig()

    def create(self, owner, name, scopes, *, created_by=None, expires_days=30,
               projects=None, sources=None, path_prefixes=None):
        """Create a new scoped token. -> (raw_token, public_record) or (None, error)."""
        clean_scopes = _clean_scopes(scopes)
        if not clean_scopes:
            return None, "At least one valid scope is required."
        label = webdoc_auth.clean_display_name(name, "")
        if not label:
            return None, "A token name is required."
        try:
            days = float(expires_days)
        except (TypeError, ValueError):
            return None, "Invalid expiry duration."
        if days <= 0 or days > self.max_days:
            return None, "Token lifetime must be between 1 and %d days." % self.max_days

        owner_lc = webdoc_auth.normalize_username(owner)
        now = time.time()
        with self._lock:
            self._maybe_reload()
            active = sum(
                1 for r in self._tokens.values()
                if r["ownerLc"] == owner_lc and not r["revoked"] and r["expiresAt"] > now
            )
            if active >= self.max_tokens_per_user:
                return None, "Maximum active tokens (%d) reached for this account." % self.max_tokens_per_user
            tid = secrets.token_hex(6)
            while tid in self._tokens:
                tid = secrets.token_hex(6)
            secret = secrets.token_urlsafe(32)
            raw_token = "%s%s_%s" % (TOKEN_PREFIX, tid, secret)
            rec = {
                "id": tid,
                "name": label[:64],
                "owner": str(owner).strip(),
                "ownerLc": owner_lc,
                "secretHash": _sha256_hex(raw_token),
                "scopes": clean_scopes,
                "projects": _clean_names(projects),
                "sources": _clean_names(sources),
                "pathPrefixes": _clean_prefixes(path_prefixes),
                "createdAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
                "createdBy": str(created_by or owner).strip(),
                "updatedAt": "",
                "updatedBy": "",
                "expiresAt": now + days * 86400.0,
                "revoked": False,
                "lastUsedAt": "",
            }
            self._tokens[tid] = rec
            self._save()
            return raw_token, public_token(rec)

    def verify(self, raw_token):
        """Constant-time verify a Bearer token. -> TokenContext or None."""
        m = TOKEN_FULL_RE.match(str(raw_token or "").strip())
        if not m:
            return None
        tid = m.group(1)
        got_hash = _sha256_hex(raw_token.strip())
        now = time.time()
        with self._lock:
            self._maybe_reload()
            rec = self._tokens.get(tid)
            if not rec:
                return None
            if not hmac.compare_digest(got_hash, rec.get("secretHash") or ""):
                return None
            if rec.get("revoked"):
                return None
            if rec.get("expiresAt", 0) <= now:
                return None
            # Throttle disk writes for lastUsedAt to at most once per 5 minutes.
            mono = time.monotonic()
            if mono - self._last_touch.get(tid, -9999.0) >= 300.0:
                self._last_touch[tid] = mono
                rec["lastUsedAt"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
                try:
                    self._save()
                except OSError:
                    pass
            return TokenContext(dict(rec))

    def list_tokens(self, owner=None):
        owner_lc = webdoc_auth.normalize_username(owner) if owner else None
        with self._lock:
            self._maybe_reload()
            rows = [
                public_token(r) for r in self._tokens.values()
                if owner_lc is None or r["ownerLc"] == owner_lc
            ]
        rows.sort(key=lambda r: (r["revoked"], r["expired"], r["createdAt"]))
        return rows

    def get(self, token_id):
        with self._lock:
            self._maybe_reload()
            rec = self._tokens.get(str(token_id or "").strip())
            return dict(rec) if rec else None

    def update(self, token_id, *, owner=None, name=_UNSET, scopes=_UNSET,
               projects=_UNSET, sources=_UNSET, path_prefixes=_UNSET, updated_by=None):
        """Update an active token's label/scopes/project/source/prefix confinement in place.

        Leaves id, owner, secretHash, expiry, and creation metadata untouched.
        Returns `(public_record, None)` on success or `(None, error_message)`.
        """
        tid = str(token_id or "").strip()
        owner_lc = webdoc_auth.normalize_username(owner) if owner else None
        now = time.time()
        with self._lock:
            self._maybe_reload()
            rec = self._tokens.get(tid)
            if not rec:
                return None, "token not found"
            if owner_lc is not None and rec["ownerLc"] != owner_lc:
                return None, "token not found"
            if rec.get("revoked"):
                return None, "Cannot update a revoked token."
            if rec.get("expiresAt", 0) <= now:
                return None, "Cannot update an expired token."

            new_name = rec["name"]
            if name is not _UNSET:
                cleaned_label = webdoc_auth.clean_display_name(name, "")
                if not cleaned_label:
                    return None, "A token name is required."
                new_name = cleaned_label[:64]

            new_scopes = rec["scopes"]
            if scopes is not _UNSET:
                cleaned_scopes = _clean_scopes(scopes)
                if not cleaned_scopes:
                    return None, "At least one valid scope is required."
                new_scopes = cleaned_scopes

            new_projects = rec["projects"] if projects is _UNSET else _clean_names(projects)
            new_sources = rec["sources"] if sources is _UNSET else _clean_names(sources)
            new_prefixes = rec["pathPrefixes"] if path_prefixes is _UNSET else _clean_prefixes(path_prefixes)

            rec["name"] = new_name
            rec["scopes"] = new_scopes
            rec["projects"] = new_projects
            rec["sources"] = new_sources
            rec["pathPrefixes"] = new_prefixes
            rec["updatedAt"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
            rec["updatedBy"] = str(updated_by or rec["owner"]).strip()
            self._save()
            return public_token(rec), None

    def revoke(self, token_id, *, owner=None):
        """Revoke one token. If owner is given, require ownership."""
        tid = str(token_id or "").strip()
        owner_lc = webdoc_auth.normalize_username(owner) if owner else None
        with self._lock:
            self._maybe_reload()
            rec = self._tokens.get(tid)
            if not rec:
                return False
            if owner_lc is not None and rec["ownerLc"] != owner_lc:
                return False
            if not rec["revoked"]:
                rec["revoked"] = True
                self._save()
            return True

    def revoke_user(self, username):
        """Revoke every token owned by `username` (e.g., when user is deleted)."""
        owner_lc = webdoc_auth.normalize_username(username)
        changed = False
        with self._lock:
            self._maybe_reload()
            for rec in self._tokens.values():
                if rec["ownerLc"] == owner_lc and not rec["revoked"]:
                    rec["revoked"] = True
                    changed = True
            if changed:
                self._save()
        return changed
