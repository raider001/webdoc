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
from email.utils import formatdate, make_msgid
import html
import os
import re
import smtplib
import ssl
import threading
import time


HEADER_INJECT_RE = re.compile(r"[\r\n\x00]")
EMAIL_RE = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+$")
HEX_COLOR_RE = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")
HTTPS_URL_RE = re.compile(r"^https?://[^\s<>\"']+$", re.I)
MAX_BRAND_LOGO_BYTES = 256 * 1024
BRAND_LOGO_CID = "webdoc-brand-logo@webdoc.local"


def _safe_hex(value, default):
    s = str(value or "").strip()
    return s if HEX_COLOR_RE.match(s) else default


def _safe_url(value, https_only=False):
    s = str(value or "").strip()[:512]
    if not s or HEADER_INJECT_RE.search(s):
        return ""
    if https_only and not s.lower().startswith("https://"):
        return ""
    return s if HTTPS_URL_RE.match(s) else ""


def _sniff_image_type(data):
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png", "logo.png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpeg", "logo.jpg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "gif", "logo.gif"
    return None, None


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

    def __init__(self, raw, here=".", default_from_name="WebDocs"):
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
        self.from_name = _safe_header(raw.get("fromName") or default_from_name or "WebDocs", 80)
        self.timeout = max(2, min(60, int(raw.get("timeoutSec") or 15)))
        sink_file = raw.get("sinkFile")
        self.sink_file = os.path.abspath(os.path.join(here, sink_file)) if sink_file else None
        brand = raw.get("brand") if isinstance(raw.get("brand"), dict) else {}
        logo_file = str(brand.get("logoFile") or "").strip()
        self.brand = {
            "logo_file": os.path.abspath(os.path.join(here, logo_file)) if logo_file else None,
            "logo_url": _safe_url(brand.get("logoUrl"), https_only=True),
            "logo_alt": _safe_header(brand.get("logoAlt") or "", 80),
            "logo_width": max(32, min(320, int(brand.get("logoWidth") or 136))),
            "site_url": _safe_url(brand.get("siteUrl"), https_only=False),
            "tagline": _safe_header(brand.get("tagline") or "", 120),
            "footer_note": _safe_header(brand.get("footerNote") or "", 200),
            "bg_color": _safe_hex(brand.get("bgColor"), "#0f172a"),
            "card_color": _safe_hex(brand.get("cardColor"), "#1e293b"),
            "border_color": _safe_hex(brand.get("borderColor"), "#334155"),
            "text_color": _safe_hex(brand.get("textColor"), "#f8fafc"),
            "muted_color": _safe_hex(brand.get("mutedColor"), "#94a3b8"),
            "accent_color": _safe_hex(brand.get("accentColor"), "#38bdf8"),
            "accent_secondary": _safe_hex(brand.get("accentSecondary"), "#818cf8"),
        }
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

    def _load_brand_logo(self):
        """Read and validate optional local brand logo for CID inline attachment."""
        path = self.cfg.brand.get("logo_file")
        if not path:
            return None, None, None
        try:
            st = os.stat(path)
            if st.st_size <= 0 or st.st_size > MAX_BRAND_LOGO_BYTES:
                return None, None, None
            with open(path, "rb") as fh:
                data = fh.read(MAX_BRAND_LOGO_BYTES + 1)
            if len(data) > MAX_BRAND_LOGO_BYTES:
                return None, None, None
            subtype, filename = _sniff_image_type(data)
            if not subtype:
                return None, None, None
            return data, subtype, filename
        except OSError:
            return None, None, None

    def _render_otp_html(self, title, formatted, expires_minutes, client_ip, has_cid_logo):
        b = self.cfg.brand
        esc = lambda v: html.escape(str(v or ""), quote=True)
        bg = b["bg_color"]
        card = b["card_color"]
        border = b["border_color"]
        text = b["text_color"]
        muted = b["muted_color"]
        accent = b["accent_color"]
        accent2 = b["accent_secondary"]
        logo_w = b["logo_width"]
        logo_alt = esc(b["logo_alt"] or title)

        logo_src = ("cid:" + BRAND_LOGO_CID) if has_cid_logo else b["logo_url"]
        logo_block = ""
        if logo_src:
            logo_block = (
                '<tr><td align="center" style="padding:28px 32px 12px 32px;">'
                '<img src="%s" width="%d" alt="%s" '
                'style="display:block;width:%dpx;max-width:100%%;height:auto;border:0;outline:none;text-decoration:none;margin:0 auto;" />'
                '</td></tr>'
            ) % (esc(logo_src), logo_w, logo_alt, logo_w)

        tagline_html = ""
        if b["tagline"]:
            tagline_html = (
                '<p style="margin:6px 0 0 0;font-size:14px;line-height:1.45;color:%s;">%s</p>'
            ) % (muted, esc(b["tagline"]))

        ip_html = ""
        if client_ip:
            ip_html = (
                '<p style="margin:10px 0 0 0;font-size:12px;line-height:1.4;color:%s;'
                'font-family:ui-monospace,\'SF Mono\',Menlo,Consolas,monospace;">'
                'Requested from %s</p>'
            ) % (muted, esc(_safe_header(client_ip, 64)))

        cta_html = ""
        if b["site_url"]:
            cta_html = (
                '<tr><td align="center" style="padding:4px 32px 24px 32px;">'
                '<a href="%s" style="display:inline-block;padding:10px 22px;border-radius:8px;'
                'border:1px solid %s;background-color:%s;color:%s;font-size:13px;font-weight:600;'
                'text-decoration:none;letter-spacing:0.02em;">Open %s &rarr;</a>'
                '</td></tr>'
            ) % (esc(b["site_url"]), border, bg, accent2, esc(title))

        footer_extra = ""
        if b["footer_note"]:
            footer_extra = '<p style="margin:8px 0 0 0;font-size:12px;line-height:1.5;color:%s;">%s</p>' % (
                muted, esc(b["footer_note"])
            )

        preheader = esc("Your %s one-time sign-in code is %s (expires in %d minutes)." % (
            title, formatted, int(expires_minutes)
        ))

        return (
            '<!doctype html>'
            '<html lang="en">'
            '<head>'
            '<meta charset="utf-8" />'
            '<meta name="viewport" content="width=device-width,initial-scale=1" />'
            '<meta name="color-scheme" content="dark" />'
            '<meta name="supported-color-schemes" content="dark" />'
            '<title>%s</title>'
            '</head>'
            '<body style="margin:0;padding:0;background-color:%s;color:%s;'
            'font-family:system-ui,-apple-system,\'Segoe UI\',Roboto,Helvetica,Arial,sans-serif;'
            '-webkit-font-smoothing:antialiased;">'
            '<div style="display:none;max-height:0;overflow:hidden;opacity:0;mso-hide:all;">%s</div>'
            '<table role="presentation" width="100%%" cellpadding="0" cellspacing="0" border="0" '
            'style="background-color:%s;margin:0;padding:0;width:100%%;">'
            '<tr><td align="center" style="padding:36px 16px;">'
            '<table role="presentation" width="520" cellpadding="0" cellspacing="0" border="0" '
            'style="width:100%%;max-width:520px;background-color:%s;border:1px solid %s;'
            'border-radius:16px;overflow:hidden;border-collapse:separate;">'
            '<tr><td style="height:4px;line-height:4px;font-size:1px;background-color:%s;'
            'background-image:linear-gradient(90deg,%s 0%%,%s 100%%);">&nbsp;</td></tr>'
            '%s'
            '<tr><td align="center" style="padding:%s 32px 8px 32px;">'
            '<h1 style="margin:0;font-size:24px;font-weight:700;letter-spacing:-0.02em;line-height:1.2;color:%s;">%s</h1>'
            '%s'
            '</td></tr>'
            '<tr><td align="center" style="padding:18px 32px 10px 32px;">'
            '<span style="display:inline-block;padding:4px 12px;border-radius:999px;'
            'border:1px solid %s;background-color:%s;color:%s;font-size:11px;font-weight:700;'
            'letter-spacing:0.12em;text-transform:uppercase;">One-Time Sign-In Code</span>'
            '</td></tr>'
            '<tr><td align="center" style="padding:8px 32px 20px 32px;">'
            '<table role="presentation" width="100%%" cellpadding="0" cellspacing="0" border="0" '
            'style="width:100%%;background-color:%s;border:1px solid %s;border-top:2px solid %s;border-radius:12px;">'
            '<tr><td align="center" style="padding:24px 16px;">'
            '<div style="font-family:ui-monospace,\'SF Mono\',\'Cascadia Mono\',Menlo,Consolas,monospace;'
            'font-size:34px;font-weight:700;letter-spacing:6px;line-height:1.2;color:%s;'
            'user-select:all;-webkit-user-select:all;">%s</div>'
            '<p style="margin:12px 0 0 0;font-size:13px;line-height:1.4;color:%s;">'
            'Expires in <strong style="color:%s;">%d minutes</strong> &middot; Single-use only</p>'
            '%s'
            '</td></tr>'
            '</table>'
            '</td></tr>'
            '%s'
            '<tr><td style="padding:0 32px;"><div style="height:1px;background-color:%s;font-size:1px;line-height:1px;">&nbsp;</div></td></tr>'
            '<tr><td align="center" style="padding:18px 32px 26px 32px;">'
            '<p style="margin:0;font-size:12px;line-height:1.55;color:%s;">'
            'If you did not request this sign-in code, you can safely ignore this email &mdash; '
            'nobody can access your account without it.</p>'
            '%s'
            '</td></tr>'
            '</table>'
            '</td></tr>'
            '</table>'
            '</body>'
            '</html>'
        ) % (
            esc(title), bg, text, preheader, bg, card, border,
            accent, accent, accent2, logo_block,
            ("6px" if logo_src else "28px"), text, esc(title), tagline_html,
            border, bg, accent2,
            bg, border, accent, text, esc(formatted),
            muted, text, int(expires_minutes), ip_html,
            cta_html, border, muted, footer_extra,
        )

    def build_otp_message(self, to_email, code, site_title="WebDocs", expires_minutes=10, client_ip=""):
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

        logo_bytes, logo_subtype, logo_filename = self._load_brand_logo()
        html_body = self._render_otp_html(title, formatted, expires_minutes, client_ip, bool(logo_bytes))

        msg = EmailMessage()
        from_addr_clean = _safe_header(self.cfg.from_addr, 254)
        from_domain = from_addr_clean.rsplit("@", 1)[1] if "@" in from_addr_clean else "localhost"
        from_header = "%s <%s>" % (self.cfg.from_name, from_addr_clean) \
            if self.cfg.from_name else from_addr_clean
        msg["From"] = from_header
        msg["To"] = to_clean
        msg["Subject"] = _safe_header(subject, 200)
        msg["Date"] = formatdate(localtime=False)
        msg["Message-ID"] = make_msgid(domain=from_domain)
        msg["Auto-Submitted"] = "auto-generated"
        msg.set_content(body)
        msg.add_alternative(html_body, subtype="html")
        if logo_bytes:
            html_part = msg.get_payload()[1]
            html_part.add_related(
                logo_bytes,
                maintype="image",
                subtype=logo_subtype,
                cid="<%s>" % BRAND_LOGO_CID,
                filename=logo_filename,
                disposition="inline",
            )
        return msg, {
            "to": to_clean,
            "subject": subject,
            "code": code,
            "formatted": formatted,
            "body": body,
            "html": html_body,
            "hasLogo": bool(logo_bytes),
        }

    def send_otp(self, to_email, code, site_title="WebDocs", expires_minutes=10, client_ip=""):
        msg, info = self.build_otp_message(to_email, code, site_title, expires_minutes, client_ip)
        to_clean = info["to"]
        formatted = info["formatted"]

        if self.cfg.sink == "memory":
            with self._lock:
                self.sent.append({
                    "to": to_clean,
                    "subject": info["subject"],
                    "code": code,
                    "body": info["body"],
                    "html": info["html"],
                    "hasLogo": info["hasLogo"],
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
