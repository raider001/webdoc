#!/usr/bin/env python3
"""webdoc_index.py - stdlib-only SQLite index for the Web Document Tool.

The browser used to load EVERY document body at boot and index it client-side
(search, page-links, requirement/test traceability). That caps the corpus at a
few thousand files. This module moves indexing to the server so the browser can
lazily fetch only what it displays, letting the tool scale to tens of thousands
of files. It is pure Python standard library (sqlite3 + re), no third-party deps
and no Node - the same constraints as serve.py. Full Markdown RENDERING still
happens client-side; the server only extracts the lightweight index data.

The DB under .webdoc-index/ is a DISPOSABLE CACHE (source of truth = the .md
files): on any schema mismatch or corruption it is rebuilt, never migrated.
Extraction regexes are ported to match the client (catalog.splitMeta,
search.extractHeadings, doclinks link scan, requirements fenced-block parsing) so
server-computed values equal what the old client produced.
"""
import os
import re
import json
import time
import sqlite3
import threading
import hashlib
import urllib.parse
from bisect import bisect_right
from concurrent.futures import ThreadPoolExecutor
from fnmatch import fnmatchcase

import webdoc_access

SCHEMA_VERSION = 17  # rebuild once: index /api/assets/* and /api/snippets/file?src=* refs for doc_asset ACLs

# ---- extraction regexes (ported from the client) ---------------------------
META_RE = re.compile(r'^﻿?\s*<!--\s*meta\b(?!\s+(?:start|end)\b)(.*?)-->\s*', re.I | re.S)
FENCE_OPEN = re.compile(r'^ {0,3}([`~]{3,})')
FENCE_CLOSE = re.compile(r'^ {0,3}([`~]{3,})[ \t]*$')
HEADING_RE = re.compile(r'^ {0,3}#{1,6}[ \t]+(.+?)(?:[ \t]+#+)?[ \t]*$', re.M)
LINK_RE = re.compile(r'\[(?:[^\]\\]|\\.)*\]\(\s*(<[^>]*>|[^()\s]+)')
META_TOKEN_RE = re.compile(r'<!--\s*meta\s+(start|end)\b\s*(.*?)-->', re.I | re.S)
FENCED_STRIP = re.compile(r'^[ \t]*(`{3,}|~{3,})[^\n]*\n.*?^[ \t]*\1[ \t\r]*$', re.M | re.S)  # \r: CRLF
INLINE_CODE = re.compile(r'`[^`]*`')
HAS_SCHEME = re.compile(r'^(?:[a-z][a-z0-9+.-]*:)', re.I)
INLINE_MD = re.compile(r'[*_`~]')


def split_meta(text):
    """Reproduce catalog.splitMeta: a leading <!--meta ...--> (JSON in an HTML
    comment) is stripped to metadata; paired block openers remain in the body."""
    meta, body, _ok = split_meta_ex(text)
    return meta, body


def split_meta_ex(text):
    """split_meta plus whether the header actually PARSED.

    The distinction matters for access control: a header with a stray comma
    parses to {}, which used to read as "this document declares no access rule" -
    so a typo in a locked page's header silently published it. Callers that care
    treat `ok=False` as a reason to restrict, not a reason to relax.
    -> (meta, body, ok)
    """
    m = META_RE.match(text)
    if not m:
        return {}, text, True          # no header at all is not an error
    try:
        meta = json.loads(m.group(1).strip())
    except Exception:
        return {}, text[m.end():], False
    if not isinstance(meta, dict):
        return {}, text[m.end():], False
    for field in ('assumes', 'next'):
        if field in meta:
            items = meta[field] if isinstance(meta[field], list) else []
            meta[field] = list(dict.fromkeys(item for item in items if isinstance(item, str)))
    return meta, text[m.end():], True


def fenced_ranges(body):
    """Character ranges inside fenced code blocks (line-scan, matches requirements.js
    fencedRanges), so literal <!--meta start--> examples in code fences aren't parsed."""
    ranges = []
    offset = 0
    open_f = None
    for raw in body.split('\n'):
        start = offset
        end = offset + len(raw)
        # A CRLF body keeps "\r" on each line, which `[ \t]*$` would reject.
        line = raw[:-1] if raw.endswith('\r') else raw
        if open_f is None:
            o = FENCE_OPEN.match(line)
            if o:
                open_f = (o.group(1)[0], len(o.group(1)), start)
        else:
            c = FENCE_CLOSE.match(line)
            if c and c.group(1)[0] == open_f[0] and len(c.group(1)) >= open_f[1]:
                ranges.append((open_f[2], end))
                open_f = None
        offset = end + 1
    if open_f is not None:
        ranges.append((open_f[2], len(body)))
    return ranges


def in_fence(ranges, pos):
    at = bisect_right(ranges, (pos, float('inf'))) - 1
    return at >= 0 and ranges[at][0] <= pos < ranges[at][1]


def comment_tokens(text, pattern):
    # Search once for each comment terminator. A regex with .*? retried from
    # every unterminated opener otherwise rescans the entire remaining file.
    pos = 0
    while True:
        start = text.find('<!--', pos)
        if start < 0:
            return
        end = text.find('-->', start + 4)
        if end < 0:
            return
        match = pattern.fullmatch(text, start, end + 3)
        if match:
            yield match
        pos = end + 3


def remove_spans(text, spans):
    # Spans arrive in document order, with parents preceding their children.
    chunks, end = [], 0
    for a, b in spans:
        if a < end:
            continue
        chunks.append(text[end:a])
        end = b
    chunks.append(text[end:])
    return ''.join(chunks)


def strip_fences(text):
    return remove_spans(text, fenced_ranges(text))


def meta_blocks(body):
    """Paired, nested, whole-line metadata; mirrors src/js/meta-blocks.ts."""
    ranges = fenced_ranges(body)
    blocks, stack = [], []

    def identity(meta):
        if 'widget' in meta:
            return 'widget:' + str(meta['widget'])
        return str(meta.get('test') or meta.get('test-case') or
                   meta.get('requirement-group') or meta.get('group') or '')

    line_start, line_end, fence = 0, body.find('\n'), 0
    if line_end < 0:
        line_end = len(body)
    for match in comment_tokens(body, META_TOKEN_RE):
        start, end = match.span()
        while start > line_end:
            line_start = line_end + 1
            line_end = body.find('\n', line_start)
            if line_end < 0:
                line_end = len(body)
        while fence < len(ranges) and ranges[fence][1] <= start:
            fence += 1
        in_code = fence < len(ranges) and ranges[fence][0] <= start < ranges[fence][1]
        # Once another token occupies this line, reject in constant time before
        # slicing or scanning its prefix/suffix again.
        if in_code or start - line_start > 3 or not re.fullmatch(r' {0,3}', body[line_start:start]):
            continue
        tail_end = line_end if end <= line_end else body.find('\n', end)
        if tail_end < 0:
            tail_end = len(body)
        if not re.fullmatch(r'[ \t\r]*', body[end:tail_end]):
            continue
        error = False
        try:
            options = json.loads(match.group(2) or '{}')
            if not isinstance(options, dict):
                raise ValueError('Expected object')
        except (ValueError, TypeError):
            options, error = {}, True
        widget = 'widget' in options or bool(re.search(r'["\']widget["\']\s*:', match.group(2)))
        if match.group(1).lower() == 'start':
            block = {'start': start, 'end': end, 'inner_start': end, 'inner_end': end,
                     'options': options, 'widget': widget, 'error': error}
            blocks.append(block)
            stack.append(block)
            if len(stack) > 64:
                return []  # fixed nesting limit bounds nested table extraction
        elif stack:
            block = stack.pop()
            block.update(end=end, inner_end=start)
            block['error'] = block['error'] or error or (block['widget'] and 'widget' not in options) \
                or bool(identity(options) and identity(options) != identity(block['options']))
    for block in stack:
        block['error'] = True
    return blocks


def strip_meta_blocks(body):
    """Index ordinary prose inside widgets while excluding requirement/test data."""
    spans = [(b['start'], b['end']) for b in meta_blocks(body) if not b['widget']]
    body = remove_spans(body, spans)
    return remove_spans(body, (m.span() for m in comment_tokens(body, META_TOKEN_RE)))


def extract_headings(body):
    s = strip_fences(body)
    s = strip_meta_blocks(s)
    out = []
    for m in HEADING_RE.finditer(s):
        t = INLINE_MD.sub('', m.group(1)).strip()
        if t:
            out.append(t)
    return out


def extract_links(body):
    """In-body [text](target) links -> list of (raw_target, is_scheme). Mirrors
    doclinks.documentLinks pre-classification (fences / inline code / meta stripped)."""
    s = strip_fences(body)
    s = INLINE_CODE.sub('', s)
    s = strip_meta_blocks(s)
    out = []
    for m in LINK_RE.finditer(s):
        target = m.group(1).strip()
        if target.startswith('<') and target.endswith('>'):
            target = target[1:-1]
        if not target or target[0] == '#':
            continue
        out.append((target, bool(HAS_SCHEME.match(target))))
    # Widget asset references count for doc_asset ACLs even without inline Markdown links.
    def _add_widget_asset(raw_val):
        if not isinstance(raw_val, str):
            return
        ref = raw_val.strip()
        if not ref or ref.startswith('//') or HAS_SCHEME.match(ref):
            return
        if ref.startswith('/docs/') or not ref.startswith('/'):
            out.append((ref, False))

    for block in meta_blocks(body):
        if block['error']:
            continue
        options = block['options']
        wname = options.get('widget')
        if wname == 'live-table':
            source = options.get('source')
            if isinstance(source, dict) and source.get('kind') in ('csv', 'json') and isinstance(source.get('src'), str):
                out.append(('/docs/' + source['src'], False))
        elif wname == 'model-viewer':
            _add_widget_asset(options.get('src'))
            raw_lods = options.get('lods')
            if isinstance(raw_lods, dict):
                for val in raw_lods.values():
                    _add_widget_asset(val)
            elif isinstance(raw_lods, list):
                for item in raw_lods:
                    if isinstance(item, str):
                        _add_widget_asset(item)
                    elif isinstance(item, dict):
                        _add_widget_asset(item.get('src'))
            raw_tex = options.get('textures')
            if isinstance(raw_tex, dict):
                for val in raw_tex.values():
                    _add_widget_asset(val)
        elif wname == 'music-player':
            _add_widget_asset(options.get('src'))
            raw_tracks = options.get('tracks')
            if isinstance(raw_tracks, list):
                for tr in raw_tracks:
                    if isinstance(tr, dict):
                        _add_widget_asset(tr.get('src') or tr.get('url') or tr.get('file'))
        elif wname == 'code-snippet':
            _add_widget_asset(options.get('src'))
    return list(dict.fromkeys(out))


def _split_row(line):
    s = line.strip()
    if s.startswith('|'):
        s = s[1:]
    if s.endswith('|'):
        s = s[:-1]
    cells, cur, i = [], '', 0
    while i < len(s):
        c = s[i]
        if c == '\\' and i + 1 < len(s):
            cur += s[i + 1]
            i += 2
            continue
        if c == '|':
            cells.append(cur)
            cur = ''
            i += 1
            continue
        cur += c
        i += 1
    cells.append(cur)
    return [c.strip() for c in cells]


def _parse_table(text):
    lines = [l.strip() for l in text.split('\n') if l.strip() and '|' in l]
    if len(lines) < 2:
        return []
    header = [h.lower().replace(' ', '-').strip() for h in _split_row(lines[0])]
    rows = []
    for r in range(2, len(lines)):
        cells = _split_row(lines[r])
        rows.append({header[i]: (cells[i] if i < len(cells) else '').strip() for i in range(len(header))})
    return rows


def _pick(rec, names):
    for n in names:
        if rec.get(n):
            return rec[n]
    return ''


def _split_refs(raw):
    return list(dict.fromkeys(s.strip() for s in str(raw).split(',') if s.strip())) if raw else []


def extract_blocks(body, component):
    """Requirement groups + test cases (fence-aware), matching requirements.extractGroups.
    Returns (requirements, tests). Requirement id upper-cased; test id NOT (client parity)."""
    reqs, tests = [], []
    for block in meta_blocks(body):
        if block['widget']:
            continue
        meta = None if block['error'] else block['options']
        rows = _parse_table(body[block['inner_start']:block['inner_end']])
        is_test = bool(meta and (meta.get('test') or meta.get('test-case')))
        if is_test:
            key = meta.get('test') or meta.get('test-case')
            if not (component and key):
                continue
            steps = []
            if isinstance(meta.get('steps'), list):
                for s in meta['steps']:
                    if isinstance(s, dict):
                        a = s.get('action') or ''
                        e = s.get('expected') or s.get('expected-response') or s.get('response') or ''
                        if a or e:
                            steps.append({'action': a, 'expected': e})
            else:
                for row in rows:
                    a = _pick(row, ['action', 'step', 'request', 'do', 'when'])
                    e = _pick(row, ['expected-response', 'expected', 'response', 'result', 'then'])
                    if a or e:
                        steps.append({'action': a, 'expected': e})
            verifies = list(dict.fromkeys(str(v) for v in meta['verifies'])) if isinstance(meta.get('verifies'), list) \
                else _split_refs(meta.get('verifies') or meta.get('verify') or '')
            tests.append({
                'id': 'T_' + component + '_' + key, 'component': component, 'key': key,
                'name': meta.get('name') or '', 'steps': steps, 'verifies_raw': verifies,
            })
        else:
            group = meta and (meta.get('requirement-group') or meta.get('group'))
            if not (component and group):
                continue
            for row in rows:
                no = _pick(row, ['requirement-no', 'req-no', 'no', 'requirement', '#'])
                if not no:
                    continue
                reqs.append({
                    'id': ('R_' + component + '_' + group + '_' + no).upper(),
                    'component': component, 'group': group, 'no': no,
                    'description': _pick(row, ['description', 'desc']),
                    'trace_to': _split_refs(_pick(row, ['trace-to', 'traceto', 'trace'])),
                })
    return reqs, tests


# A folder's own page, after a sibling `<folder>.md`: the first of these files found
# INSIDE the folder (lower-cased; see Index._level). Order is precedence.
FOLDER_PAGE_NAMES = ('index', 'readme')


def fallback_title(doc_id):
    base = doc_id.rsplit('/', 1)[-1]
    base = re.sub(r'[-_]+', ' ', base)
    return re.sub(r'\b\w', lambda m: m.group(0).upper(), base)


# ---- resolution (relink pass), ported from doclinks + requirements ----------
def join_doc_path(base_id, rel):
    rel = re.sub(r'/+$', '', str(rel or ''))
    if rel.startswith('/'):
        segs = str(base_id or '').split('/')[:1]
        rel = re.sub(r'^/+', '', rel)
    else:
        segs = str(base_id or '').split('/')
        if segs:
            segs.pop()
    for seg in rel.split('/'):
        if seg in ('', '.'):
            continue
        if seg == '..':
            if segs:
                segs.pop()
            continue
        segs.append(seg)
    return '/'.join(segs)


def resolve_doc_id(path, base_id, ids, ids_lc):
    """ids: set of ids; ids_lc: dict lower(id)->id. Mirrors doclinks.resolveDocId."""
    if not path:
        return None

    def match(c):
        if not c:
            return None
        if c in ids:
            return c
        return ids_lc.get(c.lower())
    if base_id:
        hit = match(join_doc_path(base_id, path))
        if hit:
            return hit
    hit = match(path)
    if hit:
        return hit
    lower = re.sub(r'^\.?/', '', path).lower()
    for lc, real in ids_lc.items():
        i = real.find('/')
        if i >= 0 and real[i + 1:].lower() == lower:
            return real
    return None


def resolve_req_ref(raw, component, group, req_ids_upper):
    cands = [raw, 'R_' + component + '_' + raw]
    if group:
        cands.append('R_' + component + '_' + group + '_' + raw)
    for c in cands:
        u = c.upper()
        if u in req_ids_upper:
            return u
    return None


# ---- access-control row (de)serialisation ---------------------------------
def _spec_row(spec):
    """A normalised access spec as JSON-safe plain types (tuples -> lists)."""
    if not spec:
        return None
    return {'read': list(spec['read']) if spec.get('read') is not None else None,
            'write': list(spec['write']) if spec.get('write') is not None else None,
            'readUsers': list(spec['readUsers']) if spec.get('readUsers') is not None else None,
            'writeUsers': list(spec['writeUsers']) if spec.get('writeUsers') is not None else None,
            'hidden': bool(spec.get('hidden')), 'propagate': bool(spec.get('propagate', True)),
            'inherit': bool(spec.get('inherit', True))}


def _row_spec(raw):
    """Inverse of _spec_row, back to the tuple-based shape compute_effective wants."""
    if not raw:
        return None
    return {'read': tuple(raw['read']) if raw.get('read') is not None else None,
            'write': tuple(raw['write']) if raw.get('write') is not None else None,
            'readUsers': tuple(raw['readUsers']) if raw.get('readUsers') is not None else None,
            'writeUsers': tuple(raw['writeUsers']) if raw.get('writeUsers') is not None else None,
            'hidden': bool(raw.get('hidden')), 'propagate': bool(raw.get('propagate', True)),
            'inherit': bool(raw.get('inherit', True)), 'label': '', 'malformed': False}


def _extract_section_links(body):
    """Extract non-scheme links appearing inside <!--access start--> regions, paired with
    their enclosing section ACL specs so assets linked only from restricted sections cannot
    leak via a public folder fallback."""
    out = []

    def walk(chunk, stack):
        regions = webdoc_access.parse_section_regions(chunk)
        for r in regions:
            spec_row = _spec_row(r['spec'])
            next_stack = stack + [spec_row]
            inner = chunk[r['inner_start']:r['inner_end']]
            nested = webdoc_access.parse_section_regions(inner)
            if nested:
                parts = []
                pos = 0
                for nr in nested:
                    parts.append(inner[pos:nr['start']])
                    pos = nr['end']
                parts.append(inner[pos:])
                own_text = ''.join(parts)
            else:
                own_text = inner
            for raw, is_scheme in extract_links(own_text):
                if not is_scheme:
                    out.append((raw, next_stack))
            if nested:
                walk(inner, next_stack)

    _hdr, body_only = webdoc_access.split_header(str(body))
    walk(body_only, [])
    return out


def parse_document(doc_id, component, text):
    meta, body, header_ok = split_meta_ex(text)
    title = (meta.get('title') if isinstance(meta, dict) else None) or fallback_title(doc_id)
    # Access control: the document's own `access` block, plus every group named
    # by an in-body <!--access start--> section. `public_body` is the document
    # with all restricted sections REMOVED - it is the ONLY form that reaches
    # the headings table, the link graph, the requirement/test index and the
    # full-text index, so restricted content can never surface as a search hit,
    # a heading, a map edge or a requirement row for anyone. The trade (and it
    # is documented): requirement groups and test cases written INSIDE a
    # restricted section are not indexed at all.
    doc_acl = webdoc_access.doc_access_from_meta(meta)
    if not header_ok:
        # The header did not parse, so we cannot know whether it carried an
        # access rule. Treating that as "no rule" would mean a stray comma in
        # a locked page's header publishes it. Restrict instead: the failure
        # is loud, an administrator can still read and repair the page, and it
        # errs toward less access rather than more.
        doc_acl = webdoc_access.malformed_access()
    public_body = webdoc_access.strip_all_sections(body)
    reqs, tests = extract_blocks(public_body, component) if component else ([], [])
    return {
        'title': title,
        'description': (meta.get('description') if isinstance(meta, dict) else '') or '',
        'assumes': meta.get('assumes') or [] if isinstance(meta, dict) else [],
        'next': meta.get('next') or [] if isinstance(meta, dict) else [],
        'headings': extract_headings(public_body),
        'links': extract_links(public_body),
        'section_links': _extract_section_links(body),
        'requirements': reqs, 'tests': tests, 'body': public_body,
        'access': doc_acl,
        'access_groups': webdoc_access.groups_mentioned(meta, body),
    }

class Index:
    """The SQLite-backed site index. Thread-safe: one connection per thread (WAL),
    a single write lock. Reconcile is incremental (mtime,size + config hash)."""

    def __init__(self, here, sources, index_body=False, index_dir=None, propagate_via=('next',),
                 project_name='default', domain_provider=None):
        self.here = here
        self.sources = sources           # [{name, path, component}]
        self.index_body = index_body
        self.project_name = project_name or 'default'
        self.domain_provider = domain_provider
        # Which meta relations an access lock travels along. 'next' (Recommended
        # next) is the default and the one the feature is specified around;
        # 'assumes' can be added so a lock also follows prerequisite edges.
        self.propagate_via = tuple(k for k in propagate_via if k in ('next', 'assumes')) or ('next',)
        self._acl_lock = threading.RLock()
        self._acl_cache = None           # {doc_id: eff}, rebuilt after any write
        self._owner_cache = None         # (generation, {req/test id: doc id})
        # index_dir lets a second site (e.g. a big demo) keep its own DB instead of
        # sharing/clobbering the default one when configs differ.
        self.dir = index_dir if index_dir else os.path.join(here, '.webdoc-index')
        self.db_path = os.path.join(self.dir, 'index.db')
        self._local = threading.local()
        self._wlock = threading.RLock()
        self.state = 'building'          # building | ready | error
        self.progress = {'done': 0, 'total': 0}
        self.generation = 0               # bumped on any write (own or externally-detected), for client polling
        self.epoch = str(time.time_ns())   # distinguish a restarted server with the same counter
        os.makedirs(self.dir, exist_ok=True)
        self._ensure_schema()

    # -- connection / schema --
    def _conn(self):
        c = getattr(self._local, 'conn', None)
        if c is None:
            c = sqlite3.connect(self.db_path, timeout=10)
            c.row_factory = sqlite3.Row
            c.execute('PRAGMA journal_mode=WAL')
            c.execute('PRAGMA synchronous=NORMAL')
            c.execute('PRAGMA busy_timeout=8000')
            self._local.conn = c
        return c

    def _config_hash(self):
        payload = json.dumps([[s['name'], s.get('component'), s['path']] for s in self.sources], sort_keys=True)
        return hashlib.sha1((payload + '|body=' + str(self.index_body)
                             + '|acl=' + ','.join(self.propagate_via)).encode('utf-8')).hexdigest()

    def _ensure_schema(self):
        c = self._conn()
        try:
            row = c.execute("SELECT v FROM schema_meta WHERE k='version'").fetchone()
            cfg = c.execute("SELECT v FROM schema_meta WHERE k='config_hash'").fetchone()
            if row and int(row['v']) == SCHEMA_VERSION and cfg and cfg['v'] == self._config_hash():
                return
        except sqlite3.DatabaseError:
            pass
        # rebuild (disposable cache): drop everything, recreate
        with self._wlock:
            c.executescript("""
                DROP TABLE IF EXISTS schema_meta;
                DROP TABLE IF EXISTS doc; DROP TABLE IF EXISTS meta_edge;
                DROP TABLE IF EXISTS heading; DROP TABLE IF EXISTS page_link;
                DROP TABLE IF EXISTS requirement; DROP TABLE IF EXISTS req_trace_to;
                DROP TABLE IF EXISTS test; DROP TABLE IF EXISTS test_verifies;
                DROP TABLE IF EXISTS req_trace_edge; DROP TABLE IF EXISTS req_verified_by;
                DROP TABLE IF EXISTS doc_link_edge; DROP TABLE IF EXISTS doc_fts;
                DROP TABLE IF EXISTS doc_access; DROP TABLE IF EXISTS doc_access_eff;
                DROP TABLE IF EXISTS doc_asset;
                DROP TABLE IF EXISTS section_page_link; DROP TABLE IF EXISTS doc_section_asset;
            """)
            c.executescript("""
                CREATE TABLE schema_meta(k TEXT PRIMARY KEY, v TEXT);
                CREATE TABLE doc(
                  intid INTEGER PRIMARY KEY AUTOINCREMENT,
                  id TEXT UNIQUE NOT NULL, id_lc TEXT NOT NULL,
                  source TEXT NOT NULL, rel TEXT NOT NULL,
                  title TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
                  component TEXT, mtime_ns INTEGER NOT NULL, size INTEGER NOT NULL);
                CREATE INDEX doc_source ON doc(source);
                CREATE INDEX doc_id_lc ON doc(id_lc);
                CREATE TABLE meta_edge(from_id TEXT, kind TEXT, to_raw TEXT, ord INTEGER);
                CREATE INDEX meta_edge_from ON meta_edge(from_id);
                CREATE TABLE heading(doc_id TEXT, ord INTEGER, text TEXT);
                CREATE INDEX heading_doc ON heading(doc_id);
                CREATE TABLE page_link(from_id TEXT, raw TEXT, is_scheme INTEGER, ord INTEGER);
                CREATE INDEX page_link_from ON page_link(from_id);
                CREATE TABLE requirement(
                  id TEXT PRIMARY KEY, doc_id TEXT, component TEXT, grp TEXT, no TEXT,
                  description TEXT DEFAULT '', block_ord INTEGER);
                CREATE INDEX requirement_doc ON requirement(doc_id);
                CREATE TABLE req_trace_to(req_id TEXT, raw TEXT, ord INTEGER);
                CREATE INDEX req_trace_to_req ON req_trace_to(req_id);
                CREATE TABLE test(
                  id TEXT PRIMARY KEY, doc_id TEXT, component TEXT, key TEXT, name TEXT,
                  steps_json TEXT, block_ord INTEGER);
                CREATE INDEX test_doc ON test(doc_id);
                CREATE TABLE test_verifies(test_id TEXT, raw TEXT, ord INTEGER);
                CREATE INDEX test_verifies_test ON test_verifies(test_id);
                CREATE TABLE req_trace_edge(src_req TEXT, dst_req TEXT, src_doc TEXT, dst_doc TEXT);
                CREATE TABLE req_verified_by(req_id TEXT, test_id TEXT);
                CREATE TABLE doc_link_edge(from_id TEXT, to_id TEXT, ext_url TEXT);
                CREATE INDEX doc_link_from ON doc_link_edge(from_id);
                CREATE VIRTUAL TABLE doc_fts USING fts5(
                  title, description, headings, body,
                  tokenize='unicode61 remove_diacritics 2');
                -- Access control. doc_access holds what a document DECLARES;
                -- doc_access_eff holds what it EFFECTIVELY has once `next`
                -- propagation has run (rebuilt wholesale by _relink, like the
                -- other resolved-edge tables).
                CREATE TABLE doc_access(
                  doc_id TEXT PRIMARY KEY, spec_json TEXT, groups_json TEXT);
                CREATE TABLE doc_access_eff(
                  doc_id TEXT PRIMARY KEY, read_json TEXT, write_json TEXT,
                  read_users_json TEXT, write_users_json TEXT,
                  hidden INTEGER NOT NULL DEFAULT 0, explicit INTEGER NOT NULL DEFAULT 0,
                  inherited_json TEXT, domain_from_json TEXT);
                -- Which documents REFERENCE each non-document file (an image, a
                -- report). A file carries no metadata of its own, so the pages
                -- that use it are the only honest signal of who it belongs to.
                CREATE TABLE doc_asset(path_lc TEXT, doc_id TEXT);
                CREATE INDEX doc_asset_path ON doc_asset(path_lc);
                CREATE TABLE section_page_link(from_id TEXT, raw TEXT, specs_json TEXT);
                CREATE INDEX section_page_link_from ON section_page_link(from_id);
                CREATE TABLE doc_section_asset(path_lc TEXT, doc_id TEXT, specs_json TEXT);
                CREATE INDEX doc_section_asset_path ON doc_section_asset(path_lc);
            """)
            c.execute("INSERT INTO schema_meta(k,v) VALUES('version',?)", (str(SCHEMA_VERSION),))
            c.execute("INSERT INTO schema_meta(k,v) VALUES('config_hash',?)", (self._config_hash(),))
            c.commit()

    # -- parsing one file --
    def _parse(self, doc_id, component, text, raise_on_busy=False):
        from webdoc_parse_worker import bounded_parse
        return bounded_parse(doc_id, component, text, raise_on_busy=raise_on_busy)

    def _write_doc(self, c, doc_id, source, rel, component, text, mtime_ns, size, raise_on_busy=False):
        self._write_parsed(c, doc_id, source, rel, component,
                           self._parse(doc_id, component, text, raise_on_busy=raise_on_busy), mtime_ns, size)

    # Write an ALREADY-parsed doc (parsing is done off-thread during a bulk build).
    def _write_parsed(self, c, doc_id, source, rel, component, p, mtime_ns, size):
        # clear existing child rows for this doc
        for tbl, col in (('heading', 'doc_id'), ('page_link', 'from_id'), ('section_page_link', 'from_id'), ('meta_edge', 'from_id')):
            c.execute('DELETE FROM %s WHERE %s=?' % (tbl, col), (doc_id,))
        old_reqs = [r['id'] for r in c.execute('SELECT id FROM requirement WHERE doc_id=?', (doc_id,))]
        old_tests = [r['id'] for r in c.execute('SELECT id FROM test WHERE doc_id=?', (doc_id,))]
        # Guard against cross-document requirement/test ownership hijack: an
        # unrestricted document may never silently take over an ID currently
        # owned by a restricted document.
        incoming_restricted = bool(p.get('access'))
        restricted_docs = {r['doc_id'] for r in c.execute('SELECT doc_id FROM doc_access_eff')} | {
            r['doc_id'] for r in c.execute('SELECT doc_id FROM doc_access WHERE spec_json IS NOT NULL AND spec_json != "null"')
        }
        allowed_reqs = []
        for r in p['requirements']:
            prev = c.execute('SELECT doc_id FROM requirement WHERE id=?', (r['id'],)).fetchone()
            if prev and prev['doc_id'] != doc_id and prev['doc_id'] in restricted_docs and not incoming_restricted:
                continue
            allowed_reqs.append(r)
        allowed_tests = []
        for t in p['tests']:
            prev = c.execute('SELECT doc_id FROM test WHERE id=?', (t['id'],)).fetchone()
            if prev and prev['doc_id'] != doc_id and prev['doc_id'] in restricted_docs and not incoming_restricted:
                continue
            allowed_tests.append(t)
        for rid in dict.fromkeys(old_reqs + [r['id'] for r in allowed_reqs]):
            c.execute('DELETE FROM req_trace_to WHERE req_id=?', (rid,))
        for tid in dict.fromkeys(old_tests + [t['id'] for t in allowed_tests]):
            c.execute('DELETE FROM test_verifies WHERE test_id=?', (tid,))
        c.execute('DELETE FROM requirement WHERE doc_id=?', (doc_id,))
        c.execute('DELETE FROM test WHERE doc_id=?', (doc_id,))
        # upsert the doc row (keep intid stable if it exists -> stable FTS rowid)
        row = c.execute('SELECT intid FROM doc WHERE id=?', (doc_id,)).fetchone()
        headings_txt = '\n'.join(p['headings'])
        body_txt = p['body'] if self.index_body else ''
        if row:
            intid = row['intid']
            c.execute('UPDATE doc SET source=?,rel=?,title=?,description=?,component=?,mtime_ns=?,size=? WHERE intid=?',
                      (source, rel, p['title'], p['description'], component, mtime_ns, size, intid))
            c.execute('DELETE FROM doc_fts WHERE rowid=?', (intid,))
        else:
            cur = c.execute('INSERT INTO doc(id,id_lc,source,rel,title,description,component,mtime_ns,size) VALUES(?,?,?,?,?,?,?,?,?)',
                            (doc_id, doc_id.lower(), source, rel, p['title'], p['description'], component, mtime_ns, size))
            intid = cur.lastrowid
        c.execute('INSERT INTO doc_fts(rowid,title,description,headings,body) VALUES(?,?,?,?,?)',
                  (intid, p['title'], p['description'], headings_txt, body_txt))
        if p['headings']:
            c.executemany('INSERT INTO heading(doc_id,ord,text) VALUES(?,?,?)',
                          [(doc_id, i, h) for i, h in enumerate(p['headings'])])
        if p['links']:
            c.executemany('INSERT INTO page_link(from_id,raw,is_scheme,ord) VALUES(?,?,?,?)',
                          [(doc_id, raw, 1 if is_scheme else 0, i) for i, (raw, is_scheme) in enumerate(p['links'])])
        sec_links = p.get('section_links') or []
        if sec_links:
            c.executemany('INSERT INTO section_page_link(from_id,raw,specs_json) VALUES(?,?,?)',
                          [(doc_id, raw, json.dumps(specs, separators=(',', ':'))) for raw, specs in sec_links])
        edges = [(doc_id, 'assumes', str(a), i) for i, a in enumerate(p['assumes'])] \
            + [(doc_id, 'next', str(n), i) for i, n in enumerate(p['next'])]
        if edges:
            c.executemany('INSERT INTO meta_edge(from_id,kind,to_raw,ord) VALUES(?,?,?,?)', edges)
        c.execute('DELETE FROM doc_access WHERE doc_id=?', (doc_id,))
        if p.get('access') or p.get('access_groups'):
            c.execute('INSERT INTO doc_access(doc_id,spec_json,groups_json) VALUES(?,?,?)',
                      (doc_id, json.dumps(_spec_row(p.get('access'))), json.dumps(list(p.get('access_groups') or []))))
        for i, r in enumerate(allowed_reqs):
            c.execute('INSERT OR REPLACE INTO requirement(id,doc_id,component,grp,no,description,block_ord) VALUES(?,?,?,?,?,?,?)',
                      (r['id'], doc_id, r['component'], r['group'], r['no'], r['description'], i))
            for j, raw in enumerate(r['trace_to']):
                c.execute('INSERT INTO req_trace_to(req_id,raw,ord) VALUES(?,?,?)', (r['id'], raw, j))
        for i, t in enumerate(allowed_tests):
            c.execute('INSERT OR REPLACE INTO test(id,doc_id,component,key,name,steps_json,block_ord) VALUES(?,?,?,?,?,?,?)',
                      (t['id'], doc_id, t['component'], t['key'], t['name'], json.dumps(t['steps']), i))
            for j, raw in enumerate(t['verifies_raw']):
                c.execute('INSERT INTO test_verifies(test_id,raw,ord) VALUES(?,?,?)', (t['id'], raw, j))

    # -- global relink: rebuild resolved edges from the raw refs --
    def _relink(self, c):
        c.execute('DELETE FROM req_trace_edge')
        c.execute('DELETE FROM req_verified_by')
        c.execute('DELETE FROM doc_link_edge')
        c.execute('DELETE FROM doc_asset')
        c.execute('DELETE FROM doc_section_asset')
        ids = set()
        ids_lc = {}
        for r in c.execute('SELECT id, id_lc FROM doc'):
            ids.add(r['id'])
            ids_lc[r['id_lc']] = r['id']
        req_ids = set()
        req_meta = {}
        for r in c.execute('SELECT id, doc_id, component, grp FROM requirement'):
            req_ids.add(r['id'])
            req_meta[r['id']] = (r['doc_id'], r['component'], r['grp'])
        # requirement trace-to -> resolved edge (src req -> dst req), doc-level for the map
        for r in c.execute('SELECT req_id, raw FROM req_trace_to'):
            src = r['req_id']
            meta = req_meta.get(src)
            if not meta:
                continue
            tgt = resolve_req_ref(r['raw'], meta[1], meta[2], req_ids)
            if tgt and tgt in req_meta:
                c.execute('INSERT INTO req_trace_edge(src_req,dst_req,src_doc,dst_doc) VALUES(?,?,?,?)',
                          (src, tgt, meta[0], req_meta[tgt][0]))
        # test verifies -> req_verified_by
        for r in c.execute('SELECT id, component FROM test'):
            tid, comp = r['id'], r['component']
            for v in c.execute('SELECT raw FROM test_verifies WHERE test_id=?', (tid,)):
                tgt = resolve_req_ref(v['raw'], comp, None, req_ids)
                if tgt and tgt in req_meta:
                    c.execute('INSERT INTO req_verified_by(req_id,test_id) VALUES(?,?)', (tgt, tid))
        def _asset_path_from_ref(from_id, raw_ref):
            ref = str(raw_ref or '').strip()
            if not ref:
                return ''
            hi = ref.find('#')
            if hi >= 0:
                ref = ref[:hi]
            if ref.startswith('/api/assets/'):
                tail = ref[len('/api/assets/'):].split('?', 1)[0].strip('/')
                if tail and not tail.startswith('uploads/'):
                    return urllib.parse.unquote(tail)
                return ''
            if ref.startswith('/api/snippets/file'):
                qs = urllib.parse.parse_qs(urllib.parse.urlsplit(ref).query)
                src_v = (qs.get('src') or [''])[0].strip().strip('/')
                return urllib.parse.unquote(src_v) if src_v else ''
            no_q = ref.split('?', 1)[0]
            if no_q.startswith('/docs/'):
                return urllib.parse.unquote(no_q[len('/docs/'):].strip('/'))
            if no_q and not no_q.startswith('/'):
                return urllib.parse.unquote(join_doc_path(from_id, no_q).strip('/'))
            return ''

        # page links -> doc_link_edge (internal resolved, or external URL)
        for r in c.execute('SELECT from_id, raw, is_scheme FROM page_link'):
            raw = r['raw']
            if r['is_scheme']:
                c.execute('INSERT INTO doc_link_edge(from_id,to_id,ext_url) VALUES(?,?,?)', (r['from_id'], None, raw))
            else:
                hi = raw.find('#')
                clean = (raw[:hi] if hi >= 0 else raw)
                clean = re.sub(r'\.md$', '', clean, flags=re.I)
                clean = re.sub(r'/+$', '', clean)
                tgt = resolve_doc_id(clean, r['from_id'], ids, ids_lc)
                if tgt and tgt != r['from_id']:
                    c.execute('INSERT INTO doc_link_edge(from_id,to_id,ext_url) VALUES(?,?,?)', (r['from_id'], tgt, None))
                elif not tgt:
                    # Not another document: an image, a script, a report, some other file in
                    # the library. Record WHICH page points at it, resolved via /docs/,
                    # /api/assets/, /api/snippets/file, or relative path so requests for
                    # the file can be judged by the pages that use it.
                    path = _asset_path_from_ref(r['from_id'], raw)
                    if path:
                        c.execute('INSERT INTO doc_asset(path_lc,doc_id) VALUES(?,?)',
                                  (path.lower(), r['from_id']))
        for r in c.execute('SELECT from_id, raw, specs_json FROM section_page_link'):
            raw = r['raw']
            hi = raw.find('#')
            clean = (raw[:hi] if hi >= 0 else raw)
            clean_doc = re.sub(r'/+$', '', re.sub(r'\.md$', '', clean, flags=re.I))
            if resolve_doc_id(clean_doc, r['from_id'], ids, ids_lc):
                continue
            path = _asset_path_from_ref(r['from_id'], raw)
            if path:
                c.execute('INSERT INTO doc_section_asset(path_lc,doc_id,specs_json) VALUES(?,?,?)',
                          (path.lower(), r['from_id'], r['specs_json']))
        self._recompute_access(c, ids)

    # -- effective access: propagate declared ACLs down the `next` graph --
    def _recompute_access(self, c, ids):
        """Rebuild doc_access_eff from doc_access + the `next` edges.

        Runs inside _relink because it needs the same global view: a lock on one
        document reaches every document downstream of it, so a single edited file
        can change the effective ACL of a whole chapter.
        """
        c.execute('DELETE FROM doc_access_eff')
        explicit = {}
        for r in c.execute('SELECT doc_id, spec_json FROM doc_access'):
            if r['doc_id'] not in ids:
                continue
            try:
                explicit[r['doc_id']] = _row_spec(json.loads(r['spec_json'] or 'null'))
            except ValueError:
                # An unreadable ACL row must not silently unlock the page.
                explicit[r['doc_id']] = _row_spec({'read': [], 'write': []})
        edges = []
        for r in c.execute("SELECT from_id, kind, to_raw FROM meta_edge WHERE kind IN (%s)"
                           % ','.join('?' * len(self.propagate_via)), tuple(self.propagate_via)):
            # `next` targets are authored as ids; resolve nothing here - the graph
            # endpoint already treats an unresolvable target as a missing node.
            if r['from_id'] not in ids or r['to_raw'] not in ids:
                continue
            if r['kind'] == 'assumes':
                # A row (D, 'assumes', P) means "D assumes P", so the reading order
                # is P -> D. Propagating D -> P would run the lock BACKWARDS: it
                # would lock the prerequisite and leave everything that depends on
                # it open, which is the opposite of what an author asked for.
                edges.append((r['to_raw'], r['from_id']))
            else:
                edges.append((r['from_id'], r['to_raw']))
        domain_acl = self.domain_provider(self.project_name, ids) if self.domain_provider else None
        eff = webdoc_access.compute_effective(explicit, edges, ids, domain_acl=domain_acl)
        rows = [(d, json.dumps(list(v['read'])) if v['read'] is not None else None,
                 json.dumps(list(v['write'])) if v['write'] is not None else None,
                 json.dumps(list(v['readUsers'])) if v.get('readUsers') is not None else None,
                 json.dumps(list(v['writeUsers'])) if v.get('writeUsers') is not None else None,
                 1 if v['hidden'] else 0, 1 if v['explicit'] else 0,
                 json.dumps(list(v['inheritedFrom'])) if v['inheritedFrom'] else None,
                 json.dumps(list(v['domainFrom'])) if v.get('domainFrom') else None)
                for d, v in eff.items()
                if (v['read'] is not None or v['write'] is not None
                    or v.get('readUsers') is not None or v.get('writeUsers') is not None
                    or v['hidden'])]
        if rows:
            c.executemany('INSERT INTO doc_access_eff(doc_id,read_json,write_json,read_users_json,write_users_json,hidden,explicit,inherited_json,domain_from_json)'
                          ' VALUES(?,?,?,?,?,?,?,?,?)', rows)
        # NOTE: the in-memory ACL cache is deliberately NOT dropped here. These
        # rows are not committed yet, so a reader that refilled the cache now
        # would read the OLD rows and re-cache them - a stale, possibly more
        # permissive answer that outlives the write. Every caller invalidates
        # after its commit instead (see _invalidate_acl).

    # -- reconcile: incremental walk (mtime,size), then relink --
    def reconcile(self):
        try:
            with self._wlock:
                c = self._conn()
                # Bulk-build tuning: skip fsync per commit (safe - the DB is a
                # rebuildable cache), give SQLite a big page cache, and checkpoint the
                # WAL rarely, so a large COLD build isn't throttled by WAL->DB flushes
                # (the fsync-per-checkpoint wall that appears once the DB outgrows RAM).
                c.execute('PRAGMA synchronous=OFF')
                c.execute('PRAGMA cache_size=-262144')       # ~256 MB page cache
                c.execute('PRAGMA wal_autocheckpoint=20000')
                have = {r['id']: (r['mtime_ns'], r['size']) for r in c.execute('SELECT id,mtime_ns,size FROM doc')}
                seen = set()
                files = []
                for s in self.sources:
                    root = s['path']
                    if not os.path.isdir(root):
                        continue
                    for dirpath, dirnames, filenames in os.walk(root):
                        excluded = [str(pattern).lower() for pattern in s.get('excludeDirectories', [])]
                        dirnames[:] = [d for d in dirnames if not d.startswith('.')
                                       and not any(fnmatchcase(d.lower(), pattern) for pattern in excluded)]
                        for fn in filenames:
                            if fn.startswith('.') or any(fnmatchcase(fn.lower(), pattern) for pattern in excluded) or not fn.lower().endswith('.md'):
                                continue
                            files.append((s, os.path.join(dirpath, fn)))
                self.progress = {'done': 0, 'total': len(files)}
                changed = 0
                # Read + parse files in a thread pool: reading 500k tiny files is
                # I/O-bound (each read is dominated by filesystem / AV-scan latency), so
                # overlapping them across threads is the difference between a ~20-minute
                # and a ~2-minute cold build. DB writes stay on THIS thread (SQLite has a
                # single writer); the pool threads only stat/read/parse (no DB access).
                def read_parse(sf):
                    s, fp = sf
                    try:
                        st = os.stat(fp)
                    except OSError:
                        return None
                    rel = os.path.relpath(fp, s['path']).replace('\\', '/')
                    doc_id = s['name'] + '/' + re.sub(r'\.md$', '', rel, flags=re.I)
                    prev = have.get(doc_id)
                    if prev and prev[0] == st.st_mtime_ns and prev[1] == st.st_size:
                        return ('skip', doc_id)
                    try:
                        with open(fp, 'r', encoding='utf-8-sig', errors='replace') as fh:
                            text = fh.read(16 * 1024 * 1024 + 1)
                    except OSError:
                        return ('skip', doc_id)
                    from webdoc_parse_worker import ParserBusyError
                    try:
                        parsed = self._parse(doc_id, s.get('component'), text, raise_on_busy=True)
                    except ParserBusyError:
                        return ('skip', doc_id)
                    return ('doc', doc_id, s['name'], rel, s.get('component'),
                            parsed, st.st_mtime_ns, st.st_size)
                workers = 1  # bounded parser process handles CPU work; keep scan concurrency bounded
                with ThreadPoolExecutor(max_workers=workers) as ex:
                    for res in ex.map(read_parse, files, chunksize=64):
                        self.progress['done'] += 1
                        if not res:
                            continue
                        seen.add(res[1])
                        if res[0] == 'skip':
                            continue
                        _, doc_id, source, rel, component, p, mtime_ns, size = res
                        self._write_parsed(c, doc_id, source, rel, component, p, mtime_ns, size)
                        changed += 1
                        if changed % 20000 == 0:
                            c.commit()
                # delete rows for files that disappeared
                for doc_id in list(have.keys()):
                    if doc_id not in seen:
                        self._delete_doc_rows(c, doc_id)
                        changed += 1
                if changed:
                    self._relink(c)
                    self.generation += 1   # something changed on disk (incl. external edits) - clients watching /api/index/status pick this up
                c.commit()
                if changed:
                    self._invalidate_acl()
                if changed:
                    try:
                        c.execute('PRAGMA wal_checkpoint(TRUNCATE)')   # fold the WAL back, reset synchronous
                    except Exception:
                        pass
                c.execute('PRAGMA synchronous=NORMAL')
                self.state = 'ready'
        except Exception as e:
            self.state = 'error'
            print('  ! index reconcile failed:', e)

    def _delete_doc_rows(self, c, doc_id):
        row = c.execute('SELECT intid FROM doc WHERE id=?', (doc_id,)).fetchone()
        if row:
            c.execute('DELETE FROM doc_fts WHERE rowid=?', (row['intid'],))
        for rid in [r['id'] for r in c.execute('SELECT id FROM requirement WHERE doc_id=?', (doc_id,))]:
            c.execute('DELETE FROM req_trace_to WHERE req_id=?', (rid,))
        for tid in [r['id'] for r in c.execute('SELECT id FROM test WHERE doc_id=?', (doc_id,))]:
            c.execute('DELETE FROM test_verifies WHERE test_id=?', (tid,))
        for tbl, col in (('doc', 'id'), ('heading', 'doc_id'), ('page_link', 'from_id'),
                         ('section_page_link', 'from_id'),
                         ('meta_edge', 'from_id'), ('requirement', 'doc_id'), ('test', 'doc_id'),
                         ('doc_access', 'doc_id'), ('doc_access_eff', 'doc_id')):
            c.execute('DELETE FROM %s WHERE %s=?' % (tbl, col), (doc_id,))

    # -- write-path (called from serve.py do_PUT / do_DELETE) --
    def update_doc(self, source, rel, text, raise_on_busy=False):
        with self._wlock:
            c = self._conn()
            src = next((s for s in self.sources if s['name'] == source), None)
            if not src:
                return
            doc_id = source + '/' + re.sub(r'\.md$', '', rel, flags=re.I)
            try:
                st = os.stat(os.path.join(src['path'], rel))
                mtime_ns, size = st.st_mtime_ns, st.st_size
            except OSError:
                mtime_ns, size = time.time_ns(), len(text)
            self._write_doc(c, doc_id, source, rel, src.get('component'), text, mtime_ns, size,
                            raise_on_busy=raise_on_busy)
            self._relink(c)
            self.generation += 1
            c.commit()
            self._invalidate_acl()

    def delete_doc(self, source, rel):
        with self._wlock:
            c = self._conn()
            doc_id = source + '/' + re.sub(r'\.md$', '', rel, flags=re.I)
            self._delete_doc_rows(c, doc_id)
            self._relink(c)
            self.generation += 1
            c.commit()
            self._invalidate_acl()

    def recompute_access(self):
        """Rebuild effective ACLs immediately when domain policies change."""
        with self._wlock:
            if self.state != 'ready':
                return
            c = self._conn()
            ids = {r['id'] for r in c.execute('SELECT id FROM doc')}
            self._recompute_access(c, ids)
            self.generation += 1
            c.commit()
            self._invalidate_acl()

    def docs_referencing_group(self, group_name):
        """Return document IDs whose declared or section ACL mentions `group_name`."""
        g = str(group_name or '').strip().casefold()
        if not g:
            return []
        c = self._conn()
        out = []
        for r in c.execute('SELECT doc_id, groups_json FROM doc_access ORDER BY doc_id'):
            try:
                groups = [str(x).strip().casefold() for x in json.loads(r['groups_json'] or '[]')]
            except ValueError:
                continue
            if g in groups:
                out.append(r['doc_id'])
        return out

    # -- access control --
    def _invalidate_acl(self):
        """Drop the cached effective-ACL map. Call AFTER the commit that changed
        it, never before: dropping it while the write is still uncommitted lets a
        concurrent reader refill it from the pre-write rows and keep serving the
        old, more permissive answer."""
        with self._acl_lock:
            self._acl_cache = None
            self._owner_cache = None

    def access_map(self):
        """{doc_id: effective ACL} for every RESTRICTED document, cached in memory.

        Documents absent from the map are unrestricted, which is the overwhelming
        majority - so the cache stays small even on a 50k-document library, and a
        permission check is a dict lookup rather than a query per request.
        """
        with self._acl_lock:
            if self._acl_cache is not None:
                return self._acl_cache
            seen_generation = self.generation
        m = {}
        try:
            c = self._conn()
            for r in c.execute('SELECT doc_id,read_json,write_json,read_users_json,write_users_json,hidden,explicit,inherited_json,domain_from_json FROM doc_access_eff'):
                m[r['doc_id']] = {
                    'read': tuple(json.loads(r['read_json'])) if r['read_json'] else None,
                    'write': tuple(json.loads(r['write_json'])) if r['write_json'] else None,
                    'readUsers': tuple(json.loads(r['read_users_json'])) if r['read_users_json'] else None,
                    'writeUsers': tuple(json.loads(r['write_users_json'])) if r['write_users_json'] else None,
                    'hidden': bool(r['hidden']), 'explicit': bool(r['explicit']),
                    'inheritedFrom': tuple(json.loads(r['inherited_json'])) if r['inherited_json'] else (),
                    'domainFrom': tuple(json.loads(r['domain_from_json'])) if r['domain_from_json'] else (),
                }
        except (sqlite3.DatabaseError, ValueError):
            return m          # a broken ACL table must not become "everything is public"
        with self._acl_lock:
            # Only cache if nothing was written while we were reading. Storing a
            # map built from rows a concurrent write has already superseded would
            # pin the OLD, more permissive answer until the next write.
            if self.generation == seen_generation:
                self._acl_cache = m
        return m

    def declared_access(self, doc_id):
        """The access block a document DECLARES (not the inherited result), for
        the editor's access panel."""
        c = self._conn()
        r = c.execute('SELECT spec_json FROM doc_access WHERE doc_id=?', (doc_id,)).fetchone()
        if not r or not r['spec_json']:
            return None
        try:
            return json.loads(r['spec_json'])
        except ValueError:
            return None

    def admin_list_docs(self, filter_fn=None):
        """All indexed documents (optionally filtered by `filter_fn(doc_id)`) with declared and effective ACLs."""
        c = self._conn()
        acl = self.access_map()
        declared_map = {}
        for r in c.execute('SELECT doc_id, spec_json FROM doc_access'):
            if r['spec_json']:
                try:
                    declared_map[r['doc_id']] = json.loads(r['spec_json'])
                except ValueError:
                    declared_map[r['doc_id']] = None
        out = []
        for r in c.execute('SELECT id, source, rel, title, description, mtime_ns, size FROM doc ORDER BY source, id_lc'):
            did = r['id']
            if filter_fn is not None and not filter_fn(did):
                continue
            eff = acl.get(did)
            eff_out = {
                'read': list(eff['read']) if (eff and eff.get('read') is not None) else None,
                'write': list(eff['write']) if (eff and eff.get('write') is not None) else None,
                'readUsers': list(eff['readUsers']) if (eff and eff.get('readUsers') is not None) else None,
                'writeUsers': list(eff['writeUsers']) if (eff and eff.get('writeUsers') is not None) else None,
                'hidden': bool(eff['hidden']) if eff else False,
                'explicit': bool(eff['explicit']) if eff else False,
                'inheritedFrom': list(eff['inheritedFrom']) if eff else [],
                'domainFrom': list(eff.get('domainFrom') or ()) if eff else [],
            }
            out.append({
                'id': did,
                'source': r['source'],
                'rel': r['rel'],
                'title': r['title'],
                'description': r['description'],
                'size': r['size'],
                'declared': declared_map.get(did),
                'effective': eff_out,
            })
        return out

    def canonical_id(self, doc_id):
        """The id EXACTLY as the index stores it, matched case-insensitively.

        Windows and macOS open files case-insensitively, so `/docs/Docs/Ref/Cfg.md`
        and `/docs/Docs/ref/cfg.md` are the same bytes - but they are different
        dictionary keys, and an ACL looked up under the wrong key comes back
        "unrestricted". Every permission decision goes through this first.
        """
        c = self._conn()
        r = c.execute('SELECT id FROM doc WHERE id=? LIMIT 1', (doc_id,)).fetchone()
        if r:
            return r['id']
        r = c.execute('SELECT id FROM doc WHERE id_lc=? LIMIT 1', (str(doc_id).lower(),)).fetchone()
        return r['id'] if r else None

    def asset_referrers(self, path):
        """Every document that links to one non-document file, by its
        source-relative path ("Docs/features/image.png"). Empty when nothing in
        the library points at it."""
        c = self._conn()
        return [r['doc_id'] for r in
                c.execute('SELECT DISTINCT doc_id FROM doc_asset WHERE path_lc=?', (str(path).lower(),))]

    def section_asset_specs(self, path):
        """Every (doc_id, [spec, ...]) where `path` is referenced inside a restricted
        <!--access start--> section."""
        c = self._conn()
        out = []
        for r in c.execute('SELECT doc_id, specs_json FROM doc_section_asset WHERE path_lc=?', (str(path).lower(),)):
            try:
                raw_list = json.loads(r['specs_json'] or '[]')
            except ValueError:
                raw_list = [None]
            specs = [_row_spec(sp) if sp else webdoc_access.malformed_access() for sp in raw_list]
            out.append((r['doc_id'], specs))
        return out

    def has_guest_readable_doc(self):
        """True when at least one indexed document grants `guest` read access."""
        from webdoc_auth import GUEST_GROUP
        for eff in self.access_map().values():
            r = eff.get('read')
            if r and GUEST_GROUP in r:
                return True
        return False

    def docs_in_folder(self, prefix):
        """Document ids directly inside one folder (no deeper). Used to decide
        whether a non-Markdown asset - an image, an XML report - may be served:
        an asset is exactly as restricted as the most restricted document sitting
        beside it."""
        c = self._conn()
        pre = (prefix.rstrip('/') + '/') if prefix else ''
        out = []
        for r in c.execute('SELECT id FROM doc WHERE id LIKE ?', (pre + '%',)):
            if '/' not in r['id'][len(pre):]:
                out.append(r['id'])
        return out

    def result_key_owner(self):
        """{requirement-or-test id: owning doc id}, cached per index generation.

        Lets the results sidecar be filtered: a stored pass/fail keyed by a test in
        a restricted document must not come back to a reader who cannot open it.
        """
        with self._acl_lock:
            cached = self._owner_cache
            if cached is not None and cached[0] == self.generation:
                return cached[1]
        m = {}
        c = self._conn()
        for r in c.execute('SELECT id, doc_id FROM requirement'):
            m[r['id']] = r['doc_id']
        for r in c.execute('SELECT id, doc_id FROM test'):
            m[r['id']] = r['doc_id']
        with self._acl_lock:
            self._owner_cache = (self.generation, m)
        return m

    def access_groups(self, gate=None):
        """Every group name mentioned by visible documents, so the map legend and
        access panel never leak groups declared exclusively in hidden pages."""
        out = set()
        filtering = bool(gate) and not gate.unrestricted
        for r in self._conn().execute('SELECT doc_id, groups_json FROM doc_access'):
            if filtering and gate.is_hidden(r['doc_id']):
                continue
            try:
                for g in json.loads(r['groups_json'] or '[]'):
                    out.add(g)
            except ValueError:
                continue
        return sorted(out)

    # -- read queries --
    def status(self):
        c = self._conn()
        n = c.execute('SELECT COUNT(*) n FROM doc').fetchone()['n'] if self.state == 'ready' else self.progress['done']
        pct = 100 if self.state == 'ready' else (round(100 * self.progress['done'] / self.progress['total']) if self.progress['total'] else 0)
        return {'state': self.state, 'docs': n, 'pct': pct, 'generation': self.generation,
                'version': self.epoch + ':' + str(self.generation)}

    @staticmethod
    def _fts_query(q):
        terms = re.findall(r'\w+', q or '', re.UNICODE)
        if not terms:
            return None
        return ' '.join('"%s"*' % t for t in terms[:12])

    def search(self, q, limit=50, offset=0, gate=None):
        """Full-text search. With a gate, hidden documents are dropped from the
        result set BEFORE paging, so the caller can never infer their existence
        from a short page or a gap in the ranking."""
        c = self._conn()
        mq = self._fts_query(q)
        if not mq:
            return []
        limit, offset = max(0, int(limit)), max(0, int(offset))
        filtering = bool(gate) and not gate.unrestricted
        # Over-fetch when filtering: rows are dropped after ranking, so ask for
        # enough that a page can still be filled. Capped so a wide query on a huge
        # library cannot be turned into an expensive request.
        want = min(2000, (offset + limit) * 4 + 100) if filtering else limit
        skip = 0 if filtering else offset
        try:
            rows = c.execute(
                """SELECT d.id AS id, d.title AS title,
                          snippet(doc_fts, 2, '[', ']', ' … ', 8) AS snip,
                          bm25(doc_fts, 10.0, 4.0, 2.0, 1.0) AS rank
                   FROM doc_fts JOIN doc d ON d.intid = doc_fts.rowid
                   WHERE doc_fts MATCH ? ORDER BY rank LIMIT ? OFFSET ?""",
                (mq, want, skip)).fetchall()
        except sqlite3.OperationalError:
            return []
        terms_lc = [t.lower() for t in re.findall(r'\w+', q or '', re.UNICODE)[:12]]
        out = []
        for r in rows:
            if filtering:
                vis = gate.visibility(r['id'])
                if vis == webdoc_access.HIDDEN:
                    continue
                if vis == webdoc_access.LOCKED:
                    # Only surface a LOCKED page when the query matched its
                    # public title. Returning it on a heading/description/body
                    # hit would turn /api/index/search into a Boolean oracle.
                    title_words = re.findall(r'\w+', (r['title'] or '').lower(), re.UNICODE)
                    if not terms_lc or not all(any(w.startswith(t) for w in title_words) for t in terms_lc):
                        continue
                    out.append({'id': r['id'], 'title': r['title'], 'snippet': '', 'locked': True})
                    continue
            out.append({'id': r['id'], 'title': r['title'], 'snippet': r['snip']})
        return out[offset:offset + limit] if filtering else out

    def _level(self, path, gate=None):
        """One folder level, with every folder's own PAGE worked out. Shared by
        tree() and folder() so the drawer and the folder page can never disagree
        about which document stands for a folder.

        A folder's page is the first of these that exists and that this reader can
        see: a sibling document with the folder's own path (`how-to.md` beside
        `how-to/`, so the page id IS the folder path), then `index.md` inside the
        folder, then `README.md` inside it (both matched case-insensitively). That
        document stops being listed as an ordinary child: the folder is the way to
        reach it.

        Returns None when the folder holds no document this reader may see - a
        folder of hidden pages does not exist for them, exactly as in the tree.
        """
        c = self._conn()
        filtering = bool(gate) and not gate.unrestricted
        path = (path or '').strip('/')
        prefix = (path + '/') if path else ''
        folders, docs = {}, []
        # LIKE treats _ and % as wildcards; the startswith() test below is the real
        # filter, the LIKE only narrows the scan.
        for r in c.execute('SELECT id, title, description FROM doc WHERE id LIKE ? ORDER BY id_lc', (prefix + '%',)):
            if not r['id'].startswith(prefix):
                continue
            locked = False
            if filtering:
                vis = gate.visibility(r['id'])
                if vis == webdoc_access.HIDDEN:
                    continue
                locked = vis == webdoc_access.LOCKED
            entry = {'id': r['id'], 'title': r['title'],
                     # A locked page shows its title and nothing else, as on the map.
                     'description': '' if locked else (r['description'] or '')}
            if locked:
                entry['locked'] = True
            rest = r['id'][len(prefix):]
            if '/' in rest:
                head, tail = rest.split('/', 1)
                f = folders.setdefault(head, {'name': head, 'path': prefix + head, 'docs': 0, 'inner': {}})
                f['docs'] += 1
                low = tail.lower()
                if low in FOLDER_PAGE_NAMES and low not in f['inner']:
                    f['inner'][low] = entry
            else:
                docs.append(entry)
        if path and not folders and not docs:
            return None
        def named(page, folder_name):
            # An index.md / README.md with no `title` of its own would be called
            # "Index" or "README" - its file name - which says nothing about the
            # folder. Name it after the folder instead.
            if page is not None and page['title'] == fallback_title(page['id']):
                page = dict(page, title=fallback_title(folder_name))
            return page
        by_name = {d['id'][len(prefix):]: d for d in docs}
        claimed = set()
        out_folders = []
        for name in sorted(folders, key=str.lower):
            f = folders[name]
            page = by_name.get(name) or next((f['inner'][n] for n in FOLDER_PAGE_NAMES if n in f['inner']), None)
            if page is not None and page['id'] == f['path']:
                claimed.add(page['id'])       # the sibling file now lives in the folder's row
            out_folders.append({'name': name, 'path': f['path'], 'docs': f['docs'], 'page': named(page, name)})
        # This folder's OWN page, when it is an index/README inside it - unless a
        # sibling file outranks it, in which case that inner file is just a page.
        own = None
        if path:
            sib = c.execute('SELECT id, title, description FROM doc WHERE id=?', (path,)).fetchone()
            sib_vis = sib is not None and not (filtering and gate.visibility(sib['id']) == webdoc_access.HIDDEN)
            if sib_vis:
                locked = filtering and gate.visibility(sib['id']) == webdoc_access.LOCKED
                own = {'id': sib['id'], 'title': sib['title'], 'description': '' if locked else (sib['description'] or '')}
                if locked:
                    own['locked'] = True
            else:
                lows = {d['id'][len(prefix):].lower(): d for d in docs}
                own = next((lows[n] for n in FOLDER_PAGE_NAMES if n in lows), None)
                if own is not None:
                    claimed.add(own['id'])
                    own = named(own, path.rsplit('/', 1)[-1])
        return {'path': path, 'page': own, 'folders': out_folders,
                'docs': [d for d in docs if d['id'] not in claimed]}

    def tree(self, path, gate=None):
        """Children of one folder path ('' or 'Source' or 'Source/sub'): immediate
        sub-folders + docs. Lets the client render the tree lazily, one level at a time.
        Hidden documents are omitted entirely, and a folder that contains nothing but
        hidden documents does not appear either.

        `pages` maps a child folder's name to the document that is its page (see
        _level); that document is not repeated in `docs`."""
        level = self._level(path, gate) or {'folders': [], 'docs': []}
        pages = {}
        for f in level['folders']:
            if f['page']:
                p = {'id': f['page']['id'], 'title': f['page']['title']}
                if f['page'].get('locked'):
                    p['locked'] = True
                pages[f['name']] = p
        docs = [{k: v for k, v in d.items() if k != 'description'} for d in level['docs']]
        return {'folders': [f['name'] for f in level['folders']], 'docs': docs, 'pages': pages}

    def folder(self, path, gate=None):
        """Everything a folder's page needs: its own page document (or None, for a
        folder WebDocs generates a page for), its sub-folders with their page and
        document count, and its documents with their descriptions. None when the
        folder does not exist for this reader - the caller answers 404, the same as
        for a missing document, so a folder of hidden pages cannot be detected."""
        path = (path or '').strip('/')
        if not path:
            return None
        level = self._level(path, gate)
        if level is None:
            return None
        name = path.rsplit('/', 1)[-1]
        own = level['page']
        return {
            'path': path,
            'name': name,
            # A locked page's title is public (it is on the map), so it still names the folder.
            'title': own['title'] if own else fallback_title(name),
            'page': own,
            'folders': [{'name': f['name'], 'path': f['path'], 'docs': f['docs'],
                         'title': f['page']['title'] if f['page'] else fallback_title(f['name']),
                         'description': f['page']['description'] if f['page'] else '',
                         'page': f['page']['id'] if f['page'] else None}
                        for f in level['folders']],
            'docs': level['docs'],
        }

    def resolve(self, base, paths, gate=None):
        """Resolve in-body link targets to doc ids against the FULL index (the client
        no longer holds every id under lazy boot). Mirrors doclinks.resolveDocId:
        relative-to-base, then as-is, then last-path-segment fallback; case-insensitive.
        A target the caller may not even know exists resolves to None, so a link to a
        hidden document renders as an ordinary dangling link."""
        c = self._conn()
        out = {}
        filtering = bool(gate) and not gate.unrestricted
        for p in paths:
            hit = self._resolve_one(c, base, p)
            if hit and filtering and gate.is_hidden(hit):
                hit = None
            out[p] = hit
        return out

    def _resolve_one(self, c, base, path):
        if not path:
            return None

        def hit(cand):
            if not cand:
                return None
            r = c.execute('SELECT id FROM doc WHERE id=? LIMIT 1', (cand,)).fetchone()
            if r:
                return r['id']
            r = c.execute('SELECT id FROM doc WHERE id_lc=? LIMIT 1', (cand.lower(),)).fetchone()
            return r['id'] if r else None
        if base:
            h = hit(join_doc_path(base, path))
            if h:
                return h
        h = hit(path)
        if h:
            return h
        lower = re.sub(r'^\.?/', '', path).lower()
        r = c.execute("SELECT id FROM doc WHERE instr(id_lc,'/')>0 AND substr(id_lc, instr(id_lc,'/')+1)=? LIMIT 1",
                      (lower,)).fetchone()
        return r['id'] if r else None

    def graph(self, gate=None):
        """Whole-graph payload for the map: nodes once + integer-indexed edges (assumes/
        next resolved, requirement-trace doc edges, page links + external URLs).

        With a gate: a HIDDEN document is omitted along with every edge that touches
        it, so it leaves no trace on the map. A LOCKED document is kept - the map is
        exactly where a reader is meant to see that a page exists and is restricted -
        but only its id and title travel; its description is withheld, it carries a
        `locked` flag, and each node reports the groups that could open it.
        """
        c = self._conn()
        filtering = bool(gate) and not gate.unrestricted
        acl = self.access_map()
        group_idx = {}
        group_names = []

        def gi(name):
            i = group_idx.get(name)
            if i is None:
                i = len(group_names)
                group_idx[name] = i
                group_names.append(name)
            return i
        idx = {}
        nodes = []
        for r in c.execute('SELECT id,title,description,source FROM doc ORDER BY id'):
            locked = False
            if filtering:
                vis = gate.visibility(r['id'])
                if vis == webdoc_access.HIDDEN:
                    continue
                locked = vis == webdoc_access.LOCKED
            eff = acl.get(r['id'])
            # [id, title, description, flags, groupIdx[]] - fields 3 and 4 are
            # appended, so an older client reading only [0..2] still works.
            flags = 1 if locked else 0
            if eff and eff.get('explicit'):
                flags |= 2                      # declares its own ACL (vs inherited)
            groups = [gi(g) for g in (eff.get('read') or ())] if eff else []
            nodes.append([r['id'], r['title'], '' if locked else (r['description'] or ''), flags, groups])
            idx[r['id']] = len(nodes) - 1
        # Ids that exist but were withheld. An edge touching one is dropped whole
        # rather than emitted with a -1 endpoint: even "this page links to something
        # you cannot see" is information a hidden page should not give away.
        withheld = set()
        if filtering:
            for r in c.execute('SELECT id FROM doc'):
                if r['id'] not in idx:
                    withheld.add(r['id'])
        ext_idx = {}
        ext = []

        def ni(i):
            return idx.get(i, -1)
        edges = []            # [fromIdx, toIdx, type]  type: 0 prereq,1 recnext
        for r in c.execute('SELECT from_id, kind, to_raw FROM meta_edge'):
            if r['from_id'] in withheld or r['to_raw'] in withheld:
                continue
            f = ni(r['from_id'])
            t = ni(r['to_raw'])
            if f < 0:
                continue
            if r['kind'] == 'assumes':      # assumes P on D -> prereq edge P -> D
                edges.append([t, f, 0])
            else:                           # next S on D -> recnext edge D -> S
                edges.append([f, t, 1])
        traces = []
        seen_tr = set()
        for r in c.execute('SELECT DISTINCT src_doc, dst_doc FROM req_trace_edge'):
            if r['src_doc'] in withheld or r['dst_doc'] in withheld:
                continue
            if r['src_doc'] == r['dst_doc']:
                continue
            key = r['src_doc'] + ' ' + r['dst_doc']
            if key in seen_tr:
                continue
            seen_tr.add(key)
            traces.append([ni(r['src_doc']), ni(r['dst_doc'])])
        # Exclude page-link pairs already shown as prereq/recnext/trace, and de-dupe
        # directed links - matching doclinks.js so the map is identical.
        def pk(a, b):
            return (a + '\x00' + b) if a < b else (b + '\x00' + a)
        exclude = set()
        for r in c.execute('SELECT from_id, to_raw FROM meta_edge'):
            exclude.add(pk(r['from_id'], r['to_raw']))
        for r in c.execute('SELECT src_doc, dst_doc FROM req_trace_edge'):
            exclude.add(pk(r['src_doc'], r['dst_doc']))
        plinks = []           # [fromIdx, toIdx or -1, extIndex or -1]
        seen_pl = set()
        for r in c.execute('SELECT from_id, to_id, ext_url FROM doc_link_edge'):
            if r['from_id'] in withheld or (r['to_id'] and r['to_id'] in withheld):
                continue        # never hint that a withheld page is linked from here
            f = ni(r['from_id'])
            if f < 0:
                continue
            if r['to_id']:
                if r['from_id'] == r['to_id'] or pk(r['from_id'], r['to_id']) in exclude:
                    continue
                dk = r['from_id'] + ' ' + r['to_id']
                if dk in seen_pl:
                    continue
                seen_pl.add(dk)
                plinks.append([f, ni(r['to_id']), -1])
            elif r['ext_url']:
                dk = r['from_id'] + ' ext:' + r['ext_url']
                if dk in seen_pl:
                    continue
                seen_pl.add(dk)
                ei = ext_idx.get(r['ext_url'])
                if ei is None:
                    ei = len(ext)
                    ext_idx[r['ext_url']] = ei
                    ext.append(r['ext_url'])
                plinks.append([f, -1, ei])
        return {'nodes': nodes, 'edges': edges, 'traces': [t for t in traces if t[0] >= 0 and t[1] >= 0],
                'pageLinks': plinks, 'externals': ext, 'groups': group_names}

    def coverage(self, gate=None):
        """Requirements + tests with resolved trace-from / verified-by / verifies,
        mirroring the client's requirementList()/testList() for the coverage view.

        Gated by DOCUMENT read rights, not merely by visibility: a requirement row
        carries its description, so a locked page's requirements are withheld the
        same way its body is."""
        c = self._conn()
        filtering = bool(gate) and not gate.unrestricted
        readable = (lambda doc_id: True) if not filtering else gate.can_read
        reqs = {}
        for r in c.execute('SELECT id,doc_id,component,grp,no,description FROM requirement'):
            if not readable(r['doc_id']):
                continue
            reqs[r['id']] = {'id': r['id'], 'docId': r['doc_id'], 'component': r['component'],
                             'group': r['grp'], 'no': r['no'], 'description': r['description'] or '',
                             'traceTo': [], 'traceFrom': [], 'verifiedBy': []}
        # Only reference ids that survived the filter above: a trace-to pointing
        # at a requirement in a restricted document would name it, and the id
        # carries its component and group.
        for r in c.execute('SELECT src_req,dst_req FROM req_trace_edge'):
            if r['src_req'] in reqs and r['dst_req'] in reqs:
                reqs[r['src_req']]['traceTo'].append(r['dst_req'])
                reqs[r['dst_req']]['traceFrom'].append(r['src_req'])
        verified = list(c.execute('SELECT req_id,test_id FROM req_verified_by'))
        tests = {}
        for r in c.execute('SELECT id,doc_id,component,key,name,steps_json FROM test'):
            if not readable(r['doc_id']):
                continue
            try:
                steps = json.loads(r['steps_json'] or '[]')
            except Exception:
                steps = []
            tests[r['id']] = {'id': r['id'], 'docId': r['doc_id'], 'component': r['component'],
                              'key': r['key'], 'name': r['name'] or '', 'steps': steps, 'verifies': []}
        for r in verified:
            if r['req_id'] in reqs and r['test_id'] in tests:
                reqs[r['req_id']]['verifiedBy'].append(r['test_id'])
                tests[r['test_id']]['verifies'].append(r['req_id'])
        return {'requirements': sorted(reqs.values(), key=lambda x: x['id']),
                'tests': sorted(tests.values(), key=lambda x: x['id'])}
