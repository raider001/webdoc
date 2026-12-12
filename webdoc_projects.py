#!/usr/bin/env python3
"""webdoc_projects.py - stdlib-only dynamic project store for WebDocs.

Persists projects created through the Admin Console in `.webdoc-auth/projects.json`
(0600 atomic writes, reload-on-stat-change), keeping each project's markdown files
inside an isolated subfolder of `projectsDir` and its SQLite index isolated under
`<indexDir>/<project>/`.
"""
import json
import os
import re
import shutil
import threading
import time

PROJECT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,47}$")
COMPONENT_RE = re.compile(r"^[A-Za-z0-9]{1,16}$")
RESERVED_NAMES = frozenset({
    "admin", "api", "auth", "brand", "default", "docs", "mcp", "static", "assets",
})


def _within(inner, outer):
    a = os.path.normcase(os.path.realpath(os.path.abspath(inner)))
    b = os.path.normcase(os.path.realpath(os.path.abspath(outer)))
    try:
        return os.path.commonpath([a, b]) == b
    except ValueError:
        return False


def derive_component(slug):
    """Build a valid uppercase alphanumeric component prefix from a project slug."""
    alnum = re.sub(r"[^A-Za-z0-9]+", "", str(slug or "")).upper()
    if not alnum:
        return "DOC"
    return alnum[:8]


def _clean_text(val, limit=120):
    s = re.sub(r"[\r\n\x00-\x1f]+", " ", str(val or "")).strip()
    return s[:limit]


def _starter_markdown(title, description=""):
    meta = {"title": title}
    if description:
        meta["description"] = description
    lines = [
        "<!--meta",
        json.dumps(meta, indent=2, ensure_ascii=False),
        "-->",
        "",
        f"# {title}",
        "",
    ]
    if description:
        lines.append(description)
        lines.append("")
    lines.append("Use the editor or the Admin Console to add pages and manage permissions for this project.")
    lines.append("")
    return "\n".join(lines)


class ProjectStore:
    """JSON-backed dynamic project registry (`projects.json`)."""

    def __init__(self, path, projects_dir, base_index_dir, static_projects=()):
        self.path = os.path.abspath(path)
        self.projects_dir = os.path.abspath(projects_dir) if projects_dir else None
        self.base_index_dir = os.path.abspath(base_index_dir)
        self._static_projects = [dict(p) for p in (static_projects or ())]
        self._lock = threading.RLock()
        self._records = {}  # name_lc -> raw record
        self._stat_sig = None
        self._version = 0
        try:
            os.makedirs(os.path.dirname(self.path) or ".", mode=0o700, exist_ok=True)
        except OSError:
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        self._load()

    def is_writable(self):
        if not self.projects_dir:
            return False
        try:
            os.makedirs(self.projects_dir, exist_ok=True)
            return os.access(self.projects_dir, os.W_OK)
        except OSError:
            return False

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

    def _static_name_sets(self):
        pnames = {str(p["name"]).casefold() for p in self._static_projects}
        snames = {
            str(s["name"]).casefold()
            for p in self._static_projects
            for s in (p.get("sources") or ())
        }
        return pnames, snames

    def _load(self):
        with self._lock:
            try:
                with open(self.path, encoding="utf-8") as fh:
                    data = json.load(fh)
            except FileNotFoundError:
                self._records = {}
                self._stat_sig = None
                return
            except (OSError, ValueError) as exc:
                raise RuntimeError("could not read project store %s: %s" % (self.path, exc))

            static_pnames, static_snames = self._static_name_sets()
            loaded = {}
            seen_sources = set(static_snames)
            raw_list = data.get("projects")
            if isinstance(raw_list, dict):
                items = list(raw_list.values())
            elif isinstance(raw_list, list):
                items = raw_list
            else:
                items = []

            for rec in items:
                if not isinstance(rec, dict):
                    continue
                name = str(rec.get("name") or "").strip()
                if not PROJECT_NAME_RE.match(name) or name.casefold() in RESERVED_NAMES:
                    continue
                if name.casefold() in static_pnames or name.casefold() in loaded:
                    continue
                src_name = str(rec.get("sourceName") or name).strip()
                if not PROJECT_NAME_RE.match(src_name) or src_name.casefold() in seen_sources:
                    continue
                comp = str(rec.get("component") or derive_component(name)).strip()
                if not COMPONENT_RE.match(comp):
                    comp = derive_component(name)
                if not self.projects_dir:
                    continue
                folder = os.path.abspath(os.path.join(self.projects_dir, name))
                if not _within(folder, self.projects_dir) or folder == self.projects_dir:
                    continue
                seen_sources.add(src_name.casefold())
                loaded[name.casefold()] = {
                    "name": name,
                    "title": _clean_text(rec.get("title") or name, 120) or name,
                    "description": _clean_text(rec.get("description") or "", 300),
                    "sourceName": src_name,
                    "component": comp,
                    "defaultDoc": str(rec.get("defaultDoc") or (src_name + "/overview")).strip(),
                    "createdAt": str(rec.get("createdAt") or ""),
                    "createdBy": str(rec.get("createdBy") or ""),
                    "updatedAt": str(rec.get("updatedAt") or ""),
                }
            self._records = loaded
            self._stat_sig = self._file_sig()
            self._version += 1

    def _save(self):
        with self._lock:
            payload = {
                "version": 1,
                "projects": [self._records[k] for k in sorted(self._records)],
            }
            tmp = self.path + ".tmp"
            try:
                fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                handle = os.fdopen(fd, "w", encoding="utf-8")
            except OSError:
                handle = open(tmp, "w", encoding="utf-8")
            with handle as fh:
                json.dump(payload, fh, indent=2, ensure_ascii=False)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.path)
            self._stat_sig = self._file_sig()
            self._version += 1

    def _to_runtime_project(self, rec):
        folder = os.path.abspath(os.path.join(self.projects_dir, rec["name"]))
        idx_dir = os.path.abspath(os.path.join(self.base_index_dir, rec["name"]))
        src = {
            "name": rec["sourceName"],
            "path": folder,
            "component": rec["component"],
            "testResults": None,
            "runTests": None,
            "project": rec["name"],
            "readOnly": False,
            "excludeDirectories": [],
        }
        return {
            "name": rec["name"],
            "title": rec["title"],
            "description": rec["description"],
            "defaultDoc": rec["defaultDoc"],
            "indexDir": idx_dir,
            "sources": [src],
            "dynamic": True,
            "createdAt": rec["createdAt"],
            "createdBy": rec["createdBy"],
            "updatedAt": rec["updatedAt"],
        }

    def dynamic_projects(self):
        with self._lock:
            self._maybe_reload()
            return [self._to_runtime_project(self._records[k]) for k in sorted(self._records)]

    def get(self, name):
        key = str(name or "").strip().casefold()
        with self._lock:
            self._maybe_reload()
            rec = self._records.get(key)
            return self._to_runtime_project(rec) if rec else None

    def is_dynamic(self, name):
        key = str(name or "").strip().casefold()
        with self._lock:
            self._maybe_reload()
            return key in self._records

    def create(self, name, title, description="", source_name="", component="", created_by=""):
        with self._lock:
            self._maybe_reload()
            if not self.projects_dir:
                return None, "Project creation is disabled (no writable projectsDir configured)."
            raw_name = str(name or "").strip()
            if not PROJECT_NAME_RE.match(raw_name):
                return None, "Project slug must start with a letter or digit and use only letters, digits, '-' or '_' (max 48 chars)."
            key = raw_name.casefold()
            if key in RESERVED_NAMES:
                return None, "Project slug '%s' is reserved." % raw_name
            static_pnames, static_snames = self._static_name_sets()
            if key in static_pnames or key in self._records:
                return None, "A project named '%s' already exists." % raw_name

            clean_title = _clean_text(title, 120)
            if not clean_title:
                return None, "Project title is required."
            clean_desc = _clean_text(description, 300)

            src_name = str(source_name or raw_name).strip()
            if not PROJECT_NAME_RE.match(src_name):
                return None, "Source name must use only letters, digits, '-' or '_' (max 48 chars)."
            all_sources = set(static_snames) | {r["sourceName"].casefold() for r in self._records.values()}
            if src_name.casefold() in all_sources:
                return None, "A source named '%s' already exists." % src_name

            comp = str(component or derive_component(raw_name)).strip().upper()
            if not COMPONENT_RE.match(comp):
                return None, "Component prefix must contain letters and digits only (1-16 chars)."

            try:
                os.makedirs(self.projects_dir, exist_ok=True)
            except OSError:
                return None, "Projects directory is not writable."

            folder = os.path.abspath(os.path.join(self.projects_dir, raw_name))
            if not _within(folder, self.projects_dir) or folder == self.projects_dir:
                return None, "Invalid project folder path."
            try:
                os.makedirs(folder, exist_ok=True)
                overview = os.path.join(folder, "overview.md")
                if not os.path.exists(overview):
                    with open(overview, "w", encoding="utf-8") as fh:
                        fh.write(_starter_markdown(clean_title, clean_desc))
            except OSError:
                return None, "Could not initialize project folder on disk."

            now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            rec = {
                "name": raw_name,
                "title": clean_title,
                "description": clean_desc,
                "sourceName": src_name,
                "component": comp,
                "defaultDoc": src_name + "/overview",
                "createdAt": now,
                "createdBy": str(created_by or ""),
                "updatedAt": now,
            }
            self._records[key] = rec
            self._save()
            return self._to_runtime_project(rec), None

    def update(self, name, title=None, description=None, default_doc=None):
        key = str(name or "").strip().casefold()
        with self._lock:
            self._maybe_reload()
            rec = self._records.get(key)
            if not rec:
                return None, "Dynamic project not found (config-defined projects must be edited in config.json)."
            if title is not None:
                clean_title = _clean_text(title, 120)
                if not clean_title:
                    return None, "Project title cannot be empty."
                rec["title"] = clean_title
            if description is not None:
                rec["description"] = _clean_text(description, 300)
            if default_doc is not None:
                d = str(default_doc or "").strip().strip("/")
                if d:
                    if not d.startswith(rec["sourceName"] + "/"):
                        return None, "Default document must belong to source '%s'." % rec["sourceName"]
                    rec["defaultDoc"] = d
            rec["updatedAt"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            self._save()
            return self._to_runtime_project(rec), None

    def delete(self, name):
        key = str(name or "").strip().casefold()
        with self._lock:
            self._maybe_reload()
            rec = self._records.get(key)
            if not rec:
                return None, "Dynamic project not found (config-defined projects cannot be deleted from the UI)."
            proj = self._to_runtime_project(rec)
            folder = proj["sources"][0]["path"]
            if os.path.isdir(folder) and _within(folder, self.projects_dir):
                trash_root = os.path.join(self.projects_dir, ".webdoc-deleted-projects")
                try:
                    os.makedirs(trash_root, exist_ok=True)
                    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
                    dest = os.path.join(trash_root, "%s_%s" % (stamp, rec["name"]))
                    shutil.move(folder, dest)
                except OSError:
                    pass
            del self._records[key]
            self._save()
            return proj, None
