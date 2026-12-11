#!/usr/bin/env python3
"""webdoc_audit.py - stdlib-only structured security audit logging.

Writes newline-delimited JSON records to `.webdoc-auth/audit.jsonl` (0600) with
size-based rotation. Never raises onto a request path.
"""
import json
import os
import threading
import time


DEFAULT_MAX_BYTES = 10 * 1024 * 1024
DEFAULT_BACKUPS = 5


def _safe_str(value, limit=256):
    if value is None:
        return None
    text = str(value).replace("\r", " ").replace("\n", " ")
    return text[:limit]


class AuditLogger:
    """Thread-safe rotating JSONL audit log for security-relevant events."""

    def __init__(self, path, max_bytes=DEFAULT_MAX_BYTES, backups=DEFAULT_BACKUPS, enabled=True):
        self.path = os.path.abspath(path) if path else None
        self.max_bytes = max(65536, int(max_bytes))
        self.backups = max(1, int(backups))
        self.enabled = bool(enabled and self.path)
        self._lock = threading.Lock()
        if self.enabled:
            try:
                os.makedirs(os.path.dirname(self.path) or ".", mode=0o700, exist_ok=True)
            except OSError:
                try:
                    os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
                except OSError:
                    pass

    def _rotate_locked(self):
        if not self.path or not os.path.exists(self.path):
            return
        try:
            if os.path.getsize(self.path) < self.max_bytes:
                return
        except OSError:
            return
        for idx in range(self.backups - 1, 0, -1):
            src = "%s.%d" % (self.path, idx)
            dst = "%s.%d" % (self.path, idx + 1)
            if os.path.exists(src):
                try:
                    os.replace(src, dst)
                except OSError:
                    pass
        try:
            os.replace(self.path, self.path + ".1")
        except OSError:
            pass

    def log(self, event, *, actor=None, auth_method="anonymous", token_id=None,
            ip=None, project=None, resource=None, outcome="allow", detail=None):
        """Record one security event. Never raises."""
        if not self.enabled or not self.path:
            return
        rec = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "event": _safe_str(event, 80),
            "outcome": _safe_str(outcome, 32),
            "auth": _safe_str(auth_method, 32),
            "actor": _safe_str(actor, 64),
            "tokenId": _safe_str(token_id, 32),
            "ip": _safe_str(ip, 64),
            "project": _safe_str(project, 64),
            "resource": _safe_str(resource, 256),
        }
        if detail is not None:
            if isinstance(detail, dict):
                rec["detail"] = {
                    _safe_str(k, 64): _safe_str(v, 256) if not isinstance(v, (int, float, bool, type(None))) else v
                    for k, v in list(detail.items())[:24]
                }
            else:
                rec["detail"] = _safe_str(detail, 256)
        line = (json.dumps(rec, separators=(",", ":"), ensure_ascii=True) + "\n").encode("utf-8")
        with self._lock:
            try:
                self._rotate_locked()
                try:
                    fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
                except OSError:
                    with open(self.path, "ab") as fh:
                        fh.write(line)
                    return
                with os.fdopen(fd, "ab") as fh:
                    fh.write(line)
            except OSError:
                pass


class NullAuditLogger:
    """No-op logger when auditing is disabled."""

    def log(self, *args, **kwargs):
        return None
