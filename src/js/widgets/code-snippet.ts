// Built-in `code-snippet` and `bundle` widgets for view-only stored scripts
// and downloadable AI skill / folder bundles.
//
// Security invariants:
//   * Scripts are fetched strictly from JSON `/api/snippets/file` (never
//     executed, never inserted with innerHTML, never served from /docs/).
//   * Rendering populates `<pre><code>` purely via `textContent` and runs
//     WebDocs' DOM-only `highlightWithin()` tokenizer.
//   * Downloads point exclusively to `/api/assets/<src>/<rel>?download=1`
//     (forced `text/plain` + `nosniff` + `Content-Disposition: attachment`)
//     or `/api/bundles/download?path=<source>/<folder>` (`application/zip`).
import { registerWidget } from './registry.js';
import type { WidgetContext } from './registry.js';
import { highlightWithin } from '../highlighter.js';
import { onAuthChange } from '../auth.js';
import { projectFetch, projectUrl } from '../project.js';

export interface SnippetResponse {
  path: string;
  filename: string;
  extension: string;
  language: string;
  size: number;
  sha256: string;
  totalLines: number;
  startLine: number;
  endLine: number;
  downloadUrl: string;
  content: string;
}

/**
 * Resolve a relative (`./scripts/run.py`, `../shared/a.sh`), `/docs/...`, or
 * source-qualified (`Skills/my-skill/scripts/run.py`) asset path against the
 * current document ID, rejecting traversal, dot-segments, and hostile chars.
 */
export function resolveSnippetPath(rawSrc: string, docId: string): string {
  const raw = String(rawSrc || '').trim();
  if (!raw) throw new Error('A script/file `src` path is required');
  if (/^[a-z][a-z0-9+.-]*:/i.test(raw) || raw.startsWith('//')) {
    throw new Error('External URLs are not allowed in code-snippet `src`');
  }
  if (/[\\?#\u0000-\u001f]/.test(raw)) {
    throw new Error('Invalid characters in code-snippet `src`');
  }
  let joined: string;
  if (raw.startsWith('/docs/')) {
    joined = raw.slice('/docs/'.length);
  } else if (raw.startsWith('./') || raw.startsWith('../')) {
    const cleanDoc = String(docId || '').replace(/^\/+|\/+$/g, '');
    const docDir = cleanDoc.includes('/') ? cleanDoc.slice(0, cleanDoc.lastIndexOf('/')) : cleanDoc;
    joined = (docDir ? docDir + '/' : '') + raw;
  } else if (raw.startsWith('/')) {
    throw new Error('Use a relative path or `<source>/<path>` for code-snippet `src`');
  } else {
    // Allow either `<source>/<rel>` or sibling relative file `scripts/foo.py`.
    const cleanDoc = String(docId || '').replace(/^\/+|\/+$/g, '');
    const docSrc = cleanDoc.split('/', 1)[0] || '';
    const firstSeg = raw.split('/', 1)[0] || '';
    if (docSrc && firstSeg !== docSrc && !raw.includes('/')) {
      const docDir = cleanDoc.includes('/') ? cleanDoc.slice(0, cleanDoc.lastIndexOf('/')) : cleanDoc;
      joined = (docDir ? docDir + '/' : '') + raw;
    } else if (docSrc && firstSeg !== docSrc && cleanDoc.includes('/')) {
      // Heuristic: if first segment looks like a subfolder (e.g. `scripts/foo.py`),
      // resolve relative to the document's folder unless caller already prefixed source.
      const docDir = cleanDoc.slice(0, cleanDoc.lastIndexOf('/'));
      joined = docDir + '/' + raw;
    } else {
      joined = raw;
    }
  }
  const parts: string[] = [];
  for (const seg of joined.split('/')) {
    if (!seg || seg === '.') continue;
    if (seg === '..') {
      if (parts.length <= 1) throw new Error('Snippet path cannot traverse outside its source');
      parts.pop();
      continue;
    }
    if (seg.startsWith('.')) throw new Error('Hidden dotfiles are not allowed in code-snippet `src`');
    parts.push(seg);
  }
  if (parts.length < 2) throw new Error('Snippet path must be `<source>/<relative-path>`');
  return parts.join('/');
}

/** Resolve an optional folder path for the `bundle` widget (defaults to current doc's folder). */
export function resolveBundleFolder(rawPath: string | undefined, docId: string): string {
  const cleanDoc = String(docId || '').replace(/^\/+|\/+$/g, '');
  const docFolder = cleanDoc.includes('/') ? cleanDoc.slice(0, cleanDoc.lastIndexOf('/')) : cleanDoc;
  const raw = String(rawPath || '').trim();
  if (!raw || raw === '.' || raw === './') {
    if (!docFolder) throw new Error('Bundle folder path is required');
    return docFolder;
  }
  if (/^[a-z][a-z0-9+.-]*:/i.test(raw) || raw.startsWith('//') || /[\\?#\u0000-\u001f]/.test(raw)) {
    throw new Error('Invalid bundle folder path');
  }
  let joined = raw.replace(/^\/docs\//, '');
  if (joined.startsWith('./') || joined.startsWith('../')) {
    joined = (docFolder ? docFolder + '/' : '') + joined;
  } else if (joined.startsWith('/')) {
    throw new Error('Bundle path must be relative or `<source>/<folder>`');
  }
  const parts: string[] = [];
  for (const seg of joined.split('/')) {
    if (!seg || seg === '.') continue;
    if (seg === '..') {
      if (parts.length <= 1) throw new Error('Bundle path cannot traverse outside its source');
      parts.pop();
      continue;
    }
    if (seg.startsWith('.')) throw new Error('Hidden dotfiles are not allowed in bundle path');
    parts.push(seg);
  }
  if (!parts.length) throw new Error('Bundle folder path is required');
  return parts.join('/');
}

function buildLineNumbers(startLine: number, count: number): string {
  if (count <= 0) return '';
  const nums: string[] = [];
  for (let i = 0; i < count; i++) nums.push(String(startLine + i));
  return nums.join('\n');
}

function formatBytes(n: number): string {
  if (n < 1024) return n + ' B';
  if (n < 1024 * 1024) return (n / 1024).toFixed(1) + ' KiB';
  return (n / (1024 * 1024)).toFixed(2) + ' MiB';
}

registerWidget({
  name: 'code-snippet',
  displayName: 'Code snippet',
  icon: '</>',
  description: 'Display a stored script or source file as a read-only highlighted snippet with Copy and Download.',
  editor: {
    fields: [
      { name: 'src', label: 'Script or file path', type: 'text', default: '', required: true, hint: 'Relative path like ./scripts/validate.py or <source>/<path>' },
      { name: 'title', label: 'Title (optional)', type: 'text', default: '', hint: 'Defaults to the filename' },
      { name: 'language', label: 'Language override (optional)', type: 'text', default: '', hint: 'Auto-detected from extension when empty' },
      { name: 'lines', label: 'Line range (optional)', type: 'text', default: '', hint: 'e.g. 1-60 or 25' },
      { name: 'collapsed', label: 'Start collapsed', type: 'boolean', default: false },
    ],
  },
  render(ctx: WidgetContext) {
    const resolved = resolveSnippetPath(String(ctx.options.src || ''), ctx.docId);
    const titleText = String(ctx.options.title || '').trim() || resolved.split('/').pop() || resolved;
    const collapsed = Boolean(ctx.options.collapsed);

    const card = document.createElement('section');
    card.className = 'wd-snippet';
    card.dataset.snippetPath = resolved;

    const header = document.createElement('div');
    header.className = 'wd-snippet-head';

    const meta = document.createElement('div');
    meta.className = 'wd-snippet-meta';
    const titleEl = document.createElement('strong');
    titleEl.className = 'wd-snippet-title';
    titleEl.textContent = titleText;
    const badgeEl = document.createElement('span');
    badgeEl.className = 'wd-snippet-badge';
    badgeEl.textContent = 'loading…';
    meta.append(titleEl, badgeEl);

    const actions = document.createElement('div');
    actions.className = 'wd-snippet-actions';
    const copyBtn = document.createElement('button');
    copyBtn.type = 'button';
    copyBtn.className = 'wd-snippet-btn';
    copyBtn.textContent = 'Copy';
    copyBtn.disabled = true;

    const dlLink = document.createElement('a');
    dlLink.className = 'wd-snippet-btn';
    dlLink.textContent = 'Download';
    const encodedPath = resolved.split('/').map(encodeURIComponent).join('/');
    dlLink.href = projectUrl('/api/assets/' + encodedPath + '?download=1');
    dlLink.setAttribute('download', resolved.split('/').pop() || 'script.txt');
    actions.append(copyBtn, dlLink);

    header.append(meta, actions);

    const status = document.createElement('p');
    status.className = 'wd-snippet-status';
    status.setAttribute('role', 'status');
    status.textContent = 'Loading snippet…';

    const frame = document.createElement('div');
    frame.className = 'wd-snippet-frame';
    frame.hidden = true;

    const gutter = document.createElement('span');
    gutter.className = 'wd-snippet-gutter';
    gutter.setAttribute('aria-hidden', 'true');

    const pre = document.createElement('pre');
    pre.className = 'wd-snippet-pre';
    const code = document.createElement('code');
    pre.append(code);
    frame.append(gutter, pre);

    if (collapsed) {
      const det = document.createElement('details');
      det.className = 'wd-snippet-details';
      const sum = document.createElement('summary');
      sum.className = 'wd-snippet-summary';
      sum.textContent = 'Show code';
      det.append(sum, status, frame);
      card.append(header, det, ctx.content);
    } else {
      card.append(header, status, frame, ctx.content);
    }

    return card;
  },
  mount(ctx: WidgetContext) {
    const card = ctx.host.querySelector<HTMLElement>(':scope > .wd-snippet');
    if (!card) return;
    const resolved = card.dataset.snippetPath || resolveSnippetPath(String(ctx.options.src || ''), ctx.docId);
    const badgeEl = card.querySelector<HTMLElement>('.wd-snippet-badge')!;
    const status = card.querySelector<HTMLElement>('.wd-snippet-status')!;
    const frame = card.querySelector<HTMLElement>('.wd-snippet-frame')!;
    const gutter = card.querySelector<HTMLElement>('.wd-snippet-gutter')!;
    const pre = card.querySelector<HTMLElement>('.wd-snippet-pre')!;
    const code = pre.querySelector<HTMLElement>('code')!;
    const copyBtn = card.querySelector<HTMLButtonElement>('button.wd-snippet-btn')!;
    const dlLink = card.querySelector<HTMLAnchorElement>('a.wd-snippet-btn')!;
    const langOverride = String(ctx.options.language || '').trim().toLowerCase().replace(/[^a-z0-9_+.#-]/g, '');
    const lineSpec = String(ctx.options.lines || '').trim();

    let latestContent = '';
    let active: AbortController | undefined;
    let copyTimer: ReturnType<typeof setTimeout> | undefined;

    const onCopy = () => {
      if (!latestContent) return;
      const done = () => {
        copyBtn.textContent = 'Copied';
        clearTimeout(copyTimer);
        copyTimer = setTimeout(() => { copyBtn.textContent = 'Copy'; }, 1800);
      };
      if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
        navigator.clipboard.writeText(latestContent).then(done).catch(() => {});
      }
    };
    copyBtn.addEventListener('click', onCopy);

    const load = ctx.guard(async () => {
      active?.abort();
      const req = new AbortController();
      active = req;
      status.hidden = false;
      status.textContent = 'Loading snippet…';
      frame.hidden = true;
      copyBtn.disabled = true;
      try {
        const params = new URLSearchParams({ src: resolved });
        if (lineSpec) params.set('lines', lineSpec);
        const res = await projectFetch('/api/snippets/file?' + params.toString(), {
          credentials: 'same-origin',
          cache: 'no-store',
          redirect: 'error',
          signal: req.signal,
        });
        if (req.signal.aborted || ctx.signal.aborted) return;
        if (!res.ok) {
          let errMsg = 'Snippet unavailable (' + res.status + ')';
          try {
            const body = await res.json();
            if (body && typeof body.error === 'string' && body.error) errMsg = body.error;
          } catch { /* ignore */ }
          latestContent = '';
          badgeEl.textContent = 'unavailable';
          status.textContent = errMsg;
          return;
        }
        const data = await res.json() as SnippetResponse;
        if (req.signal.aborted || ctx.signal.aborted) return;
        latestContent = data.content || '';
        const lang = langOverride || data.language || 'text';
        const shownLines = data.content ? data.content.split('\n').length : 0;
        const rangeLabel = (data.startLine > 1 || data.endLine < data.totalLines)
          ? `L${data.startLine}-${data.endLine} / ${data.totalLines}`
          : `${data.totalLines} lines`;
        badgeEl.textContent = `${lang} · ${rangeLabel} · ${formatBytes(data.size)}`;

        dlLink.href = projectUrl(data.downloadUrl);
        dlLink.setAttribute('download', data.filename || 'script.txt');

        gutter.textContent = buildLineNumbers(data.startLine || 1, shownLines);
        code.className = lang && lang !== 'text' ? 'language-' + lang : '';
        delete code.dataset.hl;
        code.textContent = latestContent;
        highlightWithin(frame);

        status.hidden = true;
        frame.hidden = false;
        copyBtn.disabled = !latestContent;
      } catch (err) {
        if (req.signal.aborted || ctx.signal.aborted) return;
        latestContent = '';
        badgeEl.textContent = 'error';
        status.textContent = err instanceof Error ? err.message : 'Could not load snippet';
      }
    });

    const unsub = onAuthChange(() => {
      latestContent = '';
      code.textContent = '';
      gutter.textContent = '';
      frame.hidden = true;
      copyBtn.disabled = true;
      load();
    });

    ctx.signal.addEventListener('abort', () => {
      active?.abort();
      clearTimeout(copyTimer);
      copyBtn.removeEventListener('click', onCopy);
      unsub();
    }, { once: true });

    load();
  },
});

registerWidget({
  name: 'bundle',
  displayName: 'Bundle download',
  icon: '⤓',
  description: 'Offer an ACL-filtered .zip download of a skill or documentation folder (docs + scripts + assets).',
  editor: {
    fields: [
      { name: 'path', label: 'Folder path (optional)', type: 'text', default: '', hint: 'Defaults to this page\'s folder (ideal for SKILL.md)' },
      { name: 'title', label: 'Button label', type: 'text', default: 'Download bundle (.zip)' },
      { name: 'description', label: 'Summary text (optional)', type: 'text', default: '' },
    ],
  },
  render(ctx: WidgetContext) {
    const folder = resolveBundleFolder(
      typeof ctx.options.path === 'string' ? ctx.options.path : undefined,
      ctx.docId,
    );
    const label = String(ctx.options.title || '').trim() || 'Download bundle (.zip)';
    const desc = String(ctx.options.description || '').trim();
    const box = document.createElement('aside');
    box.className = 'wd-bundle';

    const info = document.createElement('div');
    info.className = 'wd-bundle-info';
    const pathEl = document.createElement('code');
    pathEl.className = 'wd-bundle-path';
    pathEl.textContent = folder;
    info.append(pathEl);
    if (desc) {
      const p = document.createElement('span');
      p.className = 'wd-bundle-desc';
      p.textContent = desc;
      info.append(p);
    }

    const link = document.createElement('a');
    link.className = 'btn wd-bundle-btn';
    link.href = projectUrl('/api/bundles/download?path=' + encodeURIComponent(folder));
    link.setAttribute('download', (folder.split('/').pop() || 'bundle') + '.zip');
    link.textContent = label;

    box.append(info, link);
    if (ctx.content.childNodes.length) box.append(ctx.content);
    return box;
  },
});
