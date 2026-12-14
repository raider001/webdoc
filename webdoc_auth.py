#!/usr/bin/env python3
"""webdoc_auth.py - stdlib-only accounts, sessions, Email OTP, and TOTP 2FA.

Companion to serve.py / webdoc_index.py, written against the same constraints:
Python standard library ONLY (no third-party packages, no Node, no build step).
It owns:

  * UserStore      - on-disk account file (JSON), scrypt/PBKDF2 password hashing,
                     unique emails, and encrypted-at-rest TOTP 2FA + recovery codes.
  * SessionStore   - session tokens (SHA-256 keyed; optionally persisted to disk
                     so logins survive server restarts cleanly).
  * OtpStore       - in-memory 8-digit CSPRNG email login codes (SHA-256 keyed,
                     10m TTL, single-use, 5-attempt cap, 60s resend cooldown).
  * ChallengeStore - in-memory short-lived 2FA login challenge tokens.
  * RateLimiter    - atomic reservation + sliding-window failure limiter.
  * AuthConfig     - parsed `auth` block + Principal.

Authorisation (who may read/modify WHICH document) lives in webdoc_access.py;
this module answers "who is this request".

DISABLED BY DEFAULT. With no `auth` block in config.json, AuthConfig.enabled is
False and serve.py behaves as before unless bound publicly.
"""
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import struct
import threading
import time
import urllib.parse

import webdoc_mail

# ---- cookie / header names -------------------------------------------------
SESSION_COOKIE = "wd_session"
CSRF_COOKIE = "wd_csrf"            # readable by JS on purpose (double-submit)
HOST_SESSION_COOKIE = "__Host-wd_session"
HOST_CSRF_COOKIE = "__Host-wd_csrf"
CSRF_HEADER = "X-WebDoc-CSRF"


def session_cookie_name(secure=False):
    return HOST_SESSION_COOKIE if secure else SESSION_COOKIE


def csrf_cookie_name(secure=False):
    return HOST_CSRF_COOKIE if secure else CSRF_COOKIE


# ---- password hashing ------------------------------------------------------
# Prefer memory-hard hashlib.scrypt when OpenSSL exposes it; fall back to
# OWASP-aligned PBKDF2-HMAC-SHA256 (600,000 iterations). Both verify in
# constant time, and legacy PBKDF2 hashes transparently upgrade on login.
HASH_SCHEME = "pbkdf2_sha256"
SCRYPT_SCHEME = "scrypt"
DEFAULT_ITERATIONS = 600000
MIN_ITERATIONS = 50000
DEFAULT_SCRYPT_N = 16384
DEFAULT_SCRYPT_R = 8
DEFAULT_SCRYPT_P = 1
SALT_BYTES = 16
KEY_BYTES = 32
HAS_SCRYPT = hasattr(hashlib, "scrypt")

# Concurrency cap on slow password hashing to prevent CPU exhaustion bursts.
HASH_SEMAPHORE = threading.BoundedSemaphore(max(2, min(8, (os.cpu_count() or 2))))

MAX_PASSWORD_LENGTH = 1024

USERNAME_RE = re.compile(r'^[A-Za-z0-9](?:[A-Za-z0-9._-]{1,30}[A-Za-z0-9])$')
GROUP_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9 ._-]{0,30}[A-Za-z0-9]$')
CONTROL_RE = re.compile(r'[\x00-\x1f\x7f]')
TOKEN_RE = re.compile(r'^[A-Za-z0-9_-]{16,128}$')


def b64e(raw):
    return base64.b64encode(raw).decode("ascii")


def b64d(text):
    return base64.b64decode(text.encode("ascii"))


def hash_password(password, iterations=DEFAULT_ITERATIONS, salt=None, scheme=None):
    """Hash a password with scrypt (preferred) or PBKDF2-HMAC-SHA256."""
    use_scrypt = (scheme == SCRYPT_SCHEME) or (
        scheme is None and HAS_SCRYPT and int(iterations) >= DEFAULT_ITERATIONS
    )
    salt = salt if salt is not None else secrets.token_bytes(SALT_BYTES)
    with HASH_SEMAPHORE:
        if use_scrypt and HAS_SCRYPT:
            n, r, p = DEFAULT_SCRYPT_N, DEFAULT_SCRYPT_R, DEFAULT_SCRYPT_P
            key = hashlib.scrypt(
                password.encode("utf-8"), salt=salt, n=n, r=r, p=p,
                maxmem=64 * 1024 * 1024, dklen=KEY_BYTES,
            )
            return "%s$%d$%d$%d$%s$%s" % (SCRYPT_SCHEME, n, r, p, b64e(salt), b64e(key))
        iters = max(MIN_ITERATIONS, int(iterations))
        key = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iters, KEY_BYTES)
        return "%s$%d$%s$%s" % (HASH_SCHEME, iters, b64e(salt), b64e(key))


def verify_password(password, stored):
    """Constant-time verify against a stored scrypt or PBKDF2 hash string."""
    try:
        raw = str(stored or "")
        parts = raw.split("$")
        if not parts:
            return False
        if parts[0] == SCRYPT_SCHEME and len(parts) == 6 and HAS_SCRYPT:
            n, r, p = int(parts[1]), int(parts[2]), int(parts[3])
            if n < 1024 or n > 1048576 or r < 1 or r > 32 or p < 1 or p > 16:
                return False
            salt, expected = b64d(parts[4]), b64d(parts[5])
            with HASH_SEMAPHORE:
                got = hashlib.scrypt(
                    password.encode("utf-8"), salt=salt, n=n, r=r, p=p,
                    maxmem=128 * 1024 * 1024, dklen=len(expected),
                )
            return hmac.compare_digest(got, expected)
        if parts[0] == HASH_SCHEME and len(parts) == 4:
            iters = int(parts[1])
            if iters < 1000 or iters > 10000000:
                return False
            salt, expected = b64d(parts[2]), b64d(parts[3])
            with HASH_SEMAPHORE:
                got = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iters, len(expected))
            return hmac.compare_digest(got, expected)
        return False
    except Exception:
        return False


def needs_rehash(stored, target_iterations=DEFAULT_ITERATIONS):
    """True when an account's stored hash should be transparently upgraded on login."""
    raw = str(stored or "")
    if not raw:
        return False
    parts = raw.split("$")
    if parts[0] == SCRYPT_SCHEME:
        return False
    if parts[0] == HASH_SCHEME and len(parts) == 4:
        if HAS_SCRYPT and int(target_iterations) >= DEFAULT_ITERATIONS:
            return True
        try:
            return int(parts[1]) < int(target_iterations)
        except ValueError:
            return True
    return False


_dummy_lock = threading.Lock()
_dummy_hashes = {}


def _dummy_hash(iterations):
    key = ("scrypt" if (HAS_SCRYPT and int(iterations) >= DEFAULT_ITERATIONS) else int(iterations))
    with _dummy_lock:
        h = _dummy_hashes.get(key)
        if h is None:
            h = hash_password(secrets.token_urlsafe(24), iterations)
            _dummy_hashes[key] = h
        return h


def burn_password_time(iterations):
    """Spend a verification's worth of CPU on a hash that cannot match."""
    verify_password("x" * 24, _dummy_hash(iterations))


# ---- at-rest secret encryption (stdlib authenticated SHA-256-CTR) ----------
def _derive_enc_keys(master_key):
    raw = str(master_key or "").encode("utf-8")
    enc_k = hashlib.sha256(b"webdoc-totp-enc-v1:" + raw).digest()
    mac_k = hashlib.sha256(b"webdoc-totp-mac-v1:" + raw).digest()
    return enc_k, mac_k


def _ctr_xor(enc_k, nonce, data):
    out = bytearray(len(data))
    blk_idx = 0
    pos = 0
    while pos < len(data):
        ks = hashlib.sha256(enc_k + nonce + struct.pack(">I", blk_idx)).digest()
        take = min(len(ks), len(data) - pos)
        for i in range(take):
            out[pos + i] = data[pos + i] ^ ks[i]
        pos += take
        blk_idx += 1
    return bytes(out)


def encrypt_secret(plaintext, master_key):
    """Encrypt a TOTP secret when master_key is configured; else store prefixed raw."""
    if not plaintext:
        return ""
    if not master_key:
        return "raw:" + str(plaintext)
    enc_k, mac_k = _derive_enc_keys(master_key)
    nonce = secrets.token_bytes(16)
    ct = _ctr_xor(enc_k, nonce, str(plaintext).encode("utf-8"))
    tag = hmac.new(mac_k, b"v1:" + nonce + ct, hashlib.sha256).digest()
    return "enc1$%s$%s$%s" % (b64e(nonce), b64e(ct), b64e(tag))


def decrypt_secret(stored, master_key):
    """Decrypt a stored TOTP secret. Returns '' on missing/invalid/wrong key."""
    raw = str(stored or "")
    if not raw:
        return ""
    if raw.startswith("raw:"):
        return raw[4:]
    if raw.startswith("enc1$"):
        if not master_key:
            return ""
        try:
            _, nonce_b64, ct_b64, tag_b64 = raw.split("$", 3)
            nonce, ct, tag = b64d(nonce_b64), b64d(ct_b64), b64d(tag_b64)
            enc_k, mac_k = _derive_enc_keys(master_key)
            expected = hmac.new(mac_k, b"v1:" + nonce + ct, hashlib.sha256).digest()
            if not hmac.compare_digest(tag, expected):
                return ""
            return _ctr_xor(enc_k, nonce, ct).decode("utf-8")
        except Exception:
            return ""
    return raw  # backward-compatible bare base32


# ---- RFC 6238 TOTP (zero external dependencies) ----------------------------
TOTP_PERIOD = 30
TOTP_DIGITS = 6
_RECOVERY_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O/1/I ambiguity


def totp_generate_secret():
    """Generate a 160-bit Base32 secret (32 characters, no '=' padding)."""
    return base64.b32encode(secrets.token_bytes(20)).decode("ascii").rstrip("=")


def _b32_decode_secret(secret_b32):
    clean = re.sub(r"[\s-]+", "", str(secret_b32 or "")).upper()
    pad = (-len(clean)) % 8
    return base64.b32decode(clean + ("=" * pad), casefold=True)


def totp_code(secret_b32, for_time=None, period=TOTP_PERIOD, digits=TOTP_DIGITS):
    """Compute the RFC 6238 TOTP code for `for_time` (defaults to now)."""
    key = _b32_decode_secret(secret_b32)
    step = int((time.time() if for_time is None else for_time) // period)
    msg = struct.pack(">Q", step)
    digest = hmac.new(key, msg, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    binary = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return str(binary % (10 ** digits)).zfill(digits)


def totp_verify(secret_b32, code, last_step=None, skew=1, for_time=None, period=TOTP_PERIOD):
    """Verify a 6-digit TOTP code with +/-`skew` steps and replay protection.

    -> (True, matched_step) or (False, None).
    """
    clean = re.sub(r"[\s-]+", "", str(code or ""))
    if not re.fullmatch(r"[0-9]{6}", clean):
        return False, None
    now = time.time() if for_time is None else float(for_time)
    base_step = int(now // period)
    try:
        key = _b32_decode_secret(secret_b32)
    except Exception:
        return False, None
    for delta in range(-skew, skew + 1):
        step = base_step + delta
        if step < 0:
            continue
        if last_step is not None and step <= int(last_step):
            continue  # replay protection: never accept same or older 30s window
        msg = struct.pack(">Q", step)
        digest = hmac.new(key, msg, hashlib.sha1).digest()
        offset = digest[-1] & 0x0F
        binary = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
        expected = str(binary % (10 ** TOTP_DIGITS)).zfill(TOTP_DIGITS)
        if hmac.compare_digest(clean, expected):
            return True, step
    return False, None


def totp_uri(secret_b32, account_label, issuer="WebDocs"):
    iss = str(issuer or "WebDocs").strip()[:48] or "WebDocs"
    acct = str(account_label or "user").strip()[:96]
    label = urllib.parse.quote("%s:%s" % (iss, acct), safe=":@")
    params = urllib.parse.urlencode({
        "secret": secret_b32,
        "issuer": iss,
        "algorithm": "SHA1",
        "digits": str(TOTP_DIGITS),
        "period": str(TOTP_PERIOD),
    }, quote_via=urllib.parse.quote)
    return "otpauth://totp/%s?%s" % (label, params)


def generate_recovery_codes(count=8):
    """Generate `count` single-use recovery codes (format XXXXX-XXXXX)."""
    codes = []
    for _ in range(count):
        part1 = "".join(secrets.choice(_RECOVERY_ALPHABET) for _ in range(5))
        part2 = "".join(secrets.choice(_RECOVERY_ALPHABET) for _ in range(5))
        codes.append("%s-%s" % (part1, part2))
    return codes


def hash_recovery_code(code, username):
    norm = re.sub(r"[\s-]+", "", str(code or "")).upper()
    return hashlib.sha256(("wd-recovery-v1:%s:%s" % (normalize_username(username), norm)).encode("utf-8")).hexdigest()


# ---- validation ------------------------------------------------------------
def normalize_username(name):
    return str(name or "").strip().casefold()


def normalize_group(name):
    return str(name or "").strip().casefold()


def normalize_groups(names):
    """-> a sorted, de-duplicated tuple of casefolded group names."""
    out = set()
    for n in (names or []):
        g = normalize_group(n)
        if g:
            out.add(g)
    return tuple(sorted(out))


def validate_username(name):
    """-> (ok, message). Length/charset only; uniqueness is the store's job."""
    raw = str(name or "").strip()
    if not raw:
        return False, "A username is required."
    if len(raw) < 3 or len(raw) > 32:
        return False, "Usernames must be 3-32 characters."
    if not USERNAME_RE.match(raw):
        return False, ("Usernames may use letters, digits, dot, dash and underscore, "
                       "and must start and end with a letter or digit.")
    return True, ""


def validate_group_name(name):
    """-> (ok, canonical_key, message)."""
    raw = str(name or "").strip()
    if not raw:
        return False, "", "A group name is required."
    if CONTROL_RE.search(raw) or "\x00" in raw or "  " in raw:
        return False, "", "Group name contains invalid whitespace or control characters."
    if len(raw) < 2 or len(raw) > 32:
        return False, "", "Group names must be 2-32 characters."
    if not GROUP_RE.match(raw):
        return False, "", ("Group names may use letters, digits, spaces, dot, dash and underscore, "
                           "and must start and end with a letter or digit.")
    return True, normalize_group(raw), ""


def validate_hex_color(value):
    """-> (ok, cleaned_or_none, message). Empty/None clears to auto-derived color."""
    if value is None:
        return True, None, ""
    raw = str(value).strip()
    if not raw:
        return True, None, ""
    if not _COLOR_RE.match(raw):
        return False, None, "Color must be a hex color like #0ea5e9 or #09f."
    return True, raw.lower(), ""


def clean_group_description(value):
    return CONTROL_RE.sub("", str(value or "")).strip()[:200]


def validate_password(password, min_length=10):
    raw = str(password or "")
    if len(raw) < min_length:
        return False, "Passwords must be at least %d characters." % min_length
    if len(raw) > MAX_PASSWORD_LENGTH:
        return False, "That password is too long."
    if CONTROL_RE.search(raw):
        return False, "Passwords may not contain control characters."
    return True, ""


def clean_display_name(name, fallback):
    raw = CONTROL_RE.sub("", str(name or "")).strip()
    return raw[:64] or fallback


# ---- users -----------------------------------------------------------------
class UserStore:
    """The account file: a small JSON document, rewritten atomically under a lock."""

    def __init__(self, path, iterations=DEFAULT_ITERATIONS, secret_key=""):
        self.path = os.path.abspath(path)
        self.iterations = max(MIN_ITERATIONS, int(iterations))
        self.secret_key = str(secret_key or "")
        self._lock = threading.RLock()
        self._users = {}          # username_lc -> record
        self._last_touch_mono = {}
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
        """Reload users.json if updated externally (e.g., bootstrap_admin.py or reset-totp)."""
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
                self._users = {}
                self._stat_sig = None
                return
            except (OSError, ValueError) as e:
                raise RuntimeError("could not read the account file %s: %s" % (self.path, e))
            users = {}
            for rec in (data.get("users") or []):
                lc = normalize_username(rec.get("username"))
                if not lc:
                    continue
                users[lc] = {
                    "username": str(rec.get("username") or lc),
                    "displayName": clean_display_name(rec.get("displayName"), str(rec.get("username") or lc)),
                    "email": webdoc_mail.normalize_email(rec.get("email") or ""),
                    "passwordHash": str(rec.get("passwordHash") or ""),
                    "totpSecret": str(rec.get("totpSecret") or ""),
                    "totpEnabled": bool(rec.get("totpEnabled")),
                    "totpLastStep": rec.get("totpLastStep"),
                    "recoveryHashes": list(rec.get("recoveryHashes") or []),
                    "groups": list(normalize_groups(rec.get("groups"))),
                    "admin": bool(rec.get("admin")),
                    "disabled": bool(rec.get("disabled")),
                    "created": rec.get("created") or "",
                    "lastLogin": rec.get("lastLogin") or "",
                }
            self._users = users
            self._stat_sig = self._file_sig()

    def _save(self):
        with self._lock:
            payload = {"version": 2, "users": [self._users[k] for k in sorted(self._users)]}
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

    # -- reads --
    def count(self):
        with self._lock:
            self._maybe_reload()
            return len(self._users)

    def get(self, username):
        with self._lock:
            self._maybe_reload()
            rec = self._users.get(normalize_username(username))
            return dict(rec) if rec else None

    def get_by_email(self, email):
        norm = webdoc_mail.normalize_email(email)
        if not norm:
            return None
        with self._lock:
            self._maybe_reload()
            for rec in self._users.values():
                if rec.get("email") and rec["email"] == norm:
                    return dict(rec)
        return None

    def list_users(self):
        with self._lock:
            self._maybe_reload()
            return [public_user(dict(self._users[k])) for k in sorted(self._users)]

    # -- writes --
    def create(self, username, password=None, display_name=None, groups=(), admin=False,
               disabled=False, first_only_admin=False, email=None):
        """-> (record, None) or (None, message).

        `password` may be None/"" for passwordless (email_otp) accounts.
        """
        ok, msg = validate_username(username)
        if not ok:
            return None, msg
        email_clean = webdoc_mail.normalize_email(email or "")
        if email_clean:
            eok, emsg = webdoc_mail.validate_email(email_clean)
            if not eok:
                return None, emsg
        lc = normalize_username(username)
        password_hash = hash_password(password, self.iterations) if password else ""
        with self._lock:
            if lc in self._users:
                return None, "That username is already taken."
            if email_clean and any(u.get("email") == email_clean for u in self._users.values()):
                return None, "That email address is already registered."
            rec = {
                "username": str(username).strip(),
                "displayName": clean_display_name(display_name, str(username).strip()),
                "email": email_clean,
                "passwordHash": password_hash,
                "totpSecret": "",
                "totpEnabled": False,
                "totpLastStep": None,
                "recoveryHashes": [],
                "groups": list(normalize_groups(groups)),
                "admin": bool(admin),
                "disabled": bool(disabled),
                "created": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "lastLogin": "",
            }
            self._users[lc] = rec
            self._save()
            return dict(rec), None

    def verify(self, username, password):
        """-> (record, None) or (None, reason). Constant-time + transparent rehash."""
        lc = normalize_username(username)
        with self._lock:
            rec = self._users.get(lc)
            stored = rec["passwordHash"] if rec else None
        if not rec or not stored or not password:
            burn_password_time(self._typical_iterations())
            return None, "invalid"
        if not verify_password(password, stored):
            return None, "invalid"
        if rec.get("disabled"):
            return None, "disabled"
        # Transparently upgrade legacy hashes after successful verification.
        if needs_rehash(stored, self.iterations):
            try:
                self.set_password(rec["username"], password)
            except Exception:
                pass
        return self.get(rec["username"]), None

    def _typical_iterations(self):
        with self._lock:
            for rec in self._users.values():
                ph = str(rec.get("passwordHash", ""))
                if ph.startswith(SCRYPT_SCHEME + "$"):
                    return DEFAULT_ITERATIONS
                try:
                    return int(ph.split("$")[1])
                except (IndexError, ValueError):
                    continue
        return self.iterations

    def _mutate(self, username, fn):
        lc = normalize_username(username)
        with self._lock:
            rec = self._users.get(lc)
            if not rec:
                return None
            fn(rec)
            self._save()
            return dict(rec)

    def set_password(self, username, password):
        digest = hash_password(password, self.iterations) if password else ""
        return self._mutate(username, lambda r: r.update(passwordHash=digest))

    def set_email(self, username, email):
        clean = webdoc_mail.normalize_email(email or "")
        if clean:
            ok, msg = webdoc_mail.validate_email(clean)
            if not ok:
                return None, msg
        lc = normalize_username(username)
        with self._lock:
            rec = self._users.get(lc)
            if not rec:
                return None, "No such account."
            if clean and any(k != lc and u.get("email") == clean for k, u in self._users.items()):
                return None, "That email address is already registered."
            rec["email"] = clean
            self._save()
            return dict(rec), None

    def set_groups(self, username, groups):
        return self._mutate(username, lambda r: r.update(groups=list(normalize_groups(groups))))

    def set_admin(self, username, is_admin):
        return self._mutate(username, lambda r: r.update(admin=bool(is_admin)))

    def set_disabled(self, username, disabled):
        return self._mutate(username, lambda r: r.update(disabled=bool(disabled)))

    def set_display_name(self, username, name):
        return self._mutate(username, lambda r: r.update(
            displayName=clean_display_name(name, r.get("username"))))

    def enable_totp(self, username, secret_b32, recovery_codes, last_step=None):
        enc = encrypt_secret(secret_b32, self.secret_key)
        hashes = [hash_recovery_code(c, username) for c in recovery_codes]
        return self._mutate(username, lambda r: r.update(
            totpSecret=enc, totpEnabled=True, totpLastStep=last_step, recoveryHashes=hashes
        ))

    def disable_totp(self, username):
        return self._mutate(username, lambda r: r.update(
            totpSecret="", totpEnabled=False, totpLastStep=None, recoveryHashes=[]
        ))

    def verify_totp_or_recovery(self, username, code):
        """Verify either a 6-digit TOTP code (with replay tracking) or a single-use recovery code."""
        lc = normalize_username(username)
        with self._lock:
            rec = self._users.get(lc)
            if not rec or not rec.get("totpEnabled"):
                return False, "not_enabled"
            secret_b32 = decrypt_secret(rec.get("totpSecret"), self.secret_key)
            last_step = rec.get("totpLastStep")
            ok, matched_step = totp_verify(secret_b32, code, last_step=last_step)
            if ok:
                rec["totpLastStep"] = matched_step
                self._save()
                return True, "totp"
            # Check single-use recovery codes.
            candidate_hash = hash_recovery_code(code, rec["username"])
            hashes = list(rec.get("recoveryHashes") or [])
            for idx, stored_h in enumerate(hashes):
                if hmac.compare_digest(candidate_hash, str(stored_h)):
                    hashes.pop(idx)
                    rec["recoveryHashes"] = hashes
                    self._save()
                    return True, "recovery"
            return False, "invalid"

    def touch_login(self, username, min_interval=900):
        """Record lastLogin, throttled to avoid rewriting users.json on every burst login."""
        lc = normalize_username(username)
        now_mono = time.monotonic()
        with self._lock:
            rec = self._users.get(lc)
            if not rec:
                return None
            rec["lastLogin"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            last = self._last_touch_mono.get(lc, -99999.0)
            if now_mono - last >= min_interval or not rec.get("lastLogin"):
                self._last_touch_mono[lc] = now_mono
                self._save()
            return dict(rec)

    def delete(self, username):
        lc = normalize_username(username)
        with self._lock:
            self._maybe_reload()
            if lc not in self._users:
                return False
            del self._users[lc]
            self._save()
            return True

    def remove_group_from_all(self, group_name):
        """Strip `group_name` from every user record. -> list of affected usernames."""
        g = normalize_group(group_name)
        if not g:
            return []
        affected = []
        with self._lock:
            self._maybe_reload()
            for rec in self._users.values():
                groups = list(rec.get("groups") or [])
                if g in groups:
                    rec["groups"] = [x for x in groups if x != g]
                    affected.append(rec["username"])
            if affected:
                self._save()
        return affected

    def update_group_members(self, group_name, *, add=None, remove=None, set_members=None):
        """Atomically update membership of `group_name`. -> (affected_usernames, err)."""
        g = normalize_group(group_name)
        if not g:
            return None, "Invalid group name."
        with self._lock:
            self._maybe_reload()
            if set_members is not None:
                if not isinstance(set_members, list):
                    return None, "members must be a list of usernames"
                target_lcs = set()
                for raw_u in set_members:
                    u_lc = normalize_username(raw_u)
                    if not u_lc:
                        continue
                    if u_lc not in self._users:
                        return None, "No such account: %s" % str(raw_u)
                    target_lcs.add(u_lc)
                affected = []
                for u_lc, rec in self._users.items():
                    groups = list(rec.get("groups") or [])
                    has = g in groups
                    want = u_lc in target_lcs
                    if want and not has:
                        rec["groups"] = sorted(set(groups) | {g})
                        affected.append(rec["username"])
                    elif not want and has:
                        rec["groups"] = [x for x in groups if x != g]
                        affected.append(rec["username"])
                if affected:
                    self._save()
                return affected, None

            add_lcs = set()
            for raw_u in (add or ()):
                u_lc = normalize_username(raw_u)
                if not u_lc:
                    continue
                if u_lc not in self._users:
                    return None, "No such account: %s" % str(raw_u)
                add_lcs.add(u_lc)
            rem_lcs = set()
            for raw_u in (remove or ()):
                u_lc = normalize_username(raw_u)
                if not u_lc:
                    continue
                if u_lc not in self._users:
                    return None, "No such account: %s" % str(raw_u)
                rem_lcs.add(u_lc)
            if add_lcs & rem_lcs:
                return None, "Username cannot appear in both add and remove."
            affected = []
            for u_lc in (add_lcs | rem_lcs):
                rec = self._users[u_lc]
                groups = list(rec.get("groups") or [])
                if u_lc in add_lcs and g not in groups:
                    rec["groups"] = sorted(set(groups) | {g})
                    affected.append(rec["username"])
                elif u_lc in rem_lcs and g in groups:
                    rec["groups"] = [x for x in groups if x != g]
                    affected.append(rec["username"])
            if affected:
                self._save()
            return affected, None

    def admin_count(self, admin_groups=()):
        groups = frozenset(normalize_groups(admin_groups))
        with self._lock:
            self._maybe_reload()
            return sum(1 for r in self._users.values()
                       if not r.get("disabled")
                       and (r.get("admin") or (groups & frozenset(r.get("groups") or ()))))


def public_user(rec):
    """The subset of an account safe to send to a browser (never hashes/secrets)."""
    return {
        "username": rec.get("username"),
        "displayName": rec.get("displayName"),
        "email": rec.get("email") or "",
        "hasPassword": bool(rec.get("passwordHash")),
        "totpEnabled": bool(rec.get("totpEnabled")),
        "recoveryCodesLeft": len(rec.get("recoveryHashes") or []),
        "groups": list(rec.get("groups") or []),
        "admin": bool(rec.get("admin")),
        "disabled": bool(rec.get("disabled")),
        "created": rec.get("created") or "",
        "lastLogin": rec.get("lastLogin") or "",
    }


# ---- passwordless Email OTP store ------------------------------------------
class OtpStore:
    """In-memory 8-digit one-time email login codes (salted SHA-256 keyed)."""

    def __init__(self, ttl_seconds=600, max_attempts=5, cooldown_seconds=60, digits=8, max_entries=4096):
        self.ttl = max(60, int(ttl_seconds))
        self.max_attempts = max(1, int(max_attempts))
        self.cooldown = max(5, int(cooldown_seconds))
        self.digits = max(6, min(10, int(digits)))
        self.max_entries = int(max_entries)
        self._pepper = secrets.token_bytes(32)
        self._lock = threading.RLock()
        self._codes = {}  # email_lc -> {hash, expires, created, attempts_left}

    def _hash(self, email_lc, code):
        return hmac.new(self._pepper, ("%s:%s" % (email_lc, code)).encode("utf-8"), hashlib.sha256).hexdigest()

    def _prune_locked(self, now):
        expired = [k for k, v in self._codes.items() if v["expires"] <= now]
        for k in expired:
            del self._codes[k]
        if len(self._codes) >= self.max_entries:
            oldest = sorted(self._codes.items(), key=lambda kv: kv[1]["created"])
            for k, _ in oldest[:max(1, len(oldest) // 4)]:
                del self._codes[k]

    def issue(self, email):
        """Create a fresh code for `email`. -> (code, 0) or (None, cooldown_remaining)."""
        email_lc = webdoc_mail.normalize_email(email)
        now = time.time()
        with self._lock:
            self._prune_locked(now)
            existing = self._codes.get(email_lc)
            if existing and (now - existing["created"]) < self.cooldown:
                wait = max(1, int(self.cooldown - (now - existing["created"])))
                return None, wait
            code = str(secrets.randbelow(10 ** self.digits)).zfill(self.digits)
            self._codes[email_lc] = {
                "hash": self._hash(email_lc, code),
                "created": now,
                "expires": now + self.ttl,
                "attempts_left": self.max_attempts,
            }
            return code, 0

    def verify(self, email, code):
        """Single-use constant-time verification. Invalidates on success or after max_attempts."""
        email_lc = webdoc_mail.normalize_email(email)
        clean = re.sub(r"[\s-]+", "", str(code or ""))
        if not re.fullmatch(r"[0-9]{6,10}", clean):
            return False
        now = time.time()
        with self._lock:
            rec = self._codes.get(email_lc)
            if not rec:
                return False
            if rec["expires"] <= now:
                del self._codes[email_lc]
                return False
            got = self._hash(email_lc, clean)
            if hmac.compare_digest(got, rec["hash"]):
                del self._codes[email_lc]  # single-use
                return True
            rec["attempts_left"] -= 1
            if rec["attempts_left"] <= 0:
                del self._codes[email_lc]
            return False

    def clear(self, email):
        with self._lock:
            self._codes.pop(webdoc_mail.normalize_email(email), None)


# ---- 2FA login challenge store ---------------------------------------------
class ChallengeStore:
    """Short-lived in-memory login challenge between Factor 1 and TOTP Factor 2."""

    def __init__(self, ttl_seconds=300, max_attempts=5, max_entries=4096):
        self.ttl = max(60, int(ttl_seconds))
        self.max_attempts = max(1, int(max_attempts))
        self.max_entries = int(max_entries)
        self._lock = threading.RLock()
        self._by_digest = {}

    @staticmethod
    def _digest(token):
        return hashlib.sha256(str(token or "").encode("utf-8")).hexdigest()

    def create(self, username, kind="verify", pending_secret=None):
        """kind: 'verify' (user has TOTP enabled) or 'enroll' (mandatory first-time TOTP setup)."""
        token = secrets.token_urlsafe(32)
        now = time.time()
        with self._lock:
            expired = [k for k, v in self._by_digest.items() if v["expires"] <= now]
            for k in expired:
                del self._by_digest[k]
            if len(self._by_digest) >= self.max_entries:
                oldest = sorted(self._by_digest.items(), key=lambda kv: kv[1]["expires"])
                for k, _ in oldest[:max(1, len(oldest) // 4)]:
                    del self._by_digest[k]
            self._by_digest[self._digest(token)] = {
                "username": username,
                "kind": kind,
                "pending_secret": pending_secret,
                "expires": now + self.ttl,
                "attempts_left": self.max_attempts,
            }
        return token

    def get(self, token):
        if not token:
            return None
        now = time.time()
        d = self._digest(token)
        with self._lock:
            rec = self._by_digest.get(d)
            if not rec:
                return None
            if rec["expires"] <= now:
                del self._by_digest[d]
                return None
            return dict(rec)

    def consume_failure(self, token):
        d = self._digest(token)
        with self._lock:
            rec = self._by_digest.get(d)
            if not rec:
                return 0
            rec["attempts_left"] -= 1
            left = rec["attempts_left"]
            if left <= 0:
                del self._by_digest[d]
            return max(0, left)

    def destroy(self, token):
        with self._lock:
            self._by_digest.pop(self._digest(token), None)


# ---- sessions --------------------------------------------------------------
class SessionStore:
    """Session store keyed by SHA-256 of the cookie token.

    When `idle_seconds <= 0`, idle expiry is disabled and sessions last for the
    full `absolute_seconds` lifetime (one login per configured interval).
    When `path` is provided, active hashed sessions are persisted atomically
    (0600) so logins survive server restarts; only SHA-256 digests are written.
    """

    def __init__(self, idle_seconds=0, absolute_seconds=7 * 24 * 3600, max_sessions=20000,
                 path=None, touch_save_interval=60):
        self.idle = max(0, int(idle_seconds or 0))
        self.absolute = max(1, int(absolute_seconds))
        self.max_sessions = int(max_sessions)
        self.path = os.path.abspath(path) if path else None
        self._touch_save_interval = max(1, int(touch_save_interval))
        self._last_touch_save = 0.0
        self._lock = threading.RLock()
        self._by_digest = {}
        if self.path:
            try:
                os.makedirs(os.path.dirname(self.path) or ".", mode=0o700, exist_ok=True)
            except OSError:
                os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            self._load()

    @staticmethod
    def _digest(token):
        return hashlib.sha256(str(token or "").encode("utf-8")).hexdigest()

    def _is_expired(self, sess, now):
        if now - sess["created"] > self.absolute:
            return True
        if self.idle > 0 and (now - sess["seen"] > self.idle):
            return True
        return False

    def _load(self):
        with self._lock:
            try:
                with open(self.path, encoding="utf-8") as fh:
                    data = json.load(fh)
            except (FileNotFoundError, OSError, ValueError):
                self._by_digest = {}
                return
            raw_map = data.get("sessions") if isinstance(data, dict) else None
            if not isinstance(raw_map, dict):
                self._by_digest = {}
                return
            now = time.time()
            loaded = {}
            dropped = False
            for digest, rec in raw_map.items():
                if not isinstance(digest, str) or len(digest) != 64 or not isinstance(rec, dict):
                    dropped = True
                    continue
                username = str(rec.get("username") or "").strip()
                csrf = str(rec.get("csrf") or "").strip()
                try:
                    created = float(rec.get("created"))
                    seen = float(rec.get("seen", created))
                except (TypeError, ValueError):
                    dropped = True
                    continue
                if not username or not csrf:
                    dropped = True
                    continue
                entry = {
                    "username": username,
                    "user_lc": normalize_username(rec.get("user_lc") or username),
                    "csrf": csrf,
                    "created": created,
                    "seen": seen,
                }
                if self._is_expired(entry, now):
                    dropped = True
                    continue
                loaded[digest] = entry
            self._by_digest = loaded
            if dropped:
                self._save_locked()

    def _save_locked(self):
        if not self.path:
            return
        payload = {"version": 1, "sessions": self._by_digest}
        tmp = self.path + ".tmp"
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            handle = os.fdopen(fd, "w", encoding="utf-8")
        except OSError:
            handle = open(tmp, "w", encoding="utf-8")
        try:
            with handle as fh:
                json.dump(payload, fh, indent=2)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.path)
        except OSError:
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except OSError:
                pass

    def create(self, username):
        token = secrets.token_urlsafe(32)
        csrf = secrets.token_urlsafe(32)
        now = time.time()
        with self._lock:
            if len(self._by_digest) >= self.max_sessions:
                self._sweep_locked(now, force=True, save=False)
            self._by_digest[self._digest(token)] = {
                "username": username, "user_lc": normalize_username(username),
                "csrf": csrf, "created": now, "seen": now,
            }
            self._save_locked()
        return token, csrf

    def get(self, token, touch=True):
        if not token:
            return None
        now = time.time()
        d = self._digest(token)
        with self._lock:
            sess = self._by_digest.get(d)
            if not sess:
                return None
            if self._is_expired(sess, now):
                del self._by_digest[d]
                self._save_locked()
                return None
            if touch:
                sess["seen"] = now
                if self.path and self.idle > 0 and (now - self._last_touch_save >= self._touch_save_interval):
                    self._last_touch_save = now
                    self._save_locked()
            return dict(sess)

    def destroy(self, token):
        with self._lock:
            if self._by_digest.pop(self._digest(token), None) is not None:
                self._save_locked()

    def destroy_user(self, username):
        lc = normalize_username(username)
        with self._lock:
            removed = [k for k, v in self._by_digest.items() if v["user_lc"] == lc]
            for d in removed:
                del self._by_digest[d]
            if removed:
                self._save_locked()

    def destroy_all(self):
        with self._lock:
            if self._by_digest:
                self._by_digest.clear()
                self._save_locked()

    def sweep(self):
        with self._lock:
            self._sweep_locked(time.time())

    def _sweep_locked(self, now, force=False, save=True):
        removed = False
        for d in [k for k, v in self._by_digest.items() if self._is_expired(v, now)]:
            del self._by_digest[d]
            removed = True
        if force and len(self._by_digest) >= self.max_sessions:
            oldest = sorted(self._by_digest.items(), key=lambda kv: kv[1]["seen"])
            for d, _ in oldest[: max(1, len(oldest) // 10)]:
                del self._by_digest[d]
                removed = True
        if removed and save:
            self._save_locked()

    def count(self):
        with self._lock:
            return len(self._by_digest)


# ---- rate limiting ---------------------------------------------------------
class RateLimiter:
    """Sliding-window limiter with atomic reservation (no TOCTOU race across slow hashes)."""

    def __init__(self, max_failures=8, window_seconds=300, lock_seconds=300, max_keys=8192):
        self.max_failures = int(max_failures)
        self.window = int(window_seconds)
        self.lock_seconds = int(lock_seconds)
        self.max_keys = int(max_keys)
        self._lock = threading.RLock()
        self._hits = {}       # key -> [timestamps within the counting window]
        self._locked = {}     # key -> lockout deadline
        self._inflight = {}   # key -> count of active uncompleted attempts

    def retry_after(self, key):
        now = time.time()
        with self._lock:
            until = self._locked.get(key)
            if until is not None:
                if now < until:
                    return max(1, int(until - now))
                del self._locked[key]
                self._hits.pop(key, None)
            return 0

    def reserve(self, key):
        """Atomically check lockout + in-flight burst ceiling BEFORE slow verification.

        -> 0 when reserved (caller MUST call release(key, failed=...)), else retry_after seconds.
        """
        now = time.time()
        with self._lock:
            until = self._locked.get(key)
            if until is not None:
                if now < until:
                    return max(1, int(until - now))
                del self._locked[key]
                self._hits.pop(key, None)
            hits = [t for t in self._hits.get(key, []) if now - t < self.window]
            if hits:
                self._hits[key] = hits
            elif key in self._hits:
                del self._hits[key]
            active = self._inflight.get(key, 0)
            if len(hits) + active >= self.max_failures:
                return max(1, min(self.lock_seconds, 15))
            self._inflight[key] = active + 1
            return 0

    def release(self, key, failed=False):
        """Release an in-flight slot and optionally record a failure."""
        with self._lock:
            cur = self._inflight.get(key, 0)
            if cur <= 1:
                self._inflight.pop(key, None)
            else:
                self._inflight[key] = cur - 1
            if failed:
                self.fail(key)

    def hit_or_limit(self, key):
        """Atomically consume one quota unit (for general API / OTP send throttling).

        -> 0 when allowed, else retry_after seconds.
        """
        now = time.time()
        with self._lock:
            until = self._locked.get(key)
            if until is not None:
                if now < until:
                    return max(1, int(until - now))
                del self._locked[key]
                self._hits.pop(key, None)
            if len(self._hits) > self.max_keys:
                self._prune_locked(now)
            hits = [t for t in self._hits.get(key, []) if now - t < self.window]
            if len(hits) >= self.max_failures:
                self._locked[key] = now + self.lock_seconds
                return max(1, int(self.lock_seconds))
            hits.append(now)
            self._hits[key] = hits
            return 0

    def fail(self, key):
        now = time.time()
        with self._lock:
            if len(self._hits) > self.max_keys:
                self._prune_locked(now)
            hits = [t for t in self._hits.get(key, []) if now - t < self.window]
            hits.append(now)
            self._hits[key] = hits
            if len(hits) >= self.max_failures:
                self._locked[key] = now + self.lock_seconds

    def reset(self, key):
        with self._lock:
            self._hits.pop(key, None)
            self._locked.pop(key, None)

    def _prune_locked(self, now):
        for k in [k for k, v in self._hits.items() if not v or now - v[-1] > self.window]:
            if self._locked.get(k, 0) <= now:
                del self._hits[k]
                self._locked.pop(k, None)
        for k in [k for k, until in self._locked.items() if until <= now]:
            del self._locked[k]
        if len(self._hits) > self.max_keys:
            stale = sorted(self._hits.items(), key=lambda kv: kv[1][-1])
            for k, _ in stale[: len(stale) // 2]:
                if self._locked.get(k, 0) <= now:
                    del self._hits[k]


# ---- dynamic groups store --------------------------------------------------
def _normalize_owner_scope(raw):
    if not isinstance(raw, dict):
        return None
    kind = str(raw.get("type") or "").strip().lower()
    proj = str(raw.get("project") or "").strip()
    if kind == "project" and proj:
        return {"type": "project", "project": proj}
    src = str(raw.get("source") or "").strip()
    if kind == "source" and proj and src:
        return {"type": "source", "project": proj, "source": src}
    path = str(raw.get("path") or "").strip().strip("/")
    if kind == "folder" and proj and src and path:
        return {"type": "folder", "project": proj, "source": src, "path": path}
    return None


class GroupStore:
    """Dynamic access groups stored in `.webdoc-auth/groups.json`, merged with config.json seeds."""

    def __init__(self, path, auth_cfg):
        self.path = os.path.abspath(path)
        self.auth_cfg = auth_cfg
        self._lock = threading.RLock()
        self._overrides = {}     # key -> group record
        self._deleted_seeds = set()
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
                self._overrides = {}
                self._deleted_seeds = set()
                self._stat_sig = None
                return
            except (OSError, ValueError) as e:
                raise RuntimeError("could not read the group file %s: %s" % (self.path, e))
            loaded = {}
            raw_groups = data.get("groups") or {}
            if isinstance(raw_groups, dict):
                items = raw_groups.items()
            elif isinstance(raw_groups, list):
                items = [(g.get("name"), g) for g in raw_groups if isinstance(g, dict)]
            else:
                items = ()
            for raw_name, rec in items:
                ok, key, _ = validate_group_name(raw_name)
                if not ok or not isinstance(rec, dict):
                    continue
                _, color, _ = validate_hex_color(rec.get("color"))
                loaded[key] = {
                    "name": key,
                    "label": clean_display_name(rec.get("label"), key),
                    "description": clean_group_description(rec.get("description")),
                    "color": color,
                    "ownerScope": _normalize_owner_scope(rec.get("ownerScope")),
                    "createdAt": str(rec.get("createdAt") or ""),
                    "updatedAt": str(rec.get("updatedAt") or ""),
                }
            deleted = set()
            for raw_name in (data.get("deletedSeeds") or []):
                k = normalize_group(raw_name)
                if k:
                    deleted.add(k)
            self._overrides = loaded
            self._deleted_seeds = deleted
            self._stat_sig = self._file_sig()

    def _save(self):
        with self._lock:
            payload = {
                "version": 1,
                "groups": {k: self._overrides[k] for k in sorted(self._overrides)},
                "deletedSeeds": sorted(self._deleted_seeds),
            }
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

    def merged_map(self):
        with self._lock:
            self._maybe_reload()
            seeds = self.auth_cfg.seed_groups_map()
            protected = self.auth_cfg.protected_groups()
            readonly = self.auth_cfg.readonly_groups()
            out = {}
            for key, spec in seeds.items():
                if key in self._deleted_seeds and key not in protected:
                    continue
                out[key] = {
                    "name": key,
                    "label": spec["label"],
                    "description": spec.get("description") or "",
                    "color": spec.get("color"),
                    "ownerScope": None,
                    "isSeed": True,
                    "protected": key in protected,
                    "readOnly": key in readonly,
                }
            for key, spec in self._overrides.items():
                is_prot = key in protected
                out[key] = {
                    "name": key,
                    "label": spec["label"],
                    "description": spec.get("description") or "",
                    "color": spec.get("color"),
                    "ownerScope": None if is_prot else spec.get("ownerScope"),
                    "isSeed": key in seeds,
                    "protected": is_prot,
                    "readOnly": key in readonly,
                }
            return out

    def list_groups(self):
        m = self.merged_map()
        return [m[k] for k in sorted(m)]

    def get(self, name):
        return self.merged_map().get(normalize_group(name))

    def known_groups(self):
        return sorted(self.merged_map().keys())

    def create(self, name, label=None, description="", color=None, owner_scope=None):
        ok, key, msg = validate_group_name(name)
        if not ok:
            return None, msg
        cok, clean_col, cmsg = validate_hex_color(color)
        if not cok:
            return None, cmsg
        norm_scope = _normalize_owner_scope(owner_scope)
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        with self._lock:
            self._maybe_reload()
            current = self.merged_map()
            if key in current:
                return None, "Group '%s' already exists." % key
            if key in self.auth_cfg.protected_groups():
                return None, "Group '%s' is reserved by server configuration." % key
            rec = {
                "name": key,
                "label": clean_display_name(label, str(name).strip() or key),
                "description": clean_group_description(description),
                "color": clean_col,
                "ownerScope": norm_scope,
                "createdAt": now,
                "updatedAt": now,
            }
            self._deleted_seeds.discard(key)
            self._overrides[key] = rec
            self._save()
            return self.get(key), None

    def update(self, name, *, label=None, description=None, color=None,
               update_label=False, update_description=False, update_color=False,
               owner_scope=None, update_scope=False):
        key = normalize_group(name)
        if not key:
            return None, "Group name is required."
        if update_color:
            cok, clean_col, cmsg = validate_hex_color(color)
            if not cok:
                return None, cmsg
        else:
            clean_col = None
        with self._lock:
            self._maybe_reload()
            current = self.merged_map()
            existing = current.get(key)
            if not existing:
                return None, "No such group."
            now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            prev_ov = self._overrides.get(key) or {}
            rec = {
                "name": key,
                "label": clean_display_name(label, key) if update_label else existing["label"],
                "description": clean_group_description(description) if update_description else existing["description"],
                "color": clean_col if update_color else existing["color"],
                "ownerScope": (
                    None if key in self.auth_cfg.protected_groups()
                    else (_normalize_owner_scope(owner_scope) if update_scope else existing.get("ownerScope"))
                ),
                "createdAt": prev_ov.get("createdAt") or now,
                "updatedAt": now,
            }
            self._overrides[key] = rec
            self._save()
            return self.get(key), None

    def delete(self, name):
        key = normalize_group(name)
        if not key:
            return False, "Group name is required."
        if key in self.auth_cfg.protected_groups():
            return False, "Group '%s' is protected by server configuration and cannot be deleted." % key
        with self._lock:
            self._maybe_reload()
            current = self.merged_map()
            if key not in current:
                return False, "No such group."
            self._overrides.pop(key, None)
            if key in self.auth_cfg.seed_groups_map():
                self._deleted_seeds.add(key)
            self._save()
            return True, None


# ---- principal + config ----------------------------------------------------
class Principal:
    """Who a request is: an authenticated account, or the anonymous visitor."""

    __slots__ = ("username", "display_name", "groups", "admin", "domain_scopes",
                 "domain_admin", "authenticated", "email", "totp_enabled",
                 "auth_method", "token")

    def __init__(self, username=None, display_name=None, groups=(), admin=False,
                 authenticated=False, email="", totp_enabled=False,
                 auth_method="anonymous", token=None, domain_scopes=()):
        self.username = username
        self.display_name = display_name or username or "Guest"
        self.groups = frozenset(normalize_groups(groups))
        self.admin = bool(admin)
        self.domain_scopes = tuple(domain_scopes or ())
        self.domain_admin = bool(self.domain_scopes) and not self.admin
        self.authenticated = bool(authenticated)
        self.email = str(email or "")
        self.totp_enabled = bool(totp_enabled)
        self.auth_method = str(auth_method or ("session" if authenticated else "anonymous"))
        self.token = token  # webdoc_tokens.TokenContext when authenticated via Bearer token

    def in_any(self, groups):
        if self.admin:
            return True
        return bool(self.groups & frozenset(groups or ()))

    def is_admin_for_doc(self, doc_id, project=None):
        if self.admin:
            return True
        if not self.authenticated or not self.domain_scopes:
            return False
        import webdoc_domains
        return webdoc_domains.any_scope_contains_doc(self.domain_scopes, doc_id, project)

    def is_admin_for_scope(self, scope):
        if self.admin:
            return True
        if not self.authenticated or not self.domain_scopes:
            return False
        import webdoc_domains
        return webdoc_domains.any_scope_contains(self.domain_scopes, scope)

    def scope_keys(self):
        if not self.domain_scopes:
            return ()
        import webdoc_domains
        return tuple(sorted(webdoc_domains.scope_key(s) for s in self.domain_scopes))

    def to_json(self):
        return {
            "username": self.username, "displayName": self.display_name,
            "email": self.email, "totpEnabled": self.totp_enabled,
            "groups": sorted(self.groups), "admin": self.admin,
            "domainAdmin": self.domain_admin,
            "adminDomains": [dict(s) for s in self.domain_scopes],
            "authenticated": self.authenticated,
        }


GUEST_GROUP = "guest"
ANONYMOUS = Principal(groups=(GUEST_GROUP,))


class AuthConfig:
    """The parsed `auth` block of config.json."""

    def __init__(self, raw, here, served_over_https=False, default_totp_issuer="WebDocs"):
        raw = raw if isinstance(raw, dict) else {}
        self.enabled = bool(raw.get("enabled", False))
        self.allow_registration = bool(raw.get("allowRegistration", False))
        self.require_approval = bool(raw.get("requireApproval", False))
        self.first_user_is_admin = False  # HTTP registration never bootstraps an administrator
        self.public_read = bool(raw.get("publicRead", False))

        login_mode = str(raw.get("loginMode") or "password").strip().lower()
        if login_mode not in ("password", "email_otp", "both"):
            raise ValueError("auth.loginMode must be password, email_otp, or both")
        self.login_mode = login_mode

        totp_policy = str(raw.get("totp") or "optional").strip().lower()
        if totp_policy not in ("off", "optional", "admins", "required"):
            raise ValueError("auth.totp must be off, optional, admins, or required")
        self.totp_policy = totp_policy
        default_issuer = str(default_totp_issuer or "WebDocs").strip()[:48] or "WebDocs"
        self.totp_issuer = str(raw.get("totpIssuer") or default_issuer).strip()[:48] or "WebDocs"
        self.otp_ttl_seconds = _clamp_int(raw.get("otpTtlSeconds", 600), 60, 1800)
        self.otp_cooldown_seconds = _clamp_int(raw.get("otpCooldownSeconds", 60), 5, 600)
        self.otp_digits = _clamp_int(raw.get("otpDigits", 8), 6, 10)
        self.smtp = webdoc_mail.SmtpConfig(raw.get("smtp"), here, default_from_name=default_issuer)

        self.auth_key_env = str(raw.get("authKeyEnv") or "WEBDOC_AUTH_KEY").strip()
        raw_admins = tuple(g for g in normalize_groups(raw.get("adminGroups") or ["admins"]) if g != GUEST_GROUP)
        self.admin_groups = raw_admins or ("admins",)
        self.default_groups = normalize_groups(raw.get("defaultGroups") or [])
        self.anonymous_groups = normalize_groups(raw.get("anonymousGroups") or [])
        wg = raw.get("writeGroups", None)
        self.write_groups = tuple(g for g in normalize_groups(wg) if g != GUEST_GROUP) if isinstance(wg, list) else None
        ag = raw.get("aclGroups", None)
        self.acl_groups = tuple(g for g in normalize_groups(ag) if g != GUEST_GROUP) if isinstance(ag, list) else None

        self._seed_groups = {}
        raw_groups = raw.get("groups")
        if isinstance(raw_groups, dict):
            for name, spec in raw_groups.items():
                key = normalize_group(name)
                if not key or not GROUP_RE.match(str(name).strip()):
                    continue
                spec = spec if isinstance(spec, dict) else {}
                self._seed_groups[key] = {
                    "name": key,
                    "label": clean_display_name(spec.get("label"), str(name).strip()),
                    "description": clean_display_name(spec.get("description"), "")[:200],
                    "color": _clean_color(spec.get("color")),
                }
        elif isinstance(raw_groups, list):
            for name in raw_groups:
                key = normalize_group(name)
                if key and GROUP_RE.match(str(name).strip()):
                    self._seed_groups[key] = {"name": key, "label": str(name).strip(), "description": "", "color": None}
        for key in list(self.admin_groups) + list(self.default_groups) + list(self.anonymous_groups):
            self._seed_groups.setdefault(key, {"name": key, "label": key, "description": "", "color": None})
        self._seed_groups.setdefault(GUEST_GROUP, {
            "name": GUEST_GROUP,
            "label": "Guest (Public)",
            "description": "Public read-only visitors (never granted write access)",
            "color": "#06b6d4",
        })
        self.group_store = None

        raw_idle = raw.get("sessionIdleMinutes", 0)
        if raw_idle is None or raw_idle is False or str(raw_idle).strip() in ("", "0"):
            self.session_idle_minutes = 0
        else:
            try:
                ival = int(raw_idle)
            except (TypeError, ValueError):
                ival = 0
            self.session_idle_minutes = 0 if ival <= 0 else _clamp_int(ival, 5, 60 * 24 * 365)
        self.session_max_hours = _clamp_int(raw.get("sessionMaxHours", 168), 1, 24 * 365)
        self.password_min_length = _clamp_int(raw.get("passwordMinLength", 10), 8, 128)
        self.pbkdf2_iterations = _clamp_int(raw.get("pbkdf2Iterations", DEFAULT_ITERATIONS), MIN_ITERATIONS, 5000000)
        self.cookie_secure = bool(raw.get("cookieSecure", False)) or bool(served_over_https)
        self.max_login_failures = _clamp_int(raw.get("maxLoginFailures", 8), 3, 1000)
        self.lockout_seconds = _clamp_int(raw.get("lockoutSeconds", 300), 5, 86400)
        tp = raw.get("trustedProxies")
        self.trusted_proxies = frozenset(str(p).strip() for p in tp if str(p).strip()) \
            if isinstance(tp, list) else frozenset()
        self.security_headers = bool(raw.get("securityHeaders", True))
        self.content_security_policy = raw.get("contentSecurityPolicy", None)

        users_file = raw.get("usersFile") or os.path.join(".webdoc-auth", "users.json")
        self.users_file = os.path.abspath(os.path.join(here, users_file))
        self.auth_dir = os.path.dirname(self.users_file)
        groups_file = raw.get("groupsFile") or os.path.join(self.auth_dir, "groups.json")
        self.groups_file = os.path.abspath(os.path.join(here, groups_file))
        domains_file = raw.get("domainsFile") or os.path.join(self.auth_dir, "domains.json")
        self.domains_file = os.path.abspath(os.path.join(here, domains_file))
        projects_file = raw.get("projectsFile") or os.path.join(self.auth_dir, "projects.json")
        self.projects_file = os.path.abspath(os.path.join(here, projects_file))
        tokens_file = raw.get("tokensFile") or os.path.join(self.auth_dir, "tokens.json")
        self.tokens_file = os.path.abspath(os.path.join(here, tokens_file))
        raw_sessions_file = raw.get("sessionsFile", None)
        if raw_sessions_file is False or (isinstance(raw_sessions_file, str) and not raw_sessions_file.strip()):
            self.sessions_file = None
        elif isinstance(raw_sessions_file, str):
            self.sessions_file = os.path.abspath(os.path.join(here, raw_sessions_file.strip()))
        else:
            self.sessions_file = os.path.abspath(os.path.join(self.auth_dir, "sessions.json"))
        audit_file = raw.get("auditFile") or os.path.join(self.auth_dir, "audit.jsonl")
        self.audit_file = os.path.abspath(os.path.join(here, audit_file))
        self.audit_enabled = bool(raw.get("auditLog", True))
        self.max_token_days = _clamp_int(raw.get("maxTokenDays", 90), 1, 365)

    def secret_key(self):
        return os.environ.get(self.auth_key_env, "") if self.auth_key_env else ""

    def seed_groups_map(self):
        return dict(self._seed_groups)

    def readonly_groups(self):
        return frozenset({GUEST_GROUP})

    def protected_groups(self):
        out = set(self.admin_groups) | set(self.default_groups) | set(self.anonymous_groups) | {GUEST_GROUP}
        if self.acl_groups is not None:
            out.update(self.acl_groups)
        if self.write_groups is not None:
            out.update(self.write_groups)
        return frozenset(out)

    @property
    def groups(self):
        if self.group_store is not None:
            return self.group_store.merged_map()
        protected = self.protected_groups()
        readonly = self.readonly_groups()
        return {
            k: {**v, "ownerScope": None, "isSeed": True, "protected": k in protected, "readOnly": k in readonly}
            for k, v in self._seed_groups.items()
        }

    def totp_required_for(self, user_record, is_domain_admin=False):
        if self.totp_policy == "off":
            return False
        if self.totp_policy == "required":
            return True
        if self.totp_policy == "admins":
            return (bool(user_record.get("admin"))
                    or self.is_admin_groups(user_record.get("groups") or ())
                    or bool(is_domain_admin))
        return False

    def group_label(self, name):
        g = self.groups.get(normalize_group(name))
        return g["label"] if g else str(name)

    def known_groups(self):
        return sorted(self.groups.keys())

    def is_admin_groups(self, groups):
        return bool(frozenset(groups or ()) & frozenset(self.admin_groups))

    def acl_editor_groups(self):
        return self.acl_groups if self.acl_groups is not None else self.admin_groups

    def to_json(self, include_groups=True, visible_groups=None, guest_readable=False):
        """What /site.json & /api/auth/me publish. Redacts internal groups when private+unauth."""
        groups_map = self.groups
        if not include_groups:
            pub_groups = []
        elif visible_groups is not None:
            allowed = set(visible_groups)
            pub_groups = [
                {"name": g["name"], "label": g["label"], "description": g["description"],
                 "color": g["color"], "readOnly": bool(g.get("readOnly"))}
                for k, g in sorted(groups_map.items()) if k in allowed
            ]
        else:
            pub_groups = [
                {"name": g["name"], "label": g["label"], "description": g["description"],
                 "color": g["color"], "readOnly": bool(g.get("readOnly"))}
                for _, g in sorted(groups_map.items())
            ]
        out = {
            "enabled": self.enabled,
            "allowRegistration": self.enabled and self.allow_registration,
            "requireApproval": self.require_approval,
            "publicRead": self.public_read,
            "guestReadable": bool(guest_readable),
            "loginMode": self.login_mode,
            "totp": self.totp_policy,
            "passwordMinLength": self.password_min_length,
            "groups": pub_groups,
            "adminGroups": list(self.admin_groups) if include_groups else [],
            "readonlyGroups": sorted(self.readonly_groups()) if include_groups else [],
        }
        return out


def _clamp_int(value, low, high):
    try:
        n = int(value)
    except (TypeError, ValueError):
        n = low
    return max(low, min(high, n))


_COLOR_RE = re.compile(r'^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$')


def _clean_color(value):
    v = str(value or "").strip()
    return v if _COLOR_RE.match(v) else None


def make_principal(cfg, user_record, auth_method="session", token=None, domain_scopes=()):
    groups = normalize_groups(user_record.get("groups"))
    admin = bool(user_record.get("admin")) or cfg.is_admin_groups(groups)
    return Principal(
        username=user_record.get("username"),
        display_name=user_record.get("displayName"),
        groups=groups, admin=admin, authenticated=True,
        email=user_record.get("email") or "",
        totp_enabled=bool(user_record.get("totpEnabled")),
        auth_method=auth_method,
        token=token,
        domain_scopes=domain_scopes,
    )


def anonymous_principal(cfg):
    groups = tuple(sorted(set(cfg.anonymous_groups) | {GUEST_GROUP}))
    return Principal(groups=groups)


# ---- cookies ---------------------------------------------------------------
def parse_cookies(header):
    """First-wins Cookie: header parser (prevents sibling-subdomain cookie shadowing)."""
    out = {}
    if isinstance(header, (list, tuple)):
        raw = "; ".join(str(h) for h in header if h)
    else:
        raw = str(header or "")
    for part in raw.split(";"):
        name, sep, value = part.partition("=")
        if not sep:
            continue
        k = name.strip()
        if k and k not in out:
            out[k] = value.strip().strip('"')
    return out


def cookie_header(name, value, max_age=None, http_only=True, secure=False, same_site="Strict", path="/"):
    bits = ["%s=%s" % (name, value), "Path=" + path, "SameSite=" + same_site]
    if http_only:
        bits.append("HttpOnly")
    if secure:
        bits.append("Secure")
    if max_age is not None:
        bits.append("Max-Age=%d" % int(max_age))
    return "; ".join(bits)


def clear_cookie_header(name, secure=False, http_only=True, path="/"):
    return cookie_header(name, "", max_age=0, http_only=http_only, secure=secure, path=path)
