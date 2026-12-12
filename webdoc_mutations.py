"""Interactive handlers. Never imported in global read-only mode."""
import datetime
import hashlib
import json
import os
import re
import threading
import time
import urllib.parse
import uuid

import webdoc_access
import webdoc_auth
import webdoc_domains
import webdoc_index
import webdoc_mail
import webdoc_tokens
from webdoc_parse_worker import ParserBusyError
from serve import (
    safe_join, blocked_path, canonical_path,
    MAX_DOC_BODY, MAX_IMAGE_BODY, MAX_JSON_BODY, MAX_AUTH_BODY,
)


HISTORY_DIR = ".webdoc-history"
TRASH_DIR = ".webdoc-trash"
AUTO_XML_URL_RE = re.compile(r"^/docs/([A-Za-z0-9_-]+)/(.+\.xml)$", re.I)


def _detect_image_ext(data):
    """Validate raster image magic bytes & minimum valid header size, or None."""
    if len(data) >= 24 and data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR":
        return ".png"
    if len(data) >= 12 and data[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if len(data) >= 14 and data[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    if len(data) >= 16 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    return None


def _source_disk_usage(root, limit):
    """Sum file bytes under `root` (excluding hidden index/history/trash) up to `limit`."""
    total = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if not d.startswith(".")]
        for fn in filenames:
            if fn.startswith("."):
                continue
            try:
                total += os.path.getsize(os.path.join(dirpath, fn))
            except OSError:
                continue
            if total >= limit:
                return total
    return total


def _extract_asset_targets(doc_id, body, known_doc_ids, known_doc_ids_lc):
    """Return set of (source, rel_path) asset targets linked from `body`."""
    targets = set()
    for raw, is_scheme in webdoc_index.extract_links(body):
        if is_scheme:
            continue
        hi = raw.find("#")
        clean = raw[:hi] if hi >= 0 else raw
        doc_cand = re.sub(r"/+$", "", re.sub(r"\.md$", "", clean, flags=re.I))
        if webdoc_index.resolve_doc_id(doc_cand, doc_id, known_doc_ids, known_doc_ids_lc):
            continue
        ref = clean.strip()
        if not ref:
            continue
        if ref.startswith("/docs/"):
            path = urllib.parse.unquote(ref[len("/docs/"):]).strip("/")
        elif not ref.startswith("/"):
            path = urllib.parse.unquote(webdoc_index.join_doc_path(doc_id, ref)).strip("/")
        else:
            continue
        if "/" in path:
            s_name, _, s_rel = path.partition("/")
            if s_name and s_rel:
                targets.add((s_name, s_rel))
    return targets


def _save_revision_snapshot(src_root, canon_rel, old_bytes, max_revisions=30):
    """Persist a pre-edit revision copy under `<src>/.webdoc-history/<rel_no_md>/`."""
    if max_revisions <= 0:
        return None
    stem = re.sub(r"\.md$", "", canon_rel, flags=re.I).strip("/")
    hist_dir = os.path.join(src_root, HISTORY_DIR, *stem.split("/"))
    os.makedirs(hist_dir, exist_ok=True)
    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    digest = hashlib.sha256(old_bytes).hexdigest()[:8]
    rev_name = "%s_%s.md" % (ts, digest)
    rev_path = os.path.join(hist_dir, rev_name)
    tmp = "%s.%d.tmp" % (rev_path, threading.get_ident())
    with open(tmp, "wb") as fh:
        fh.write(old_bytes)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, rev_path)
    # Prune oldest revisions beyond retention cap.
    try:
        entries = sorted(f for f in os.listdir(hist_dir) if f.endswith(".md"))
        if len(entries) > max_revisions:
            for old in entries[:-max_revisions]:
                try:
                    os.remove(os.path.join(hist_dir, old))
                except OSError:
                    pass
    except OSError:
        pass
    return rev_name


class MutationHandler:
    def _auth_register(self):
        cfg = self.config["auth"]
        if not cfg.allow_registration:
            self._drain_early_body()
            return self._json(403, {"error": "Registration is closed on this server."})
        body = self._read_json(MAX_AUTH_BODY)
        if body is None:
            return self._json(400, {"error": "invalid request"})
        ip = self._client_ip()
        wait = self.register_limiter.reserve("ip:" + ip)
        if wait:
            return self._json(429, {"error": "Too many attempts. Try again in %d seconds." % wait,
                                    "retryAfter": wait}, extra=[("Retry-After", str(wait))])
        try:
            username = str(body.get("username") or "").strip()
            password = str(body.get("password") or "")
            email = str(body.get("email") or "").strip()
            display = body.get("displayName")
            ok, msg = webdoc_auth.validate_username(username)
            if not ok:
                self.register_limiter.release("ip:" + ip, failed=True)
                return self._json(400, {"error": msg})
            if cfg.login_mode == "email_otp":
                ok, msg = webdoc_mail.validate_email(email)
                if not ok:
                    self.register_limiter.release("ip:" + ip, failed=True)
                    return self._json(400, {"error": msg})
                password = None
            else:
                ok, msg = webdoc_auth.validate_password(password, cfg.password_min_length)
                if not ok:
                    self.register_limiter.release("ip:" + ip, failed=True)
                    return self._json(400, {"error": msg})
            disabled = bool(cfg.require_approval)
            rec, err = self.users.create(
                username, password, display,
                groups=[g for g in cfg.default_groups if g not in cfg.admin_groups],
                disabled=disabled, admin=False, email=email or None,
            )
            if err:
                self.register_limiter.release("ip:" + ip, failed=True)
                return self._json(409, {"error": err})
            # Count successful registrations against the limiter too.
            self.register_limiter.release("ip:" + ip, failed=True)
        except Exception:
            self.register_limiter.release("ip:" + ip, failed=True)
            raise
        self._audit("auth.register", actor=rec["username"], outcome="allow",
                    detail={"pendingApproval": disabled})
        if disabled:
            return self._json(202, {
                "ok": True, "pendingApproval": True,
                "message": "Your account was created and is waiting for an administrator to approve it.",
            })
        if cfg.login_mode == "email_otp":
            return self._json(201, {
                "ok": True,
                "message": "Account created. Request a sign-in code with your email to log in.",
            })
        return self._complete_factor1_login(rec)

    def _runs_post(self):
        body = self._read_json()
        origin = self.headers.get("Origin", "")
        host = (self.headers.get("Host") or "").strip()
        scheme = "https" if (self.config.get("servedOverHttps") or self.config["auth"].cookie_secure) else "http"
        if (not self._origin_matches_host(origin, host, expected_scheme=scheme)
                or self.headers.get("X-WebDoc-Run") != "1"):
            return self._json(403, {"error": "same Origin and X-WebDoc-Run: 1 required"})
        if not self.config["auth"].enabled:
            try:
                hostname = urllib.parse.urlsplit(origin).hostname
            except ValueError:
                hostname = None
            if hostname not in ("127.0.0.1", "localhost", "::1"):
                return self._json(403, {"error": "local runner requires a local host origin"})
        if not self._guard_mutation():
            return
        if not isinstance(body, dict) or set(body) != {"source", "ids"}:
            return self._json(400, {"error": "only source and ids accepted"})
        source = body["source"]
        if not isinstance(source, str) or not self._source(source):
            return self._json(400, {"error": "unknown source"})
        if self.config.get("projects"):
            owner = next((p for p in self.config["projects"] if any(s["name"] == source for s in p["sources"])), None)
            if not owner or owner["name"] != self.project["name"]:
                return self._not_found()
        if not self._can_write_source(source):
            self._audit("runs.submit", resource=source, outcome="deny")
            return self._deny(what="test runs")
        if self.run_limiter is not None:
            wait = self.run_limiter.hit_or_limit("run:" + (self.principal.username or self._client_ip()))
            if wait:
                return self._json(429, {"error": "Too many test runs. Try again in %d seconds." % wait,
                                        "retryAfter": wait}, extra=[("Retry-After", str(wait))])
        try:
            if self.runs is None:
                raise ValueError("test running unavailable")
            described = self._run_described(source, write=True)
            if not isinstance(body["ids"], list) or not self._may_run(source, body["ids"], described):
                self._audit("runs.submit", resource=source, outcome="deny", detail={"ids": body.get("ids")})
                return self._deny(what="test runs")
            rid = self.runs.submit(source, body["ids"], described)
            self._audit("runs.submit", resource=source, outcome="allow", detail={"runId": rid, "ids": body["ids"]})
            return self._json(202, {"id": rid, "state": "waiting"})
        except (ValueError, TypeError):
            return self._json(400, {"error": "request failed"})

    def _sidecar_put(self, name, filename):
        fp = self._sidecar_path(name, filename)
        if fp is None:
            return self._json(404, {"error": "unknown source"})
        if not self._can_write_source(name):
            return self._deny(what="results")
        body = self._read_body(MAX_JSON_BODY)
        if body is None:
            return self._json(413, {"error": "request body rejected"})
        try:
            obj = json.loads((body or b"{}").decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return self._json(400, {"error": "request failed"})
        if not isinstance(obj, dict):
            return self._json(400, {"error": "expected a JSON object"})

        is_auto = (filename == self.AUTO_FILE)
        with self.write_lock:
            try:
                with open(fp, encoding="utf-8") as fh:
                    stored = json.load(fh)
            except (OSError, ValueError):
                stored = {}
            if not isinstance(stored, dict):
                stored = {}

            if is_auto:
                # Validate auto-results sidecar strictly: only same-origin /docs/<src>/...xml
                # URLs readable by caller, and only link keys whose test docs caller can write.
                clean_urls = []
                for u in (obj.get("urls") if isinstance(obj.get("urls"), list) else []):
                    if not isinstance(u, str):
                        continue
                    m = AUTO_XML_URL_RE.match(u.strip())
                    if not m:
                        continue
                    u_src, u_rel = m.group(1), urllib.parse.unquote(m.group(2))
                    if self._source(u_src) and self._asset_readable(u_src, u_rel):
                        clean_urls.append(u.strip())
                owner = self.index.result_key_owner() if self.index else {}
                stored_links = stored.get("links") if isinstance(stored.get("links"), dict) else {}
                new_links = obj.get("links") if isinstance(obj.get("links"), dict) else {}
                merged_links = {}
                if self.gate.unrestricted:
                    merged_links = dict(new_links)
                else:
                    for k, v in new_links.items():
                        doc_id = owner.get(k)
                        if doc_id and self.gate.can_write(doc_id):
                            merged_links[k] = v
                    # Preserve every key belonging to restricted/unreadable/unowned (redacted-section) tests.
                    for k, v in stored_links.items():
                        doc_id = owner.get(k)
                        if doc_id is None or not self.gate.can_write(doc_id):
                            merged_links[k] = v
                obj = {"urls": clean_urls, "links": merged_links}
            elif not self.gate.unrestricted:
                owner = self.index.result_key_owner() if self.index else {}
                merged = {}
                for k, v in obj.items():
                    doc_id = owner.get(k)
                    if doc_id and self.gate.can_write(doc_id):
                        merged[k] = v
                # Protected stored keys ALWAYS win (including unowned keys from restricted sections).
                for k, v in stored.items():
                    doc_id = owner.get(k)
                    if doc_id is None or not self.gate.can_write(doc_id):
                        merged[k] = v
                obj = merged

            try:
                tmp = "%s.%d.tmp" % (fp, threading.get_ident())
                with open(tmp, "w", encoding="utf-8") as fh:
                    json.dump(obj, fh, indent=2)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp, fp)
            except OSError:
                return self._json(500, {"error": "request failed"})
        self._audit("sidecar.write", resource="%s/%s" % (name, filename), outcome="allow")
        return self._json(200, {"ok": True})

    def _folder_has_unreadable_docs(self, folder_prefix):
        """True if the nearest folder with documents above `folder_prefix` has any doc unreadable to caller."""
        if not self.index or self.gate.unrestricted:
            return False
        probe = folder_prefix
        while True:
            siblings = self.index.docs_in_folder(probe)
            if siblings:
                return any(not self.gate.can_read(d) for d in siblings)
            if "/" not in probe:
                return False
            probe = probe.rsplit("/", 1)[0]

    def _user_groups_for_boundary(self, username):
        cfg = self.config["auth"]
        rec = self.users.get(username) if self.users else None
        if not rec:
            return (), False
        groups = webdoc_auth.normalize_groups(rec.get("groups"))
        is_admin = bool(rec.get("admin")) or cfg.is_admin_groups(groups)
        return groups, is_admin

    def _check_doc_enclosing_domain(self, doc_id, proposed_access):
        if self.principal.admin:
            return None
        dom_store = getattr(self, "domains", None)
        if not dom_store:
            return None
        pmap = dom_store.policies_map()
        enc = webdoc_domains.enclosing_boundary_for_doc(
            pmap, self._project_name(), doc_id, self.principal.domain_scopes
        )
        return webdoc_domains.check_not_widening(proposed_access, enc, self._user_groups_for_boundary)

    def _check_write_policy(self, doc_id, fspath, body):
        """Authorise one document write.

        Returns None when permitted, or `(status_code, payload_dict)` on refusal.
        Shared by HTTP PUT and MCP write/create/patch/ACL tools.
        """
        src_name = doc_id.split("/", 1)[0]
        src = self._source(src_name)
        if src and src.get("readOnly"):
            return 403, {"error": "source is read-only"}
        cfg = self.config["auth"]
        if not cfg.enabled:
            return None
        if webdoc_index is None:
            return 503, {"error": "document parsing is unavailable; writes are refused"}
        proj_name = self._project_name()
        vis = self.gate.visibility(doc_id)
        if vis == webdoc_access.HIDDEN:
            return 404, {"error": "not found"}
        if not self.gate.can_write(doc_id):
            eff = self.gate.eff(doc_id)
            groups = [g for g in sorted((eff or {}).get("read") or ()) if g not in webdoc_access.UNPARSABLE]
            return 403, {
                "error": "restricted", "what": "document",
                "requiresGroups": groups,
                "authenticated": self.principal.authenticated,
                "signInRequired": not self.principal.authenticated,
            }
        try:
            text = body.decode("utf-8-sig")
        except UnicodeDecodeError:
            return 400, {"error": "documents must be valid UTF-8"}
        new_meta, new_body = webdoc_index.split_meta(text)
        new_sig = webdoc_access.access_signature(new_meta, new_body)
        try:
            with open(fspath, encoding="utf-8-sig") as fh:
                old_text = fh.read()
        except OSError:
            old_text = None

        can_acl = webdoc_access.can_edit_acl(cfg, self.principal, doc_id=doc_id, project=proj_name)
        if self.principal.token is not None:
            can_acl = can_acl and self.principal.token.has_scope("acl:write")

        if old_text is not None:
            _r, withheld = webdoc_access.redact_sections(cfg, self.principal, old_text, doc_id=doc_id, project=proj_name)
            if withheld:
                return 403, {
                    "error": "This page contains %d section(s) you are not cleared to see, "
                             "so it cannot be edited here." % withheld,
                    "redactedSections": withheld,
                }
            old_meta, old_body = webdoc_index.split_meta(old_text)
            old_sig = webdoc_access.access_signature(old_meta, old_body)
        else:
            old_meta, old_body = {}, ""
            old_sig = webdoc_access.access_signature({}, "")
            # F-01 anti-shadowing: a non-ACL-editor cannot create a new unrestricted
            # .md file inside a restricted folder or its asset-only subfolder.
            parent_folder = doc_id.rsplit("/", 1)[0]
            if not can_acl and self._folder_has_unreadable_docs(parent_folder):
                return 403, {
                    "error": "Creating a document inside a restricted folder requires access-management rights.",
                    "aclChange": True,
                    "requiresGroups": sorted(cfg.acl_editor_groups()),
                }

        # F-05: Guard `next`/`assumes` changes on ANY restricted page (read, write, user ACL, OR hidden).
        eff = self.gate.eff(doc_id)
        if (eff.get("read") is not None or eff.get("write") is not None
                or eff.get("readUsers") is not None or eff.get("writeUsers") is not None
                or eff.get("hidden")) and old_text is not None:
            def rel_edges(meta):
                return json.dumps({k: sorted(str(v) for v in (meta.get(k) or []))
                                   for k in ("next", "assumes")}, sort_keys=True)
            if rel_edges(new_meta) != rel_edges(old_meta) and not can_acl:
                return 403, {
                    "error": "This page is restricted, so changing its Assumed-knowledge or "
                             "Recommended-next links needs access-management rights - those links "
                             "are what carry the restriction to the pages after it.",
                    "aclChange": True,
                    "requiresGroups": sorted(cfg.acl_editor_groups()),
                }

        if new_sig != old_sig:
            if not can_acl:
                return 403, {
                    "error": "Changing who can see this page needs access-management rights.",
                    "aclChange": True,
                    "requiresGroups": sorted(cfg.acl_editor_groups()),
                }
            if webdoc_access.has_guest_write(new_meta.get("access")):
                return 400, {
                    "error": "The 'guest' group is strictly read-only and cannot be granted write access.",
                    "aclChange": True,
                }
            werr = self._check_doc_enclosing_domain(doc_id, webdoc_access.doc_access_from_meta(new_meta))
            if werr:
                return 403, {"error": werr, "aclChange": True}

        # F-05: Prevent non-admin aclGroups / domain-admin escalation via monotonic-union `next`/`assumes` edges.
        if not self.principal.admin and self.index:
            doc_is_restricted = bool(
                eff.get("read") is not None or eff.get("write") is not None
                or eff.get("readUsers") is not None or eff.get("writeUsers") is not None
                or eff.get("hidden") or webdoc_access.doc_access_from_meta(new_meta)
            )
            caller_dom_admin = self.principal.is_admin_for_doc(doc_id, proj_name)
            for field in ("next", "assumes"):
                old_targets = set(str(v) for v in (old_meta.get(field) or []))
                new_targets = set(str(v) for v in (new_meta.get(field) or []))
                for added in (new_targets - old_targets):
                    canon_t = self.index.canonical_id(added)
                    if canon_t and (not self.gate.can_read(canon_t) or not self.gate.can_write(canon_t)):
                        return 403, {
                            "error": "Cannot add a propagation link targeting a page you cannot read and edit.",
                            "aclChange": True,
                        }
                    if canon_t and doc_is_restricted and caller_dom_admin and not self.principal.is_admin_for_doc(canon_t, proj_name):
                        return 403, {
                            "error": "Cannot add a propagation link targeting a page outside your administered domain.",
                            "aclChange": True,
                        }

        # F-02: Prevent cross-document requirement/test ID ownership hijack.
        if not self.gate.unrestricted and self.index and src:
            pub_new = webdoc_access.strip_all_sections(new_body)
            new_reqs, new_tests = webdoc_index.extract_blocks(pub_new, src.get("component"))
            owners = self.index.result_key_owner()
            for item in (new_reqs + new_tests):
                prev_owner = owners.get(item["id"])
                if prev_owner and prev_owner != doc_id:
                    if not self.gate.can_read(prev_owner) or not self.gate.can_write(prev_owner):
                        return 403, {
                            "error": "Cannot claim requirement or test ID '%s' owned by a restricted document." % item["id"],
                        }

        # F-01: Prevent asset-referrer hijacking at write time.
        if not self.gate.unrestricted and self.index:
            c = self.index._conn()
            known_ids = set()
            known_ids_lc = {}
            for r in c.execute("SELECT id, id_lc FROM doc"):
                known_ids.add(r["id"])
                known_ids_lc[r["id_lc"]] = r["id"]
            old_assets = _extract_asset_targets(doc_id, webdoc_access.strip_all_sections(old_body), known_ids, known_ids_lc)
            new_assets = _extract_asset_targets(doc_id, webdoc_access.strip_all_sections(new_body), known_ids, known_ids_lc)
            for tgt_src, tgt_rel in (new_assets - old_assets):
                s_obj = self._source(tgt_src)
                if not s_obj:
                    continue
                if blocked_path(s_obj, tgt_rel):
                    continue
                if not self._asset_readable(tgt_src, tgt_rel):
                    return 403, {
                        "error": "Cannot reference an asset you do not have permission to access.",
                    }

        return None

    def _check_write(self, doc_id, fspath, body):
        """HTTP wrapper around _check_write_policy -> truthy if response sent, else None."""
        refusal = self._check_write_policy(doc_id, fspath, body)
        if refusal is None:
            return None
        code, payload = refusal
        self._audit("doc.write", resource=doc_id, outcome="deny", detail={"status": code})
        return self._json(code, payload)

    def _write_doc_atomic(self, src, fspath, doc_id, body):
        """Atomically save document with automatic pre-edit revision snapshot + index update."""
        existed = os.path.exists(fspath)
        canon_rel = os.path.relpath(fspath, src["path"]).replace("\\", "/")
        revision = None
        if existed:
            try:
                with open(fspath, "rb") as fh:
                    old_bytes = fh.read()
                if old_bytes != body:
                    revision = _save_revision_snapshot(
                        src["path"], canon_rel, old_bytes,
                        max_revisions=int(self.config.get("maxRevisionsPerDoc", 30)),
                    )
            except OSError:
                pass
        os.makedirs(os.path.dirname(fspath), exist_ok=True)
        tmp = "%s.%d.tmp" % (fspath, threading.get_ident())
        with open(tmp, "wb") as fh:
            fh.write(body)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, fspath)
        if self.index:
            try:
                self.index.update_doc(src["name"], canon_rel, body.decode("utf-8", "replace"), raise_on_busy=True)
            except ParserBusyError:
                raise
            except Exception as e:
                print("  ! index update failed:", e)
        self._audit("doc.update" if existed else "doc.create", resource=doc_id, outcome="allow",
                    detail={"bytes": len(body), "revision": revision})
        return existed, revision

    def _put(self):
        """Write a document (PUT /docs/<source>/<path>.md) or results sidecar."""
        path = urllib.parse.unquote(urllib.parse.urlparse(self.path).path)
        if not self._guard_mutation():
            return
        if path.startswith("/api/tests/"):
            return self._tests_put(path[len("/api/tests/"):])
        if path.startswith("/api/auto/"):
            return self._auto_put(path[len("/api/auto/"):])
        if not path.startswith("/docs/"):
            return self._json(405, {"error": "writes are only allowed under /docs/"})
        rest = path[len("/docs/"):].strip("/")
        name, _, rel = rest.partition("/")
        src = self._source(name)
        if src and blocked_path(src, rel):
            return self._not_found()
        if not src:
            return self._json(404, {"error": f"unknown source '{name}'"})
        if not rel or not rel.lower().endswith(".md"):
            return self._json(400, {"error": "path must be a .md file"})
        fspath = safe_join(src["path"], rel)
        if not fspath:
            return self._not_found()
        if self._acl_blocked():
            return self._not_ready()
        doc_id = self._doc_id_for(src, fspath)
        body = self._read_body(self.config.get("maxDocBodyBytes", MAX_DOC_BODY))
        if body is None:
            return self._json(413, {"error": "request body rejected"})
        with self.write_lock:
            if self._check_write(doc_id, fspath, body):
                return
            try:
                existed, revision = self._write_doc_atomic(src, fspath, doc_id, body)
            except ParserBusyError:
                return self._json(503, {"error": "index parser busy; retry shortly"}, extra=[("Retry-After", "1")])
            except (OSError, ValueError):
                return self._json(500, {"error": "request failed"})
        out_id = name + "/" + rel[:-3]
        return self._json(200 if existed else 201,
                          {"ok": True, "id": out_id, "created": not existed, "revision": revision})

    def _save_image_core(self, doc_param, body):
        """Shared validated image upload implementation for HTTP POST /api/images and MCP."""
        doc_clean = str(doc_param or "").strip().strip("/")
        if doc_clean.lower().endswith(".md"):
            doc_clean = doc_clean[:-3]
        if "\\" in doc_clean:
            return 400, {"error": "invalid document path"}
        name, _, rel_doc = doc_clean.partition("/")
        src = self._source(name)
        if not src or not rel_doc:
            return 400, {"error": "valid ?doc=<source>/<path> parameter is required"}
        if blocked_path(src, rel_doc + ".md"):
            return 404, {"error": "not found"}
        if self._acl_blocked():
            return 503, {"error": "index building"}
        if not self._can_write_source(name):
            return 403, {"error": "restricted", "what": "images"}

        # Canonicalize target document path & enforce document + redaction + folder ACLs (F-04).
        doc_fspath = safe_join(src["path"], rel_doc + ".md")
        if not doc_fspath:
            return 404, {"error": "not found"}
        if os.path.exists(doc_fspath):
            try:
                doc_id = self._doc_id_for(src, doc_fspath)
            except Exception:
                return 404, {"error": "not found"}
        else:
            doc_id = name + "/" + os.path.relpath(doc_fspath, src["path"]).replace("\\", "/")[:-3]
            if self.index:
                canon = self.index.canonical_id(doc_id)
                if canon:
                    doc_id = canon

        cfg = self.config["auth"]
        if cfg.enabled:
            vis = self.gate.visibility(doc_id)
            if vis == webdoc_access.HIDDEN:
                return 404, {"error": "not found"}
            if not self.gate.can_write(doc_id):
                eff = self.gate.eff(doc_id)
                groups = [g for g in sorted((eff or {}).get("read") or ()) if g not in webdoc_access.UNPARSABLE]
                return 403, {"error": "restricted", "what": "document", "requiresGroups": groups}
            if os.path.exists(doc_fspath) and self._redacted_count(doc_id):
                return 403, {"error": "This page contains sections you are not cleared to see."}
            if not os.path.exists(doc_fspath):
                parent_folder = doc_id.rsplit("/", 1)[0]
                if not webdoc_access.can_edit_acl(cfg, self.principal) and self._folder_has_unreadable_docs(parent_folder):
                    return 403, {"error": "Cannot upload images into a restricted folder."}

        if not body:
            return 400, {"error": "empty image body"}
        max_img = int(self.config.get("maxImageBodyBytes", MAX_IMAGE_BODY))
        if len(body) > max_img:
            return 413, {"error": "image exceeds size limit"}
        ext = _detect_image_ext(body)
        if not ext:
            return 415, {"error": "unsupported image format (PNG, JPEG, GIF, or WebP required)"}

        # Upload rate limit & per-source disk quota.
        if self.upload_limiter is not None:
            wait = self.upload_limiter.hit_or_limit("img:" + (self.principal.username or self._client_ip()))
            if wait:
                return 429, {"error": "Too many image uploads. Try again in %d seconds." % wait, "retryAfter": wait}
        disk_quota = int(self.config.get("maxSourceDiskBytes", 512 * 1024 * 1024))
        if disk_quota > 0 and _source_disk_usage(src["path"], disk_quota) + len(body) > disk_quota:
            return 413, {"error": "source storage quota exceeded"}

        canon_rel_doc = doc_id.split("/", 1)[1]
        doc_dir = os.path.dirname(canon_rel_doc).replace("\\", "/").strip("/")
        doc_stem = os.path.basename(canon_rel_doc)
        safe_stem = re.sub(r"[^a-zA-Z0-9_-]+", "-", doc_stem).strip("-")[:48] or "image"
        digest = hashlib.sha256(body).hexdigest()[:10]
        filename = f"{safe_stem}-{digest}{ext}"
        rel_img = f"{doc_dir}/images/{filename}" if doc_dir else f"images/{filename}"
        if blocked_path(src, rel_img):
            return 404, {"error": "not found"}
        fspath = safe_join(src["path"], rel_img)
        if not fspath:
            return 404, {"error": "not found"}

        with self.write_lock:
            try:
                existed = os.path.exists(fspath)
                if not existed:
                    os.makedirs(os.path.dirname(fspath), exist_ok=True)
                    tmp = "%s.%d.tmp" % (fspath, threading.get_ident())
                    with open(tmp, "wb") as fh:
                        fh.write(body)
                        fh.flush()
                        os.fsync(fh.fileno())
                    os.replace(tmp, fspath)
            except OSError:
                return 500, {"error": "could not save image"}

        url = "/docs/" + urllib.parse.quote(name) + "/" + "/".join(
            urllib.parse.quote(seg) for seg in rel_img.split("/")
        )
        self._audit("image.upload", resource=name + "/" + rel_img, outcome="allow",
                    detail={"doc": doc_id, "bytes": len(body), "created": not existed})
        return (200 if existed else 201), {
            "ok": True,
            "src": "images/" + filename,
            "url": url,
            "created": not existed,
        }

    def _images_post(self):
        """Upload a pasted/raw raster image into the document's sibling `images/` store."""
        if not self._guard_mutation():
            return
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        doc_param = (qs.get("doc") or [""])[0]
        body = self._read_body(self.config.get("maxImageBodyBytes", MAX_IMAGE_BODY))
        if body is None:
            return self._json(413, {"error": "image exceeds size limit"})
        code, payload = self._save_image_core(doc_param, body)
        extra = [("Retry-After", str(payload["retryAfter"]))] if code == 429 and "retryAfter" in payload else ()
        return self._json(code, payload, extra=extra)

    def _check_delete_policy(self, doc_id, fspath):
        """Authorise a delete. Returns None to proceed or `(status, payload)` on refusal."""
        src = self._source(doc_id.split("/", 1)[0])
        if src and src.get("readOnly"):
            return 403, {"error": "source is read-only"}
        cfg = self.config["auth"]
        if not cfg.enabled:
            return None
        vis = self.gate.visibility(doc_id)
        if vis == webdoc_access.HIDDEN:
            return 404, {"error": "not found"}
        if not self.gate.can_write(doc_id):
            eff = self.gate.eff(doc_id)
            groups = [g for g in sorted((eff or {}).get("read") or ()) if g not in webdoc_access.UNPARSABLE]
            return 403, {"error": "restricted", "what": "document", "requiresGroups": groups}
        try:
            with open(fspath, encoding="utf-8-sig") as fh:
                text = fh.read()
        except OSError:
            return 404, {"error": "not found"}
        proj_name = self._project_name()
        _r, withheld = webdoc_access.redact_sections(cfg, self.principal, text, doc_id=doc_id, project=proj_name)
        if withheld:
            return 403, {
                "error": "This page contains sections you are not cleared to see, so it cannot be deleted here.",
                "redactedSections": withheld,
            }
        eff = self.gate.eff(doc_id)
        can_acl = webdoc_access.can_edit_acl(cfg, self.principal, doc_id=doc_id, project=proj_name)
        if self.principal.token is not None:
            can_acl = can_acl and self.principal.token.has_scope("acl:write")
        # F-05: Protect read, write, user ACL, AND hidden restricted pages on delete.
        if (eff.get("read") is not None or eff.get("write") is not None
                or eff.get("readUsers") is not None or eff.get("writeUsers") is not None
                or eff.get("hidden")) and not can_acl:
            return 403, {
                "error": "Deleting a restricted page needs access-management rights.",
                "aclChange": True,
                "requiresGroups": sorted(cfg.acl_editor_groups()),
            }
        return None

    def _check_delete(self, doc_id, fspath):
        refusal = self._check_delete_policy(doc_id, fspath)
        if refusal is None:
            return None
        code, payload = refusal
        self._audit("doc.delete", resource=doc_id, outcome="deny", detail={"status": code})
        return self._json(code, payload)

    def _soft_delete_doc(self, src, fspath, canon_rel, doc_id):
        """Move deleted file to hidden `.webdoc-trash/<trash_id>/` (recoverable by admins)."""
        ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        trash_id = "%s_%s" % (ts, uuid.uuid4().hex[:8])
        entry_dir = os.path.join(src["path"], TRASH_DIR, trash_id)
        os.makedirs(entry_dir, exist_ok=True)
        os.replace(fspath, os.path.join(entry_dir, "content.md"))
        meta = {
            "trashId": trash_id,
            "id": doc_id,
            "source": src["name"],
            "rel": canon_rel,
            "deletedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "deletedBy": self.principal.username or "anonymous",
            "authMethod": self.principal.auth_method,
            "tokenId": self.principal.token.id if self.principal.token else None,
        }
        with open(os.path.join(entry_dir, "meta.json"), "w", encoding="utf-8") as fh:
            json.dump(meta, fh, indent=2)
        # Prune now-empty parent directories up to (never including) the source root.
        root_abs = os.path.abspath(src["path"])
        d = os.path.dirname(os.path.abspath(fspath))
        while d != root_abs and d.startswith(root_abs + os.sep):
            if os.listdir(d):
                break
            os.rmdir(d)
            d = os.path.dirname(d)
        if self.index:
            try:
                self.index.delete_doc(src["name"], canon_rel)
            except Exception as e:
                print("  ! index delete failed:", e)
        self._audit("doc.delete", resource=doc_id, outcome="allow", detail={"trashId": trash_id})
        return trash_id

    def _delete(self):
        """Delete a document (soft-delete to `.webdoc-trash/`) or revoke an API token."""
        path = urllib.parse.unquote(urllib.parse.urlparse(self.path).path)
        if not self._guard_mutation():
            return
        if path.startswith("/api/auth/tokens/"):
            return self._tokens_delete(path[len("/api/auth/tokens/"):].strip("/"))
        if not path.startswith("/docs/"):
            return self._json(405, {"error": "deletes are only allowed under /docs/"})
        rest = path[len("/docs/"):].strip("/")
        name, _, rel = rest.partition("/")
        src = self._source(name)
        if src and blocked_path(src, rel):
            return self._not_found()
        if not src:
            return self._json(404, {"error": f"unknown source '{name}'"})
        if not rel or not rel.lower().endswith(".md"):
            return self._json(400, {"error": "path must be a .md file"})
        fspath = safe_join(src["path"], rel)
        if not fspath:
            return self._not_found()
        if not os.path.isfile(fspath):
            return self._json(404, {"error": "not found"})
        if self._acl_blocked():
            return self._not_ready()
        canon_rel = os.path.relpath(fspath, src["path"]).replace("\\", "/")
        doc_id = self._doc_id_for(src, fspath)
        with self.write_lock:
            if self._check_delete(doc_id, fspath):
                return
            try:
                trash_id = self._soft_delete_doc(src, fspath, canon_rel, doc_id)
            except OSError:
                return self._json(500, {"error": "request failed"})
        return self._json(200, {"ok": True, "id": doc_id, "deleted": True, "trashId": trash_id})

    # -- Trash restore (global admin or scoped domain admin) ------------------
    def _source_admin_overlap(self, source_name):
        if self.principal.admin:
            return True
        proj_name = self._project_name()
        src_scope = {"type": "source", "project": proj_name, "source": source_name}
        return any(webdoc_domains.scopes_overlap(s, src_scope) for s in self.principal.domain_scopes)

    def _trash_list(self, source_name):
        if not self._require_any_admin():
            return self._json(403, {"error": "administrators only"})
        src = self._source(source_name.strip("/"))
        if not src:
            return self._not_found()
        if not self._source_admin_overlap(src["name"]):
            return self._json(403, {"error": "outside your administered domain"})
        proj_name = self._project_name()
        tdir = os.path.join(src["path"], TRASH_DIR)
        items = []
        if os.path.isdir(tdir):
            for entry in sorted(os.listdir(tdir), reverse=True):
                meta_path = os.path.join(tdir, entry, "meta.json")
                try:
                    with open(meta_path, encoding="utf-8") as fh:
                        item = json.load(fh)
                except (OSError, ValueError):
                    continue
                if not self.principal.admin:
                    doc_id = str(item.get("id") or "")
                    if not doc_id and item.get("rel"):
                        doc_id = src["name"] + "/" + re.sub(r"\.md$", "", str(item["rel"]), flags=re.I)
                    if not self.principal.is_admin_for_doc(doc_id, proj_name):
                        continue
                items.append(item)
        return self._json(200, {"items": items})

    def _trash_restore_core(self, source_name, trash_id):
        if not self._require_any_admin():
            return 403, {"error": "administrators only"}
        src = self._source(source_name.strip("/"))
        if not src:
            return 404, {"error": "unknown source"}
        if not self._source_admin_overlap(src["name"]):
            return 403, {"error": "outside your administered domain"}
        if src.get("readOnly"):
            return 403, {"error": "source is read-only"}
        if not re.fullmatch(r"[0-9T]+Z_[a-f0-9]{8}", str(trash_id or "")):
            return 400, {"error": "invalid trashId"}
        entry_dir = os.path.join(src["path"], TRASH_DIR, trash_id)
        meta_path = os.path.join(entry_dir, "meta.json")
        content_path = os.path.join(entry_dir, "content.md")
        if not os.path.isfile(meta_path) or not os.path.isfile(content_path):
            return 404, {"error": "trash entry not found"}
        try:
            with open(meta_path, encoding="utf-8") as fh:
                meta = json.load(fh)
            rel = str(meta.get("rel") or "")
        except (OSError, ValueError):
            return 400, {"error": "corrupt trash entry"}
        if not rel or blocked_path(src, rel) or not rel.lower().endswith(".md"):
            return 400, {"error": "invalid trashed path"}
        dst = safe_join(src["path"], rel)
        if not dst:
            return 400, {"error": "invalid restore destination"}
        doc_id = src["name"] + "/" + rel[:-3]
        if not self.principal.admin and not self.principal.is_admin_for_doc(doc_id, self._project_name()):
            return 403, {"error": "outside your administered domain"}
        with self.write_lock:
            if os.path.exists(dst):
                return 409, {"error": "a document already exists at that path"}
            with open(content_path, "rb") as fh:
                data = fh.read()
            if not self.principal.admin:
                try:
                    t_meta, _ = webdoc_index.split_meta(data.decode("utf-8-sig", "replace"))
                    werr = self._check_doc_enclosing_domain(doc_id, webdoc_access.doc_access_from_meta(t_meta))
                    if werr:
                        return 403, {"error": werr}
                except Exception:
                    pass
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            tmp = "%s.%d.tmp" % (dst, threading.get_ident())
            with open(tmp, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, dst)
            try:
                os.remove(content_path)
                os.remove(meta_path)
                os.rmdir(entry_dir)
            except OSError:
                pass
            if self.index:
                self.index.update_doc(src["name"], rel, data.decode("utf-8", "replace"))
        self._audit("doc.restore", resource=doc_id, outcome="allow", detail={"trashId": trash_id})
        return 200, {"ok": True, "id": doc_id, "restored": True}

    def _trash_restore_post(self, source_name):
        if not self._guard_mutation():
            return
        body = self._read_json(MAX_AUTH_BODY)
        if body is None:
            return self._json(400, {"error": "invalid request"})
        code, payload = self._trash_restore_core(source_name, body.get("trashId"))
        return self._json(code, payload)

    # -- Admin document & per-document permission management -----------------
    def _clean_access_payload(self, raw_access):
        """Validate & normalise an admin-submitted document access object.

        -> (cleaned_dict_or_None, error_message_or_None)
        """
        cfg = self.config["auth"]
        if raw_access is None:
            return None, None
        if not isinstance(raw_access, dict):
            return None, "access must be an object or null"

        known_groups = self._visible_group_names() if not self.principal.admin else set(cfg.known_groups())
        known_users = {webdoc_auth.normalize_username(u["username"]) for u in self.users.list_users()}

        def clean_group_list(val, field):
            if val is None:
                return [], None
            if not isinstance(val, list):
                return None, f"{field} must be a list of group names"
            out = []
            for item in val:
                if not isinstance(item, str):
                    return None, f"{field} entries must be strings"
                g = webdoc_auth.normalize_group(item)
                if not g:
                    continue
                if g not in known_groups:
                    return None, f"Unknown group '{item}' in {field}"
                if g not in out:
                    out.append(g)
            return sorted(out), None

        def clean_user_list(val, field):
            if val is None:
                return [], None
            if not isinstance(val, list):
                return None, f"{field} must be a list of usernames"
            out = []
            for item in val:
                if not isinstance(item, str):
                    return None, f"{field} entries must be strings"
                u = webdoc_auth.normalize_username(item)
                if not u:
                    continue
                if u not in known_users:
                    return None, f"Unknown user '{item}' in {field}"
                if u not in out:
                    out.append(u)
            return sorted(out), None

        read_groups, err = clean_group_list(raw_access.get("read"), "read")
        if err:
            return None, err
        write_groups, err = clean_group_list(raw_access.get("write"), "write")
        if err:
            return None, err
        if webdoc_auth.GUEST_GROUP in write_groups:
            return None, "The 'guest' group is strictly read-only and cannot be granted write access."
        read_users, err = clean_user_list(raw_access.get("readUsers"), "readUsers")
        if err:
            return None, err
        write_users, err = clean_user_list(raw_access.get("writeUsers"), "writeUsers")
        if err:
            return None, err

        admins_only = bool(raw_access.get("adminsOnly", False))
        hidden = bool(raw_access.get("hidden", False))
        inherit = bool(raw_access.get("inherit", True))

        cleaned = {}
        if admins_only:
            cleaned["read"] = []
            if hidden:
                cleaned["hidden"] = True
        else:
            if read_groups:
                cleaned["read"] = read_groups
            if read_users:
                cleaned["readUsers"] = read_users
            if write_groups:
                cleaned["write"] = write_groups
            if write_users:
                cleaned["writeUsers"] = write_users
            if hidden:
                cleaned["hidden"] = True
        if not inherit:
            cleaned["inherit"] = False
        return (cleaned if cleaned else None), None

    def _rewrite_doc_meta_access(self, raw_text, access_obj):
        """Update or insert the `access` block inside the document's leading <!--meta {...}--> header."""
        m = webdoc_index.META_RE.match(raw_text)
        if m:
            try:
                meta = json.loads(m.group(1).strip())
            except ValueError:
                raise ValueError("existing document meta header is not valid JSON")
            if not isinstance(meta, dict):
                raise ValueError("existing document meta header is not a JSON object")
            rest = raw_text[m.end():]
        else:
            meta = {}
            rest = raw_text
        if access_obj is None:
            meta.pop("access", None)
        else:
            meta["access"] = access_obj
        if not meta:
            return rest.lstrip("\r\n")
        header = "<!--meta\n" + json.dumps(meta, indent=2, ensure_ascii=False) + "\n-->\n\n"
        return header + rest.lstrip("\r\n")

    def _admin_docs_post(self, action):
        if not self._require_any_admin():
            return self._json(403, {"error": "administrators only"})
        if self._acl_blocked():
            return self._not_ready()
        if not self.index or self.index.state != "ready":
            return self._json(503, {"error": "index building"})
        body = self._read_json(self.config.get("maxDocBodyBytes", MAX_DOC_BODY))
        if body is None or not isinstance(body, dict):
            return self._json(400, {"error": "invalid request"})
        proj_name = self._project_name()

        if action == "create":
            src_name = str(body.get("source") or "").strip()
            raw_path = str(body.get("path") or "").strip().strip("/")
            title = str(body.get("title") or "").strip()[:200]
            content = str(body.get("body") or "")
            src = self._source(src_name)
            if not src:
                return self._json(400, {"error": "unknown source"})
            if src.get("readOnly"):
                return self._json(403, {"error": "source is read-only"})
            if not raw_path or "\\" in raw_path:
                return self._json(400, {"error": "valid document path required"})
            rel_no_md = re.sub(r"\.md$", "", raw_path, flags=re.I).strip("/")
            parts = [p for p in rel_no_md.split("/") if p]
            if not parts or any(p in (".", "..") or p.startswith(".") for p in parts):
                return self._json(400, {"error": "invalid path segments"})
            rel_md = "/".join(parts) + ".md"
            if blocked_path(src, rel_md):
                return self._json(400, {"error": "path is blocked"})
            fspath = safe_join(src["path"], rel_md)
            if not fspath:
                return self._json(400, {"error": "invalid document path"})
            doc_id = src_name + "/" + "/".join(parts)
            if not self.principal.is_admin_for_doc(doc_id, proj_name):
                self._audit("admin.doc.create", resource=doc_id, outcome="deny")
                return self._json(403, {"error": "outside your administered domain"})
            access_obj, err = self._clean_access_payload(body.get("access"))
            if err:
                return self._json(400, {"error": err})
            werr = self._check_doc_enclosing_domain(doc_id, access_obj)
            if werr:
                self._audit("admin.doc.create", resource=doc_id, outcome="deny")
                return self._json(403, {"error": werr})
            doc_title = title or parts[-1].replace("-", " ").replace("_", " ").strip().title()
            meta = {"title": doc_title}
            if access_obj is not None:
                meta["access"] = access_obj
            header = "<!--meta\n" + json.dumps(meta, indent=2, ensure_ascii=False) + "\n-->\n\n"
            md_body = content.strip("\r\n") if content.strip() else f"# {doc_title}\n\n"
            if not md_body.endswith("\n"):
                md_body += "\n"
            data_bytes = (header + md_body).encode("utf-8")
            max_doc = int(self.config.get("maxDocBodyBytes", MAX_DOC_BODY))
            if len(data_bytes) > max_doc:
                return self._json(413, {"error": "document exceeds size limit"})
            disk_quota = int(self.config.get("maxSourceDiskBytes", 512 * 1024 * 1024))
            if disk_quota > 0 and _source_disk_usage(src["path"], disk_quota) + len(data_bytes) > disk_quota:
                return self._json(413, {"error": "source storage quota exceeded"})
            with self.write_lock:
                if os.path.exists(fspath) or self.index.canonical_id(doc_id):
                    return self._json(409, {"error": f"Document '{doc_id}' already exists."})
                try:
                    self._write_doc_atomic(src, fspath, doc_id, data_bytes)
                except ParserBusyError:
                    return self._json(503, {"error": "index parser busy; retry shortly"}, extra=[("Retry-After", "1")])
                except OSError:
                    return self._json(500, {"error": "could not create document"})
            self._audit("admin.doc.create", resource=doc_id, outcome="allow", detail={"access": access_obj})
            return self._json(201, {"ok": True, "id": doc_id})

        if action == "access":
            raw_id = str(body.get("id") or "").strip().strip("/")
            # Check domain scope BEFORE index existence lookup to prevent cross-domain hidden oracle.
            if not self.principal.admin and not self.principal.is_admin_for_doc(raw_id, proj_name):
                self._audit("admin.doc.access", resource=raw_id, outcome="deny")
                return self._json(403, {"error": "outside your administered domain"})
            canon = self.index.canonical_id(raw_id)
            if not canon:
                return self._json(404, {"error": "document not found"})
            if not self.principal.is_admin_for_doc(canon, proj_name):
                self._audit("admin.doc.access", resource=canon, outcome="deny")
                return self._json(403, {"error": "outside your administered domain"})
            src_name, _, rel_no_md = canon.partition("/")
            src = self._source(src_name)
            if not src:
                return self._json(404, {"error": "unknown source"})
            if src.get("readOnly"):
                return self._json(403, {"error": "source is read-only"})
            rel_md = rel_no_md + ".md"
            if blocked_path(src, rel_md):
                return self._json(404, {"error": "not found"})
            fspath = safe_join(src["path"], rel_md)
            if not fspath or not os.path.isfile(fspath):
                return self._json(404, {"error": "document not found"})
            access_obj, err = self._clean_access_payload(body.get("access"))
            if err:
                return self._json(400, {"error": err})
            werr = self._check_doc_enclosing_domain(canon, access_obj)
            if werr:
                self._audit("admin.doc.access", resource=canon, outcome="deny")
                return self._json(403, {"error": werr})
            with self.write_lock:
                try:
                    with open(fspath, encoding="utf-8-sig") as fh:
                        old_text = fh.read()
                    new_text = self._rewrite_doc_meta_access(old_text, access_obj)
                except (OSError, ValueError) as exc:
                    return self._json(400, {"error": str(exc)})
                data_bytes = new_text.encode("utf-8")
                max_doc = int(self.config.get("maxDocBodyBytes", MAX_DOC_BODY))
                if len(data_bytes) > max_doc:
                    return self._json(413, {"error": "document exceeds size limit"})
                try:
                    self._write_doc_atomic(src, fspath, canon, data_bytes)
                except ParserBusyError:
                    return self._json(503, {"error": "index parser busy; retry shortly"}, extra=[("Retry-After", "1")])
                except OSError:
                    return self._json(500, {"error": "could not update permissions"})
            self._audit("admin.doc.access", resource=canon, outcome="allow", detail={"access": access_obj})
            return self._json(200, {"ok": True, "id": canon})

        if action == "delete":
            raw_id = str(body.get("id") or "").strip().strip("/")
            if not self.principal.admin and not self.principal.is_admin_for_doc(raw_id, proj_name):
                self._audit("admin.doc.delete", resource=raw_id, outcome="deny")
                return self._json(403, {"error": "outside your administered domain"})
            canon = self.index.canonical_id(raw_id)
            if not canon:
                return self._json(404, {"error": "document not found"})
            if not self.principal.is_admin_for_doc(canon, proj_name):
                self._audit("admin.doc.delete", resource=canon, outcome="deny")
                return self._json(403, {"error": "outside your administered domain"})
            src_name, _, rel_no_md = canon.partition("/")
            src = self._source(src_name)
            if not src:
                return self._json(404, {"error": "unknown source"})
            if src.get("readOnly"):
                return self._json(403, {"error": "source is read-only"})
            rel_md = rel_no_md + ".md"
            if blocked_path(src, rel_md):
                return self._json(404, {"error": "not found"})
            fspath = safe_join(src["path"], rel_md)
            if not fspath or not os.path.isfile(fspath):
                return self._json(404, {"error": "document not found"})
            canon_rel = os.path.relpath(fspath, src["path"]).replace("\\", "/")
            with self.write_lock:
                try:
                    trash_id = self._soft_delete_doc(src, fspath, canon_rel, canon)
                except OSError:
                    return self._json(500, {"error": "could not delete document"})
            self._audit("admin.doc.delete", resource=canon, outcome="allow", detail={"trashId": trash_id})
            return self._json(200, {"ok": True, "id": canon, "trashId": trash_id})

        return self._json(404, {"error": "unknown admin document action"})

    # -- Dynamic Groups Administration ---------------------------------------
    def _admin_groups_post(self, action):
        if not self._require_any_admin():
            return self._json(403, {"error": "administrators only"})
        cfg = self.config["auth"]
        gstore = getattr(self, "groups", None) or cfg.group_store
        if gstore is None:
            return self._json(503, {"error": "group management is unavailable"})
        body = self._read_json(MAX_AUTH_BODY)
        if body is None or not isinstance(body, dict):
            return self._json(400, {"error": "invalid request"})
        root_cfg = type(self).config
        projects_cfg = root_cfg.get("projects") or ()

        def _parse_owner_scope(raw_scope):
            if raw_scope is None:
                return None, None
            sc, serr = webdoc_domains.validate_scope(raw_scope, projects_cfg, blocked_fn=blocked_path)
            if not sc:
                return None, serr
            return sc, None

        if action == "create":
            raw_scope = body.get("ownerScope")
            scope, serr = _parse_owner_scope(raw_scope)
            if serr:
                return self._json(400, {"error": serr})
            if not self.principal.admin:
                if scope is None or not self.principal.is_admin_for_scope(scope):
                    self._audit("admin.group.create", resource=str(body.get("name") or ""), outcome="deny")
                    return self._json(403, {"error": "Domain admins can only create groups scoped to their own domain."})
            rec, err = gstore.create(
                body.get("name"),
                label=body.get("label"),
                description=body.get("description") or "",
                color=body.get("color"),
                owner_scope=scope,
            )
            if err:
                status = 409 if "already exists" in err else 400
                return self._json(status, {"error": err})
            self._audit("admin.group.create", resource=rec["name"], outcome="allow",
                        detail={"ownerScope": webdoc_domains.scope_key(scope) if scope else "global",
                                "color": rec.get("color")})
            return self._json(201, {"ok": True, "group": rec})

        raw_name = str(body.get("name") or "").strip()
        existing = gstore.get(raw_name)
        if not existing:
            return self._json(404, {"error": "No such group."})
        key = existing["name"]
        owner_scope = existing.get("ownerScope")
        can_manage = self.principal.admin or (owner_scope is not None and self.principal.is_admin_for_scope(owner_scope))
        if not can_manage:
            self._audit("admin.group." + action, resource=key, outcome="deny")
            return self._json(403, {"error": "You cannot manage that group."})

        if action == "update":
            update_scope = "ownerScope" in body
            new_scope = owner_scope
            if update_scope:
                new_scope, serr = _parse_owner_scope(body.get("ownerScope"))
                if serr:
                    return self._json(400, {"error": serr})
                if existing.get("protected") and new_scope is not None:
                    return self._json(400, {"error": "Protected configuration groups must remain global."})
                if not self.principal.admin and (new_scope is None or not self.principal.is_admin_for_scope(new_scope)):
                    return self._json(403, {"error": "Cannot move a group outside your administered domain."})
            rec, err = gstore.update(
                key,
                label=body.get("label"),
                description=body.get("description"),
                color=body.get("color"),
                update_label=("label" in body),
                update_description=("description" in body),
                update_color=("color" in body),
                owner_scope=new_scope,
                update_scope=update_scope,
            )
            if err:
                return self._json(400, {"error": err})
            self._audit("admin.group.update", resource=key, outcome="allow")
            return self._json(200, {"ok": True, "group": rec})

        if action == "delete":
            if existing.get("protected"):
                return self._json(400, {"error": "Group '%s' is protected by server configuration and cannot be deleted." % key})
            indexes = getattr(self, "indexes", None) or ({"default": self.index} if self.index else {})
            dom_store = getattr(self, "domains", None)
            ref_docs = []
            for pname, idx in indexes.items():
                if not idx or idx.state != "ready":
                    continue
                for did in idx.docs_referencing_group(key):
                    if not self.principal.admin and not self.principal.is_admin_for_doc(did, pname):
                        return self._json(403, {"error": "Cannot delete a group referenced by documents outside your domain."})
                    ref_docs.append(did)
            ref_doms = []
            if dom_store:
                pmap = dom_store.policies_map()
                for dkey in dom_store.domains_referencing_group(key):
                    pol = pmap.get(dkey)
                    if pol and not self.principal.admin and not self.principal.is_admin_for_scope(pol["scope"]):
                        return self._json(403, {"error": "Cannot delete a group referenced by domains outside your scope."})
                    ref_doms.append(dkey)
            ok, err = gstore.delete(key)
            if not ok:
                return self._json(400, {"error": err})
            affected = self.users.remove_group_from_all(key)
            for uname in affected:
                self.sessions.destroy_user(uname)
            self._audit("admin.group.delete", resource=key, outcome="allow",
                        detail={"removedUsers": len(affected), "refDocs": len(ref_docs), "refDomains": len(ref_doms)})
            return self._json(200, {
                "ok": True,
                "deleted": key,
                "removedFromUsers": affected,
                "referencedDocs": ref_docs,
                "referencedDomains": ref_doms,
            })

        if action == "members":
            if not self.principal.admin and existing.get("protected"):
                return self._json(403, {"error": "Protected configuration groups can only be assigned by global administrators."})
            add_list = body.get("add")
            rem_list = body.get("remove")
            set_list = body.get("members") if "members" in body else None
            if set_list is None and add_list is None and rem_list is None:
                return self._json(400, {"error": "Provide 'members', 'add', or 'remove'."})
            for lst_name, lst in (("add", add_list), ("remove", rem_list), ("members", set_list)):
                if lst is not None and not isinstance(lst, list):
                    return self._json(400, {"error": "%s must be a list of usernames" % lst_name})
            # Guard last administrator if modifying an adminGroup.
            if key in cfg.admin_groups:
                target_set = None
                if set_list is not None:
                    target_set = {webdoc_auth.normalize_username(u) for u in set_list if u}
                elif rem_list:
                    cur_members = {
                        webdoc_auth.normalize_username(u["username"])
                        for u in self.users.list_users()
                        if key in (u.get("groups") or ())
                    }
                    rem_norm = {webdoc_auth.normalize_username(u) for u in rem_list if u}
                    target_set = cur_members - rem_norm
                if target_set is not None:
                    remaining_admins = 0
                    admin_grp_set = frozenset(cfg.admin_groups)
                    for u in self.users.list_users():
                        if u.get("disabled"):
                            continue
                        u_lc = webdoc_auth.normalize_username(u["username"])
                        u_groups = set(u.get("groups") or ())
                        if u_lc in target_set:
                            u_groups.add(key)
                        else:
                            u_groups.discard(key)
                        if u.get("admin") or (admin_grp_set & u_groups):
                            remaining_admins += 1
                    if remaining_admins < 1:
                        return self._json(400, {"error": "That would remove the last administrator."})
            affected, err = self.users.update_group_members(
                key, add=add_list, remove=rem_list, set_members=set_list
            )
            if err:
                return self._json(400, {"error": err})
            for uname in affected:
                # Non-global admins should not revoke global admin sessions via domain-group edits.
                if not self.principal.admin:
                    rec_u = self.users.get(uname)
                    if rec_u and (rec_u.get("admin") or cfg.is_admin_groups(rec_u.get("groups") or ())):
                        continue
                self.sessions.destroy_user(uname)
            self._audit("admin.group.members", resource=key, outcome="allow", detail={"changed": len(affected)})
            return self._json(200, {"ok": True, "changedUsers": affected})

        return self._json(404, {"error": "unknown group action"})

    # -- Domain Permissions & Domain Admin Delegation ------------------------
    def _admin_domains_post(self, action):
        if not self._require_any_admin():
            return self._json(403, {"error": "administrators only"})
        dom_store = getattr(self, "domains", None)
        if dom_store is None:
            return self._json(503, {"error": "domain management is unavailable"})
        body = self._read_json(MAX_AUTH_BODY)
        if body is None or not isinstance(body, dict):
            return self._json(400, {"error": "invalid request"})
        projects_cfg = type(self).config.get("projects") or ()
        scope, serr = webdoc_domains.validate_scope(body.get("scope"), projects_cfg, blocked_fn=blocked_path)
        if not scope:
            return self._json(400, {"error": serr})
        skey = webdoc_domains.scope_key(scope)

        if action == "access":
            if not self.principal.admin and not self.principal.is_admin_for_scope(scope):
                self._audit("admin.domain.access", resource=skey, outcome="deny")
                return self._json(403, {"error": "outside your administered domain"})
            access_obj, err = self._clean_access_payload(body.get("access"))
            if err:
                return self._json(400, {"error": err})
            if not self.principal.admin:
                pmap = dom_store.policies_map()
                enc = webdoc_domains.enclosing_boundary_for_scope(pmap, scope, self.principal.domain_scopes)
                werr = webdoc_domains.check_not_widening(access_obj, enc, self._user_groups_for_boundary)
                if werr:
                    self._audit("admin.domain.access", resource=skey, outcome="deny")
                    return self._json(403, {"error": werr})
            pol = dom_store.set_access(scope, access_obj, updated_by=self.principal.username)
            indexes = getattr(self, "indexes", None) or {}
            idx = indexes.get(scope["project"]) or self.index
            if idx is not None:
                idx.recompute_access()
            self._audit("admin.domain.access", resource=skey, outcome="allow", detail={"access": access_obj})
            return self._json(200, {"ok": True, "key": skey, "policy": pol})

        if action == "admins":
            if not self.principal.admin:
                self._audit("admin.domain.admins", resource=skey, outcome="deny")
                return self._json(403, {"error": "global administrators only"})
            raw_admins = body.get("admins")
            if not isinstance(raw_admins, list):
                return self._json(400, {"error": "admins must be a list of usernames"})
            clean_admins = []
            for raw_u in raw_admins:
                if not isinstance(raw_u, str):
                    return self._json(400, {"error": "admins entries must be strings"})
                u_lc = webdoc_auth.normalize_username(raw_u)
                if not u_lc:
                    continue
                rec = self.users.get(u_lc)
                if not rec:
                    return self._json(400, {"error": "Unknown user '%s'." % raw_u})
                if u_lc not in clean_admins:
                    clean_admins.append(u_lc)
            old_admins, new_admins = dom_store.set_admins(scope, clean_admins, updated_by=self.principal.username)
            for removed in (set(old_admins) - set(new_admins)):
                self.sessions.destroy_user(removed)
            self._audit("admin.domain.admins", resource=skey, outcome="allow", detail={"admins": new_admins})
            return self._json(200, {"ok": True, "key": skey, "admins": new_admins})

        return self._json(404, {"error": "unknown domain action"})

    # -- Dynamic Project Administration (Global Admin only) ------------------
    def _admin_projects_post(self, action):
        if not (self.config["auth"].enabled and self.principal.admin):
            return self._json(403, {"error": "global administrators only"})
        proj_store = getattr(self, "projects", None)
        if proj_store is None:
            return self._json(503, {"error": "dynamic project management is unavailable"})
        body = self._read_json(MAX_AUTH_BODY)
        if body is None or not isinstance(body, dict):
            return self._json(400, {"error": "invalid request"})

        import serve as _serve
        root_cfg = type(self).config
        dom_store = getattr(self, "domains", None)

        if action == "create":
            name = str(body.get("name") or "").strip()
            title = str(body.get("title") or "").strip()
            desc = str(body.get("description") or "").strip()
            src_name = str(body.get("sourceName") or "").strip()
            comp = str(body.get("component") or "").strip()
            proj, err = proj_store.create(
                name, title, description=desc, source_name=src_name,
                component=comp, created_by=self.principal.username,
            )
            if err:
                status = 409 if "already exists" in err else 400
                return self._json(status, {"error": err})
            _serve.sync_dynamic_projects(root_cfg, handler_cls=type(self))
            if dom_store is not None:
                # Private by default (administrators only, hidden) until explicitly opened.
                dom_store.set_access(
                    {"type": "project", "project": proj["name"]},
                    {"read": [], "hidden": True},
                    updated_by=self.principal.username,
                )
            domain_provider = dom_store.domain_acl_for_project if dom_store else None
            idx = webdoc_index.Index(
                _serve.HERE, proj["sources"],
                index_body=root_cfg.get("indexBody", False),
                index_dir=proj["indexDir"],
                propagate_via=root_cfg.get("propagateVia", ("next",)),
                project_name=proj["name"],
                domain_provider=domain_provider,
            )
            idx.reconcile()
            with type(self).projects_lock:
                if type(self).indexes is None:
                    type(self).indexes = {}
                type(self).indexes[proj["name"]] = idx
            self._audit("admin.project.create", resource=proj["name"], outcome="allow",
                        detail={"title": proj["title"], "source": proj["sources"][0]["name"]})
            return self._json(201, {
                "ok": True,
                "project": {
                    "name": proj["name"],
                    "title": proj["title"],
                    "description": proj.get("description") or "",
                    "defaultDoc": proj.get("defaultDoc") or "",
                    "sources": [s["name"] for s in proj["sources"]],
                    "dynamic": True,
                },
            })

        if action == "update":
            name = str(body.get("name") or "").strip()
            if not name:
                return self._json(400, {"error": "project name is required"})
            proj, err = proj_store.update(
                name,
                title=body.get("title") if "title" in body else None,
                description=body.get("description") if "description" in body else None,
                default_doc=body.get("defaultDoc") if "defaultDoc" in body else None,
            )
            if err:
                status = 404 if "not found" in err.lower() else 400
                return self._json(status, {"error": err})
            _serve.sync_dynamic_projects(root_cfg, handler_cls=type(self))
            self._audit("admin.project.update", resource=proj["name"], outcome="allow",
                        detail={"title": proj["title"]})
            return self._json(200, {"ok": True, "project": {
                "name": proj["name"],
                "title": proj["title"],
                "description": proj.get("description") or "",
                "defaultDoc": proj.get("defaultDoc") or "",
                "sources": [s["name"] for s in proj["sources"]],
                "dynamic": True,
            }})

        if action == "delete":
            name = str(body.get("name") or "").strip()
            confirm = str(body.get("confirmName") or "").strip()
            if not name or confirm != name:
                return self._json(400, {"error": "Type the exact project slug to confirm deletion."})
            proj, err = proj_store.delete(name)
            if err:
                return self._json(404, {"error": err})
            if dom_store is not None:
                dom_store.remove_project_policies(proj["name"])
            with type(self).projects_lock:
                if isinstance(type(self).indexes, dict):
                    type(self).indexes.pop(proj["name"], None)
            _serve.sync_dynamic_projects(root_cfg, handler_cls=type(self))
            self._audit("admin.project.delete", resource=proj["name"], outcome="allow")
            return self._json(200, {"ok": True, "deleted": proj["name"]})

        return self._json(404, {"error": "unknown project action"})

    # -- Scoped API / MCP Token Management -----------------------------------
    def _tokens_post(self):
        cfg = self.config["auth"]
        if not cfg.enabled or self.tokens is None:
            return self._json(404, {"error": "tokens unavailable"})
        if not self.principal.authenticated:
            return self._json(401, {"error": "Sign in first."})
        body = self._read_json(MAX_AUTH_BODY)
        if body is None:
            return self._json(400, {"error": "invalid request"})
        target_user = str(body.get("owner") or self.principal.username).strip()
        if webdoc_auth.normalize_username(target_user) != webdoc_auth.normalize_username(self.principal.username):
            if not self.principal.admin:
                return self._json(403, {"error": "administrators only"})
        rec = self.users.get(target_user)
        if not rec or rec.get("disabled"):
            return self._json(404, {"error": "No such active account."})
        dom_store = getattr(self, "domains", None)
        dom_scopes = dom_store.admin_scopes_for(rec["username"]) if dom_store else ()
        target_principal = webdoc_auth.make_principal(cfg, rec, domain_scopes=dom_scopes)
        scopes = body.get("scopes") or ["docs:read"]
        if not isinstance(scopes, list):
            return self._json(400, {"error": "scopes must be a list"})
        requested = {str(s).strip().lower() for s in scopes}
        if not requested or not requested.issubset(webdoc_tokens.ALL_SCOPES_SET):
            return self._json(400, {"error": "invalid scope requested"})
        # Enforce least privilege: never mint a scope the owner cannot exercise.
        if (requested & webdoc_tokens.ADMIN_ONLY_SCOPES) and not target_principal.admin:
            return self._json(403, {"error": "docs:restore scope requires an administrator account"})
        if ("acl:write" in requested) and not (webdoc_access.can_edit_acl(cfg, target_principal) or bool(target_principal.domain_scopes)):
            return self._json(403, {"error": "acl:write scope requires access-management rights"})
        if ("runs:execute" in requested) and not self.principal.admin:
            return self._json(403, {"error": "only administrators may mint runs:execute tokens"})
        raw_projects = body.get("projects")
        validated_projects = None
        if raw_projects is not None:
            if not isinstance(raw_projects, list):
                return self._json(400, {"error": "projects must be a list"})
            cleaned_projs = [str(p).strip() for p in raw_projects if str(p).strip()]
            if cleaned_projs:
                root_cfg = type(self).config
                visible_by_name = {
                    p["name"]: p for p in (root_cfg.get("projects") or ())
                    if self._project_visible_to_caller(p)
                }
                invalid = [p for p in cleaned_projs if p not in visible_by_name]
                if invalid:
                    return self._json(400, {"error": "Unknown or inaccessible project(s): " + ", ".join(invalid)})
                validated_projects = list(dict.fromkeys(cleaned_projs))
        raw_token, info = self.tokens.create(
            rec["username"],
            body.get("name"),
            list(requested),
            created_by=self.principal.username,
            expires_days=body.get("expiresDays", 30),
            projects=validated_projects,
            sources=body.get("sources"),
            path_prefixes=body.get("pathPrefixes"),
        )
        if not raw_token:
            return self._json(400, {"error": info})
        self._audit("token.create", resource=info["id"], outcome="allow",
                    detail={"owner": rec["username"], "scopes": info["scopes"],
                            "projects": info.get("projects") or [], "name": info["name"]})
        return self._json(201, {"ok": True, "token": raw_token, "record": info})

    def _tokens_delete(self, token_id):
        cfg = self.config["auth"]
        if not cfg.enabled or self.tokens is None:
            return self._json(404, {"error": "tokens unavailable"})
        if not self.principal.authenticated:
            return self._json(401, {"error": "Sign in first."})
        owner = None if self.principal.admin else self.principal.username
        ok = self.tokens.revoke(token_id, owner=owner)
        if not ok:
            return self._json(404, {"error": "token not found"})
        self._audit("token.revoke", resource=token_id, outcome="allow")
        return self._json(200, {"ok": True, "revoked": True})
