#!/usr/bin/env python3
"""webdoc_domains.py - stdlib-only project/source/folder domain permissions & delegated Domain Admins.

Persists domain access rules and delegated domain administrator assignments in
`.webdoc-auth/domains.json` (0600 atomic writes, reload-on-stat-change), so
updates made in the Admin Console take effect immediately without restarting.
"""
import json
import os
import re
import threading
import time

import webdoc_access
import webdoc_auth

_HOSTILE_CHARS = re.compile(r'[<>:"|?*\x00-\x1f]')


def scope_key(scope):
    kind = scope["type"]
    if kind == "project":
        return "project:" + scope["project"]
    if kind == "source":
        return "source:" + scope["source"]
    if kind == "folder":
        return "folder:" + scope["path"].casefold()
    raise ValueError("unknown scope type: %r" % (kind,))


def _find_project(projects_cfg, name):
    for p in (projects_cfg or ()):
        if p["name"] == name:
            return p
    return None


def _find_source(projects_cfg, source_name):
    for p in (projects_cfg or ()):
        for s in (p.get("sources") or ()):
            if s["name"] == source_name:
                return p, s
    return None, None


def validate_scope(raw_scope, projects_cfg, blocked_fn=None):
    """Validate and canonicalise a project, source, or folder scope dict.

    -> (canonical_scope_dict, "") or (None, error_message).
    """
    if not isinstance(raw_scope, dict):
        return None, "Domain scope must be an object."
    kind = str(raw_scope.get("type") or "").strip().lower()
    req_proj = str(raw_scope.get("project") or "").strip()
    req_src = str(raw_scope.get("source") or "").strip()
    req_path = str(raw_scope.get("path") or "").strip()

    if kind == "project":
        if not req_proj:
            return None, "Project name is required."
        proj = _find_project(projects_cfg, req_proj)
        if not proj:
            return None, "Unknown project '%s'." % req_proj
        return {"type": "project", "project": proj["name"]}, ""

    if kind == "source":
        if not req_src:
            return None, "Source name is required."
        owner, src = _find_source(projects_cfg, req_src)
        if not src:
            return None, "Unknown source '%s'." % req_src
        if req_proj and req_proj != owner["name"]:
            return None, "Source '%s' does not belong to project '%s'." % (req_src, req_proj)
        return {"type": "source", "project": owner["name"], "source": src["name"]}, ""

    if kind == "folder":
        if "\\" in req_path or "%" in req_path:
            return None, "Invalid characters in folder path."
        clean = req_path.strip("/")
        if not req_src and "/" in clean:
            req_src, _, rel_raw = clean.partition("/")
        elif req_src and clean.casefold().startswith((req_src + "/").casefold()):
            _, _, rel_raw = clean.partition("/")
        else:
            rel_raw = clean
        if not req_src:
            return None, "Source name is required for a folder domain."
        owner, src = _find_source(projects_cfg, req_src)
        if not src:
            return None, "Unknown source '%s'." % req_src
        if req_proj and req_proj != owner["name"]:
            return None, "Source '%s' does not belong to project '%s'." % (req_src, req_proj)
        if not rel_raw:
            return None, "Folder path cannot be empty (use a source domain for the source root)."
        parts = [p for p in rel_raw.split("/") if p]
        if not parts or len(parts) > 16:
            return None, "Folder path must contain 1-16 path segments."
        for seg in parts:
            if seg in (".", "..") or seg.startswith("."):
                return None, "Folder path cannot contain '.' or '..' or hidden segments."
            if _HOSTILE_CHARS.search(seg) or seg != seg.rstrip(" ."):
                return None, "Folder path contains forbidden characters."
        rel_clean = "/".join(parts)
        if rel_clean.casefold().endswith(".md"):
            return None, "Folder domain path should name a folder, not a .md file."
        if blocked_fn is not None and blocked_fn(src, rel_clean):
            return None, "Folder path is in an excluded directory."
        return {
            "type": "folder",
            "project": owner["name"],
            "source": src["name"],
            "path": src["name"] + "/" + rel_clean,
        }, ""

    return None, "Domain scope type must be 'project', 'source', or 'folder'."


def scope_contains(outer, inner):
    """True when `outer` equals or encloses `inner`."""
    ot = outer["type"]
    it = inner["type"]
    if ot == "project":
        return inner["project"] == outer["project"]
    if ot == "source":
        return it in ("source", "folder") and inner["source"] == outer["source"]
    if ot == "folder":
        if it != "folder":
            return False
        op = outer["path"].casefold()
        ip = inner["path"].casefold()
        return ip == op or ip.startswith(op + "/")
    return False


def any_scope_contains(scopes, target_scope):
    return any(scope_contains(s, target_scope) for s in (scopes or ()))


def scopes_overlap(a, b):
    return scope_contains(a, b) or scope_contains(b, a)


def scope_contains_doc(scope, doc_id, project_name=None):
    """True when `doc_id` (e.g. 'Docs/eng/plan') sits inside `scope`."""
    clean = str(doc_id or "").strip().strip("/")
    if not clean or "/" not in clean:
        return False
    if clean.lower().endswith(".md"):
        clean = clean[:-3]
    src_name, _, _ = clean.partition("/")
    kind = scope["type"]
    if kind == "project":
        return project_name is not None and project_name == scope["project"]
    if kind == "source":
        if project_name is not None and project_name != scope["project"]:
            return False
        return src_name == scope["source"]
    if kind == "folder":
        if project_name is not None and project_name != scope["project"]:
            return False
        p_lc = scope["path"].casefold()
        d_lc = clean.casefold()
        return d_lc == p_lc or d_lc.startswith(p_lc + "/")
    return False


def any_scope_contains_doc(scopes, doc_id, project_name=None):
    return any(scope_contains_doc(s, doc_id, project_name) for s in (scopes or ()))


def ancestor_keys_for_scope(scope):
    """Ordered list of domain keys from outermost project down to `scope` inclusive."""
    keys = ["project:" + scope["project"]]
    kind = scope["type"]
    if kind == "project":
        return keys
    keys.append("source:" + scope["source"])
    if kind == "source":
        return keys
    parts = scope["path"].split("/")
    for idx in range(2, len(parts) + 1):
        keys.append("folder:" + "/".join(parts[:idx]).casefold())
    return keys


def ancestor_keys_for_doc(project_name, doc_id):
    """Ordered list of domain keys from project down to deepest folder covering `doc_id`."""
    clean = str(doc_id or "").strip().strip("/")
    if clean.lower().endswith(".md"):
        clean = clean[:-3]
    if not clean or "/" not in clean:
        return ["project:" + project_name] if project_name else []
    parts = clean.split("/")
    keys = []
    if project_name:
        keys.append("project:" + project_name)
    keys.append("source:" + parts[0])
    for idx in range(2, len(parts) + 1):
        keys.append("folder:" + "/".join(parts[:idx]).casefold())
    return keys


def _spec_has_effect(spec):
    if not spec:
        return False
    return bool(
        spec.get("read") is not None
        or spec.get("write") is not None
        or spec.get("readUsers") is not None
        or spec.get("writeUsers") is not None
        or spec.get("hidden")
    )


def cascade_domain_access(policies_by_key, keys):
    """Cascade domain access policies along `keys` (outermost -> innermost).

    Returns an effective domain ACL dict or None if unrestricted.
    """
    read = None
    read_users = None
    write = None
    write_users = None
    hidden = False
    explicit = False
    origins = []

    for key in keys:
        pol = policies_by_key.get(key)
        if not pol:
            continue
        raw_acc = pol.get("access")
        if raw_acc is None:
            continue
        spec = webdoc_access.normalize_access(raw_acc)
        if spec is None:
            continue
        inherit = spec.get("inherit", True)
        declares_read = spec["read"] is not None or spec.get("readUsers") is not None
        declares_write = spec["write"] is not None or spec.get("writeUsers") is not None

        if declares_read:
            read = spec["read"]
            read_users = spec.get("readUsers")
        elif not inherit:
            read = None
            read_users = None

        if declares_write:
            write = spec["write"]
            write_users = spec.get("writeUsers")
        elif not inherit:
            write = None
            write_users = None

        if spec.get("hidden"):
            hidden = True
        elif not inherit:
            hidden = False

        if declares_read or declares_write or spec.get("hidden"):
            origins.append(key)
            explicit = True
        elif not inherit:
            # Explicit opt-out resets inherited origins above this level.
            origins = []
            explicit = False

    if not explicit and read is None and read_users is None and write is None and write_users is None and not hidden:
        return None
    return {
        "read": read,
        "write": write,
        "readUsers": read_users,
        "writeUsers": write_users,
        "hidden": bool(hidden),
        "explicit": bool(explicit),
        "domainFrom": tuple(origins),
    }


def _outermost_admin_scope(caller_scopes, target_checker):
    """Return the outermost caller admin scope matching `target_checker(scope)`."""
    matching = [s for s in (caller_scopes or ()) if target_checker(s)]
    if not matching:
        return None
    rank = {"project": 0, "source": 1, "folder": 2}
    matching.sort(key=lambda s: (rank.get(s["type"], 9), len(s.get("path", ""))))
    return matching[0]


def enclosing_boundary_for_scope(policies_by_key, target_scope, caller_scopes=()):
    """Effective restriction strictly above caller's admin boundary for `target_scope`."""
    outer = _outermost_admin_scope(caller_scopes, lambda s: scope_contains(s, target_scope))
    boundary_scope = outer if outer is not None else target_scope
    keys = ancestor_keys_for_scope(boundary_scope)[:-1]
    return cascade_domain_access(policies_by_key, keys)


def enclosing_boundary_for_doc(policies_by_key, project_name, doc_id, caller_scopes=()):
    """Effective restriction strictly above caller's admin boundary for `doc_id`."""
    outer = _outermost_admin_scope(caller_scopes, lambda s: scope_contains_doc(s, doc_id, project_name))
    if outer is not None:
        keys = ancestor_keys_for_scope(outer)[:-1]
    else:
        keys = ancestor_keys_for_doc(project_name, doc_id)
    return cascade_domain_access(policies_by_key, keys)


def check_not_widening(proposed_raw, enclosing_eff, user_groups_fn):
    """Enforce that a non-global-admin rule cannot widen access beyond `enclosing_eff`.

    `user_groups_fn(username)` -> `(iterable_of_groups, is_global_admin)`.
    Returns None when permitted, else an explanatory error message string.
    """
    if enclosing_eff is None or not _spec_has_effect(enclosing_eff):
        return None
    proposed = (
        proposed_raw if (isinstance(proposed_raw, dict) and "malformed" in proposed_raw)
        else webdoc_access.normalize_access(proposed_raw)
    )
    if proposed is None:
        # Clearing a child rule reverts to inheriting `enclosing_eff`, never widening.
        return None

    has_enc_read = enclosing_eff.get("read") is not None or enclosing_eff.get("readUsers") is not None
    has_enc_write = enclosing_eff.get("write") is not None or enclosing_eff.get("writeUsers") is not None
    has_enc_hidden = bool(enclosing_eff.get("hidden"))

    if not proposed.get("inherit", True) and (has_enc_read or has_enc_write or has_enc_hidden):
        return "Cannot disable inheritance ('inherit: false') inside a restricted enclosing domain."

    if has_enc_read and (proposed.get("read") is not None or proposed.get("readUsers") is not None):
        enc_groups = {g for g in (enclosing_eff.get("read") or ()) if g not in webdoc_access.UNPARSABLE}
        enc_users = {u for u in (enclosing_eff.get("readUsers") or ()) if u not in webdoc_access.UNPARSABLE}
        prop_groups = [g for g in (proposed.get("read") or ()) if g not in webdoc_access.UNPARSABLE]
        prop_users = [u for u in (proposed.get("readUsers") or ()) if u not in webdoc_access.UNPARSABLE]
        for g in prop_groups:
            if g not in enc_groups:
                return "Cannot grant read access to group '%s' outside enclosing domain restrictions." % g
        for u in prop_users:
            if u in enc_users:
                continue
            u_groups, u_admin = user_groups_fn(u)
            if not u_admin and not (set(u_groups or ()) & enc_groups):
                return "Cannot grant read access to '@%s', who is outside the enclosing domain's allowed readers." % u

    if has_enc_write and (proposed.get("write") is not None or proposed.get("writeUsers") is not None):
        enc_wgroups = {g for g in (enclosing_eff.get("write") or ()) if g not in webdoc_access.UNPARSABLE}
        enc_wusers = {u for u in (enclosing_eff.get("writeUsers") or ()) if u not in webdoc_access.UNPARSABLE}
        prop_wgroups = [g for g in (proposed.get("write") or ()) if g not in webdoc_access.UNPARSABLE]
        prop_wusers = [u for u in (proposed.get("writeUsers") or ()) if u not in webdoc_access.UNPARSABLE]
        for g in prop_wgroups:
            if g not in enc_wgroups:
                return "Cannot grant write access to group '%s' outside enclosing domain restrictions." % g
        for u in prop_wusers:
            if u in enc_wusers:
                continue
            u_groups, u_admin = user_groups_fn(u)
            if not u_admin and not (set(u_groups or ()) & enc_wgroups):
                return "Cannot grant write access to '@%s', who is outside the enclosing domain's allowed editors." % u

    return None


class DomainStore:
    """JSON-backed domain ACLs and delegated Domain Admin store in `.webdoc-auth/domains.json`."""

    def __init__(self, path, projects_cfg=()):
        self.path = os.path.abspath(path)
        self.projects_cfg = projects_cfg or ()
        self._lock = threading.RLock()
        self._policies = {}  # scope_key -> record
        self._stat_sig = None
        self._version = 0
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
                return True
            return False

    def _load(self):
        with self._lock:
            try:
                with open(self.path, encoding="utf-8") as fh:
                    data = json.load(fh)
            except FileNotFoundError:
                self._policies = {}
                self._stat_sig = None
                return
            except (OSError, ValueError) as e:
                raise RuntimeError("could not read domain store %s: %s" % (self.path, e))
            loaded = {}
            raw_policies = data.get("policies") or {}
            if isinstance(raw_policies, dict):
                for _k, rec in raw_policies.items():
                    if not isinstance(rec, dict):
                        continue
                    scope, err = validate_scope(rec.get("scope"), self.projects_cfg)
                    if not scope:
                        continue
                    key = scope_key(scope)
                    raw_acc = rec.get("access")
                    access = dict(raw_acc) if isinstance(raw_acc, dict) else None
                    if access and isinstance(access.get("write"), list):
                        w_clean = [g for g in webdoc_auth.normalize_groups(access["write"]) if g != webdoc_auth.GUEST_GROUP]
                        if w_clean:
                            access["write"] = w_clean
                        else:
                            access.pop("write", None)
                    admins = sorted({
                        webdoc_auth.normalize_username(u)
                        for u in (rec.get("admins") or ())
                        if isinstance(u, str) and webdoc_auth.normalize_username(u)
                    })
                    if access is None and not admins:
                        continue
                    loaded[key] = {
                        "key": key,
                        "scope": scope,
                        "access": access,
                        "admins": admins,
                        "updatedAt": str(rec.get("updatedAt") or ""),
                        "updatedBy": str(rec.get("updatedBy") or ""),
                    }
            self._policies = loaded
            self._stat_sig = self._file_sig()
            self._version += 1

    def _save(self):
        with self._lock:
            payload = {
                "version": 1,
                "policies": {k: self._policies[k] for k in sorted(self._policies)},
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
            self._version += 1

    def set_projects_cfg(self, projects_cfg):
        """Update the known project/source list after live project creation or deletion."""
        with self._lock:
            self.projects_cfg = list(projects_cfg or ())
            self._stat_sig = None
            self._load()

    def remove_project_policies(self, project_name):
        """Drop all domain policies scoped to `project_name`."""
        changed = False
        with self._lock:
            self._maybe_reload()
            for key in list(self._policies):
                sc = self._policies[key].get("scope") or {}
                if sc.get("project") == project_name:
                    del self._policies[key]
                    changed = True
            if changed:
                self._save()
        return changed

    def project_has_guest_read(self, project_name):
        """True when any domain policy in `project_name` grants `guest` read access."""
        with self._lock:
            self._maybe_reload()
            for rec in self._policies.values():
                sc = rec.get("scope") or {}
                if sc.get("project") != project_name:
                    continue
                acc = rec.get("access") or {}
                r = acc.get("read")
                if isinstance(r, list) and webdoc_auth.GUEST_GROUP in webdoc_auth.normalize_groups(r):
                    return True
        return False

    def version_token(self):
        with self._lock:
            self._maybe_reload()
            return self._version

    def policies_map(self):
        with self._lock:
            self._maybe_reload()
            return {
                k: {
                    "key": v["key"],
                    "scope": dict(v["scope"]),
                    "access": dict(v["access"]) if v.get("access") is not None else None,
                    "admins": list(v["admins"]),
                    "updatedAt": v["updatedAt"],
                    "updatedBy": v["updatedBy"],
                }
                for k, v in self._policies.items()
            }

    def get_policy(self, key):
        return self.policies_map().get(key)

    def admin_scopes_for(self, username):
        u_lc = webdoc_auth.normalize_username(username)
        if not u_lc:
            return ()
        with self._lock:
            self._maybe_reload()
            out = []
            for rec in self._policies.values():
                if u_lc in rec.get("admins", ()):
                    out.append(dict(rec["scope"]))
            out.sort(key=scope_key)
            return tuple(out)

    def all_user_admin_domains(self):
        """Map username_lc -> sorted list of scope dicts."""
        with self._lock:
            self._maybe_reload()
            out = {}
            for rec in sorted(self._policies.values(), key=lambda r: r["key"]):
                for u in rec.get("admins", ()):
                    out.setdefault(u, []).append(dict(rec["scope"]))
            return out

    def set_access(self, scope, access_obj, updated_by=""):
        key = scope_key(scope)
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        with self._lock:
            self._maybe_reload()
            cur = self._policies.get(key)
            admins = list(cur["admins"]) if cur else []
            clean_acc = dict(access_obj) if isinstance(access_obj, dict) and access_obj else None
            if clean_acc and isinstance(clean_acc.get("write"), list):
                w_clean = [g for g in webdoc_auth.normalize_groups(clean_acc["write"]) if g != webdoc_auth.GUEST_GROUP]
                if w_clean:
                    clean_acc["write"] = w_clean
                else:
                    clean_acc.pop("write", None)
            if clean_acc is None and not admins:
                self._policies.pop(key, None)
            else:
                self._policies[key] = {
                    "key": key,
                    "scope": dict(scope),
                    "access": clean_acc,
                    "admins": admins,
                    "updatedAt": now,
                    "updatedBy": str(updated_by or ""),
                }
            self._save()
            return self.get_policy(key)

    def set_admins(self, scope, admins, updated_by=""):
        key = scope_key(scope)
        norm_admins = sorted({
            webdoc_auth.normalize_username(u)
            for u in (admins or ())
            if isinstance(u, str) and webdoc_auth.normalize_username(u)
        })
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        with self._lock:
            self._maybe_reload()
            cur = self._policies.get(key)
            old_admins = list(cur["admins"]) if cur else []
            access = dict(cur["access"]) if (cur and cur.get("access") is not None) else None
            if access is None and not norm_admins:
                self._policies.pop(key, None)
            else:
                self._policies[key] = {
                    "key": key,
                    "scope": dict(scope),
                    "access": access,
                    "admins": norm_admins,
                    "updatedAt": now,
                    "updatedBy": str(updated_by or ""),
                }
            self._save()
            return old_admins, norm_admins

    def remove_user_from_all_admins(self, username):
        u_lc = webdoc_auth.normalize_username(username)
        if not u_lc:
            return False
        changed = False
        with self._lock:
            self._maybe_reload()
            for key in list(self._policies):
                rec = self._policies[key]
                admins = rec.get("admins") or []
                if u_lc in admins:
                    rec["admins"] = [a for a in admins if a != u_lc]
                    if rec.get("access") is None and not rec["admins"]:
                        del self._policies[key]
                    changed = True
            if changed:
                self._save()
        return changed

    def domains_referencing_group(self, group_name):
        g = webdoc_auth.normalize_group(group_name)
        if not g:
            return []
        out = []
        with self._lock:
            self._maybe_reload()
            for key, rec in sorted(self._policies.items()):
                acc = rec.get("access") or {}
                for field in ("read", "write"):
                    vals = acc.get(field) or ()
                    if isinstance(vals, list) and g in webdoc_auth.normalize_groups(vals):
                        out.append(key)
                        break
        return out

    def domain_acl_for_project(self, project_name, doc_ids):
        """Return `{doc_id: cascaded_domain_acl}` for every doc in `project_name`."""
        pmap = self.policies_map()
        if not pmap:
            return {}
        out = {}
        for did in doc_ids:
            eff = cascade_domain_access(pmap, ancestor_keys_for_doc(project_name, did))
            if eff is not None:
                out[did] = eff
        return out
