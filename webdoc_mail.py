#!/usr/bin/env python3
"""webdoc_mail.py - stdlib-only outbound SMTP delivery for passwordless OTP login.

Zero third-party dependencies. Supports:
  * TLS-verified SMTP over SSL (port 465) or STARTTLS (port 587)
  * Internal Docker outbound-only relay (allowInsecureRelay: true, e.g. smtp-relay:25/587)
  * Local dev / test sinks ("console", "file", "memory") requiring no live SMTP server

Credentials are ALWAYS read from an environment variable (default WEBDOC_SMTP_PASSWORD),
never stored in plaintext inside config.json.
"""
from email.message import EmailMessage
import os
import re
import smtplib
import ssl
import threading
import time


HEADER_INJECT_RE = re.compile(r"[\r\n\x00]")
EMAIL_RE = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+$")


def normalize_email(addr):
    return str(addr or "").strip().lower()


def validate_email(addr):
    clean = normalize_email(addr)
    if not clean or len(clean) > 254 or HEADER_INJECT_RE.search(clean) or not EMAIL_RE.match(clean):
        return False, "A valid email address is required."
    return True, ""


def _safe_header(value, limit=200):
    return HEADER_INJECT_RE.sub(" ", str(value or "")).strip()[:limit]


class SmtpConfig:
    """Parsed `auth.smtp` configuration."""

    def __init__(self, raw, here="."):
        raw = raw if isinstance(raw, dict) else {}
        self.sink = str(raw.get("sink") or "smtp").strip().lower()
        if self.sink not in ("smtp", "console", "file", "memory"):
            raise ValueError("auth.smtp.sink must be one of smtp, console, file, memory")
        if raw.get("password"):
            raise ValueError(
                "auth.smtp.password must not be placed in config.json; "
                "set auth.smtp.passwordEnv and export the password in the environment"
            )
        self.host = str(raw.get("host") or "").strip()
        self.port = int(raw.get("port") or 587)
        self.use_ssl = bool(raw.get("useSsl", self.port == 465))
        self.starttls = bool(raw.get("starttls", not self.use_ssl))
        self.allow_insecure_relay = bool(raw.get("allowInsecureRelay", False))
        self.username = str(raw.get("username") or "").strip()
        self.password_env = str(raw.get("passwordEnv") or "WEBDOC_SMTP_PASSWORD").strip()
        self.from_addr = str(raw.get("from") or "noreply@localhost").strip()
        self.from_name = _safe_header(raw.get("fromName") or "WebDocs", 80)
        self.timeout = max(2, min(60, int(raw.get("timeoutSec") or 15)))
        sink_file = raw.get("sinkFile")
        self.sink_file = os.path.abspath(os.path.join(here, sink_file)) if sink_file else None
        if self.sink == "smtp" and self.host:
            if not self.use_ssl and not self.starttls and not self.allow_insecure_relay:
                raise ValueError(
                    "auth.smtp requires TLS (useSsl or starttls) unless allowInsecureRelay is true"
                )

    @property
    def configured(self):
        return self.sink != "smtp" or bool(self.host)

    def password(self):
        return os.environ.get(self.password_env, "") if self.password_env else ""


class Mailer:
    """Outbound-only email dispatcher with strict header sanitization."""

    def __init__(self, cfg):
        self.cfg = cfg
        self._lock = threading.Lock()
        self.sent = []  # populated when sink == "memory" (for automated tests)

    def send_otp(self, to_email, code, site_title="WebDocs", expires_minutes=10, client_ip=""):
        ok, err = validate_email(to_email)
        if not ok:
            raise ValueError(err)
        to_clean = normalize_email(to_email)
        title = _safe_header(site_title or "WebDocs", 80)
        # Format 8-digit code as XXXX-XXXX for readability while keeping digits-only verify.
        formatted = "%s-%s" % (code[:4], code[4:]) if len(code) == 8 else code
        subject = "%s sign-in code: %s" % (title, formatted)
        ip_line = ("\nRequest IP: %s\n" % _safe_header(client_ip, 64)) if client_ip else "\n"
        body = (
            "Your one-time sign-in code for %s is:\n\n"
            "    %s\n\n"
            "This code expires in %d minutes and can only be used once.\n"
            "%s"
            "If you did not request this sign-in code, you can safely ignore this email "
            "and notify your administrator.\n"
        ) % (title, formatted, int(expires_minutes), ip_line)

        if self.cfg.sink == "memory":
            with self._lock:
                self.sent.append({
                    "to": to_clean,
                    "subject": subject,
                    "code": code,
                    "body": body,
                    "ts": time.time(),
                })
                if len(self.sent) > 256:
                    self.sent = self.sent[-256:]
            return True

        if self.cfg.sink == "console":
            print("  [mail:console] OTP for %s -> %s (expires %dm)" % (to_clean, formatted, int(expires_minutes)))
            return True

        if self.cfg.sink == "file":
            if not self.cfg.sink_file:
                raise RuntimeError("auth.smtp.sinkFile is required when sink='file'")
            os.makedirs(os.path.dirname(self.cfg.sink_file) or ".", exist_ok=True)
            line = "%s\t%s\t%s\n" % (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), to_clean, code)
            with self._lock:
                try:
                    fd = os.open(self.cfg.sink_file, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
                    with os.fdopen(fd, "a", encoding="utf-8") as fh:
                        fh.write(line)
                except OSError:
                    with open(self.cfg.sink_file, "a", encoding="utf-8") as fh:
                        fh.write(line)
            return True

        # Standard outbound SMTP delivery (TLS verified unless explicit internal relay).
        if not self.cfg.host:
            raise RuntimeError("SMTP host is not configured")
        msg = EmailMessage()
        from_header = "%s <%s>" % (self.cfg.from_name, _safe_header(self.cfg.from_addr, 254)) \
            if self.cfg.from_name else _safe_header(self.cfg.from_addr, 254)
        msg["From"] = from_header
        msg["To"] = to_clean
        msg["Subject"] = _safe_header(subject, 200)
        msg["Auto-Submitted"] = "auto-generated"
        msg.set_content(body)

        ctx = ssl.create_default_context()
        if self.cfg.use_ssl:
            with smtplib.SMTP_SSL(self.cfg.host, self.cfg.port, timeout=self.cfg.timeout, context=ctx) as conn:
                if self.cfg.username:
                    conn.login(self.cfg.username, self.cfg.password())
                conn.send_message(msg)
        else:
            with smtplib.SMTP(self.cfg.host, self.cfg.port, timeout=self.cfg.timeout) as conn:
                conn.ehlo()
                if self.cfg.starttls:
                    conn.starttls(context=ctx)
                    conn.ehlo()
                if self.cfg.username:
                    conn.login(self.cfg.username, self.cfg.password())
                conn.send_message(msg)
        return True
