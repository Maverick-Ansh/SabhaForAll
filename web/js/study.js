// Study (the Council tab): four guides read any research paper or document with you.
//   Atlas maps the document and tours what matters, Vernier weighs its numbers, Lantern walks
//   through every paragraph & figure, and Horizon finds new ideas and newer work.
//   Supports PDF/DOCX/PPTX/MD/HTML/LaTeX uploads, Drive docs, arXiv, direct PDF & web URLs,
//   inline extracted figures with lightbox zoom, synced Original PDF page viewer, highlight-to-ask,
//   and tactile touch-to-lower / dockable guide reading UX.
import { h, icon, setText, clear } from './dom.js';
import { get, post, del, enc, upload, authedUrl } from './api.js';
import { renderInto, mathPieces, texNode } from './md.js';
import { toast } from './notify.js';
import { fmtAgo, fmtNum } from './format.js';
import { subscribe } from './store.js';
import { segmentedSwitch, wireFileDrop, createStreamView, fmtBytes, dropOverlayCard } from './ui.js';

const GUIDES = [
  { id: 'atlas', name: 'Atlas', hue: 'sky', role: 'The overview', line: 'Maps the whole document, then walks you through what matters.', go: 'Take the tour' },
  { id: 'vernier', name: 'Vernier', hue: 'mint', role: 'The numbers', line: 'Finds key results and measurements and weighs why they matter.', go: 'See the numbers' },
  { id: 'lantern', name: 'Lantern', hue: 'sun', role: 'Paragraph by paragraph', line: 'Explains every paragraph and figure to you, one Next at a time.', go: 'Start reading' },
  { id: 'horizon', name: 'Horizon', hue: 'rose', role: 'What comes next', line: 'New ideas, ways around the limits, newer papers to read.', go: 'Look ahead' },
];
const G = Object.fromEntries(GUIDES.map((g) => [g.id, g]));
const GLYPH = {
  atlas: [['circle', { cx: 12, cy: 12, r: 8.5 }], ['ellipse', { cx: 12, cy: 12, rx: 3.6, ry: 8.5 }], ['path', { d: 'M3.5 12h17M5 7.5h14M5 16.5h14' }]],
  vernier: [['path', { d: 'M3 8.5h18v7H3z' }], ['path', { d: 'M6.5 8.5v3M10 8.5v4.2M13.5 8.5v3M17 8.5v4.2' }]],
  lantern: [['path', { d: 'M9.5 3.5h5M12 3.5v2.2M8 7.2h8l-.9 11.3H8.9z' }], ['path', { d: 'M12 10.4c1.3 1.5 1.3 3.1 0 4.3-1.3-1.2-1.3-2.8 0-4.3z' }], ['path', { d: 'M7.5 20.5h9' }]],
  horizon: [['path', { d: 'M3 17h18M7 20.5h10' }], ['path', { d: 'M7.2 17a4.8 4.8 0 0 1 9.6 0' }], ['path', { d: 'M12 7.5v2M5.8 10.4l1.4 1.3M18.2 10.4l-1.4 1.3' }]],
};
const BUSY = ['working', 'waiting'];
const DOC_ACCEPT = '.pdf,.docx,.pptx,.md,.markdown,.txt,.html,.htm,.tex';
const DOC_EXTS = new Set(['.pdf', '.docx', '.pptx', '.md', '.markdown', '.txt', '.html', '.htm', '.tex']);

// Lazy client-side PDF.js loader (jsDelivr CDN, cached by browser) for zero-latency 60fps local page rendering
const PDFJS_VER = '4.10.38';
const PDFJS_BASE = `https://cdn.jsdelivr.net/npm/pdfjs-dist@${PDFJS_VER}/build/`;
let pdfjsLib = null;
let pdfjsPromise = null;
function ensurePdfJs() {
  if (pdfjsLib) return Promise.resolve(pdfjsLib);
  if (!pdfjsPromise) {
    pdfjsPromise = import(PDFJS_BASE + 'pdf.min.mjs')
      .then((m) => {
        if (m && m.GlobalWorkerOptions) m.GlobalWorkerOptions.workerSrc = PDFJS_BASE + 'pdf.worker.min.mjs';
        pdfjsLib = m;
        return m;
      })
      .catch(() => null);
  }
  return pdfjsPromise;
}

// Heuristic: detect garbled embedded OCR layers in old scanned PDFs so clicks route through crisp region OCR
function looksNoisyScan(text) {
  const t = String(text || '').trim();
  if (t.length < 30) return true;
  const words = t.split(/\s+/);
  let bad = 0;
  for (const w of words) {
    if (/[^A-Za-z0-9.,;:!?()[\]{}\-+=/\\'"%$]/.test(w) || (w.length >= 5 && (w.match(/[A-Z]/g) || []).length >= 3 && /[a-z]/.test(w))) bad++;
  }
  return (bad / Math.max(1, words.length)) > 0.2;
}

function glyph(id, size = 20) {
  return h('svg', { viewBox: '0 0 24 24', width: size, height: size, fill: 'none', stroke: 'currentColor', 'stroke-width': 1.5,
    'stroke-linecap': 'round', 'stroke-linejoin': 'round', 'aria-hidden': 'true' }, (GLYPH[id] || []).map(([t, a]) => h(t, a)));
}
const chev = (dir) => h('svg', { viewBox: '0 0 24 24', width: 15, height: 15, fill: 'none', stroke: 'currentColor', 'stroke-width': 2,
  'stroke-linecap': 'round', 'stroke-linejoin': 'round', 'aria-hidden': 'true' },
  h('path', { d: dir === 'l' ? 'M14.5 6l-6 6 6 6' : dir === 'd' ? 'M6 9.5l6 6 6-6' : dir === 'u' ? 'M6 14.5l6-6 6 6' : 'M9.5 6l6 6-6 6' }));
const md = (text, cls = '') => { const d = h('div', { class: 'md st-md ' + cls }); renderInto(d, text || ''); return d; };

// Render paragraph text with KaTeX math; optional highlight range s..e wrapped in <mark>.
function paintPara(el, text, s = null, e = null) {
  const nodes = [];
  const on = (a, b) => s != null && a < e && b > s;
  for (const pc of mathPieces(text || '')) {
    if (pc.tex != null) { const m = texNode(pc.tex, pc.display); nodes.push(on(pc.s, pc.e) ? h('mark.st-hl', null, m) : m); continue; }
    if (!on(pc.s, pc.e)) { nodes.push(document.createTextNode(text.slice(pc.s, pc.e))); continue; }
    const a = Math.max(s, pc.s), b = Math.min(e, pc.e);
    if (a > pc.s) nodes.push(document.createTextNode(text.slice(pc.s, a)));
    nodes.push(h('mark.st-hl', null, text.slice(a, b)));
    if (b < pc.e) nodes.push(document.createTextNode(text.slice(b, pc.e)));
  }
  el.replaceChildren(...nodes);
}

const SURFACES = [
  { id: 'dark', name: 'Bright Dark', swatch: '#141821', ring: '#edf0f7' },
  { id: 'sepia', name: 'Sepia', swatch: '#f4ecd8', ring: '#5c4328' },
  { id: 'paper', name: 'Paper', swatch: '#faf9f5', ring: '#1a1d24' },
  { id: 'slate', name: 'Night Slate', swatch: '#1c2433', ring: '#e8eef8' },
  { id: 'forest', name: 'Eye-Care Sage', swatch: '#e8f1eb', ring: '#1d3629' },
];

export function createStudy() {
  let currentId = null, study = null, paper = null, pollT = 0, active = false, list = [];
  let tour = null;                      // { gid, idx } for a tour, { gid: 'lantern', i } for Lantern
  let docked = false;                   // true when Lantern/guide is smoothly lowered to the bottom pill
  let viewMode = 'original';            // 'original' (default for PDFs: as-is arXiv view) | 'reader' | 'split'
  let viewModePinned = false;           // true once user explicitly picks a view mode for this document
  let origPage = 1;                     // active visible page in Original PDF viewer
  let origZoom = 1.0;                   // zoom scale for Original PDF page stack
  let origHighlight = null;             // { page, bbox, hue, i }
  let origPageEls = [];                 // [{ page, wrap, canvas, img, hitsEl, hlEl, loaded, renderedZoom, rendering }]
  let origIo = null;                    // IntersectionObserver for lazy-loading crisp PDF pages
  let origFallback = false;             // true if PyMuPDF page PNG renderer unavailable
  let pdfDoc = null;                    // client-side PDF.js document instance (zero-latency local render)
  let pdfDocId = null;                  // study id currently loaded in pdfDoc
  let pdfDocFailed = false;             // true if PDF.js unavailable -> graceful server PNG fallback
  let lasso = null;                     // active click-and-drag yellow Lantern spotlight { page, wrap, boxEl, x0, y0, x1, y1, dragged }
  let showGuidesPop = false;            // compact Guides dropdown in top bar
  let zenMode = false;                  // zero-distraction full-screen reading mode
  let pendingFile = null;               // File chosen via upload picker or dropzone
  let driveDocs = [];                   // doc files available in Sabha Drive
  let showFiguresStrip = false;
  let showOutline = false;
  const explains = new Map();
  const picked = new Set(GUIDES.map((g) => g.id));
  let linked = (location.hash.match(/^#\/council\/(st_\w+)/) || [])[1] || null;

  // Reading preferences (persisted: surface theme, brightness %, font size, font family, line spacing)
  let prefs = { size: 'md', font: 'serif', surface: 'dark', bright: 105, leading: 'comfort' };
  try {
    const saved = JSON.parse(localStorage.getItem('sabha.study.prefs') || 'null');
    if (saved && typeof saved === 'object') prefs = { ...prefs, ...saved };
  } catch { /* ignore */ }
  const savePrefs = () => { try { localStorage.setItem('sabha.study.prefs', JSON.stringify(prefs)); } catch { /* ignore */ } };

  // ---------- rail: saved papers & docs ----------
  const railList = h('div.rail-list.scroll');
  const syncBtn = h('button.btn.ghost.sm.icon', { title: 'Sync saved papers from cloud', onclick: async () => {
    syncBtn.disabled = true;
    try { const r = await post('/api/studies/sync'); list = r.studies || []; renderRail(); toast('Papers synced'); }
    catch (err) { toast('Could not sync', { sub: err.message, tone: 'coral' }); }
    finally { syncBtn.disabled = false; }
  } }, icon('refresh', 14));
  const rail = h('aside.talk-rail', null,
    h('div.rail-head', null, h('span.micro', null, 'library'),
      h('span.spacer'),
      syncBtn,
      h('button.btn.ghost.sm.icon', { title: 'Read a new paper or doc', onclick: () => open(null) }, icon('plus', 15))),
    railList);

  function renderRail() {
    clear(railList);
    if (!list.length) railList.appendChild(h('div.empty-note', null, 'No papers or docs yet.'));
    for (const s of list) {
      let armed = false;
      const delBtn = h('button.rail-del', { title: 'Delete', onclick: async (e) => {
        e.stopPropagation();
        if (!armed) { armed = true; delBtn.classList.add('armed'); setText(delBtn, 'delete?'); setTimeout(() => { armed = false; delBtn.classList.remove('armed'); clear(delBtn).appendChild(icon('x', 12)); }, 2500); return; }
        try { await del(`/api/studies/${enc(s.id)}`); list = list.filter((x) => x.id !== s.id); if (s.id === currentId) open(null); else renderRail(); } catch (err) { toast('Could not delete', { sub: err.message, tone: 'coral' }); }
      } }, icon('x', 12));
      const busy = s.status === 'fetching' || Object.values(s.guides || {}).some((v) => BUSY.includes(v));
      const subBits = [s.status === 'failed' ? 'could not open' : '', s.in_cloud ? (s.on_box === false ? 'cloud' : 'saved') : '', fmtAgo(s.created_ts)].filter(Boolean).join(' · ');
      railList.appendChild(h('div', { class: 'rail-item' + (s.id === currentId ? ' on' : ''), role: 'button', tabindex: 0, onclick: () => open(s.id) },
        h('span.st-railmarks', null, GUIDES.map((g) => h('i', { 'data-hue': g.hue, class: (s.guides || {})[g.id] || '' }))),
        h('div.rail-text', null, h('div.rail-title.ellipsis', null, s.title || 'Document'),
          h('div.rail-sub.micro', null, subBits)),
        busy ? h('span.rail-busy') : null, delBtn));
    }
  }
  async function loadList() {
    try { list = (await get('/api/studies')).studies || []; } catch { list = list || []; }
    renderRail();
  }

  // ---------- holistic hero: upload PDF/doc, Drive picker, URL/arXiv, or paste ----------
  const fileIn = h('input', { type: 'file', accept: DOC_ACCEPT, hidden: true, onchange: () => {
    const f = fileIn.files && fileIn.files[0];
    if (f) setPendingFile(f);
    fileIn.value = '';
  } });
  const fileChip = h('div.st-filechip', { hidden: true });
  const dropZone = h('div.st-dropzone', {
    role: 'button', tabindex: 0,
    onclick: () => fileIn.click(),
    onkeydown: (e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); fileIn.click(); } },
  },
    h('span.st-drop-ico', null, icon('upload', 18)),
    h('div.st-drop-text', null,
      h('div.st-drop-title', null, 'Drop any PDF or research doc here, or click to upload'),
      h('div.micro.dim', null, 'PDF (with figures & original pages) · DOCX · PPTX · Markdown · HTML · LaTeX · TXT')),
    fileIn);

  function setPendingFile(file) {
    pendingFile = file || null;
    clear(fileChip);
    if (!pendingFile) { fileChip.hidden = true; dropZone.classList.remove('has-file'); return; }
    dropZone.classList.add('has-file');
    fileChip.hidden = false;
    fileChip.append(
      icon('file', 15),
      h('span.st-filechip-name.ellipsis', null, pendingFile.name),
      h('span.micro.dim', null, fmtBytes(pendingFile.size)),
      h('button.btn.ghost.icon.sm', { type: 'button', title: 'Remove file', onclick: (e) => { e.stopPropagation(); setPendingFile(null); } }, icon('x', 13)),
    );
  }

  const driveRow = h('div.st-drive-row', { hidden: true });
  async function loadDriveDocs() {
    try {
      const r = await get('/api/drive');
      driveDocs = (r.files || []).filter((f) => f.status === 'ready' && DOC_EXTS.has((f.ext || '').toLowerCase())).slice(0, 8);
    } catch { driveDocs = []; }
    clear(driveRow);
    if (!driveDocs.length) { driveRow.hidden = true; return; }
    driveRow.hidden = false;
    driveRow.append(
      h('span.micro.dim', null, 'From Drive:'),
      h('div.st-drive-chips', null, driveDocs.map((f) => h('button.st-drive-chip', {
        type: 'button',
        title: `Open ${f.name} in Council`,
        onclick: () => beginDriveFile(f.name),
      }, icon('file', 12), h('span.ellipsis', null, f.name)))),
    );
  }

  const srcIn = h('input.input.c-src', { placeholder: 'arXiv id, PDF link, or any research article URL (e.g. 1706.03762)', 'aria-label': 'Paper or document link', autocomplete: 'off', spellcheck: 'false' });
  const qIn = h('textarea.textarea', { rows: 2, placeholder: 'What do you want to understand? (optional)', 'aria-label': 'Question' });
  const textIn = h('textarea.textarea.mono', { rows: 6, placeholder: 'Paste paper, article, Markdown, or LaTeX text here.', 'aria-label': 'Document text' });
  const pickEls = GUIDES.map((g) => h('button', { class: 'st-pick on', 'data-hue': g.hue, 'aria-pressed': 'true', type: 'button',
    onclick: (e) => { const b = e.currentTarget; if (picked.has(g.id)) picked.delete(g.id); else picked.add(g.id); b.classList.toggle('on', picked.has(g.id)); b.setAttribute('aria-pressed', String(picked.has(g.id))); } },
    h('span.st-pick-glyph', null, glyph(g.id, 19)),
    h('span.st-pick-text', null, h('span.st-pick-name', null, g.name, h('span.st-pick-role', null, g.role)), h('span.st-pick-line', null, g.line)),
    h('span.st-pick-tick', null, icon('check', 13))));
  const goBtn = h('button.btn.brand.c-go', { onclick: begin }, 'Begin', icon('send', 14));
  const formErr = h('div.c-err', { role: 'alert' });
  const hero = h('div.c-hero.scroll', null, h('div.c-hero-col.st-hero', null,
    h('div.micro.c-eyebrow', null, 'study'),
    h('h1.display.c-h1', null, 'Read any paper or doc', h('br'), h('span.greet-2', null, 'with four guides.')),
    h('p.dim.c-lede', null, 'Upload any PDF, Word doc, slides, or drop an arXiv or web link. Figures and original pages come right in—Atlas maps it, Vernier weighs the numbers, Lantern explains paragraph by paragraph, and Horizon looks ahead.'),
    h('div.card.c-form', null,
      dropZone, fileChip,
      h('div.st-or', null, h('span.micro.dim', null, 'or paste a link / arXiv id')),
      srcIn, driveRow, qIn,
      h('div.st-picks', null, pickEls),
      h('div.c-row', null, h('details.c-paste', null, h('summary', null, 'Paste raw text or LaTeX instead'), textIn), h('span.spacer'), goBtn),
      formErr)));
  srcIn.addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); begin(); } });

  async function beginUpload(file) {
    formErr.textContent = '';
    goBtn.disabled = true;
    const origText = goBtn.textContent;
    setText(goBtn, 'Uploading…');
    try {
      const fd = new FormData();
      fd.append('file', file, file.name);
      if (qIn.value.trim()) fd.append('question', qIn.value.trim());
      fd.append('guides', JSON.stringify([...picked]));
      const s = await upload('/api/studies/upload', fd);
      setPendingFile(null); srcIn.value = ''; qIn.value = ''; textIn.value = '';
      list = [s, ...list.filter((x) => x.id !== s.id)];
      open(s.id);
    } catch (e) {
      formErr.textContent = e.message;
      toast('Upload failed', { sub: e.message, tone: 'coral' });
    } finally {
      goBtn.disabled = false;
      goBtn.replaceChildren(document.createTextNode(origText || 'Begin'), icon('send', 14));
    }
  }

  async function beginDriveFile(name) {
    formErr.textContent = '';
    goBtn.disabled = true;
    try {
      const s = await post('/api/studies', { drive_file: name, question: qIn.value.trim(), guides: [...picked] });
      qIn.value = '';
      list = [s, ...list.filter((x) => x.id !== s.id)];
      open(s.id);
    } catch (e) { formErr.textContent = e.message; } finally { goBtn.disabled = false; }
  }

  async function begin() {
    if (pendingFile) { await beginUpload(pendingFile); return; }
    formErr.textContent = '';
    if (!srcIn.value.trim() && !textIn.value.trim()) {
      formErr.textContent = 'Upload a PDF/doc, enter an arXiv id or URL, or paste text.';
      srcIn.focus();
      return;
    }
    goBtn.disabled = true;
    try {
      const s = await post('/api/studies', { source: srcIn.value.trim(), text: textIn.value, question: qIn.value.trim(), guides: [...picked] });
      srcIn.value = ''; qIn.value = ''; textIn.value = '';
      list = [s, ...list.filter((x) => x.id !== s.id)];
      open(s.id);
    } catch (e) { formErr.textContent = e.message; } finally { goBtn.disabled = false; }
  }

  // ---------- open paper stage (Persistent sleek topbar + As-Is Original PDF + Reflow Reader + Split) ----------
  const progressFill = h('div.st-progress-fill');
  const progressBar = h('div.st-progress', { 'aria-hidden': 'true' }, progressFill);
  const topTitleEl = h('span.st-bar-title.ellipsis');
  const statusEl = h('span.st-status');
  const pdfCtrlEl = h('div.st-bar-pdf', { hidden: true });
  const headActs = h('div.st-head-acts');
  const topBar = h('header.st-topbar', null,
    h('div.st-bar-left', null, statusEl, topTitleEl, pdfCtrlEl),
    headActs);
  const guidesPop = h('div.st-guides-pop', { hidden: true });

  const titleEl = h('h1.display.st-title');
  const metaEl = h('div.st-meta.dim');
  const errEl = h('div.mcard-err', { hidden: true });
  const cardsEl = h('div.st-guides');
  const figsStripEl = h('div.st-figstrip', { hidden: true });
  const outlineEl = h('nav.st-outline', { hidden: true, 'aria-label': 'Document sections' });
  const typoPop = h('div.st-typo-pop', { hidden: true });
  const paperEl = h('article.st-paper', { 'aria-label': 'The document' });
  const lampBtn = h('button.st-lamp', { hidden: true, title: 'Lantern explains this paragraph', 'data-hue': 'sun', onclick: () => { const i = +lampBtn.dataset.i; if (Number.isFinite(i)) openLantern(i); } }, glyph('lantern', 15));
  const col = h('div.st-col', null,
    h('header.st-head', null, titleEl, metaEl),
    errEl, typoPop, cardsEl,
    h('div.st-paper-wrap', null, lampBtn, paperEl));
  const scroller = h('div.st-scroll.scroll', null, col);

  // Continuous, crisp, as-is Original PDF paper viewer (arXiv reading experience)
  const origPagesEl = h('div.st-orig-pages');
  const origCanvas = h('div.st-orig-canvas.scroll', null, origPagesEl);
  const origPane = h('section.st-orig-pane', { hidden: true, 'aria-label': 'Original paper' }, origCanvas);

  const overlaysHost = h('div.st-overlays', null, figsStripEl, outlineEl);
  const stage = h('div.st-stage', null, scroller, origPane);

  const wirePath = h('path', { class: 'st-wire-path' });
  const wireDot = h('circle', { class: 'st-wire-dot', r: 3.5, cx: -10, cy: -10 });
  const wire = h('svg', { class: 'st-wire', 'aria-hidden': 'true' }, wirePath, wireDot);
  const win = h('aside.st-win', { hidden: true, role: 'dialog', 'aria-live': 'polite' });
  // Compact docked bottom pill when Lantern/guide is lowered (tap to raise, or step Back/Next inline!)
  const dockBar = h('div.st-dock', { hidden: true });
  // Highlight-to-Ask floating selection pill
  const selPill = h('div.st-selpill', { hidden: true });
  // Full-screen figure lightbox
  const lightbox = h('div.st-lightbox', { hidden: true, role: 'dialog', 'aria-modal': 'true', 'aria-label': 'Figure viewer' });
  const dropOverlay = dropOverlayCard('Drop PDF or research doc to study with Sabha');
  const zenFab = h('div.zen-fab', { hidden: true });

  const session = h('div.st-session', { hidden: true }, progressBar, topBar, guidesPop, overlaysHost, stage, wire, win, dockBar, selPill, lightbox, zenFab);
  const el = h('div.view.council.study', { 'data-view': 'council' }, rail, h('main.c-main', null, hero, session, dropOverlay));

  function setZen(on) {
    zenMode = !!(on && currentId);
    document.body.classList.toggle('zen', zenMode);
    el.classList.toggle('st-zen', zenMode);
    renderZenFab();
    renderHead();
  }

  function renderZenFab() {
    if (!zenMode) { zenFab.hidden = true; return; }
    const lanternOn = !!(tour && tour.gid === 'lantern');
    const total = Math.max(1, (paper && paper.page_count) || 1);
    zenFab.replaceChildren(
      paper && paper.has_pdf && viewMode === 'original' ? h('span.zen-fab-name', null, `p. ${origPage} / ${total}`) : null,
      h('button', {
        type: 'button',
        class: 'st-lantern-toggle' + (lanternOn ? ' on' : ''),
        'data-hue': 'sun',
        title: lanternOn ? 'Turn Lantern OFF' : 'Turn Lantern ON (L)',
        onclick: toggleLantern,
      }, glyph('lantern', 13), h('span', null, 'Lantern'), h('span.st-sw-track', null, h('i.st-sw-thumb'))),
      h('button.btn.ghost.sm', { type: 'button', title: 'Exit Zen mode (Esc / Z)', onclick: () => setZen(false) }, icon('x', 13), 'Exit Zen'),
    );
    zenFab.hidden = false;
  }

  // Close Guides popover on outside click
  document.addEventListener('click', (e) => {
    if (!showGuidesPop) return;
    if (guidesPop.contains(e.target) || (e.target.closest && e.target.closest('.st-guides-btn'))) return;
    showGuidesPop = false;
    guidesPop.hidden = true;
  });

  function applyPrefs() {
    paperEl.dataset.size = prefs.size;
    paperEl.dataset.font = prefs.font;
    paperEl.dataset.leading = prefs.leading || 'comfort';
    session.dataset.surface = prefs.surface || 'dark';
    const br = Math.max(80, Math.min(125, Number(prefs.bright) || 105));
    session.style.setProperty('--st-bright', (br / 100).toFixed(2));
  }
  applyPrefs();

  wireFileDrop(el, dropOverlay, dropZone, (f) => {
    if (currentId) open(null);
    setPendingFile(f);
    beginUpload(f);
  });

  function openExportUrl(path) { window.open(authedUrl(path), '_blank'); }

  // ---------- reading scroll progress + live PDF page tracking ----------
  let progRaf = 0;
  function updateProgress(targetEl) {
    if (progRaf) return;
    progRaf = requestAnimationFrame(() => {
      progRaf = 0;
      const max = targetEl.scrollHeight - targetEl.clientHeight;
      const pct = max > 0 ? Math.min(100, Math.max(0, (targetEl.scrollTop / max) * 100)) : 0;
      progressFill.style.width = `${pct.toFixed(1)}%`;
    });
  }
  scroller.addEventListener('scroll', () => { if (viewMode !== 'original') updateProgress(scroller); }, { passive: true });
  let origScrollRaf = 0;
  origCanvas.addEventListener('scroll', () => {
    if (viewMode === 'original') updateProgress(origCanvas);
    if (origScrollRaf || !origPageEls.length) return;
    origScrollRaf = requestAnimationFrame(() => {
      origScrollRaf = 0;
      const cr = origCanvas.getBoundingClientRect();
      const midY = cr.top + cr.height * 0.34;
      let best = origPage;
      let bestDist = Infinity;
      for (const item of origPageEls) {
        const r = item.wrap.getBoundingClientRect();
        if (r.top <= midY && r.bottom >= midY) { best = item.page; bestDist = 0; break; }
        const d = Math.min(Math.abs(r.top - midY), Math.abs(r.bottom - midY));
        if (d < bestDist) { bestDist = d; best = item.page; }
      }
      if (best !== origPage) {
        origPage = best;
        saveReadingPos(currentId, { page: origPage });
        renderPdfControls();
      }
    });
  }, { passive: true });

  function saveReadingPos(sid, patch) {
    if (!sid) return;
    try {
      const key = `sabha.study.pos.${sid}`;
      const cur = JSON.parse(localStorage.getItem(key) || '{}');
      localStorage.setItem(key, JSON.stringify({ ...cur, ...patch, ts: Date.now() }));
    } catch { /* ignore */ }
  }

  function loadReadingPos(sid) {
    if (!sid) return null;
    try {
      const raw = localStorage.getItem(`sabha.study.pos.${sid}`);
      return raw ? JSON.parse(raw) : null;
    } catch { return null; }
  }

  // ---------- tactile touch-to-lower / press-to-peek & dockable guide window ----------
  // Touching OR pressing anywhere on the text/doc side (`stage`) smoothly lowers Lantern/guide
  // so the reader can read & scroll the actual document unobstructed.
  // Crucially: touch uses native touchstart/touchmove/touchend (NEVER cancelled by pointercancel
  // when browser native scrolling kicks in!). If the user scrolls while touching, Lantern stays
  // docked in the sleek bottom pill so it never snaps back in their face mid-reading.
  let peek = null; // { mode: 'touch'|'mouse', pid, t0, x, y, scrollTop, moved, scrolled, el }
  let suppressClickUntil = 0;

  function setDocked(on) {
    docked = !!(on && tour);
    session.classList.toggle('st-docked', docked);
    if (docked) {
      wirePath.setAttribute('d', ''); wireDot.setAttribute('cx', -10);
      renderDock();
    } else {
      dockBar.hidden = true;
      if (tour && !win.hidden && !raf) raf = requestAnimationFrame(drawWire);
    }
  }

  function renderDock() {
    if (!tour || !docked) { dockBar.hidden = true; return; }
    const meta = G[tour.gid];
    let sub = meta.role;
    if (tour.gid === 'lantern' && paper) {
      if (tour.region) {
        sub = `Selection · p. ${tour.region.page}`;
      } else {
        const total = paper.paras.filter((p) => p.kind === 'p').length;
        const k = paper.paras.slice(0, tour.i + 1).filter((p) => p.kind === 'p').length;
        sub = paper.paras[tour.i]?.kind === 'fig' ? `Figure · tap to raise` : `para ${k} of ${total}`;
      }
    } else if (study && study.guides[tour.gid]) {
      const len = (study.guides[tour.gid].tour || []).length;
      sub = `${tour.idx + 1} of ${len}`;
    }
    dockBar.setAttribute('data-hue', meta.hue);
    dockBar.replaceChildren(
      h('button.st-dock-main', {
        type: 'button',
        title: `Raise ${meta.name}`,
        onclick: () => setDocked(false),
      },
        h('span.st-dock-glyph', null, glyph(tour.gid, 16)),
        h('span.st-dock-name', null, meta.name),
        h('span.micro.st-dock-sub', null, sub),
        h('span.st-dock-raise', null, chev('u'), 'Open')),
      h('div.st-dock-nav', null,
        h('button.btn.ghost.icon.sm', { type: 'button', title: 'Previous', onclick: (e) => { e.stopPropagation(); step(-1); } }, chev('l')),
        h('button.btn.ghost.icon.sm', { type: 'button', title: 'Next', onclick: (e) => { e.stopPropagation(); step(1); } }, chev('r')),
        h('button.btn.ghost.icon.sm', { type: 'button', title: 'Close guide', onclick: (e) => { e.stopPropagation(); closeTour(); } }, icon('x', 13))),
    );
    dockBar.hidden = false;
  }

  function canStartPeekTarget(target) {
    if (!tour || win.hidden || docked) return false;
    if (!target || win.contains(target) || dockBar.contains(target) || selPill.contains(target) || lightbox.contains(target)) return false;
    if (target.closest('a, input, textarea, select, .st-fig-acts, .st-card, .st-typo-pop, .st-topbar, .st-guides-pop')) return false;
    if (target.closest('button') && !target.closest('.st-orig-hit')) return false;
    return stage.contains(target);
  }

  function beginPeek(mode, pid, x, y, target) {
    if (peek) return;
    const pEl = target.closest('.st-p, .st-abstract, .st-fig');
    peek = {
      mode, pid, t0: performance.now(), x, y,
      scrollTop: scroller.scrollTop, origScroll: origCanvas.scrollTop,
      moved: false, scrolled: false, el: pEl,
    };
    if (pEl) pEl.classList.add('st-peek-p');
    session.classList.add('st-peeking');
  }

  function endPeek(keepDockedIfScrolled = true) {
    if (!peek) return;
    const heldMs = performance.now() - peek.t0;
    const didScroll = peek.scrolled
      || Math.abs(scroller.scrollTop - peek.scrollTop) > 12
      || Math.abs(origCanvas.scrollTop - peek.origScroll) > 12;
    if (heldMs >= 160 || peek.moved || didScroll) suppressClickUntil = performance.now() + 380;
    if (peek.el) peek.el.classList.remove('st-peek-p');
    session.classList.remove('st-peeking');
    const wasTouch = peek.mode === 'touch';
    peek = null;
    // When the user scrolled the document with their finger, smoothly dock Lantern at the bottom
    // so they can finish reading freely and tap the bottom pill whenever ready!
    if (keepDockedIfScrolled && wasTouch && didScroll && tour) {
      setDocked(true);
    }
  }

  // Touch events on the text/doc stage (immune to pointercancel during native scrolling!)
  stage.addEventListener('touchstart', (e) => {
    if (!e.touches.length) return;
    const t = e.touches[0];
    if (!canStartPeekTarget(e.target)) return;
    beginPeek('touch', t.identifier, t.clientX, t.clientY, e.target);
  }, { passive: true });
  stage.addEventListener('touchmove', (e) => {
    if (!peek || peek.mode !== 'touch') return;
    const t = e.touches[0];
    if (!t) return;
    if (Math.hypot(t.clientX - peek.x, t.clientY - peek.y) > 10) peek.moved = true;
    if (Math.abs(scroller.scrollTop - peek.scrollTop) > 8 || Math.abs(origCanvas.scrollTop - peek.origScroll) > 8) peek.scrolled = true;
  }, { passive: true });
  addEventListener('touchend', (e) => {
    if (peek && peek.mode === 'touch' && e.touches.length === 0) endPeek(true);
  }, { passive: true });
  addEventListener('touchcancel', (e) => {
    if (peek && peek.mode === 'touch' && e.touches.length === 0) endPeek(false);
  }, { passive: true });

  // Mouse press-and-hold on the reflow text stage (desktop); PDF pages use click-and-drag yellow Lantern spotlight!
  stage.addEventListener('pointerdown', (e) => {
    if (e.pointerType !== 'mouse' || e.button !== 0) return;
    if (e.target && e.target.closest && e.target.closest('.st-orig-pane')) return;
    if (!canStartPeekTarget(e.target)) return;
    beginPeek('mouse', e.pointerId, e.clientX, e.clientY, e.target);
  });
  addEventListener('pointermove', (e) => {
    if (!peek || peek.mode !== 'mouse' || e.pointerId !== peek.pid) return;
    if (Math.hypot(e.clientX - peek.x, e.clientY - peek.y) > 8) {
      peek.moved = true;
      // If desktop user is dragging to highlight text, let selection happen cleanly without flicker
    }
  });
  addEventListener('pointerup', (e) => {
    if (peek && peek.mode === 'mouse' && e.pointerId === peek.pid) endPeek(false);
  });
  stage.addEventListener('contextmenu', (e) => {
    if (peek && tour) e.preventDefault();
  });
  addEventListener('blur', () => { if (peek) endPeek(false); });

  // ---------- highlight-to-ask selection pill ----------
  let selText = '', selParaIdx = null;
  function hideSelPill() { selPill.hidden = true; selText = ''; selParaIdx = null; }
  document.addEventListener('selectionchange', () => {
    if (!active || !currentId || !paper) return;
    const sel = getSelection();
    const txt = sel ? sel.toString().trim() : '';
    if (!txt || txt.length < 4 || txt.length > 900 || !sel.rangeCount) { hideSelPill(); return; }
    const range = sel.getRangeAt(0);
    const anc = range.commonAncestorContainer;
    const node = anc.nodeType === 1 ? anc : anc.parentElement;
    if (!node || !paperEl.contains(node)) { hideSelPill(); return; }
    const pEl = node.closest('.st-p');
    selText = txt;
    selParaIdx = pEl ? +pEl.dataset.i : null;
    const r = range.getBoundingClientRect();
    const sr = session.getBoundingClientRect();
    if (!r.width && !r.height) { hideSelPill(); return; }
    const left = Math.max(12, Math.min(sr.width - 210, r.left - sr.left + r.width / 2 - 90));
    const top = Math.max(10, r.top - sr.top - 42);
    selPill.style.left = `${left}px`;
    selPill.style.top = `${top}px`;
    selPill.replaceChildren(
      h('button.btn.sm.brand', {
        type: 'button',
        onmousedown: (e) => e.preventDefault(),
        onclick: () => askSelection(selText, selParaIdx),
      }, glyph('lantern', 14), 'Explain selection'),
    );
    selPill.hidden = false;
  });

  async function askSelection(snippet, paraIdx) {
    hideSelPill();
    try { getSelection().removeAllRanges(); } catch { /* ignore */ }
    if (paraIdx != null && Number.isFinite(paraIdx)) {
      await openLantern(paraIdx);
    } else if (!tour) {
      await openLantern(firstPara(null));
    }
    setDocked(false);
    // Find the ask handler on the open window and trigger with selection
    const q = `Explain this highlighted passage clearly: "${snippet.slice(0, 140)}${snippet.length > 140 ? '…' : ''}"`;
    if (win._askDirect) win._askDirect(q, snippet);
  }

  paperEl.addEventListener('mouseover', (e) => {
    const p = e.target.closest('.st-p');
    if (!p || (p.dataset.kind !== 'p' && p.dataset.kind !== 'eq')) return;
    lampBtn.hidden = false; lampBtn.dataset.i = p.dataset.i;
    lampBtn.style.top = `${p.offsetTop + 2}px`;
  });
  paperEl.addEventListener('click', (e) => {
    if (performance.now() < suppressClickUntil) return;
    if (e.target.closest('button, a, .st-fig-img')) return;
    const p = e.target.closest('.st-p');
    if (p && tour && tour.gid === 'lantern' && !getSelection().toString()) {
      setDocked(false);
      openLantern(+p.dataset.i);
    }
  });

  // ---------- Continuous, As-Is Original PDF Paper Viewer ----------
  function setViewMode(mode, userTriggered = false) {
    if (!paper || !paper.has_pdf) mode = 'reader';
    if (mode === 'split' && innerWidth < 1180) mode = 'original';
    if (userTriggered) viewModePinned = true;
    viewMode = mode;
    session.dataset.viewMode = mode;
    origPane.hidden = mode === 'reader';
    scroller.hidden = mode === 'original';
    if (mode === 'original') typoPop.hidden = true;
    renderHead();
    if (mode !== 'reader') {
      ensureOriginalPages();
      updateOriginalHighlight(false);
    }
    if (tour && !win.hidden && !docked && !raf) raf = requestAnimationFrame(drawWire);
  }

  let zoomReRenderT = 0;
  function applyOrigZoom() {
    const pct = Math.round(origZoom * 100);
    const maxW = Math.round(860 * origZoom);
    origPagesEl.style.setProperty('--st-pdf-w', `${maxW}px`);
    renderPdfControls();
    if (pdfDoc && origPageEls.length) {
      clearTimeout(zoomReRenderT);
      zoomReRenderT = setTimeout(() => {
        const cr = origCanvas.getBoundingClientRect();
        for (const rec of origPageEls) {
          const r = rec.wrap.getBoundingClientRect();
          if (r.bottom >= cr.top - 500 && r.top <= cr.bottom + 500) renderOrigPage(rec, true);
        }
      }, 180);
    }
    return pct;
  }

  function scrollToOrigPage(pageNum, bbox = null, smooth = true) {
    const total = Math.max(1, (paper && paper.page_count) || 1);
    const pg = Math.max(1, Math.min(Number(pageNum) || 1, total));
    origPage = pg;
    renderPdfControls();
    const rec = origPageEls[pg - 1];
    if (!rec) return;
    renderOrigPage(rec);
    // Preload immediate neighbors for zero-flicker reading
    if (origPageEls[pg - 2]) renderOrigPage(origPageEls[pg - 2]);
    if (origPageEls[pg]) renderOrigPage(origPageEls[pg]);
    const cr = origCanvas.getBoundingClientRect();
    const wr = rec.wrap.getBoundingClientRect();
    let targetTop = wr.top - cr.top + origCanvas.scrollTop - 16;
    if (Array.isArray(bbox) && bbox.length === 4 && wr.height > 40) {
      const y0 = Math.max(0, Math.min(1, bbox[1]));
      const y1 = Math.max(y0, Math.min(1, bbox[3]));
      const boxMid = wr.height * ((y0 + y1) * 0.5);
      targetTop = wr.top - cr.top + origCanvas.scrollTop + boxMid - cr.height * (narrow() ? 0.24 : 0.38);
    }
    origCanvas.scrollTo({ top: Math.max(0, targetTop), behavior: smooth ? 'smooth' : 'auto' });
  }

  const pdfDocCache = new Map(); // studyId -> PDFDocumentProxy (LRU 3 for 0ms paper switches!)
  const studyCache = new Map(); // studyId -> { study, paper, explains }

  async function initClientPdf(studyId) {
    if (!studyId || pdfDocId === studyId || pdfDocFailed) return;
    pdfDocId = studyId;
    if (pdfDocCache.has(studyId)) {
      pdfDoc = pdfDocCache.get(studyId);
      const cr = origCanvas.getBoundingClientRect();
      for (const rec of origPageEls) {
        const r = rec.wrap.getBoundingClientRect();
        if (r.bottom >= cr.top - 700 && r.top <= cr.bottom + 700) renderOrigPage(rec, true);
      }
      return;
    }
    const mod = await ensurePdfJs();
    if (!mod || studyId !== currentId) {
      if (!mod) pdfDocFailed = true;
      return;
    }
    try {
      const url = authedUrl(`/api/studies/${enc(studyId)}/original`);
      // Use HTTP Range streaming (disableAutoFetch: true) so 20MB PDFs never stall page 1!
      const loadingTask = mod.getDocument({ url, disableAutoFetch: true, disableStream: false, disableRange: false });
      const loaded = await loadingTask.promise;
      if (studyId !== currentId) {
        pdfDocCache.set(studyId, loaded);
        return;
      }
      pdfDoc = loaded;
      pdfDocCache.set(studyId, loaded);
      if (pdfDocCache.size > 3) {
        const oldestKey = pdfDocCache.keys().next().value;
        if (oldestKey && oldestKey !== studyId) {
          try { pdfDocCache.get(oldestKey).destroy(); } catch { /* ignore */ }
          pdfDocCache.delete(oldestKey);
        }
      }
      // Upgrade currently visible pages to crisp vector PDF.js canvas seamlessly
      const cr = origCanvas.getBoundingClientRect();
      for (const rec of origPageEls) {
        const r = rec.wrap.getBoundingClientRect();
        if (r.bottom >= cr.top - 700 && r.top <= cr.bottom + 700) renderOrigPage(rec, true);
      }
    } catch {
      if (studyId === currentId) {
        pdfDocFailed = true;
        const cr = origCanvas.getBoundingClientRect();
        for (const rec of origPageEls) {
          const r = rec.wrap.getBoundingClientRect();
          if (r.bottom >= cr.top - 400 && r.top <= cr.bottom + 400) loadOrigPageImg(rec);
        }
      }
    }
  }

  async function renderOrigPage(rec, forceCanvas = false) {
    if (!rec || origFallback || !currentId) return;
    // Fast path: client-side PDF.js local canvas render (~15ms, crisp at any zoom!)
    if (pdfDoc && !pdfDocFailed) {
      const targetScale = Math.min(2.3, Math.max(1.35, (window.devicePixelRatio || 1.25) * origZoom * 1.15));
      if (!forceCanvas && rec.renderedZoom && Math.abs(rec.renderedZoom - targetScale) < 0.15) return;
      if (rec.rendering) return;
      rec.rendering = true;
      try {
        const pdfPage = await pdfDoc.getPage(rec.page);
        if (!rec.wrap.isConnected) return;
        const baseVp = pdfPage.getViewport({ scale: 1 });
        const cssW = Math.max(320, rec.wrap.clientWidth || Math.round(860 * origZoom));
        const dpr = Math.min(2.2, window.devicePixelRatio || 1.25);
        const effScale = Math.min(3.0, (cssW * dpr) / Math.max(1, baseVp.width));
        const vp = pdfPage.getViewport({ scale: effScale });
        const c = rec.canvas;
        c.width = Math.round(vp.width);
        c.height = Math.round(vp.height);
        c.hidden = false;
        const ctx = c.getContext('2d', { alpha: false });
        if (ctx) {
          ctx.fillStyle = '#ffffff';
          ctx.fillRect(0, 0, c.width, c.height);
          await pdfPage.render({ canvasContext: ctx, viewport: vp }).promise;
          rec.renderedZoom = targetScale;
          rec.loaded = true;
          rec.img.hidden = true;
          rec.wrap.classList.add('loaded');
          rec.wrap.classList.remove('err');
          const oldErr = rec.wrap.querySelector('.st-orig-retry');
          if (oldErr) oldErr.remove();
        }
      } catch {
        loadOrigPageImg(rec);
      } finally {
        rec.rendering = false;
      }
      return;
    }
    // Instant path: paint ANY visible page immediately via ultra-fast ~95 KB server JPEG (zero blank wait!)
    loadOrigPageImg(rec);
  }

  function loadOrigPageImg(rec, retry = 0) {
    if (!rec || (rec.loaded && retry === 0) || origFallback || !currentId) return;
    rec.loaded = true;
    rec.img.hidden = false;
    rec.img.setAttribute('fetchpriority', rec.page <= 2 || Math.abs(rec.page - origPage) <= 1 ? 'high' : 'auto');
    const base = authedUrl(`/api/studies/${enc(currentId)}/page/${rec.page}.jpg`);
    const url = retry > 0 ? `${base}${base.includes('?') ? '&' : '?'}r=${retry}&t=${Date.now()}` : base;
    rec.wrap.classList.remove('err');
    const oldErr = rec.wrap.querySelector('.st-orig-retry');
    if (oldErr) oldErr.remove();
    rec.img.onerror = () => {
      if (pdfDoc && !pdfDocFailed) { renderOrigPage(rec, true); return; }
      if (retry < 2) {
        setTimeout(() => { if (rec.wrap.isConnected) loadOrigPageImg(rec, retry + 1); }, 1100 * (retry + 1));
        return;
      }
      rec.loaded = false;
      rec.wrap.classList.add('err');
      if (!rec.wrap.querySelector('.st-orig-retry')) {
        const pdfUrl = authedUrl(`/api/studies/${enc(currentId)}/original`);
        rec.wrap.appendChild(h('div.st-orig-retry', null,
          h('span.dim', null, `Page ${rec.page} failed to load`),
          h('div.st-orig-retry-acts', null,
            h('button.btn.brand.sm', { type: 'button', onclick: () => loadOrigPageImg(rec, 1) }, 'Retry page'),
            h('a.btn.ghost.sm', { href: pdfUrl, target: '_blank', rel: 'noopener' }, 'Open PDF ↗'))));
      }
    };
    rec.img.onload = () => {
      rec.wrap.classList.add('loaded');
      rec.wrap.classList.remove('err');
    };
    rec.img.src = url;
  }

  function clearOriginalPages() {
    if (origIo) { origIo.disconnect(); origIo = null; }
    // Keep pdfDoc cached in pdfDocCache for 0ms switching back to this paper!
    pdfDoc = null;
    pdfDocId = null;
    pdfDocFailed = false;
    origPageEls = [];
    origFallback = false;
    clear(origPagesEl);
  }

  // Click-and-drag glowing yellow Lantern spotlight on ANY PDF page (works naturally anytime, even with Lantern OFF or in Zen Mode!)
  function wirePageLasso(wrap, pg) {
    wrap.addEventListener('pointerdown', (e) => {
      if (e.pointerType !== 'mouse' || e.button !== 0) return;
      if (e.target.closest('.st-orig-retry, a')) return;
      const rect = wrap.getBoundingClientRect();
      if (rect.width < 20 || rect.height < 20) return;
      const sx = Math.max(0, Math.min(1, (e.clientX - rect.left) / rect.width));
      const sy = Math.max(0, Math.min(1, (e.clientY - rect.top) / rect.height));
      lasso = {
        page: pg, wrap, rect, pid: e.pointerId,
        startX: e.clientX, startY: e.clientY,
        sx, sy, ex: sx, ey: sy, dragged: false, boxEl: null,
      };
      try { wrap.setPointerCapture(e.pointerId); } catch { /* ignore */ }
    });
    wrap.addEventListener('pointermove', (e) => {
      if (!lasso || lasso.wrap !== wrap || e.pointerId !== lasso.pid) return;
      const dist = Math.hypot(e.clientX - lasso.startX, e.clientY - lasso.startY);
      if (!lasso.dragged && dist < 8) return;
      if (!lasso.dragged) {
        lasso.dragged = true;
        lasso.boxEl = h('div.st-lasso-box', null, h('span.st-lasso-tag', null, 'Release for Lantern'));
        wrap.appendChild(lasso.boxEl);
        wrap.classList.add('st-lassoing');
      }
      const r = lasso.rect;
      lasso.ex = Math.max(0, Math.min(1, (e.clientX - r.left) / r.width));
      lasso.ey = Math.max(0, Math.min(1, (e.clientY - r.top) / r.height));
      const x0 = Math.min(lasso.sx, lasso.ex), x1 = Math.max(lasso.sx, lasso.ex);
      const y0 = Math.min(lasso.sy, lasso.ey), y1 = Math.max(lasso.sy, lasso.ey);
      lasso.boxEl.style.left = `${(x0 * 100).toFixed(2)}%`;
      lasso.boxEl.style.top = `${(y0 * 100).toFixed(2)}%`;
      lasso.boxEl.style.width = `${Math.max(0.5, (x1 - x0) * 100).toFixed(2)}%`;
      lasso.boxEl.style.height = `${Math.max(0.5, (y1 - y0) * 100).toFixed(2)}%`;
    });
    const finishLasso = (e, cancelled = false) => {
      if (!lasso || lasso.wrap !== wrap || e.pointerId !== lasso.pid) return;
      const cur = lasso;
      lasso = null;
      try { wrap.releasePointerCapture(e.pointerId); } catch { /* ignore */ }
      wrap.classList.remove('st-lassoing');
      if (cur.boxEl) cur.boxEl.remove();
      if (cancelled) return;
      if (cur.dragged) {
        suppressClickUntil = performance.now() + 300;
        const x0 = Math.min(cur.sx, cur.ex), x1 = Math.max(cur.sx, cur.ex);
        const y0 = Math.min(cur.sy, cur.ey), y1 = Math.max(cur.sy, cur.ey);
        if ((x1 - x0) * cur.rect.width >= 14 || (y1 - y0) * cur.rect.height >= 12) {
          setDocked(false);
          openLanternRegion(cur.page, [x0, y0, x1, y1]);
        }
        return;
      }
      // Single click on an unmapped diagram/image area while Lantern is ON: explain that visual region directly!
      if (tour && tour.gid === 'lantern' && !e.target.closest('.st-orig-hit')) {
        const cx = cur.sx, cy = cur.sy;
        const bx = [Math.max(0.05, cx - 0.34), Math.max(0.04, cy - 0.14), Math.min(0.95, cx + 0.34), Math.min(0.96, cy + 0.14)];
        setDocked(false);
        openLanternRegion(cur.page, bx);
      }
    };
    wrap.addEventListener('pointerup', (e) => finishLasso(e, false));
    wrap.addEventListener('pointercancel', (e) => finishLasso(e, true));
  }

  function ensureOriginalPages() {
    if (!currentId || !paper || !paper.has_pdf) return;
    if (!paper.page_count) {
      if (!origFallback) {
        origFallback = true;
        const pdfUrl = authedUrl(`/api/studies/${enc(currentId)}/original`);
        origPagesEl.replaceChildren(
          h('iframe.st-pdf-embed', { src: pdfUrl, title: 'Original PDF paper' }));
      }
      renderPdfControls();
      return;
    }
    if (origPageEls.length === Math.max(1, paper.page_count || 1) && origPagesEl.childElementCount > 0) {
      initClientPdf(currentId);
      renderPdfControls();
      return;
    }
    clearOriginalPages();
    const total = Math.max(1, paper.page_count || 1);
    const sizes = Array.isArray(paper.page_sizes) ? paper.page_sizes : [];

    // Group readable paragraphs with bbox by page so clicking directly on the PDF jumps Lantern there
    const parasByPage = new Map();
    for (const p of (paper.paras || [])) {
      if (!p.page || !Array.isArray(p.bbox) || p.bbox.length !== 4) continue;
      if (p.kind !== 'p' && p.kind !== 'eq' && p.kind !== 'fig') continue;
      if (!parasByPage.has(p.page)) parasByPage.set(p.page, []);
      parasByPage.get(p.page).push(p);
    }

    const frag = document.createDocumentFragment();
    for (let pg = 1; pg <= total; pg++) {
      const sz = sizes[pg - 1];
      const aspect = (Array.isArray(sz) && sz[0] > 0 && sz[1] > 0) ? `${sz[0]} / ${sz[1]}` : '612 / 792';
      const canvas = h('canvas.st-orig-canvas-pg', { hidden: true });
      const img = h('img.st-orig-img', { alt: `Page ${pg}`, draggable: 'false', decoding: 'async', hidden: true });
      const hlEl = h('div.st-orig-hl', { hidden: true });
      const hitsEl = h('div.st-orig-hits');
      const pgParas = parasByPage.get(pg) || [];
      for (const p of pgParas) {
        const [x0, y0, x1, y1] = p.bbox;
        const w = Math.max(2, (x1 - x0) * 100);
        const ht = Math.max(1.4, (y1 - y0) * 100);
        const area = (x1 - x0) * (y1 - y0);
        const isVisualOrScan = p.kind === 'fig' || (area >= 0.08 && looksNoisyScan(p.text));
        hitsEl.appendChild(h('button', {
          type: 'button',
          class: 'st-orig-hit' + (isVisualOrScan ? ' is-fig' : ''),
          'data-i': String(p.i),
          title: isVisualOrScan ? 'Click or drag to have Lantern explain this figure/diagram' : p.kind === 'eq' ? 'Ask Lantern to explain this equation' : 'Ask Lantern to explain this paragraph (or drag anywhere to spotlight)',
          style: {
            left: `${Math.max(0, x0 * 100).toFixed(2)}%`,
            top: `${Math.max(0, y0 * 100).toFixed(2)}%`,
            width: `${Math.min(100, w).toFixed(2)}%`,
            height: `${Math.min(100, ht).toFixed(2)}%`,
          },
          onclick: (e) => {
            e.stopPropagation();
            if (performance.now() < suppressClickUntil) return;
            if (!tour) return;
            setDocked(false);
            if (isVisualOrScan) openLanternRegion(p.page, p.bbox);
            else openLantern(p.i);
          },
        }));
      }
      const badge = h('span.st-orig-pgbadge.micro', null, String(pg));
      const wrap = h('div.st-orig-page', { 'data-page': String(pg), style: { aspectRatio: aspect } }, canvas, img, hitsEl, hlEl, badge);
      wirePageLasso(wrap, pg);
      origPageEls.push({ page: pg, wrap, canvas, img, hitsEl, hlEl, loaded: false, renderedZoom: 0, rendering: false });
      frag.appendChild(wrap);
    }
    origPagesEl.appendChild(frag);
    applyOrigZoom();

    if ('IntersectionObserver' in window) {
      origIo = new IntersectionObserver((entries) => {
        for (const en of entries) {
          if (!en.isIntersecting) continue;
          const pg = Number(en.target.dataset.page);
          const rec = origPageEls[pg - 1];
          if (rec) renderOrigPage(rec);
        }
      }, { root: origCanvas, rootMargin: '600px 0px' });
      for (const rec of origPageEls) origIo.observe(rec.wrap);
    }
    // Kick off client-side PDF.js download ONCE + paint first 2 pages right away
    initClientPdf(currentId);
    for (let i = 0; i < Math.min(2, origPageEls.length); i++) renderOrigPage(origPageEls[i]);
    updateOriginalHighlight(false);
  }

  function updateOriginalHighlight(scrollIntoView = true) {
    for (const rec of origPageEls) {
      rec.hlEl.hidden = true;
      rec.wrap.classList.remove('st-orig-active');
    }
    if (!tour || !origHighlight || !origPageEls.length) return;
    const rec = origPageEls[origHighlight.page - 1];
    if (!rec) return;
    renderOrigPage(rec);
    rec.wrap.classList.add('st-orig-active');
    if (Array.isArray(origHighlight.bbox) && origHighlight.bbox.length === 4) {
      const [x0, y0, x1, y1] = origHighlight.bbox;
      const padX = 0.008, padY = 0.005;
      const lx = Math.max(0, x0 - padX);
      const ty = Math.max(0, y0 - padY);
      const rw = Math.min(1 - lx, Math.max(0.03, (x1 - x0) + padX * 2));
      const rh = Math.min(1 - ty, Math.max(0.018, (y1 - y0) + padY * 2));
      rec.hlEl.hidden = false;
      rec.hlEl.setAttribute('data-hue', origHighlight.hue || 'sun');
      rec.hlEl.style.left = `${(lx * 100).toFixed(2)}%`;
      rec.hlEl.style.top = `${(ty * 100).toFixed(2)}%`;
      rec.hlEl.style.width = `${(rw * 100).toFixed(2)}%`;
      rec.hlEl.style.height = `${(rh * 100).toFixed(2)}%`;
    }
    if (scrollIntoView) scrollToOrigPage(origHighlight.page, origHighlight.bbox, true);
  }

  function syncOriginalToPara(p, hue = 'sun', scrollIntoView = true) {
    if (!paper || !paper.has_pdf || !p) return;
    if (p.page && p.page >= 1) {
      origPage = p.page;
      saveReadingPos(currentId, { page: origPage, para: p.i });
      origHighlight = { page: p.page, bbox: p.bbox || null, hue, i: p.i };
      if (viewMode !== 'reader') {
        ensureOriginalPages();
        updateOriginalHighlight(scrollIntoView);
      }
    }
  }

  function renderPdfControls() {
    if (zenMode) renderZenFab();
    if (!currentId || !paper || !paper.has_pdf || viewMode === 'reader') {
      pdfCtrlEl.hidden = true;
      return;
    }
    pdfCtrlEl.hidden = false;
    const total = Math.max(1, paper.page_count || 1);
    origPage = Math.max(1, Math.min(origPage, total));
    const pdfUrl = authedUrl(`/api/studies/${enc(currentId)}/original`);
    pdfCtrlEl.replaceChildren(
      h('span.st-bar-sep'),
      h('button.btn.ghost.icon.sm', { title: 'Previous page', disabled: origPage <= 1, onclick: () => scrollToOrigPage(origPage - 1) }, chev('l')),
      h('span.micro.st-orig-pg', null, `${origPage} / ${total}`),
      h('button.btn.ghost.icon.sm', { title: 'Next page', disabled: origPage >= total, onclick: () => scrollToOrigPage(origPage + 1) }, chev('r')),
      h('span.st-bar-sep'),
      h('button.btn.ghost.sm.st-zoom-btn', { title: 'Zoom out', onclick: () => { origZoom = Math.max(0.65, +(origZoom - 0.12).toFixed(2)); applyOrigZoom(); } }, '−'),
      h('span.micro.dim.st-zoom-val', null, `${Math.round(origZoom * 100)}%`),
      h('button.btn.ghost.sm.st-zoom-btn', { title: 'Zoom in', onclick: () => { origZoom = Math.min(1.9, +(origZoom + 0.12).toFixed(2)); applyOrigZoom(); } }, '+'),
      h('a.btn.ghost.sm', { href: pdfUrl, target: '_blank', rel: 'noopener', title: 'Open raw PDF in new tab' }, 'PDF ↗'),
    );
  }

  function detectCurrentOrigPage() {
    if (!origPageEls.length) return origPage;
    const cr = origCanvas.getBoundingClientRect();
    const midY = cr.top + cr.height * 0.34;
    let best = origPage;
    let bestDist = Infinity;
    for (const item of origPageEls) {
      const r = item.wrap.getBoundingClientRect();
      if (r.top <= midY && r.bottom >= midY) return item.page;
      const d = Math.abs((r.top + r.bottom) / 2 - midY);
      if (d < bestDist) { bestDist = d; best = item.page; }
    }
    return best;
  }

  function firstParaOnPage(pg) {
    if (!paper || !paper.paras) return 0;
    const readable = paper.paras.filter((p) => p.kind === 'p' || p.kind === 'eq' || p.kind === 'fig');
    if (!readable.length) return 0;
    const onPg = readable.filter((p) => p.page === pg);
    if (onPg.length) {
      // Pick the paragraph closest to where the reader's eyes currently are on this PDF page!
      const rec = origPageEls[pg - 1];
      if (rec) {
        const cr = origCanvas.getBoundingClientRect();
        const wr = rec.wrap.getBoundingClientRect();
        if (wr.height > 40) {
          const focusFrac = Math.max(0, Math.min(1, (cr.top + cr.height * 0.32 - wr.top) / wr.height));
          let best = onPg[0], bestD = Infinity;
          for (const p of onPg) {
            if (!Array.isArray(p.bbox) || p.bbox.length !== 4) continue;
            const mid = (p.bbox[1] + p.bbox[3]) * 0.5;
            const d = Math.abs(mid - focusFrac);
            if (d < bestD) { bestD = d; best = p; }
          }
          return best.i;
        }
      }
      return onPg[0].i;
    }
    // Nearest paragraph by page number (never snap back to page 1!)
    const withPage = readable.filter((p) => Number(p.page) > 0);
    if (withPage.length) {
      let best = withPage[0], bestD = Infinity;
      for (const p of withPage) {
        const d = Math.abs(p.page - pg);
        if (d < bestD) { bestD = d; best = p; }
      }
      return best.i;
    }
    // If paras lack page numbers (e.g. HTML extract), map proportionally by page progress
    const totalPgs = Math.max(1, paper.page_count || 1);
    const frac = Math.max(0, Math.min(1, (pg - 1) / Math.max(1, totalPgs - 1)));
    return readable[Math.min(readable.length - 1, Math.round(frac * (readable.length - 1)))].i;
  }

  function visibleReflowPara() {
    if (!paper || !paper.paras) return 0;
    const sr = scroller.getBoundingClientRect();
    const targetY = sr.top + sr.height * 0.28;
    let bestIdx = null, bestD = Infinity;
    for (const elP of paperEl.querySelectorAll('.st-p[data-i]')) {
      const r = elP.getBoundingClientRect();
      const idx = Number(elP.dataset.i);
      if (!Number.isFinite(idx) || !isReadable(idx)) continue;
      if (r.top <= targetY && r.bottom >= targetY) return idx;
      const d = Math.abs((r.top + r.bottom) * 0.5 - targetY);
      if (d < bestD) { bestD = d; bestIdx = idx; }
    }
    return bestIdx != null ? bestIdx : firstPara(mark ? mark.i : null);
  }

  function toggleLantern() {
    if (!paper) return;
    if (tour && tour.gid === 'lantern') {
      closeTour();
      return;
    }
    setDocked(false);
    if (viewMode !== 'reader' && paper.has_pdf) {
      origPage = detectCurrentOrigPage();
      const startIdx = firstParaOnPage(origPage);
      openLantern(startIdx, false, { keepPosition: true });
    } else {
      const startIdx = visibleReflowPara();
      openLantern(startIdx, false, { keepPosition: true });
    }
  }

  // ---------- Lightbox for extracted figures ----------
  function openLightbox(p) {
    if (!p || !p.img || !currentId) return;
    const src = authedUrl(`/api/studies/${enc(currentId)}/asset/${enc(p.img)}`);
    const closeLb = () => { lightbox.hidden = true; clear(lightbox); };
    lightbox.replaceChildren(
      h('div.st-lb-backdrop', { onclick: closeLb }),
      h('div.st-lb-box', null,
        h('div.st-lb-head', null,
          h('span.micro', null, p.page ? `Figure · Page ${p.page}` : 'Figure'),
          h('span.spacer'),
          h('button.btn.ghost.sm', { onclick: () => { closeLb(); openLantern(p.i); } }, glyph('lantern', 14), 'Explain figure'),
          p.page && paper && paper.has_pdf ? h('button.btn.ghost.sm', { onclick: () => { closeLb(); setViewMode('original', true); scrollToOrigPage(p.page, p.bbox || null, true); } }, icon('book', 13), `Page ${p.page}`) : null,
          h('a.btn.ghost.sm', { href: src, download: p.img }, icon('download', 13), 'Save'),
          h('button.btn.ghost.icon.sm', { title: 'Close (Esc)', onclick: closeLb }, icon('x', 15))),
        h('div.st-lb-imgwrap.scroll', null, h('img.st-lb-img', { src, alt: p.caption || 'Figure' })),
        p.caption ? h('div.st-lb-cap', null, p.caption) : null),
    );
    lightbox.hidden = false;
  }

  // ---------- Eye-Comfort & Typography Studio Popover ----------
  function renderTypo() {
    const brVal = Math.max(80, Math.min(125, Number(prefs.bright) || 105));
    const brLbl = h('span.micro.mono.st-br-val', null, `${brVal}%`);
    const brSlider = h('input.st-br-range', {
      type: 'range', min: '80', max: '125', step: '5', value: String(brVal),
      'aria-label': 'Text brightness',
      oninput: (e) => {
        prefs.bright = Number(e.target.value);
        setText(brLbl, `${prefs.bright}%`);
        savePrefs();
        applyPrefs();
      },
    });
    typoPop.replaceChildren(
      h('div.st-typo-row', null,
        h('span.micro.dim', null, 'Theme'),
        h('div.st-swatches', null, SURFACES.map((sf) => h('button', {
          type: 'button',
          class: 'st-swatch' + (prefs.surface === sf.id ? ' on' : ''),
          title: sf.name,
          'aria-label': sf.name,
          'aria-pressed': String(prefs.surface === sf.id),
          style: { background: sf.swatch, color: sf.ring },
          onclick: () => { prefs.surface = sf.id; savePrefs(); applyPrefs(); renderTypo(); },
        }, sf.name.split(' ')[0])))),
      h('div.st-typo-row', null,
        h('span.micro.dim', null, 'Brightness'),
        brSlider, brLbl),
      h('div.st-typo-row', null,
        h('span.micro.dim', null, 'Size'),
        [['sm', 'A−'], ['md', 'A'], ['lg', 'A+'], ['xl', 'XL']].map(([sz, lbl]) => h('button', {
          type: 'button',
          class: 'btn ghost sm' + (prefs.size === sz ? ' on' : ''),
          onclick: () => { prefs.size = sz; savePrefs(); applyPrefs(); renderTypo(); },
        }, lbl))),
      h('div.st-typo-row', null,
        h('span.micro.dim', null, 'Font'),
        [['serif', 'Serif'], ['sans', 'Sans']].map(([ft, lbl]) => h('button', {
          type: 'button',
          class: 'btn ghost sm' + (prefs.font === ft ? ' on' : ''),
          onclick: () => { prefs.font = ft; savePrefs(); applyPrefs(); renderTypo(); },
        }, lbl))),
      h('div.st-typo-row', null,
        h('span.micro.dim', null, 'Spacing'),
        [['compact', 'Compact'], ['comfort', 'Comfort'], ['airy', 'Airy']].map(([ld, lbl]) => h('button', {
          type: 'button',
          class: 'btn ghost sm' + ((prefs.leading || 'comfort') === ld ? ' on' : ''),
          onclick: () => { prefs.leading = ld; savePrefs(); applyPrefs(); renderTypo(); },
        }, lbl))),
    );
  }
  function toggleTypo() {
    typoPop.hidden = !typoPop.hidden;
    if (!typoPop.hidden) renderTypo();
  }

  // ---------- Guide cards & Header ----------
  function stateLine(gid, g) {
    if (!g) return '';
    if (g.state === 'off') return 'Not asked to read this one';
    if (g.state === 'waiting') return study && study.status === 'failed' ? 'The document could not be opened' : 'Waiting for the document';
    if (g.state === 'working') return g.note || 'Reading';
    if (g.state === 'failed') return g.error || 'Something went wrong';
    if (g.state === 'stopped') return 'Stopped before it finished';
    if (gid === 'lantern') {
      const ex = g.extra || {};
      const n = ex.explained || 0;
      const tot = ex.total || (paper ? (paper.paras || []).filter((p) => p.kind === 'p' || p.kind === 'eq' || p.kind === 'fig').length : 0);
      if (ex.packing) return `Packing for offline… ${n} / ${tot || '?'}`;
      return n ? `${n}${tot ? ` / ${tot}` : ''} explained for offline` : 'Ready when you are';
    }
    return `${(g.tour || []).length} stops ready`;
  }

  function renderCards() {
    const buildList = () => GUIDES.map((meta) => {
      const g = (study && study.guides || {})[meta.id] || {};
      const ready = meta.id === 'lantern' ? g.state !== 'off' && !!paper : g.state === 'done' && (g.tour || []).length;
      const canRun = meta.id !== 'lantern' && study && study.status === 'ready' && ['off', 'failed', 'stopped'].includes(g.state);
      const btn = ready
        ? h('button.btn.sm.st-card-go', { onclick: () => { showGuidesPop = false; guidesPop.hidden = true; openTour(meta.id); } }, meta.go, chev('r'))
        : canRun ? h('button.btn.sm.ghost', { onclick: () => runGuide(meta.id) }, g.state === 'off' ? 'Ask ' + meta.name : 'Try again') : null;
      let packBtn = null;
      if (meta.id === 'lantern' && study && study.status === 'ready' && paper) {
        const ex = g.extra || {};
        const tot = ex.total || (paper.paras || []).filter((p) => p.kind === 'p' || p.kind === 'eq' || p.kind === 'fig').length;
        const doneN = ex.explained || explains.size || 0;
        if (ex.packing) {
          packBtn = h('button.btn.sm.ghost', {
            title: 'Stop pre-explaining remaining paragraphs',
            onclick: async () => {
              try {
                await post(`/api/studies/${enc(study.id)}/explain_all/stop`);
                toast('Stopped Lantern packing');
              } catch (e) { toast('Could not stop packing', { sub: e.message, tone: 'coral' }); }
            },
          }, icon('stop', 12), `Stop (${doneN}/${tot})`);
        } else if (tot > 0 && doneN < tot) {
          packBtn = h('button.btn.sm.ghost', {
            title: 'Pre-explain all paragraphs & figures in the background so your .sabha phone download has complete offline Lantern',
            onclick: async () => {
              try {
                const r = await post(`/api/studies/${enc(study.id)}/explain_all`);
                toast('Packing all Lantern for offline', { sub: `${r.explained}/${r.total} ready — download .sabha anytime` });
              } catch (e) { toast('Could not start packing', { sub: e.message, tone: 'coral' }); }
            },
          }, icon('download', 12), `Pack all (${doneN}/${tot})`);
        } else if (tot > 0) {
          packBtn = h('button.btn.sm.ghost', {
            title: 'All paragraphs explained — download .sabha for Sabha Pocket',
            onclick: () => openExportUrl(`/api/studies/${enc(study.id)}/export.sabha`),
          }, icon('download', 12), '.sabha ready');
        }
      }
      const isOn = tour && tour.gid === meta.id;
      return h('div', { class: `st-card ${g.state || ''}${isOn ? ' on' : ''}`, 'data-hue': meta.hue },
        h('div.st-card-top', null, h('span.st-glyph', null, glyph(meta.id, 18)),
          h('div.st-card-names', null, h('div.st-card-name', null, meta.name), h('div.micro.st-card-role', null, meta.role))),
        h('div.st-card-line', null, stateLine(meta.id, g)),
        h('div.st-card-foot', null, btn, packBtn));
    });
    clear(cardsEl);
    cardsEl.append(...buildList());
    clear(guidesPop);
    if (showGuidesPop) {
      guidesPop.append(
        h('div.st-gpop-head', null,
          h('span.micro', null, 'Reading Guides'),
          h('span.spacer'),
          h('button.btn.ghost.icon.sm', { onclick: () => { showGuidesPop = false; guidesPop.hidden = true; } }, icon('x', 13))),
        h('div.st-gpop-grid', null, ...buildList()));
    }
    guidesPop.hidden = !showGuidesPop;
  }

  function renderFiguresStrip() {
    clear(figsStripEl);
    const figs = (paper && paper.paras || []).filter((p) => p.kind === 'fig' && p.img);
    if (!showFiguresStrip || !figs.length) { figsStripEl.hidden = true; return; }
    figsStripEl.hidden = false;
    figsStripEl.append(
      h('div.st-figstrip-head', null, h('span.micro', null, `Figures in this document (${figs.length})`),
        h('span.spacer'),
        h('button.btn.ghost.icon.sm', { onclick: () => { showFiguresStrip = false; figsStripEl.hidden = true; renderHead(); } }, icon('x', 13))),
      h('div.st-figstrip-row.scroll', null, figs.map((f) => h('button.st-figthumb', {
        type: 'button',
        title: f.caption || 'Jump to figure',
        onclick: () => {
          if (viewMode === 'original' && f.page) {
            scrollToOrigPage(f.page, f.bbox || null, true);
          } else {
            const elFig = paraEl(f.i);
            if (elFig) bring(elFig);
          }
          openLightbox(f);
        },
      },
        h('img', { src: authedUrl(`/api/studies/${enc(currentId)}/asset/${enc(f.img)}`), alt: f.caption || 'Figure', loading: 'lazy' }),
        h('span.st-figthumb-cap.ellipsis', null, f.caption || (f.page ? `Page ${f.page}` : 'Figure'))))),
    );
  }

  function renderOutline() {
    clear(outlineEl);
    const secs = (paper && paper.sections) || [];
    if (!showOutline || !secs.length) { outlineEl.hidden = true; return; }
    outlineEl.hidden = false;
    outlineEl.append(
      h('div.st-outline-head', null, h('span.micro', null, 'Sections'), h('span.spacer'),
        h('button.btn.ghost.icon.sm', { onclick: () => { showOutline = false; outlineEl.hidden = true; renderHead(); } }, icon('x', 13))),
      h('div.st-outline-list', null, secs.map((s) => h('button.st-outline-item', {
        type: 'button',
        onclick: () => {
          const fp = paper.paras[s.first];
          if (viewMode === 'original' && fp && fp.page) {
            scrollToOrigPage(fp.page, fp.bbox || null, true);
          } else {
            const target = paraEl(s.first);
            if (target) bring(target);
          }
          showOutline = false; outlineEl.hidden = true; renderHead();
        },
      }, s.title))),
    );
  }

  function renderHead() {
    const s = study;
    if (!s) return;
    const p = s.paper;
    const docTitle = (p && p.title) || s.title || 'Document';
    setText(titleEl, docTitle);
    setText(topTitleEl, docTitle);
    topTitleEl.title = docTitle;
    clear(metaEl);
    if (p) {
      const who = (p.authors || []).slice(0, 4).join(', ') + ((p.authors || []).length > 4 ? ' and others' : '');
      if (who) metaEl.append(h('span', null, who));
      if (p.url) metaEl.append(h('a', { href: p.url, target: '_blank', rel: 'noopener' }, p.url.replace(/^https?:\/\//, '')));
      else if (p.filename) metaEl.append(h('span.mono', null, p.filename));
      const bits = [];
      if (p.n_words) bits.push(`${fmtNum(p.n_words)} words · ~${Math.max(1, Math.round(p.n_words / 230))} min`);
      if (p.page_count) bits.push(`${p.page_count} pages`);
      if (p.n_figures) bits.push(`${p.n_figures} figures`);
      if (p.n_equations) bits.push(`${p.n_equations} equations`);
      if (bits.length) metaEl.append(h('span', null, bits.join(' · ')));
    } else if (s.source) metaEl.append(h('span', null, s.source));
    const busy = s.status === 'fetching' || Object.values(s.guides).some((g) => BUSY.includes(g.state));
    statusEl.className = 'st-status ' + (s.status === 'failed' ? 'failed' : busy ? 'busy' : 'ready');
    statusEl.title = s.status === 'fetching' ? 'Getting the document' : s.status === 'failed' ? 'Could not open' : busy ? 'Guides are reading' : 'Ready';
    setText(statusEl, '');
    renderPdfControls();
    clear(headActs);
    if (s.status === 'ready') {
      // Prominent sleek Lantern ON/OFF toggle: OFF = pure untouched arXiv paper, ON = guided walkthrough
      const lanternOn = !!(tour && tour.gid === 'lantern');
      headActs.append(h('button', {
        type: 'button',
        class: 'st-lantern-toggle' + (lanternOn ? ' on' : ''),
        'data-hue': 'sun',
        'aria-pressed': String(lanternOn),
        title: lanternOn ? 'Turn Lantern OFF to read the paper untouched' : 'Turn Lantern ON to walk through the paper paragraph by paragraph',
        onclick: toggleLantern,
      },
        glyph('lantern', 14),
        h('span', null, 'Lantern'),
        h('span.st-sw-track', null, h('i.st-sw-thumb'))));

      // Zen Mode button (zero distraction to your vision)
      headActs.append(h('button', {
        type: 'button',
        class: 'btn ghost sm' + (zenMode ? ' on' : ''),
        title: 'Zen mode — hide all UI chrome for distraction-free reading (Z)',
        onclick: () => setZen(!zenMode),
      }, icon('expand', 13), 'Zen'));

      // Compact Guides dropdown (Atlas, Vernier, Horizon)
      const otherActive = !!(tour && tour.gid !== 'lantern');
      headActs.append(h('button', {
        type: 'button',
        class: 'btn ghost sm st-guides-btn' + (showGuidesPop || otherActive ? ' on' : ''),
        title: 'Atlas, Vernier & Horizon guides',
        onclick: (e) => { e.stopPropagation(); showGuidesPop = !showGuidesPop; renderCards(); renderHead(); },
      },
        h('span.st-railmarks.sm', null, GUIDES.map((g) => h('i', { 'data-hue': g.hue, class: (s.guides[g.id] || {}).state || '' }))),
        h('span', null, otherActive ? G[tour.gid].name : 'Guides'),
        chev(showGuidesPop ? 'u' : 'd')));

      // Live Lantern offline pack status & .sabha download button right next to Guides:
      // While Lantern is concurrently processing all paragraphs, shows live progress (Packing x/y);
      // once 100% done, lights up as a crisp highlighted ".sabha" download button!
      const lextra = (s.guides && s.guides.lantern && s.guides.lantern.extra) || {};
      const totalReadable = lextra.total || (paper ? (paper.paras || []).filter((x) => x.kind === 'p' || x.kind === 'eq' || x.kind === 'fig').length : 0);
      const doneReadable = Math.max(Number(lextra.explained) || 0, explains.size || 0);
      const isPacking = !!lextra.packing;
      const allPacked = totalReadable > 0 && doneReadable >= totalReadable && !isPacking;
      if (allPacked) {
        headActs.append(h('button.btn.brand.sm', {
          title: `All ${totalReadable} Lantern explanations complete — download .sabha for Sabha Pocket`,
          onclick: () => openExportUrl(`/api/studies/${enc(s.id)}/export.sabha`),
        }, icon('download', 13), '.sabha'));
      } else if (isPacking) {
        headActs.append(h('span.btn.ghost.sm', {
          style: { cursor: 'default', opacity: '0.88' },
          title: `Lantern is concurrently explaining all ${totalReadable} passages — .sabha download activates automatically when complete`,
        }, glyph('lantern', 13), `Packing ${doneReadable}/${totalReadable}…`));
      } else if (totalReadable > 0) {
        headActs.append(h('button.btn.ghost.sm', {
          title: `Process all ${totalReadable} Lantern explanations concurrently so .sabha has full offline Lantern`,
          onclick: async () => {
            try {
              const r = await post(`/api/studies/${enc(s.id)}/explain_all`);
              toast('Lantern packing started', { sub: `Processing ${r.total - r.explained} passages concurrently — .sabha appears when complete` });
              refresh();
            } catch (e) { toast('Could not start Lantern pack', { sub: e.message, tone: 'coral' }); }
          },
        }, glyph('lantern', 13), `Pack Lantern (${doneReadable}/${totalReadable})`));
      } else {
        headActs.append(h('button.btn.brand.sm', {
          title: 'Download portable .sabha bundle for Sabha Pocket phone app',
          onclick: () => openExportUrl(`/api/studies/${enc(s.id)}/export.sabha`),
        }, icon('download', 13), '.sabha'));
      }

      // Clean Paper (as-is PDF) vs Reflow switch
      if (paper && paper.has_pdf) {
        const modes = innerWidth >= 1220
          ? [['original', 'Paper'], ['reader', 'Reflow'], ['split', 'Split']]
          : [['original', 'Paper'], ['reader', 'Reflow']];
        headActs.append(segmentedSwitch(modes, viewMode, (m) => setViewMode(m, true), 'Paper view'));
      }

      if (paper && paper.sections && paper.sections.length > 1) {
        headActs.append(h('button', {
          class: 'btn ghost sm' + (showOutline ? ' on' : ''),
          title: 'Jump to a section',
          onclick: () => { showOutline = !showOutline; renderOutline(); renderHead(); },
        }, icon('log', 13), 'Sections'));
      }
      const nFigs = (paper && paper.n_figures) || (p && p.n_figures) || 0;
      if (nFigs > 0) {
        headActs.append(h('button', {
          class: 'btn ghost sm' + (showFiguresStrip ? ' on' : ''),
          title: 'Browse extracted figures',
          onclick: () => { showFiguresStrip = !showFiguresStrip; renderFiguresStrip(); renderHead(); },
        }, icon('image', 13), `${nFigs}`));
      }
      if (viewMode !== 'original') {
        headActs.append(h('button', {
          class: 'btn ghost sm' + (!typoPop.hidden ? ' on' : ''),
          title: 'Reflow typography & theme',
          onclick: toggleTypo,
        }, 'Aa'));
      }
      const saveBtn = h('button.btn.ghost.sm', {
        title: 'Save analyzed document to box & cloud archive',
        onclick: async () => {
          saveBtn.disabled = true;
          try {
            const r = await post(`/api/studies/${enc(s.id)}/save`);
            const li = list.find((x) => x.id === s.id);
            if (li && r.in_cloud) { li.in_cloud = true; renderRail(); }
            toast(r.in_cloud ? 'Saved to cloud archive' : 'Saved on this box');
          } catch (err) { toast('Could not save', { sub: err.message, tone: 'coral' }); }
          finally { saveBtn.disabled = false; }
        },
      }, icon('check', 13), 'Save');
      headActs.append(
        saveBtn,
        h('button.btn.ghost.sm', { title: 'Download full analysis as Markdown', onclick: () => openExportUrl(`/api/studies/${enc(s.id)}/export.md?download=1`) }, 'MD'),
        h('button.btn.ghost.sm', { title: 'Open offline HTML report', onclick: () => openExportUrl(`/api/studies/${enc(s.id)}/export.html`) }, 'HTML'));
    }
    if (zenMode) renderZenFab();
    errEl.hidden = !s.error; setText(errEl, s.error || '');
    renderCards();
  }

  function renderPaper() {
    clear(paperEl);
    lampBtn.hidden = true;
    if (!paper) {
      if (study && study.status === 'fetching') paperEl.append(h('div.st-ghost', null, h('i'), h('i'), h('i'), h('i')));
      return;
    }
    const abs = study && study.paper && study.paper.abstract;
    if (abs) paperEl.append(h('section.st-abstract', null, h('div.micro', null, 'abstract'), h('p', null, abs)));
    let sec = -1;
    let lastPage = 0;
    for (const p of paper.paras) {
      if (p.sec !== sec) { sec = p.sec; const t = (paper.sections[sec] || {}).title; if (t) paperEl.append(h('h2.st-sec', null, t)); }
      if (paper.has_pdf && p.page && p.page !== lastPage) {
        lastPage = p.page;
        paperEl.append(h('div.st-pagemark', null,
          h('button.st-pagepill', {
            type: 'button',
            title: `View original page ${p.page}`,
            onclick: () => { origPage = p.page; setViewMode(innerWidth >= 1100 ? 'split' : 'original'); },
          }, icon('book', 11), `Page ${p.page}`)));
      }
      if (p.kind === 'eq' && p.img) {
        const eqUrl = authedUrl(`/api/studies/${enc(currentId)}/asset/${enc(p.img)}`);
        const eqEl = h('div.st-p.st-eq', { 'data-i': p.i, 'data-kind': 'eq', onclick: () => { setDocked(false); openLantern(p.i); } },
          h('div.st-eq-body', null,
            h('img.st-eq-img', { src: eqUrl, alt: p.text || 'Equation', loading: 'lazy' })),
          h('div.st-eq-bar', null,
            p.eq_num ? h('span.micro.mono.st-eq-num', null, `Eq ${p.eq_num}`) : h('span.micro.dim', null, 'Equation'),
            h('span.spacer'),
            h('button.btn.ghost.sm.st-eq-ask', {
              type: 'button',
              title: 'Lantern breaks down this equation symbol by symbol',
              onclick: (e) => { e.stopPropagation(); setDocked(false); openLantern(p.i); },
            }, glyph('lantern', 13), 'Explain equation')));
        paperEl.append(eqEl);
        continue;
      }
      if (p.kind === 'fig' && p.img) {
        const imgUrl = authedUrl(`/api/studies/${enc(currentId)}/asset/${enc(p.img)}`);
        const capNode = h('figcaption.st-fig-cap');
        if (p.caption) paintPara(capNode, p.caption);
        const figEl = h('figure.st-p.st-fig', { 'data-i': p.i, 'data-kind': 'fig' },
          h('div.st-fig-frame', null,
            h('img.st-fig-img', { src: imgUrl, alt: p.caption || 'Document figure', loading: 'lazy', onclick: () => openLightbox(p) }),
            h('div.st-fig-acts', null,
              h('button.btn.sm.ghost', { type: 'button', title: 'Zoom figure', onclick: (e) => { e.stopPropagation(); openLightbox(p); } }, icon('expand', 12), 'Zoom'),
              h('button.btn.sm.ghost', { type: 'button', title: 'Lantern explains this figure', onclick: (e) => { e.stopPropagation(); setDocked(false); openLantern(p.i); } }, glyph('lantern', 13), 'Explain'))),
          p.caption ? capNode : null);
        paperEl.append(figEl);
        continue;
      }
      const table = p.kind === 'p' && /^\|/.test(p.text);
      const node = h(p.kind === 'h' ? 'h3' : table ? 'pre' : 'p', { class: `st-p${p.kind === 'h' ? ' st-sub' : ''}${table ? ' st-table' : ''}`, 'data-i': p.i, 'data-kind': p.kind });
      paintPara(node, p.text);
      paperEl.append(node);
    }
    renderFiguresStrip();
    renderOutline();
  }

  // ---------- real-time WS updates + live token streaming for Lantern, Region Spotlight & Ask ----------
  const lanternStreams = new Map(); // `${sid}:${i}` -> { slot, sv, started }
  const regionStreams = new Map();  // reqId -> { slot, sv, started }
  const askStreams = new Map();     // reqId -> { box, sv, started }
  let askSeq = 0;

  subscribe('study', (ev) => {
    const t = ev && ev.type;
    const d = ev && ev.data;
    if (!d || !d.id) return;
    if (t === 'study.lantern_delta' && d.id === currentId && d.delta) {
      const key = `${d.id}:${d.i}`;
      const st = lanternStreams.get(key);
      if (st && tour && tour.gid === 'lantern' && !tour.region && tour.i === d.i) {
        if (!st.started) { st.started = true; st.slot.replaceChildren(st.sv.el); }
        st.sv.append(d.delta);
      }
      return;
    }
    if (t === 'study.region_delta' && d.id === currentId && d.req_id && d.delta) {
      const st = regionStreams.get(d.req_id);
      if (st && tour && tour.gid === 'lantern' && tour.region && tour.region.reqId === d.req_id) {
        if (!st.started) { st.started = true; st.slot.replaceChildren(st.sv.el); }
        st.sv.append(d.delta);
      }
      return;
    }
    if (t === 'study.ask_delta' && d.id === currentId && d.req_id && d.delta) {
      const st = askStreams.get(d.req_id);
      if (st) {
        if (!st.started) { st.started = true; st.box.lastChild.replaceWith(st.sv.el); }
        st.sv.append(d.delta);
      }
      return;
    }
    if (t !== 'study.updated') return;
    if (d.study) {
      const idx = list.findIndex((x) => x.id === d.id);
      if (idx >= 0) list[idx] = { ...list[idx], ...d.study };
      else list.unshift(d.study);
      renderRail();
    }
    if (active && d.id === currentId) {
      clearTimeout(pollT);
      pollT = setTimeout(refresh, 180);
    }
  });

  function schedule() {
    clearTimeout(pollT);
    const s = study;
    if (!s || !active) return;
    const busy = s.status === 'fetching'
      || Object.values(s.guides).some((g) => BUSY.includes(g.state))
      || !!(s.guides && s.guides.lantern && s.guides.lantern.extra && s.guides.lantern.extra.packing);
    if (busy) pollT = setTimeout(refresh, 2500);
  }
  function applyLoadedPaper(id, p) {
    if (id !== currentId || !p) return;
    paper = p;
    if (p.explains && typeof p.explains === 'object') {
      for (const [k, v] of Object.entries(p.explains)) {
        const idx = Number(k);
        if (Number.isFinite(idx) && typeof v === 'string') explains.set(idx, v);
      }
    }
    if (study) studyCache.set(id, { study, paper, explains: new Map(explains) });
    renderPaper();
    const savedPos = loadReadingPos(id);
    if (!viewModePinned) {
      setViewMode(p.has_pdf ? 'original' : 'reader', false);
    } else {
      if (viewMode !== 'reader' && p.has_pdf) ensureOriginalPages();
      renderHead();
    }
    if (savedPos && savedPos.page > 1 && p.has_pdf && p.page_count >= savedPos.page) {
      requestAnimationFrame(() => scrollToOrigPage(savedPos.page, null, false));
    }
  }

  async function refresh() {
    const id = currentId;
    if (!id) return;
    try {
      const needPaper = !paper;
      // Fire study + paper IN PARALLEL (eliminates sequential 2-RTT waterfall!)
      const [s, p] = needPaper
        ? await Promise.all([
          get(`/api/studies/${enc(id)}`),
          get(`/api/studies/${enc(id)}/paper`).catch(() => null),
        ])
        : [await get(`/api/studies/${enc(id)}`), null];
      if (id !== currentId) return;
      const wasReady = study && study.status === 'ready';
      study = s;
      if (s.status === 'ready' && (!paper || !wasReady)) {
        if (p) applyLoadedPaper(id, p);
        else await loadPaper(id);
      } else if (study && paper) {
        studyCache.set(id, { study, paper, explains: new Map(explains) });
      }
      renderHead();
      const li = list.find((x) => x.id === id);
      if (li) { li.status = s.status; li.title = s.title; li.guides = Object.fromEntries(Object.entries(s.guides).map(([k, v]) => [k, v.state])); renderRail(); }
    } catch (e) { if (e.status === 404) { open(null); return; } }
    schedule();
  }
  async function loadPaper(id) {
    try {
      const p = await get(`/api/studies/${enc(id)}/paper`);
      applyLoadedPaper(id, p);
    } catch { /* not ready yet */ }
  }
  async function runGuide(gid) {
    try { study = await post(`/api/studies/${enc(currentId)}/guides/${gid}/run`); renderHead(); schedule(); } catch (e) { toast('Could not start ' + G[gid].name, { sub: e.message, tone: 'coral' }); }
  }

  async function open(id) {
    if (!id && zenMode) setZen(false);
    closeTour();
    hideSelPill();
    lightbox.hidden = true;
    typoPop.hidden = true;
    showGuidesPop = false;
    guidesPop.hidden = true;
    showFiguresStrip = false;
    showOutline = false;
    viewMode = 'reader';
    viewModePinned = false;
    origPage = 1;
    origZoom = 1.0;
    origHighlight = null;
    clearOriginalPages();
    session.dataset.viewMode = 'reader';
    origPane.hidden = true;
    scroller.hidden = false;
    currentId = id; study = null; paper = null; explains.clear();
    try { localStorage.setItem('sabha.study', id || ''); } catch { /* ignore */ }
    renderRail();
    hero.hidden = !!id; session.hidden = !id;
    clear(paperEl); clear(cardsEl); clear(figsStripEl); clear(outlineEl);
    figsStripEl.hidden = true; outlineEl.hidden = true;
    pdfCtrlEl.hidden = true;
    progressFill.style.width = '0%';
    if (!id) { loadDriveDocs(); return; }
    scroller.scrollTop = 0;
    origCanvas.scrollTop = 0;
    // 0ms instant switch from memory cache while latest guide/pack state refreshes silently!
    const cached = studyCache.get(id);
    if (cached && cached.study && cached.paper) {
      study = cached.study;
      for (const [k, v] of cached.explains.entries()) explains.set(k, v);
      applyLoadedPaper(id, cached.paper);
      renderHead();
    }
    await refresh();
    if (!paper && study && study.status === 'fetching') renderPaper();
  }

  // ---------- floating guide window & SVG wire ----------
  let mark = null;
  let raf = 0;
  const narrow = () => innerWidth < 1100;

  function unmark() {
    if (mark) {
      const p = paraEl(mark.i);
      const item = paper && paper.paras[mark.i];
      if (p && item && item.kind !== 'fig' && item.kind !== 'eq') paintPara(p, item.text);
      mark = null;
    }
    for (const f of paperEl.querySelectorAll('.st-focus')) { f.classList.remove('st-focus'); f.removeAttribute('data-hue'); }
  }
  const paraEl = (i) => paperEl.querySelector(`.st-p[data-i="${i}"]`);

  function spot(at, hue, opts = {}) {
    unmark();
    if (!at || !paper || !paper.paras[at.i]) return null;
    const item = paper.paras[at.i];
    const shouldScroll = !opts.keepPosition;
    syncOriginalToPara(item, hue, shouldScroll);
    const p = paraEl(at.i);
    if (!p) return null;
    p.classList.add('st-focus'); p.setAttribute('data-hue', hue);
    if (item.kind !== 'fig' && item.kind !== 'eq' && at.s != null && at.e > at.s) {
      paintPara(p, item.text, at.s, at.e);
      mark = { i: at.i };
    }
    if (shouldScroll && viewMode !== 'original') bring(p);
    return p;
  }
  function bring(target) {
    const r = target.getBoundingClientRect(), sr = scroller.getBoundingClientRect();
    const top = r.top - sr.top + scroller.scrollTop - scroller.clientHeight * (narrow() ? 0.08 : 0.24);
    scroller.scrollTo({ top: Math.max(0, top), behavior: 'smooth' });
  }

  function drawWire() {
    raf = 0;
    if (!tour || win.hidden || docked || viewMode !== 'reader') return;
    raf = requestAnimationFrame(drawWire);
    const marks = paperEl.querySelectorAll('.st-hl');
    const target = marks[marks.length - 1] || paperEl.querySelector('.st-focus');
    const hide = () => { wirePath.setAttribute('d', ''); wireDot.setAttribute('cx', -10); };
    if (!target || narrow()) return hide();
    const rects = target.getClientRects();
    const r = rects[rects.length - 1] || target.getBoundingClientRect();
    const w = win.getBoundingClientRect(), sr = scroller.getBoundingClientRect(), o = wire.getBoundingClientRect();
    if (r.bottom < sr.top + 8 || r.top > sr.bottom - 8) return hide();
    const sx = w.left - 4 - o.left, sy = w.top + 38 - o.top;
    const ex = Math.min(r.right + 10 - o.left, sx - 40), ey = r.top + r.height / 2 - o.top;
    if (ex >= sx - 20) return hide();
    const dx = sx - ex;
    wirePath.setAttribute('d', `M${sx},${sy} C${sx - dx * 0.45},${sy} ${ex + dx * 0.35},${ey} ${ex},${ey}`);
    wireDot.setAttribute('cx', ex); wireDot.setAttribute('cy', ey);
  }

  function frame(gid, sub, body, foot, askFor, last = false, pageNum = null, extraSugs = null) {
    const meta = G[gid];
    const dockBtn = h('button.btn.ghost.icon.st-dock-btn', {
      title: 'Lower window to read document (H)',
      onclick: () => setDocked(true),
    }, chev('d'));
    const closeBtn = h('button.btn.ghost.icon.st-x', { title: 'Close (Esc)', onclick: closeTour }, icon('x', 15));
    const origBtn = (pageNum && paper && paper.has_pdf)
      ? h('button.st-win-orig', {
        type: 'button',
        title: `Jump to page ${pageNum} on original paper`,
        onclick: () => {
          if (viewMode === 'reader') setViewMode('original', true);
          scrollToOrigPage(pageNum, origHighlight && origHighlight.page === pageNum ? origHighlight.bbox : null, true);
        },
      }, icon('book', 12), `p. ${pageNum}`)
      : null;

    win.setAttribute('data-hue', meta.hue);
    win.setAttribute('aria-label', `${meta.name}, ${meta.role.toLowerCase()}`);
    const askIn = h('input.st-ask-in', { placeholder: `Ask ${meta.name} about this…`, 'aria-label': `Ask ${meta.name}` });
    const askOut = h('div.st-ask-out');
    const send = async (q, selection = '') => {
      q = (q || askIn.value).trim();
      if (!q) return;
      askIn.value = '';
      const box = h('div.st-answer', null, h('div.st-q', null, q), h('div.st-think', null, h('i'), h('i'), h('i')));
      askOut.append(box);
      box.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
      const reqId = `ask_${Date.now().toString(36)}_${++askSeq}`;
      const sv = createStreamView();
      askStreams.set(reqId, { box, sv, started: false });
      try {
        const payload = { guide: gid, question: q, req_id: reqId, ...askFor() };
        if (selection) payload.selection = selection;
        const r = await post(`/api/studies/${enc(currentId)}/ask`, payload);
        const st = askStreams.get(reqId);
        askStreams.delete(reqId);
        if (st && st.started) st.sv.finish(r.answer);
        else box.lastChild.replaceWith(md(r.answer));
      } catch (e) {
        askStreams.delete(reqId);
        box.lastChild.replaceWith(h('div.st-err', null, e.message));
      }
    };
    win._askDirect = send;
    askIn.addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); send(); } });

    // Swipe-down gesture on the guide window header to smoothly lower/dock on touch screens!
    const winHead = h('div.st-win-head', null, h('span.st-glyph', null, glyph(gid, 18)),
      h('div.st-win-names', null, h('div.st-win-name', null, meta.name), h('div.micro.st-win-sub', null, sub)),
      origBtn, dockBtn, closeBtn);
    let headSwipeY = null;
    winHead.addEventListener('touchstart', (e) => { if (e.touches.length === 1) headSwipeY = e.touches[0].clientY; }, { passive: true });
    winHead.addEventListener('touchmove', (e) => {
      if (headSwipeY != null && e.touches.length === 1 && e.touches[0].clientY - headSwipeY > 36) {
        headSwipeY = null;
        setDocked(true);
      }
    }, { passive: true });
    winHead.addEventListener('touchend', () => { headSwipeY = null; }, { passive: true });

    const qs = extraSugs && extraSugs.length
      ? extraSugs
      : (gid === 'atlas' && last ? ((study.guides.atlas.extra || {}).questions || []) : []);
    const inner = h('div.st-win-body.scroll', null, h('div.st-stop', null, body), askOut);
    win.replaceChildren(
      h('div.st-win-glow'),
      h('div.st-win-handle', { 'aria-hidden': 'true' }),
      winHead,
      inner,
      h('div.st-win-foot', null, foot),
      h('div.st-ask', null, qs.length ? h('div.st-sugs', null, qs.map((q) => h('button.st-sug', { onclick: () => send(q) }, q))) : null,
        h('div.st-ask-row', null, askIn, h('button.btn.ghost.icon.sm', { title: 'Ask', onclick: () => send() }, icon('send', 14)))));
    win.hidden = false;
    session.classList.add('st-touring');
    inner.scrollTop = 0;
    if (docked) renderDock();
    else if (!raf) raf = requestAnimationFrame(drawWire);
    renderHead();
  }

  function openTour(gid, idx = 0) {
    setDocked(false);
    if (gid === 'lantern') {
      if (viewMode !== 'reader' && paper && paper.has_pdf) {
        origPage = detectCurrentOrigPage();
        openLantern(firstParaOnPage(origPage), false, { keepPosition: true });
      } else {
        openLantern(visibleReflowPara(), false, { keepPosition: true });
      }
      return;
    }
    const g = study && study.guides[gid];
    if (!g || !(g.tour || []).length) return;
    tour = { gid, idx: Math.max(0, Math.min(idx, g.tour.length - 1)) };
    showStop();
  }

  function showStop() {
    const gid = tour.gid, meta = G[gid], stops = study.guides[gid].tour, k = tour.idx, s = stops[k];
    spot(s.at, meta.hue);
    const pageNum = s.at && paper && paper.paras[s.at.i] ? paper.paras[s.at.i].page : null;
    const body = [h('h3.st-stop-title', null, s.title)];
    if (s.kind === 'value') {
      body.push(h('div.st-value', null, h('span.st-num', null, s.value), h('span.st-what', null, s.what)));
      if (s.compare) body.push(h('div.st-compare', null, h('span.micro', null, 'compared with'), ' ', s.compare));
      if (s.say) body.push(md(s.say));
    } else if (s.kind === 'idea') {
      body.push(md(s.say));
      if (s.why) body.push(h('div.st-kv', null, h('span.micro', null, 'why it could work'), h('span', null, s.why)));
      if (s.try) body.push(h('div.st-kv', null, h('span.micro', null, 'smallest test'), h('span', null, s.try)));
    } else if (s.kind === 'list') {
      body.push(h('ol.st-list', null, (s.items || []).map((t) => h('li', null, t))));
    } else if (s.kind === 'fixes') {
      body.push(h('div.st-fixes', null, (s.items || []).map((x) => h('div.st-fix', null, h('div.st-limit', null, x.limit), h('div.st-fixto', null, chev('r'), h('span', null, x.fix))))));
    } else if (s.kind === 'papers') {
      body.push(h('div.st-papers', null, (s.items || []).map((x) => h('a.st-paperlink', { href: x.url, target: '_blank', rel: 'noopener' },
        h('div.st-pl-title', null, x.title), h('div.micro.st-pl-meta', null, [x.date, (x.authors || []).join(', ')].filter(Boolean).join(' · ')),
        x.why ? h('div.st-pl-why', null, x.why) : null))));
    } else {
      body.push(md(s.say));
    }
    if (s.quote && !s.at) body.push(h('blockquote.st-quote', null, s.quote));
    const dots = h('div.st-dots', null, stops.map((_, n) => h('button', { class: 'st-dot' + (n === k ? ' on' : n < k ? ' seen' : ''), title: stops[n].title, 'aria-label': `Stop ${n + 1}`, onclick: () => { tour.idx = n; showStop(); } })));
    const back = h('button.btn.ghost.sm', { disabled: k === 0, onclick: () => step(-1) }, chev('l'), 'Back');
    const next = k < stops.length - 1
      ? h('button.btn.brand.sm.st-next', { onclick: () => step(1) }, 'Next', chev('r'))
      : h('button.btn.brand.sm.st-next', { onclick: closeTour }, 'Done', icon('check', 14));
    frame(gid, `${meta.role} · ${k + 1} of ${stops.length}`, body, [dots, h('span.spacer'), back, next],
      () => ({ stop: { title: s.title, say: [s.value, s.what, s.say].filter(Boolean).join(' ') }, ...(s.at ? { i: s.at.i } : {}) }),
      k === stops.length - 1, pageNum);
  }

  function step(d) {
    if (!tour) return;
    if (tour.gid === 'lantern') {
      if (tour.region) {
        const baseIdx = firstParaOnPage(tour.region.page);
        const j = d > 0 ? baseIdx : (prevPara(baseIdx) ?? baseIdx);
        if (j != null) openLantern(j);
        return;
      }
      const j = d > 0 ? nextPara(tour.i) : prevPara(tour.i);
      if (j != null) openLantern(j);
      return;
    }
    const n = tour.idx + d, len = study.guides[tour.gid].tour.length;
    if (n < 0) return;
    if (n >= len) { closeTour(); return; }
    tour.idx = n; showStop();
  }

  // ---------- Lantern (paragraphs, equations & figures) ----------
  const isReadable = (i) => paper && paper.paras[i] && (paper.paras[i].kind === 'p' || paper.paras[i].kind === 'eq' || paper.paras[i].kind === 'fig');
  function firstPara(from) { if (from != null && isReadable(from)) return from; return paper ? (paper.paras.find((p) => p.kind === 'p' || p.kind === 'eq' || p.kind === 'fig') || {}).i ?? 0 : 0; }
  function nextPara(i) { for (let j = i + 1; paper && j < paper.paras.length; j++) if (isReadable(j)) return j; return null; }
  function prevPara(i) { for (let j = i - 1; j >= 0; j--) if (isReadable(j)) return j; return null; }

  function enhanceLanternMd(root) {
    if (!root || root.querySelector('.st-origin')) return root;
    const kids = Array.from(root.children);
    const idx = kids.findIndex((el) => {
      const txt = (el.textContent || '').trim();
      if (/^H[2-5]$/.test(el.tagName) && /how a researcher arrived/i.test(txt)) return true;
      if (el.tagName === 'P' && el.firstElementChild && el.firstElementChild.tagName === 'STRONG' && /how a researcher arrived/i.test(el.firstElementChild.textContent || '')) return true;
      return false;
    });
    if (idx < 0) return root;
    const card = h('div.st-origin', null,
      h('div.st-origin-head', null,
        h('span.st-origin-dot', { 'aria-hidden': 'true' }),
        h('span.st-origin-title', null, 'How a researcher arrived here')));
    const first = kids[idx];
    // Keep any trailing text inside a bold-lead paragraph (after the bold title)
    if (first.tagName === 'P') {
      first.firstElementChild.remove();
      if ((first.textContent || '').trim()) card.append(first);
      else first.remove();
    } else {
      first.remove();
    }
    for (let j = idx + 1; j < kids.length; j++) {
      const node = kids[j];
      // Merge consecutive <ol> blocks (when LLM leaves blank lines between numbered steps) into one continuous timeline
      if (node.tagName === 'OL' && card.lastElementChild && card.lastElementChild.tagName === 'OL') {
        while (node.firstChild) card.lastElementChild.appendChild(node.firstChild);
        node.remove();
      } else {
        card.append(node);
      }
    }
    root.append(card);
    return root;
  }

  async function openLantern(i, forceRefresh = false, opts = {}) {
    if (!paper) return;
    i = firstPara(i);
    const item = paper.paras[i];
    if (!item) return;
    tour = { gid: 'lantern', i };
    const total = paper.paras.filter((p) => p.kind === 'p' || p.kind === 'eq' || p.kind === 'fig').length;
    const k = paper.paras.slice(0, i + 1).filter((p) => p.kind === 'p' || p.kind === 'eq' || p.kind === 'fig').length;
    const secTitle = (paper.sections[item.sec] || {}).title || '';
    spot({ i }, 'sun', opts);
    const slot = h('div.st-lantern');
    const jump = h('select.st-jump', { 'aria-label': 'Jump to a section', onchange: (e) => { const f = +e.target.value; openLantern(firstPara(nextPara(f - 1) ?? f)); } },
      paper.sections.map((s, n) => h('option', { value: s.first, selected: n === item.sec }, s.title)));
    const regen = h('button.btn.ghost.icon.sm', {
      type: 'button',
      title: 'Re-explain this passage with fresh derivation steps',
      onclick: () => openLantern(i, true),
    }, icon('refresh', 13));
    const back = h('button.btn.ghost.sm', { disabled: prevPara(i) == null, onclick: () => step(-1) }, chev('l'), 'Back');
    const next = nextPara(i) != null
      ? h('button.btn.brand.sm.st-next', { onclick: () => step(1) }, 'Next', chev('r'))
      : h('button.btn.brand.sm.st-next', { onclick: closeTour }, 'Done', icon('check', 14));
    const bar = h('div.st-lbar', null, h('i', { style: { width: `${(100 * k / Math.max(1, total)).toFixed(1)}%` } }));
    const bodyNodes = [bar];
    if (item.kind === 'fig' && item.img) {
      bodyNodes.push(h('img.st-lantern-fig', {
        src: authedUrl(`/api/studies/${enc(currentId)}/asset/${enc(item.img)}`),
        alt: item.caption || 'Figure',
        onclick: () => openLightbox(item),
      }));
    } else if (item.kind === 'eq' && item.img) {
      bodyNodes.push(h('div.st-lantern-eq', null,
        h('img.st-eq-img', {
          src: authedUrl(`/api/studies/${enc(currentId)}/asset/${enc(item.img)}`),
          alt: item.text || 'Equation',
        })));
    }
    bodyNodes.push(slot);
    const hasMath = item.kind === 'eq' || /\$[^$\n]+\$|\\\[|\\\(/.test(item.text || '');
    const sugs = hasMath
      ? ['Show every algebraic step from start to finish', 'What breaks if we drop or change a term?']
      : null;
    const label = item.kind === 'fig' ? `figure · ${k} of ${total}` : item.kind === 'eq' ? `equation ${item.eq_num || ''} · ${k} of ${total}`.replace(/\s+/g, ' ') : `paragraph ${k} of ${total}`;
    frame('lantern', `${label}${secTitle ? ' · ' + secTitle : ''}`, bodyNodes, [jump, regen, h('span.spacer'), back, next], () => ({ i }), false, item.page || null, sugs);
    const have = forceRefresh ? null : explains.get(i);
    if (have) { slot.append(enhanceLanternMd(md(have))); return; }
    const waitMsg = item.kind === 'fig' ? 'Lantern is studying this figure' : item.kind === 'eq' ? 'Lantern is breaking down this equation & how it was derived' : 'Lantern is reading this paragraph';
    slot.append(h('div.st-think.big', null, h('i'), h('i'), h('i')), h('div.micro.dim', null, waitMsg));
    const streamKey = `${currentId}:${i}`;
    const sv = createStreamView();
    lanternStreams.set(streamKey, { slot, sv, started: false });
    try {
      const r = await post(`/api/studies/${enc(currentId)}/explain`, forceRefresh ? { i, refresh: true } : { i });
      explains.set(i, r.text);
      const st = lanternStreams.get(streamKey);
      lanternStreams.delete(streamKey);
      if (tour && tour.gid === 'lantern' && tour.i === i) {
        if (st && st.started) { st.sv.finish(r.text); enhanceLanternMd(st.sv.el); }
        else slot.replaceChildren(enhanceLanternMd(md(r.text)));
      }
    } catch (e) {
      lanternStreams.delete(streamKey);
      if (tour && tour.gid === 'lantern' && tour.i === i) slot.replaceChildren(h('div.st-err', null, e.message), h('button.btn.sm.ghost', { onclick: () => openLantern(i, forceRefresh) }, 'Try again'));
    }
  }

  // ---------- Lantern Custom Region Spotlight (click-and-drag yellow box or click any scanned diagram/figure) ----------
  async function openLanternRegion(page, bbox) {
    if (!paper || !currentId || !paper.has_pdf) return;
    const reqId = `reg_${Date.now().toString(36)}_${++askSeq}`;
    const regState = { page, bbox, reqId, ctx: '' };
    tour = { gid: 'lantern', i: firstParaOnPage(page), region: regState };
    origPage = page;
    origHighlight = { page, bbox, hue: 'sun' };
    unmark();
    ensureOriginalPages();
    updateOriginalHighlight(false);

    const cropSlot = h('div.st-reg-crop', { hidden: true });
    const slot = h('div.st-lantern');
    slot.append(h('div.st-think.big', null, h('i'), h('i'), h('i')), h('div.micro.dim', null, `Lantern is reading your highlighted selection on page ${page}…`));

    const back = h('button.btn.ghost.sm', { onclick: () => step(-1) }, chev('l'), 'Back');
    const next = h('button.btn.brand.sm.st-next', { onclick: () => step(1) }, 'Next', chev('r'));
    const retryBtn = h('button.btn.ghost.icon.sm', {
      type: 'button',
      title: 'Re-explain this highlighted region',
      onclick: () => openLanternRegion(page, bbox),
    }, icon('refresh', 13));
    const sugs = ['Walk through every label & arrow in this selection', 'How does this connect to the rest of the paper?'];
    frame(
      'lantern',
      `spotlight · page ${page}`,
      [cropSlot, slot],
      [h('span.micro.dim', null, 'Drag anywhere on PDF to spotlight'), retryBtn, h('span.spacer'), back, next],
      () => ({ region_context: regState.ctx || `Page ${page} selected region` }),
      false,
      page,
      sugs,
    );

    const sv = createStreamView();
    regionStreams.set(reqId, { slot, sv, started: false });
    try {
      const r = await post(`/api/studies/${enc(currentId)}/explain_region`, { page, bbox, req_id: reqId });
      const st = regionStreams.get(reqId);
      regionStreams.delete(reqId);
      if (!tour || tour.gid !== 'lantern' || !tour.region || tour.region.reqId !== reqId) return;
      regState.ctx = [r.caption ? `Caption: ${r.caption}` : '', r.extracted_text ? `Extracted text/OCR:\n${r.extracted_text}` : '', `Lantern explanation:\n${r.text || ''}`].filter(Boolean).join('\n\n');
      if (r.img) {
        const imgUrl = authedUrl(`/api/studies/${enc(currentId)}/asset/${enc(r.img)}`);
        cropSlot.hidden = false;
        cropSlot.replaceChildren(
          h('img.st-lantern-fig', {
            src: imgUrl,
            alt: r.caption || `Selected region on page ${page}`,
            onclick: () => openLightbox({ i: tour.i, img: r.img, page, bbox, caption: r.caption || `Page ${page} selection` }),
          }),
          r.caption ? h('div.micro.dim.st-reg-cap', null, r.caption) : null);
      }
      if (st && st.started) { st.sv.finish(r.text); enhanceLanternMd(st.sv.el); }
      else slot.replaceChildren(enhanceLanternMd(md(r.text)));
    } catch (e) {
      regionStreams.delete(reqId);
      if (tour && tour.gid === 'lantern' && tour.region && tour.region.reqId === reqId) {
        slot.replaceChildren(h('div.st-err', null, e.message), h('button.btn.sm.ghost', { onclick: () => openLanternRegion(page, bbox) }, 'Try again'));
      }
    }
  }

  function closeTour() {
    endPeek(false);
    docked = false;
    dockBar.hidden = true;
    session.classList.remove('st-docked');
    tour = null;
    origHighlight = null;
    updateOriginalHighlight(false);
    win.hidden = true;
    session.classList.remove('st-touring');
    unmark();
    wirePath.setAttribute('d', ''); wireDot.setAttribute('cx', -10);
    cancelAnimationFrame(raf); raf = 0;
    if (study) renderHead();
  }

  addEventListener('keydown', (e) => {
    if (!active || e.ctrlKey || e.metaKey || e.altKey) return;
    if (!lightbox.hidden && e.key === 'Escape') { e.preventDefault(); lightbox.hidden = true; clear(lightbox); return; }
    if (e.target && (e.target.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(e.target.tagName))) return;
    if (currentId && paper && (e.key === 'z' || e.key === 'Z')) { e.preventDefault(); setZen(!zenMode); return; }
    if (currentId && paper && (e.key === 'l' || e.key === 'L')) { e.preventDefault(); toggleLantern(); return; }
    if (zenMode && !tour && e.key === 'Escape') { e.preventDefault(); setZen(false); return; }
    if (!tour) return;
    if (e.key === 'ArrowRight') { e.preventDefault(); step(1); }
    else if (e.key === 'ArrowLeft') { e.preventDefault(); step(-1); }
    else if (e.key === 'Escape') { e.preventDefault(); if (docked) setDocked(false); else closeTour(); }
    else if (e.key === 'h' || e.key === 'H') { e.preventDefault(); setDocked(!docked); }
  });

  function openFromHash() {
    const m = location.hash.match(/^#\/council\/(st_\w+)/);
    if (m && m[1] && m[1] !== currentId) open(m[1]);
  }
  addEventListener('hashchange', openFromHash);

  loadList().then(() => {
    let saved = linked; linked = null;
    try { saved = saved || localStorage.getItem('sabha.study'); } catch { /* ignore */ }
    if (saved && list.some((s) => s.id === saved)) open(saved);
    else loadDriveDocs();
  });
  return {
    el,
    setActive(on) {
      active = on;
      if (on) {
        loadList();
        const m = location.hash.match(/^#\/council\/(st_\w+)/);
        if (m && m[1] && m[1] !== currentId) { open(m[1]); return; }
        if (currentId) refresh();
        else { loadDriveDocs(); requestAnimationFrame(() => srcIn.focus()); }
      } else {
        clearTimeout(pollT);
        hideSelPill();
        if (zenMode) setZen(false);
        if (tour) closeTour();
      }
    },
  };
}
