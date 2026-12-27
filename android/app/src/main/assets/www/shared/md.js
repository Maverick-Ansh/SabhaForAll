// Small, safe markdown renderer. Builds DOM nodes only; never touches innerHTML.
// Supports headings, paragraphs, bold/italic, inline code, fenced code, lists (one nesting level),
// blockquotes, rules, links (http/https/mailto only, rel=noopener) and simple pipe tables.
import { h } from './dom.js';

// ---------- math: $…$, \(…\), $$…$$, \[…\] rendered with KaTeX (loaded on first use from jsDelivr) ----------
// Math is cut out before bold/italic so `$K_u$` never turns into emphasis. Until KaTeX is loaded (or if it cannot be),
// the TeX source shows as plain text without the dollars; every pending formula is rendered once it arrives.
const KATEX = 'https://cdn.jsdelivr.net/npm/katex@0.16.11/dist/';
let katexState = 'none'; // none | loading | ready | failed
const pending = new Set();
function ensureKatex() {
  if (katexState !== 'none') return;
  katexState = 'loading';
  document.head.appendChild(h('link', { rel: 'stylesheet', href: KATEX + 'katex.min.css', crossorigin: 'anonymous' }));
  const s = h('script', { src: KATEX + 'katex.min.js', crossorigin: 'anonymous' });
  s.onload = () => { katexState = window.katex ? 'ready' : 'failed'; for (const el of pending) if (el.isConnected) paintMath(el); pending.clear(); };
  s.onerror = () => { katexState = 'failed'; pending.clear(); };
  document.head.appendChild(s);
}
function paintMath(el) {
  try {
    window.katex.render(el.dataset.tex, el, { displayMode: el.classList.contains('math-block'), throwOnError: false, output: 'htmlAndMathml', strict: 'ignore' });
  } catch { el.textContent = el.dataset.tex; }
}
function mathNode(tex, display) {
  const el = h(display ? 'div' : 'span', { class: display ? 'math math-block' : 'math', 'data-tex': tex.trim() });
  if (katexState === 'ready') paintMath(el);
  else { el.textContent = tex.trim(); if (katexState !== 'failed') { pending.add(el); ensureKatex(); } }
  return el;
}

// Paper text with only its math rendered (Study): pieces {s, e, tex, display} in order, tex null for plain text, so a caller
// can rebuild the text and wrap any character range in a <mark> while every formula stays whole.
function looksLikeInlineMath(body) {
  if (!body || body.includes('\n')) return false;
  const trimmed = body.trim();
  if (!trimmed || /\\$/.test(trimmed)) return false;
  const padded = trimmed !== body;
  // Reject currency spans like "$2 per GPU hour" or "$ 5" when no math/TeX operators are present
  if (/^\d[\d,.]*[KMBkmb]?(?:\s+[A-Za-z]{2,})?$/.test(trimmed) && !/[\\_^=<>+\-*/|{}\[\]]/.test(trimmed)) {
    if (padded || /\s/.test(trimmed)) return false;
  }
  // If space-padded like `$ \Sigma $` or `$ x_t $`, require clear math/TeX signal (never match "$ 5 and $ 10")
  if (padded && !(/[\\_^=<>+\-*/|{}()\[\]]/.test(trimmed) || /^[A-Za-z][A-Za-z0-9]{0,2}$/.test(trimmed))) return false;
  // Strip explicit TeX text/font commands before checking for accidental English prose swallow
  const plain = trimmed
    .replace(/\\(?:text|mathrm|mathbf|mathit|mathsf|mathtt|mathcal|mathbb|operatorname|textbf|textit)\{[^{}]*\}/g, ' ')
    .replace(/\\[A-Za-z]+/g, ' ');
  // Never swallow a sentence boundary (". The ...")
  if (/[.!?]\s+[A-Z][a-z]{2,}/.test(plain)) return false;
  // Never swallow 4+ consecutive plain English words (3+ letters each)
  if (/(?:^|[\s,;:(])[A-Za-z]{3,}(?:[\s,;:-]+[A-Za-z]{3,}){3,}(?=$|[\s,;:).!?])/.test(plain)) return false;
  return true;
}

const MATH_ONLY = /\\\$|\$\$([\s\S]+?)\$\$|\\\[([\s\S]+?)\\\]|\\\(([\s\S]+?)\\\)|\$([^$\n]+?)\$/g;
export function mathPieces(text) {
  const out = [];
  let last = 0, m;
  const re = new RegExp(MATH_ONLY.source, 'g');
  const pushPlain = (s, e) => {
    if (e <= s) return;
    if (out.length && out[out.length - 1].tex === null && out[out.length - 1].e === s) out[out.length - 1].e = e;
    else out.push({ s, e, tex: null, display: false });
  };
  while ((m = re.exec(text))) {
    if (m[0] === '\\$') {
      pushPlain(last, m.index + 2);
      last = m.index + 2;
      continue;
    }
    if (m[4] !== undefined && !looksLikeInlineMath(m[4])) {
      pushPlain(last, m.index + 1);
      last = m.index + 1;
      re.lastIndex = m.index + 1;
      continue;
    }
    pushPlain(last, m.index);
    const display = m[1] !== undefined || m[2] !== undefined;
    out.push({ s: m.index, e: m.index + m[0].length, tex: m[1] ?? m[2] ?? m[3] ?? m[4], display });
    last = m.index + m[0].length;
  }
  pushPlain(last, text.length);
  return out;
}
export const texNode = (tex, display = false) => mathNode(tex, display);

const INLINE = /\\\$|\$\$([\s\S]+?)\$\$|\\\[([\s\S]+?)\\\]|\\\(([\s\S]+?)\\\)|\$([^$\n]+?)\$|(`+)([\s\S]*?[^`]|[^`])\5(?!`)|\*\*([^*][\s\S]*?)\*\*|__([^_][\s\S]*?)__|\*([^*\s][^*]*?)\*|(^|[^\w])_([^_\s][^_]*?)_(?!\w)|\[([^\]\n]+)\]\(([^)\s]+)(?:\s+"[^"]*")?\)|(https?:\/\/[^\s<>()]+[^\s<>().,;:!?'"*_])/g;

function safeHref(url) {
  const u = String(url || '').trim();
  return /^(https?:|mailto:)/i.test(u) ? u : null;
}
function link(text, url) {
  const href = safeHref(url);
  if (!href) return document.createTextNode(text);
  return h('a', { href, target: '_blank', rel: 'noopener noreferrer' }, text);
}

export function inline(text, depth = 0) {
  const out = [];
  if (depth > 4) { out.push(text); return out; }
  const re = new RegExp(INLINE.source, 'g');
  let last = 0, m;
  while ((m = re.exec(text))) {
    let start = m.index;
    if (m[10] !== undefined) start += m[10].length;
    if (m[0] === '\\$') {
      if (start > last) pushText(out, text.slice(last, start));
      pushText(out, '$');
      last = m.index + 2;
      continue;
    }
    if (m[4] !== undefined && !looksLikeInlineMath(m[4])) {
      if (start > last) pushText(out, text.slice(last, start));
      pushText(out, '$');
      last = start + 1;
      re.lastIndex = start + 1;
      continue;
    }
    if (start > last) pushText(out, text.slice(last, start));
    if (m[1] !== undefined) out.push(mathNode(m[1], true));
    else if (m[2] !== undefined) out.push(mathNode(m[2], true));
    else if (m[3] !== undefined) out.push(mathNode(m[3], false));
    else if (m[4] !== undefined) out.push(mathNode(m[4], false));
    else if (m[5] !== undefined) {
      // If an LLM wrapped LaTeX inside backticks like `$\Sigma_z$`, `$$...$$`, or `\Sigma_z`, render it as crisp KaTeX math!
      const rawCode = m[6].trim();
      const bm = rawCode.match(/^\$\$([\s\S]+)\$\$$/) || rawCode.match(/^\\\[([\s\S]+)\\\]$/);
      const im = !bm && (rawCode.match(/^\$([^$\n]+)\$$/) || rawCode.match(/^\\\(([\s\S]+)\\\)$/));
      const rawTex = !bm && !im && !rawCode.includes('\n') && /\\(?:frac|sum|prod|int|sqrt|mathbb|mathcal|theta|alpha|beta|gamma|sigma|Sigma|lambda|tau|nabla|partial|exp|log|cdot|times|le|ge|leq|geq|approx|equiv|sim|bar|hat|tilde|vec|bm|mathbf|mathrm|text|overline|leftarrow|rightarrow|varepsilon|epsilon|mu|delta|Delta|pi|phi|varphi)\b/.test(rawCode);
      if (bm) out.push(mathNode(bm[1], true));
      else if (im && looksLikeInlineMath(im[1])) out.push(mathNode(im[1], false));
      else if (rawTex) out.push(mathNode(rawCode, false));
      else out.push(h('code', null, m[6]));
    }
    else if (m[7] !== undefined) out.push(h('strong', null, inline(m[7], depth + 1)));
    else if (m[8] !== undefined) out.push(h('strong', null, inline(m[8], depth + 1)));
    else if (m[9] !== undefined) out.push(h('em', null, inline(m[9], depth + 1)));
    else if (m[11] !== undefined) out.push(h('em', null, inline(m[11], depth + 1)));
    else if (m[12] !== undefined) out.push(link(m[12], m[13]));
    else if (m[14] !== undefined) out.push(link(m[14], m[14]));
    last = re.lastIndex;
    if (m[0].length === 0) re.lastIndex++;
  }
  if (last < text.length) pushText(out, text.slice(last));
  return out;
}
// keep single newlines inside a paragraph as line breaks
function pushText(out, s) {
  const parts = s.split('\n');
  parts.forEach((p, i) => { if (i) out.push(h('br')); if (p) out.push(p); });
}

const RE_FENCE = /^\s{0,3}(```+|~~~+)\s*([\w+-]*)\s*$/;
const RE_HEAD = /^\s{0,3}(#{1,6})\s+(.*?)\s*#*\s*$/;
const RE_HR = /^\s{0,3}([-*_])(\s*\1){2,}\s*$/;
const RE_LI = /^(\s*)([-*+]|\d{1,3}[.)])\s+(.*)$/;
const RE_QUOTE = /^\s{0,3}>\s?(.*)$/;
const RE_TSEP = /^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$/;
const RE_MATH_OPEN = /^\s{0,3}(\$\$|\\\[)(.*)$/;

function cells(line) {
  let s = line.trim();
  if (s.startsWith('|')) s = s.slice(1);
  if (s.endsWith('|')) s = s.slice(0, -1);
  return s.split('|').map((c) => c.trim());
}

function blocks(lines, depth) {
  const out = [];
  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    if (!line.trim()) { i++; continue; }
    let m;
    if ((m = line.match(RE_FENCE))) {
      const fence = m[1];
      const body = [];
      i++;
      while (i < lines.length && !lines[i].trim().startsWith(fence)) body.push(lines[i++]);
      i++;
      out.push(h('pre', m[2] ? { 'data-lang': m[2] } : null, h('code', null, body.join('\n'))));
      continue;
    }
    if ((m = line.match(RE_MATH_OPEN))) { // display math: $$ … $$ or \[ … \], on one line or over several
      const close = m[1] === '$$' ? '$$' : '\\]';
      let body = m[2];
      let end = body.indexOf(close);
      i++;
      while (end < 0 && i < lines.length) { body += '\n' + lines[i++]; end = body.indexOf(close); }
      const tail = end >= 0 ? body.slice(end + close.length).trim() : '';
      out.push(mathNode(end >= 0 ? body.slice(0, end) : body, true));
      if (tail) out.push(h('p', null, inline(tail)));
      continue;
    }
    if ((m = line.match(RE_HEAD))) { out.push(h('h' + m[1].length, null, inline(m[2]))); i++; continue; }
    if (RE_HR.test(line)) { out.push(h('hr')); i++; continue; }
    if (RE_QUOTE.test(line) && depth < 3) {
      const inner = [];
      while (i < lines.length && (m = lines[i].match(RE_QUOTE))) { inner.push(m[1]); i++; }
      out.push(h('blockquote', null, blocks(inner, depth + 1)));
      continue;
    }
    if (line.includes('|') && i + 1 < lines.length && RE_TSEP.test(lines[i + 1])) {
      const head = cells(line);
      i += 2;
      const rows = [];
      while (i < lines.length && lines[i].includes('|') && lines[i].trim()) rows.push(cells(lines[i++]));
      out.push(h('table', null,
        h('thead', null, h('tr', null, head.map((c) => h('th', null, inline(c))))),
        h('tbody', null, rows.map((r) => h('tr', null, r.map((c) => h('td', null, inline(c))))))));
      continue;
    }
    if ((m = line.match(RE_LI))) {
      const ordered = /\d/.test(m[2]);
      const baseIndent = m[1].length;
      const list = h(ordered ? 'ol' : 'ul', ordered && parseInt(m[2], 10) !== 1 ? { start: parseInt(m[2], 10) } : null);
      let li = null, sub = null;
      while (i < lines.length) {
        const l = lines[i];
        const lm = l.match(RE_LI);
        if (lm && lm[1].length <= baseIndent + 1) {
          li = h('li', null, inline(lm[3]));
          list.appendChild(li); sub = null; i++;
        } else if (lm && li && lm[1].length > baseIndent + 1) {
          if (!sub) { sub = h(/\d/.test(lm[2]) ? 'ol' : 'ul'); li.appendChild(sub); }
          sub.appendChild(h('li', null, inline(lm[3]))); i++;
        } else if (l.trim() && li && /^\s{2,}/.test(l)) {
          li.appendChild(h('br')); inline(l.trim()).forEach((n) => li.append(n)); i++;
        } else break;
      }
      out.push(list);
      continue;
    }
    // paragraph
    const para = [];
    while (i < lines.length && lines[i].trim() && !RE_FENCE.test(lines[i]) && !RE_HEAD.test(lines[i]) &&
      !RE_HR.test(lines[i]) && !RE_LI.test(lines[i]) && !RE_QUOTE.test(lines[i]) && !RE_MATH_OPEN.test(lines[i])) para.push(lines[i++]);
    if (!para.length) { out.push(h('p', null, line)); i++; continue; }
    out.push(h('p', null, inline(para.join('\n'))));
  }
  return out;
}

// Render markdown text into a .md container element.
export function md(text, cls = '') {
  const el = h('div', { class: 'md' + (cls ? ' ' + cls : '') });
  renderInto(el, text);
  return el;
}
export function renderInto(el, text) {
  while (el.firstChild) el.removeChild(el.firstChild);
  const src = String(text == null ? '' : text).replace(/\r\n?/g, '\n');
  for (const node of blocks(src.split('\n'), 0)) el.appendChild(node);
  return el;
}
