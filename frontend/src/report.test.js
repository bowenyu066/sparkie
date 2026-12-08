import test from 'node:test';
import assert from 'node:assert/strict';

/* A DOM shim small enough to read, large enough to run report.js: the module only ever builds
   nodes and reads them back. Ported from the old workspace page's tests when the meeting board
   took over showing reports. */
/* A DOM shim small enough to read, large enough to run workspace.js: the module
   only ever builds nodes and reads them back, so this covers the whole surface. */
const VOID = new Set(['img', 'hr', 'br', 'input', 'embed']);

class TextNode { constructor(value) { this.nodeType = 3; this.text = String(value); } }

class Element {
  constructor(tag) {
    this.tag = tag; this.tagName = tag.toUpperCase(); this.nodeType = 1;
    this.childNodes = []; this.dataset = {}; this.attrs = {};
    this.className = ''; this.parentNode = null;
    const self = this;
    this.classList = {
      set() { return new Set(String(self.className).split(/\s+/).filter(Boolean)); },
      contains(name) { return this.set().has(name); },
      add(name) { const s = this.set(); s.add(name); self.className = [...s].join(' '); },
      remove(name) { const s = this.set(); s.delete(name); self.className = [...s].join(' '); },
      toggle(name, on) { on ? this.add(name) : this.remove(name); },
    };
  }
  get children() { return this.childNodes.filter(node => node.nodeType === 1); }
  get childElementCount() { return this.children.length; }
  get lastElementChild() { return this.children.at(-1) || null; }
  append(...nodes) {
    for (const node of nodes) {
      const child = node instanceof Element || node instanceof TextNode ? node : new TextNode(node);
      if (child instanceof Element) child.parentNode = this;
      this.childNodes.push(child);
    }
  }
  remove() { if (this.parentNode) this.parentNode.childNodes = this.parentNode.childNodes.filter(n => n !== this); }
  setAttribute(key, value) { this.attrs[key] = String(value); }
  getAttribute(key) { return this.attrs[key] ?? null; }
  set textContent(value) { this.childNodes = value === '' || value == null ? [] : [new TextNode(value)]; }
  get textContent() { return this.childNodes.map(n => (n.nodeType === 3 ? n.text : n.textContent)).join(''); }
  matches(selector) {
    const attr = selector.match(/^\[([\w-]+)="([^"]*)"\]$/);
    if (attr) {
      const key = attr[1].replace(/^data-/, '').replace(/-(\w)/g, (_, c) => c.toUpperCase());
      return attr[1].startsWith('data-') ? this.dataset[key] === attr[2] : this.attrs[attr[1]] === attr[2];
    }
    if (selector.startsWith('.')) return this.classList.contains(selector.slice(1));
    return this.tag === selector;
  }
  *walk() { for (const child of this.children) { yield child; yield* child.walk(); } }
  querySelector(selector) { for (const el of this.walk()) if (el.matches(selector)) return el; return null; }
  querySelectorAll(selector) { return [...this.walk()].filter(el => el.matches(selector)); }
  get tags() { return [...this.walk()].map(el => el.tag); }
}

globalThis.document = { createElement: tag => new Element(tag) };
const { renderMarkdown, safeUrl, renderContent } = await import('./report.js');
const api = { renderMarkdown, safeUrl };
const harness = () => ({ api });

test('markdown renders headings, emphasis, lists, code and links as real nodes', () => {
  const { api } = harness();
  const md = api.renderMarkdown([
    '# Research notes',
    '',
    'Sparkie **confirmed** *two* findings; see `plan.md`。',
    '',
    '- First item',
    '  - Nested item',
    '- Second item',
    '',
    '1. Step one',
    '2. Step two',
    '',
    '> A quoted sentence',
    '',
    '```python',
    'print("hi")',
    '```',
    '',
    '[Documentation](https://example.com/doc)',
  ].join('\n'));

  assert.equal(md.querySelector('h1').textContent, 'Research notes');
  assert.equal(md.querySelector('strong').textContent, 'confirmed');
  assert.equal(md.querySelector('em').textContent, 'two');
  assert.equal(md.querySelector('code').textContent, 'plan.md');
  const ul = md.querySelector('ul');
  assert.equal(ul.children.length, 2, 'two top-level items');
  // CommonMark nests the sublist inside its parent <li>, never as a <ul> sibling.
  assert.equal(ul.children[0].querySelector('ul').querySelector('li').textContent, 'Nested item');
  assert.equal(md.querySelector('ol').children.length, 2);
  assert.equal(md.querySelector('blockquote').textContent, 'A quoted sentence');
  const pre = md.querySelector('pre');
  assert.equal(pre.dataset.lang, 'python');
  assert.equal(pre.querySelector('code').textContent, 'print("hi")');
  const anchor = md.querySelector('a');
  assert.equal(anchor.href, 'https://example.com/doc');
  assert.equal(anchor.rel, 'noopener noreferrer');
});

test('markdown renders pipe tables as real tables', () => {
  const { api } = harness();
  const md = api.renderMarkdown([
    '| # | Task | Status |',
    '|---|---|---|',
    '| 1 | Research **products** | Done |',
    '| 2 | Weather | Done |',
    '',
    'after the table',
  ].join('\n'));
  const table = md.querySelector('table');
  assert.equal(table.querySelectorAll('th').length, 3);
  assert.equal(table.querySelector('th').textContent, '#');
  const cells = table.querySelectorAll('td');
  assert.equal(cells.length, 6);
  assert.equal(cells[1].querySelector('strong').textContent, 'products');
  assert.equal(md.querySelector('p').textContent, 'after the table');
});

test('markdown never injects markup and drops unsafe link schemes', () => {
  const { api } = harness();
  const md = api.renderMarkdown('<script>alert(1)</script>\n\n[Click me](javascript:alert(1))');
  assert.ok(!md.tags.includes('script'), 'raw html stays text');
  assert.ok(md.textContent.includes('<script>alert(1)</script>'));
  assert.equal(md.querySelector('a'), null, 'javascript: is not linkified');
  assert.equal(api.safeUrl('javascript:alert(1)'), null);
  assert.equal(api.safeUrl('data:image/png;base64,AAA', 'image/'), 'data:image/png;base64,AAA');
  assert.equal(api.safeUrl('data:text/html,<script>', 'image/'), null);
});


test('a report renders by its content shape', () => {
  const render = artifact => { const mount = new Element('div'); return [renderContent(artifact, mount), mount]; };

  let [shape, mount] = render({ title: 'r', content: { markdown: '## Subheading' } });
  assert.equal(shape, 'markdown');
  assert.equal(mount.querySelector('h2').textContent, 'Subheading');

  [shape, mount] = render({ content: { answer: 'Plain text answer' } });
  assert.ok(mount.querySelector('.stage-md').textContent.includes('Plain text answer'));

  [shape, mount] = render({ content: { image: 'https://example.com/x.png', caption: 'Image' } });
  assert.equal(shape, 'image');
  assert.equal(mount.querySelector('img').src, 'https://example.com/x.png');

  [shape, mount] = render({ content: { pdf: 'https://example.com/x.pdf' } });
  assert.equal(mount.querySelector('iframe').src, 'https://example.com/x.pdf');
  assert.equal(mount.querySelector('iframe').getAttribute('sandbox'), null,
    'Chrome refuses to show its PDF viewer inside a sandboxed frame');

  [shape, mount] = render({ content: { url: 'https://example.com' } });
  assert.equal(mount.querySelector('iframe').getAttribute('sandbox'), 'allow-scripts allow-popups allow-forms');

  [shape, mount] = render({ type: 'demo', content: { rows: [1, 2] } });
  assert.equal(shape, 'json');
  assert.ok(mount.querySelector('.stage-json').textContent.includes('"rows"'));

  [shape, mount] = render({ content: { image: 'javascript:alert(1)' } });
  assert.equal(mount.querySelector('img'), null, 'an unsafe image falls back to raw data');
  assert.ok(mount.querySelector('.stage-note'));

  assert.equal(render({ content: '' })[0], null, 'nothing to show yet');
});

test('a markdown report shows the document itself, not the completion summary around it', () => {
  const mount = new Element('div');
  renderContent({ title: 'Boston weather report', summary: 'Completion wrapper',
                  content: { markdown: '# Boston weather report\n\nActual report body.' } }, mount);
  assert.equal(mount.querySelectorAll('h1').length, 1);
  assert.ok(!mount.textContent.includes('Completion wrapper'));
});

test('a data URL keeps everything after its first comma', async () => {
  const realURL = globalThis.URL, made = [];
  globalThis.URL = class extends realURL { static createObjectURL(blob) { made.push(blob); return 'blob:x'; } };
  try {
    const mount = new Element('div');
    renderContent({ content: { pdf: 'data:application/pdf,Revenue%20rose,%20but%20costs%20doubled' } }, mount);
    assert.equal(await made[0].text(), 'Revenue rose, but costs doubled');
  } finally { globalThis.URL = realURL; }
});

test('a markdown report served by the backend is fetched from the backend', () => {
  const realFetch = globalThis.fetch, asked = [];
  globalThis.fetch = url => { asked.push(url); return new Promise(() => {}); };
  try {
    renderContent({ content: { markdown_url: '/files/notes.md' } }, new Element('div'), 'http://backend:8790');
    assert.deepEqual(asked, ['http://backend:8790/files/notes.md']);
  } finally { globalThis.fetch = realFetch; }
});
