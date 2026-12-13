import { describe, it, expect, vi, afterEach } from 'vitest';
import { resolveSnippetPath, resolveBundleFolder } from '../../src/js/widgets/code-snippet.js';
import { preprocessWidgets, renderWidgets } from '../../src/js/widgets.js';
import { renderContent, teardownMounted } from '../../src/js/reader.js';
import { setActiveProject } from '../../src/js/project.js';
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
    setActiveProject(null);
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

  it('keeps /api/assets, /api/bundles/download, relative .svg, and widget links live through full reader resolveLinks()', async () => {
    setActiveProject('ai-skills');
    globalThis.fetch = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.startsWith('/api/snippets/file')) {
        return new Response(JSON.stringify({
          path: 'ai-skills/skill/scripts/ortho_qa.py',
          filename: 'ortho_qa.py',
          extension: '.py',
          language: 'python',
          size: 16,
          sha256: 'b'.repeat(64),
          totalLines: 1,
          startLine: 1,
          endLine: 1,
          downloadUrl: '/api/assets/ai-skills/skill/scripts/ortho_qa.py?download=1',
          content: 'print("ready")\n',
        }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      }
      if (url.startsWith('/api/index/resolve')) {
        return new Response(JSON.stringify({ resolved: {} }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      return new Response('{}', { status: 404 });
    }) as typeof fetch;

    const md = [
      '- [Download script](/api/assets/ai-skills/skill/scripts/ortho_qa.py?download=1)',
      '- [Download zip](/api/bundles/download?path=ai-skills/skill)',
      '- [Diagram](diagram.svg)',
      '- [Missing page](does-not-exist)',
      '',
      '<!--meta start {"widget": "code-snippet", "src": "./ortho_qa.py"}-->',
      '<!--meta end {"widget": "code-snippet"}-->',
      '',
      '<!--meta start {"widget": "bundle", "title": "Zip Bundle"}-->',
      '<!--meta end {"widget": "bundle"}-->',
    ].join('\n');

    const rendered = renderContent(md, 'ai-skills/skill/scripts/index', 'page', 0, true);
    document.body.append(rendered);
    await new Promise(r => setTimeout(r, 40));

    const links = [...rendered.querySelectorAll<HTMLAnchorElement>('a')];
    const byText = new Map(links.map(a => [a.textContent?.trim() || '', a]));

    const dlScript = byText.get('Download script')!;
    expect(dlScript.classList.contains('doc-link-broken')).toBe(false);
    expect(dlScript.getAttribute('href')).toBe('/api/assets/ai-skills/skill/scripts/ortho_qa.py?download=1&project=ai-skills');
    expect(dlScript.hasAttribute('download')).toBe(true);

    const dlZip = byText.get('Download zip')!;
    expect(dlZip.classList.contains('doc-link-broken')).toBe(false);
    expect(dlZip.getAttribute('href')).toBe('/api/bundles/download?path=ai-skills%2Fskill&project=ai-skills');
    expect(dlZip.hasAttribute('download')).toBe(true);

    const diagram = byText.get('Diagram')!;
    expect(diagram.classList.contains('doc-link-broken')).toBe(false);
    expect(diagram.getAttribute('href')).toBe('/docs/ai-skills/skill/scripts/diagram.svg');

    const missing = byText.get('Missing page')!;
    expect(missing.classList.contains('doc-link-broken')).toBe(true);
    expect(missing.getAttribute('href')).toBe('#');

    const widgetDl = rendered.querySelector<HTMLAnchorElement>('.wd-snippet a.wd-snippet-btn')!;
    expect(widgetDl.classList.contains('doc-link-broken')).toBe(false);
    expect(widgetDl.getAttribute('href')).toBe('/api/assets/ai-skills/skill/scripts/ortho_qa.py?download=1&project=ai-skills');

    const widgetBundle = rendered.querySelector<HTMLAnchorElement>('.wd-bundle a.wd-bundle-btn')!;
    expect(widgetBundle.classList.contains('doc-link-broken')).toBe(false);
    expect(widgetBundle.getAttribute('href')).toBe('/api/bundles/download?path=ai-skills%2Fskill%2Fscripts&project=ai-skills');

    teardownMounted(rendered);
  });
});
