/* Report rendering for the meeting board: a presented artifact as DOM, never through innerHTML.
   Moved here from the old workspace page, which the dashboard replaced (2026-12-08). */

/* ---------------------------------------------------------------- markdown --
   A compact markdown renderer that builds DOM nodes directly. Nothing is ever
   assigned through innerHTML, so artifact content can never inject markup —
   every span of text lands in a textContent, every href passes safeUrl(). */

const SAFE_URL = /^(https?:\/\/|mailto:)/i;
const INLINE = new RegExp([
  '`([^`]+)`',                                   // 1 inline code
  '\\*\\*([^*]+?)\\*\\*',                        // 2 **bold**
  '(?<![\\w\\\\])__([^_]+?)__(?![\\w])',         // 3 __bold__
  '\\*([^*\\n]+?)\\*',                           // 4 *italic*
  '(?<![\\w\\\\])_([^_\\n]+?)_(?![\\w])',        // 5 _italic_
  '\\[([^\\]]*)\\]\\(([^)\\s]+)\\)',             // 6 label / 7 href
  '(<?https?://[^\\s<>)]+>?)',                   // 8 bare url
].join('|'), 'g');

function safeUrl(raw, dataPrefix) {
  const url = String(raw ?? '').trim();
  if (SAFE_URL.test(url)) return url;
  if (url.startsWith('/') && !url.startsWith('//')) return url;
  if (dataPrefix && new RegExp(`^data:${dataPrefix}`, 'i').test(url)) return url;
  return null;
}

function link(url, label) {
  const anchor = document.createElement('a');
  anchor.href = url; anchor.textContent = label;
  anchor.target = '_blank'; anchor.rel = 'noopener noreferrer';
  return anchor;
}

function inline(text, parent) {
  const source = String(text ?? '');
  let cursor = 0;
  for (const match of source.matchAll(INLINE)) {
    const [full, code, bold1, bold2, em1, em2, label, href, bare] = match;
    if (match.index > cursor) parent.append(source.slice(cursor, match.index));
    if (code != null) {
      const el = document.createElement('code'); el.textContent = code; parent.append(el);
    } else if (bold1 ?? bold2) {
      const el = document.createElement('strong'); el.textContent = bold1 ?? bold2; parent.append(el);
    } else if (em1 ?? em2) {
      const el = document.createElement('em'); el.textContent = em1 ?? em2; parent.append(el);
    } else if (bare != null) {
      const url = safeUrl(bare.replace(/^<|>$/g, ''));
      parent.append(url ? link(url, url) : bare);
    } else {
      const url = safeUrl(href);
      parent.append(url ? link(url, label || url) : `${label || ''}(${href})`);
    }
    cursor = match.index + full.length;
  }
  if (cursor < source.length) parent.append(source.slice(cursor));
  return parent;
}

function renderMarkdown(source) {
  const root = document.createElement('div');
  root.className = 'md';
  const lines = String(source ?? '').split(/\r?\n/);
  const stack = [];          // open lists, innermost last: {indent, ordered, el}
  let paragraph = null;
  let index = 0;
  const closeBlocks = () => { paragraph = null; stack.length = 0; };

  const openList = (indent, ordered) => {
    while (stack.length && stack[stack.length - 1].indent > indent) stack.pop();
    const top = stack[stack.length - 1];
    if (top && top.indent === indent) {
      if (top.ordered === ordered) return top.el;
      stack.pop();
    }
    const parent = stack[stack.length - 1];
    const el = document.createElement(ordered ? 'ol' : 'ul');
    if (parent && parent.indent < indent) (parent.el.lastElementChild || parent.el).append(el);
    else { stack.length = 0; root.append(el); }
    stack.push({ indent, ordered, el });
    return el;
  };

  while (index < lines.length) {
    const line = lines[index].replace(/\s+$/, '');

    const fence = line.match(/^\s{0,3}```\s*([\w+#.-]*)\s*$/);
    if (fence) {
      closeBlocks();
      const body = [];
      for (index += 1; index < lines.length && !/^\s{0,3}```\s*$/.test(lines[index]); index += 1) {
        body.push(lines[index]);
      }
      index += 1;
      const pre = document.createElement('pre');
      const code = document.createElement('code');
      if (fence[1]) { code.dataset.lang = fence[1]; pre.dataset.lang = fence[1]; }
      code.textContent = body.join('\n');
      pre.append(code); root.append(pre);
      continue;
    }

    if (!line.trim()) { closeBlocks(); index += 1; continue; }

    const heading = line.match(/^\s{0,3}(#{1,6})\s+(.*)$/);
    if (heading) {
      closeBlocks();
      const el = document.createElement(`h${heading[1].length}`);
      inline(heading[2].replace(/\s+#+\s*$/, ''), el);
      root.append(el); index += 1; continue;
    }

    if (/^\s{0,3}([-*_])\s*(\1\s*){2,}$/.test(line)) {
      closeBlocks(); root.append(document.createElement('hr')); index += 1; continue;
    }

    if (/^\s{0,3}>\s?/.test(line)) {
      closeBlocks();
      const quoted = [];
      while (index < lines.length) {
        const match = lines[index].match(/^\s{0,3}>\s?(.*)$/);
        if (!match) break;
        quoted.push(match[1]); index += 1;
      }
      const quote = document.createElement('blockquote');
      quote.append(renderMarkdown(quoted.join('\n')));
      root.append(quote); continue;
    }

    const item = line.match(/^(\s*)(?:[-*+]|(\d{1,9})[.)])\s+(.*)$/);
    if (item) {
      paragraph = null;
      const list = openList(Math.floor(item[1].length / 2), item[2] != null);
      if (item[2] != null && !list.childElementCount && Number(item[2]) !== 1) list.start = Number(item[2]);
      const li = document.createElement('li');
      inline(item[3].replace(/^\[([ xX])\]\s+/, (_, box) => (box === ' ' ? '☐ ' : '☑ ')), li);
      list.append(li); index += 1; continue;
    }

    // Pipe table: header row, |---|---| delimiter, then body rows.
    if (/^\s*\|.*\|/.test(line) && index + 1 < lines.length &&
        /^\s*\|?(\s*:?-+:?\s*\|)+\s*:?-+:?\s*\|?\s*$/.test(lines[index + 1])) {
      closeBlocks();
      const cells = row => row.trim().replace(/^\|/, '').replace(/\|$/, '')
        .split('|').map(cell => cell.trim());
      const table = document.createElement('table');
      const head = document.createElement('tr');
      for (const cell of cells(line)) {
        const th = document.createElement('th');
        inline(cell, th); head.append(th);
      }
      const thead = document.createElement('thead');
      thead.append(head); table.append(thead);
      const tbody = document.createElement('tbody');
      for (index += 2; index < lines.length && /^\s*\|.*\|/.test(lines[index]); index += 1) {
        const tr = document.createElement('tr');
        for (const cell of cells(lines[index])) {
          const td = document.createElement('td');
          inline(cell, td); tr.append(td);
        }
        tbody.append(tr);
      }
      table.append(tbody); root.append(table); continue;
    }

    if (stack.length && /^\s{2,}\S/.test(line)) {
      const li = stack[stack.length - 1].el.lastElementChild;
      if (li) { li.append(' '); inline(line.trim(), li); index += 1; continue; }
    }

    if (!paragraph) { stack.length = 0; paragraph = document.createElement('p'); root.append(paragraph); }
    else paragraph.append(' ');
    inline(line.trim(), paragraph);
    index += 1;
  }
  return root;
}

/* ---------------------------------------------------------------- artifacts */

const KIND_LABEL = {
  report: 'report', markdown: 'markdown', image: 'image',
  pdf: 'pdf', url: 'link', demo: 'demo', json: 'json', markdown_url: 'markdown',
};

// A URL that serves markdown: *.md / *.markdown paths, or a data:text/markdown URI.
function isMarkdownUrl(raw) {
  const url = String(raw ?? '').trim();
  return /^data:text\/markdown/i.test(url) || /\.(md|markdown|mdown)([?#].*)?$/i.test(url);
}

// What shape does the payload actually carry? Drives both the stage renderer
// and the little coloured badge in the artifact list.
function contentShape(content) {
  if (typeof content === 'string') return content.trim() ? 'markdown' : null;
  if (!content || typeof content !== 'object') return null;
  if (typeof content.markdown === 'string' && content.markdown.trim()) return 'markdown';
  if (typeof content.answer === 'string' && content.answer.trim()) return 'markdown';
  if (isMarkdownUrl(content.markdown_url) || isMarkdownUrl(content.url)) return 'markdown_url';
  if (content.image) return 'image';
  if (content.pdf) return 'pdf';
  if (content.url) return 'url';
  return 'json';
}

// URL-backed artifacts store a content_url instead of inline content_json.
function artifactContent(artifact) {
  const content = artifact?.content;
  if (content == null || content === '') {
    return artifact?.content_url ? { url: artifact.content_url } : content;
  }
  return content;
}

function artifactKind(artifact) {
  const shape = contentShape(artifactContent(artifact));
  if (shape && shape !== 'json' && shape !== 'markdown') return shape;
  const declared = artifact?.type;
  if (declared && declared !== 'artifact.ready' && KIND_LABEL[declared]) return declared;
  return shape || 'report';
}

function markdownBody(artifact) {
  const content = artifact.content;
  if (typeof content === 'string') return content;
  if (content && typeof content === 'object') {
    if (typeof content.markdown === 'string') return content.markdown;
    if (typeof content.answer === 'string') return content.answer;
    if (content.image) return `![image](${content.image})`;
    if (content.pdf) return `[PDF](${content.pdf})`;
    if (content.markdown_url) return `<${content.markdown_url}>`;
    if (content.url) return `<${content.url}>`;
    return `\`\`\`json\n${JSON.stringify(content, null, 2)}\n\`\`\``;
  }
  return content == null ? '' : String(content);
}

// Browsers refuse to navigate iframes/embeds to data: URIs — reblob them.
const blobUrls = [];
function mediaUrl(raw, dataPrefix) {
  const url = safeUrl(raw, dataPrefix);
  if (!url || !url.startsWith('data:')) return url;
  try {
    const comma = url.indexOf(',');
    if (comma < 0) return null;
    const head = url.slice(0, comma), body = url.slice(comma + 1);
    const mime = head.slice(5).split(';')[0] || 'application/octet-stream';
    const bytes = head.includes(';base64')
      ? Uint8Array.from(atob(body), c => c.charCodeAt(0))
      : new TextEncoder().encode(decodeURIComponent(body));
    const blob = URL.createObjectURL(new Blob([bytes], { type: mime }));
    blobUrls.push(blob);
    return blob;
  } catch { return null; }
}

function mediaFrame(tag, url, title, { sandbox = true } = {}) {
  const frame = document.createElement(tag);
  frame.src = url;
  frame.title = title;
  if (tag === 'iframe') {
    frame.loading = 'lazy';
    frame.referrerPolicy = 'no-referrer';
    // Chrome's PDF viewer refuses to render inside a sandboxed frame; our own
    // blob URLs are trusted content, so PDF frames skip the sandbox.
    if (sandbox) frame.setAttribute('sandbox', 'allow-scripts allow-popups allow-forms');
  }
  return frame;
}

function jsonFallback(content, note) {
  const wrap = document.createElement('div');
  if (note) {
    const warning = document.createElement('p');
    warning.className = 'stage-note';
    warning.textContent = note;
    wrap.append(warning);
  }
  const pre = document.createElement('pre');
  pre.className = 'stage-json';
  pre.textContent = typeof content === 'string' ? content : JSON.stringify(content, null, 2);
  wrap.append(pre);
  return wrap;
}

// Renders artifact.content by shape and returns the shape actually used.
function renderContent(artifact, mount, server = '') {
  const content = artifactContent(artifact);
  if (content == null || content === '') return null;

  const shape = contentShape(content);

  if (shape === 'markdown') {
    const body = typeof content === 'string' ? content : (content.markdown ?? content.answer);
    const article = document.createElement('div');
    article.className = 'stage-md';
    article.append(renderMarkdown(body));
    mount.append(article);
    return 'markdown';
  }

  if (shape === 'markdown_url') {
    // Markdown served by URL — fetch it and render inline like inline markdown.
    const raw = content.markdown_url ?? content.url;
    let url = mediaUrl(raw, 'text/markdown') || safeUrl(raw);
    if (!url) { mount.append(jsonFallback(content, 'Unsafe markdown URL — showing raw data.')); return 'json'; }
    // Relative paths live on the workspace backend, not the vite origin.
    if (url.startsWith('/') && server) url = `${server}${url}`;
    const article = document.createElement('div');
    article.className = 'stage-md';
    mount.append(article);
    const note = document.createElement('p');
    note.className = 'stage-note';
    note.textContent = 'Loading markdown…';
    article.append(note);
    fetch(url).then(response => {
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      return response.text();
    }).then(text => {
      if (!article.isConnected) return;
      note.remove();
      article.append(renderMarkdown(text));
    }).catch(() => {
      if (!article.isConnected) return;
      note.textContent = 'Cannot embed — ';
      note.append(link(url, 'open .md in a new tab'));
    });
    return 'markdown';
  }

  if (shape === 'image') {
    const url = safeUrl(content.image, 'image/');
    if (!url) { mount.append(jsonFallback(content, 'Unsafe image URL — showing raw data.')); return 'json'; }
    const box = document.createElement('div');
    box.className = 'stage-media';
    const img = document.createElement('img');
    img.src = url;
    img.alt = content.alt || artifact.title || 'artifact image';
    box.append(img);
    if (content.caption) {
      const caption = document.createElement('p');
      caption.className = 'stage-caption';
      caption.textContent = content.caption;
      box.append(caption);
    }
    mount.append(box);
    return 'image';
  }

  if (shape === 'pdf') {
    const url = mediaUrl(content.pdf, 'application/pdf');
    if (!url) { mount.append(jsonFallback(content, 'Unsafe PDF URL — showing raw data.')); return 'json'; }
    const box = document.createElement('div');
    box.className = 'stage-media stage-media-tall';
    box.append(mediaFrame('iframe', url, artifact.title || 'PDF', { sandbox: false }));
    const row = document.createElement('p');
    row.className = 'stage-caption';
    row.append('Preview unavailable? ', link(url, 'open PDF in a new tab'));
    box.append(row);
    mount.append(box);
    return 'pdf';
  }

  if (shape === 'url') {
    const url = safeUrl(content.url);
    if (!url) { mount.append(jsonFallback(content, 'Unsafe link URL — showing raw data.')); return 'json'; }
    const box = document.createElement('div');
    box.className = 'stage-media stage-media-tall';
    box.append(mediaFrame('iframe', url, content.title || artifact.title || url));
    const row = document.createElement('p');
    row.className = 'stage-caption';
    row.append('Source: ', link(url, content.title || url));
    box.append(row);
    mount.append(box);
    return 'url';
  }

  mount.append(jsonFallback(content));
  return 'json';
}


export { safeUrl, link, renderMarkdown, contentShape, artifactContent, artifactKind, markdownBody, renderContent, blobUrls };
