import { describe, it, expect, vi, afterEach } from 'vitest';
import { resolveSnippetPath, resolveBundleFolder } from '../../src/js/widgets/code-snippet.js';
import { preprocessWidgets, renderWidgets } from '../../src/js/widgets.js';
import { renderMarkdown } from '../../src/js/commonmark.js';
import { sanitizeToFragment } from '../../src/js/sanitize.js';

describe('code-snippet path resolution', () => {
  it('resolves relative, /docs/, and source-qualified snippet paths cleanly', () => {
    expect(resolveSnippetPath('./scripts/audit.py', 'Skills/mesh-audit/SKILL'))
      .toBe('Skills/mesh-audit/scripts/audit.py');
    expect(resolveSnippetPath('../shared/helper.sh', 'Skills/mesh-audit/SKILL'))
      .toBe('Skills/shared/helper.sh');
    expect(resolveSnippetPath('/docs/Skills/mesh-audit/scripts/audit.py', 'Skills/mesh-audit/SKILL'))
      .toBe('Skills/mesh-audit/scripts/audit.py');
    expect(resolveSnippetPath('Skills/mesh-audit/scripts/audit.py', 'Skills/mesh-audit/SKILL'))
      .toBe('Skills/mesh-audit/scripts/audit.py');
    expect(resolveSnippetPath('scripts/audit.py', 'Skills/mesh-audit/SKILL'))
      .toBe('Skills/mesh-audit/scripts/audit.py');
  });

  it('rejects traversal, external URLs, dotfiles, and hostile characters', () => {
    expect(() => resolveSnippetPath('../../../etc/passwd', 'Skills/mesh-audit/SKILL')).toThrow();
    expect(() => resolveSnippetPath('https://evil.example/a.js', 'Skills/mesh-audit/SKILL')).toThrow();
    expect(() => resolveSnippetPath('./.env', 'Skills/mesh-audit/SKILL')).toThrow();
    expect(() => resolveSnippetPath('./scripts/a.py?x=1', 'Skills/mesh-audit/SKILL')).toThrow();
  });

  it('resolves bundle folders defaulting to the current document folder', () => {
    expect(resolveBundleFolder(undefined, 'Skills/mesh-audit/SKILL')).toBe('Skills/mesh-audit');
    expect(resolveBundleFolder('.', 'Skills/mesh-audit/SKILL')).toBe('Skills/mesh-audit');
    expect(resolveBundleFolder('./scripts', 'Skills/mesh-audit/SKILL')).toBe('Skills/mesh-audit/scripts');
    expect(() => resolveBundleFolder('../../../escape', 'Skills/mesh-audit/SKILL')).toThrow();
  });
});

describe('code-snippet and bundle widgets', () => {
  const origFetch = globalThis.fetch;

  afterEach(() => {
    globalThis.fetch = origFetch;
    document.body.innerHTML = '';
  });

  it('renders hostile script/HTML content strictly as escaped highlighted text with a safe download link', async () => {
    const hostileCode = "const html = '<script>alert(1)</script>';\nconsole.log(html);";
    globalThis.fetch = vi.fn(async () => new Response(JSON.stringify({
      path: 'Skills/mesh-audit/scripts/demo.js',
      filename: 'demo.js',
      extension: '.js',
      language: 'javascript',
      size: hostileCode.length,
      sha256: 'a'.repeat(64),
      totalLines: 2,
      startLine: 1,
      endLine: 2,
      downloadUrl: '/api/assets/Skills/mesh-audit/scripts/demo.js?download=1',
      content: hostileCode,
    }), { status: 200, headers: { 'Content-Type': 'application/json' } })) as typeof fetch;

    const md = [
      '<!--meta start {"widget": "code-snippet", "src": "./scripts/demo.js", "title": "Demo JS"}-->',
      '<!--meta end {"widget": "code-snippet"}-->',
      '',
      '<!--meta start {"widget": "bundle", "title": "Download Skill (.zip)"}-->',
      '<!--meta end {"widget": "bundle"}-->',
    ].join('\n');

    const root = document.createElement('article');
    root.className = 'doc';
    root.append(sanitizeToFragment(renderMarkdown(preprocessWidgets(md))));
    document.body.append(root);

    const teardowns: (() => void)[] = [];
    renderWidgets(root, {
      docId: 'Skills/mesh-audit/SKILL',
      path: '0',
      depth: 0,
      renderContent: (m) => {
        const d = document.createElement('div');
        d.append(sanitizeToFragment(renderMarkdown(m)));
        return d;
      },
      register: (_h, fn) => teardowns.push(fn),
      teardown: () => {},
    });

    await new Promise(r => setTimeout(r, 30));

    // Zero <script> tags injected into DOM!
    expect(root.querySelector('script')).toBeNull();
    const code = root.querySelector('.wd-snippet-pre > code')!;
    expect(code.textContent).toBe(hostileCode);
    expect(root.querySelector('.wd-snippet-gutter')!.textContent).toBe('1\n2');
    const dl = root.querySelector<HTMLAnchorElement>('a.wd-snippet-btn')!;
    expect(dl.getAttribute('href')).toBe('/api/assets/Skills/mesh-audit/scripts/demo.js?download=1');
    expect(dl.getAttribute('download')).toBe('demo.js');

    const bundleBtn = root.querySelector<HTMLAnchorElement>('a.wd-bundle-btn')!;
    expect(bundleBtn.getAttribute('href')).toBe('/api/bundles/download?path=Skills%2Fmesh-audit');
    expect(bundleBtn.textContent).toBe('Download Skill (.zip)');

    teardowns.forEach(fn => fn());
  });
});
