// Study (the Council tab): four guides read one paper with you. PROTOCOL.md section 32.
//   Atlas maps the paper and tours what matters, Vernier tours the numbers, Lantern explains each paragraph
//   one Next at a time, Horizon brings new ideas and newer papers. Each guide speaks through one floating
//   window that highlights the exact sentence it is talking about, with a line from the window to it.
import { h, icon, setText, clear } from './dom.js';
import { get, post, del, enc, getToken } from './api.js';
import { renderInto, mathPieces, texNode } from './md.js';
import { toast } from './notify.js';
import { fmtAgo, fmtNum } from './format.js';

const GUIDES = [
  { id: 'atlas', name: 'Atlas', hue: 'sky', role: 'The overview', line: 'Maps the whole paper, then walks you through what matters.', go: 'Take the tour' },
  { id: 'vernier', name: 'Vernier', hue: 'mint', role: 'The numbers', line: 'Finds the results and shows why they make the paper strong.', go: 'See the numbers' },
  { id: 'lantern', name: 'Lantern', hue: 'sun', role: 'Paragraph by paragraph', line: 'Explains every paragraph to you, one Next at a time.', go: 'Start reading' },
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

function glyph(id, size = 20) {
  return h('svg', { viewBox: '0 0 24 24', width: size, height: size, fill: 'none', stroke: 'currentColor', 'stroke-width': 1.5,
    'stroke-linecap': 'round', 'stroke-linejoin': 'round', 'aria-hidden': 'true' }, (GLYPH[id] || []).map(([t, a]) => h(t, a)));
}
const chev = (dir) => h('svg', { viewBox: '0 0 24 24', width: 15, height: 15, fill: 'none', stroke: 'currentColor', 'stroke-width': 2,
  'stroke-linecap': 'round', 'stroke-linejoin': 'round', 'aria-hidden': 'true' }, h('path', { d: dir === 'l' ? 'M14.5 6l-6 6 6 6' : 'M9.5 6l6 6-6 6' }));
const md = (text, cls = '') => { const d = h('div', { class: 'md st-md ' + cls }); renderInto(d, text || ''); return d; };

// A paragraph of the paper: plain text with its formulas rendered; characters s..e wrapped in <mark> when given.
function paintPara(el, text, s = null, e = null) {
  const nodes = [];
  const on = (a, b) => s != null && a < e && b > s;
  for (const pc of mathPieces(text)) {
    if (pc.tex != null) { const m = texNode(pc.tex); nodes.push(on(pc.s, pc.e) ? h('mark.st-hl', null, m) : m); continue; }
    if (!on(pc.s, pc.e)) { nodes.push(document.createTextNode(text.slice(pc.s, pc.e))); continue; }
    const a = Math.max(s, pc.s), b = Math.min(e, pc.e);
    if (a > pc.s) nodes.push(document.createTextNode(text.slice(pc.s, a)));
    nodes.push(h('mark.st-hl', null, text.slice(a, b)));
    if (b < pc.e) nodes.push(document.createTextNode(text.slice(b, pc.e)));
  }
  el.replaceChildren(...nodes);
}

export function createStudy() {
  let currentId = null, study = null, paper = null, pollT = 0, active = false, list = [];
  let tour = null;                      // { gid, idx } for a tour, { gid: 'lantern', i } for Lantern
  const explains = new Map();           // paragraph -> explanation, for the open study
  const picked = new Set(GUIDES.map((g) => g.id));
  let linked = (location.hash.match(/^#\/council\/(st_\w+)/) || [])[1] || null;

  // ---------- rail: the studies ----------
  const railList = h('div.rail-list.scroll');
  const syncBtn = h('button.btn.ghost.sm.icon', { title: 'Sync saved papers from cloud', onclick: async () => {
    syncBtn.disabled = true;
    try { const r = await post('/api/studies/sync'); list = r.studies || []; renderRail(); toast('Papers synced'); }
    catch (err) { toast('Could not sync', { sub: err.message, tone: 'coral' }); }
    finally { syncBtn.disabled = false; }
  } }, icon('refresh', 14));
  const rail = h('aside.talk-rail', null,
    h('div.rail-head', null, h('span.micro', null, 'papers'),
      h('span.spacer'),
      syncBtn,
      h('button.btn.ghost.sm.icon', { title: 'Read a new paper', onclick: () => open(null) }, icon('plus', 15))),
    railList);

  function renderRail() {
    clear(railList);
    if (!list.length) railList.appendChild(h('div.empty-note', null, 'No papers yet.'));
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
        h('div.rail-text', null, h('div.rail-title.ellipsis', null, s.title || 'Paper'),
          h('div.rail-sub.micro', null, subBits)),
        busy ? h('span.rail-busy') : null, delBtn));
    }
  }
  async function loadList() {
    try { list = (await get('/api/studies')).studies || []; } catch { list = list || []; }
    renderRail();
  }

  // ---------- a new paper ----------
  const srcIn = h('input.input.c-src', { placeholder: 'arXiv id or link, for example 1706.03762', 'aria-label': 'Paper', autocomplete: 'off', spellcheck: 'false' });
  const qIn = h('textarea.textarea', { rows: 2, placeholder: 'What do you want to understand? (optional)', 'aria-label': 'Question' });
  const textIn = h('textarea.textarea.mono', { rows: 6, placeholder: 'Paste the paper text here.', 'aria-label': 'Paper text' });
  const pickEls = GUIDES.map((g) => h('button', { class: 'st-pick on', 'data-hue': g.hue, 'aria-pressed': 'true', type: 'button',
    onclick: (e) => { const b = e.currentTarget; if (picked.has(g.id)) picked.delete(g.id); else picked.add(g.id); b.classList.toggle('on', picked.has(g.id)); b.setAttribute('aria-pressed', String(picked.has(g.id))); } },
    h('span.st-pick-glyph', null, glyph(g.id, 19)),
    h('span.st-pick-text', null, h('span.st-pick-name', null, g.name, h('span.st-pick-role', null, g.role)), h('span.st-pick-line', null, g.line)),
    h('span.st-pick-tick', null, icon('check', 13))));
  const goBtn = h('button.btn.brand.c-go', { onclick: begin }, 'Begin', icon('send', 14));
  const formErr = h('div.c-err', { role: 'alert' });
  const hero = h('div.c-hero.scroll', null, h('div.c-hero-col.st-hero', null,
    h('div.micro.c-eyebrow', null, 'study'),
    h('h1.display.c-h1', null, 'Read a paper', h('br'), h('span.greet-2', null, 'with four guides.')),
    h('p.dim.c-lede', null, 'Give it a paper. Atlas maps it for you, Vernier weighs its numbers, Lantern walks you through it one paragraph at a time, and Horizon shows where the idea can go next.'),
    h('div.card.c-form', null,
      srcIn, qIn,
      h('div.st-picks', null, pickEls),
      h('div.c-row', null, h('details.c-paste', null, h('summary', null, 'No link? Paste the text instead'), textIn), h('span.spacer'), goBtn),
      formErr)));
  srcIn.addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); begin(); } });

  async function begin() {
    formErr.textContent = '';
    if (!srcIn.value.trim() && !textIn.value.trim()) { formErr.textContent = 'Give a paper: an arXiv id, a link, or pasted text.'; srcIn.focus(); return; }
    goBtn.disabled = true;
    try {
      const s = await post('/api/studies', { source: srcIn.value.trim(), text: textIn.value, question: qIn.value.trim(), guides: [...picked] });
      srcIn.value = ''; qIn.value = ''; textIn.value = '';
      list = [s, ...list.filter((x) => x.id !== s.id)];
      open(s.id);
    } catch (e) { formErr.textContent = e.message; } finally { goBtn.disabled = false; }
  }

  // ---------- an open paper ----------
  const statusEl = h('span.st-status');
  const headActs = h('div.st-head-acts');
  const titleEl = h('h1.display.st-title');
  const metaEl = h('div.st-meta.dim');
  const errEl = h('div.mcard-err', { hidden: true });
  const cardsEl = h('div.st-guides');
  const paperEl = h('article.st-paper', { 'aria-label': 'The paper' });
  const lampBtn = h('button.st-lamp', { hidden: true, title: 'Lantern explains this paragraph', 'data-hue': 'sun', onclick: () => { const i = +lampBtn.dataset.i; if (Number.isFinite(i)) openLantern(i); } }, glyph('lantern', 15));
  const col = h('div.st-col', null, h('header.st-head', null, h('div.st-head-top', null, statusEl, headActs), titleEl, metaEl), errEl, cardsEl, h('div.st-paper-wrap', null, lampBtn, paperEl));
  const scroller = h('div.st-scroll.scroll', null, col);
  const wirePath = h('path', { class: 'st-wire-path' });
  const wireDot = h('circle', { class: 'st-wire-dot', r: 3.5, cx: -10, cy: -10 });
  const wire = h('svg', { class: 'st-wire', 'aria-hidden': 'true' }, wirePath, wireDot);
  const win = h('aside.st-win', { hidden: true, role: 'dialog', 'aria-live': 'polite' });
  const session = h('div.st-session', { hidden: true }, scroller, wire, win);
  const el = h('div.view.council.study', { 'data-view': 'council' }, rail, h('main.c-main', null, hero, session));

  function openExportUrl(path) {
    const tok = getToken();
    const sep = path.includes('?') ? '&' : '?';
    window.open(tok ? `${path}${sep}token=${enc(tok)}` : path, '_blank');
  }

  // ---------- press-and-hold peek: hold any paragraph to temporarily hide Lantern / guide window ----------
  let peek = null; // { pid, t0, x, y, moved, el }
  let suppressClickUntil = 0;

  function endPeek() {
    if (!peek) return;
    const heldMs = performance.now() - peek.t0;
    if (heldMs >= 180 || peek.moved) suppressClickUntil = performance.now() + 380;
    if (peek.el) peek.el.classList.remove('st-peek-p');
    session.classList.remove('st-peeking');
    peek = null;
  }

  paperEl.addEventListener('pointerdown', (e) => {
    if (!tour || win.hidden) return;
    if (e.pointerType === 'mouse' && e.button !== 0) return;
    const p = e.target.closest('.st-p, .st-abstract');
    if (!p) return;
    peek = { pid: e.pointerId, t0: performance.now(), x: e.clientX, y: e.clientY, moved: false, el: p };
    p.classList.add('st-peek-p');
    session.classList.add('st-peeking');
  });
  paperEl.addEventListener('pointermove', (e) => {
    if (!peek || e.pointerId !== peek.pid) return;
    if (Math.hypot(e.clientX - peek.x, e.clientY - peek.y) > 10) peek.moved = true;
  });
  paperEl.addEventListener('contextmenu', (e) => {
    if (peek && tour) e.preventDefault();
  });
  addEventListener('pointerup', (e) => { if (peek && e.pointerId === peek.pid) endPeek(); });
  addEventListener('pointercancel', (e) => { if (peek && e.pointerId === peek.pid) endPeek(); });
  addEventListener('touchend', () => { if (peek) endPeek(); }, { passive: true });
  addEventListener('touchcancel', () => { if (peek) endPeek(); }, { passive: true });
  addEventListener('blur', () => { if (peek) endPeek(); });

  paperEl.addEventListener('mouseover', (e) => {
    const p = e.target.closest('.st-p');
    if (!p || p.dataset.kind !== 'p') return;
    lampBtn.hidden = false; lampBtn.dataset.i = p.dataset.i;
    lampBtn.style.top = `${p.offsetTop + 2}px`;
  });
  paperEl.addEventListener('click', (e) => {
    if (performance.now() < suppressClickUntil) return;
    const p = e.target.closest('.st-p');
    if (p && tour && tour.gid === 'lantern' && !getSelection().toString()) openLantern(+p.dataset.i);
  });

  function stateLine(gid, g) {
    if (!g) return '';
    if (g.state === 'off') return 'Not asked to read this one';
    if (g.state === 'waiting') return study && study.status === 'failed' ? 'The paper could not be opened' : 'Waiting for the paper';
    if (g.state === 'working') return g.note || 'Reading';
    if (g.state === 'failed') return g.error || 'Something went wrong';
    if (g.state === 'stopped') return 'Stopped before it finished';
    if (gid === 'lantern') { const n = (g.extra || {}).explained || 0; return n ? `${n} paragraphs explained so far` : 'Ready when you are'; }
    return `${(g.tour || []).length} stops ready`;
  }

  function renderCards() {
    clear(cardsEl);
    for (const meta of GUIDES) {
      const g = (study && study.guides || {})[meta.id] || {};
      const ready = meta.id === 'lantern' ? g.state !== 'off' && !!paper : g.state === 'done' && (g.tour || []).length;
      const canRun = meta.id !== 'lantern' && study && study.status === 'ready' && ['off', 'failed', 'stopped'].includes(g.state);
      const btn = ready
        ? h('button.btn.sm.st-card-go', { onclick: () => openTour(meta.id) }, meta.go, chev('r'))
        : canRun ? h('button.btn.sm.ghost', { onclick: () => runGuide(meta.id) }, g.state === 'off' ? 'Ask ' + meta.name : 'Try again') : null;
      const isOn = tour && tour.gid === meta.id;
      cardsEl.appendChild(h('div', { class: `st-card ${g.state || ''}${isOn ? ' on' : ''}`, 'data-hue': meta.hue },
        h('div.st-card-top', null, h('span.st-glyph', null, glyph(meta.id, 20)),
          h('div.st-card-names', null, h('div.st-card-name', null, meta.name), h('div.micro.st-card-role', null, meta.role))),
        h('div.st-card-line', null, stateLine(meta.id, g)),
        h('div.st-card-foot', null, btn)));
    }
  }

  function renderHead() {
    const s = study;
    if (!s) return;
    const p = s.paper;
    setText(titleEl, (p && p.title) || s.title || 'Paper');
    clear(metaEl);
    if (p) {
      const who = (p.authors || []).slice(0, 4).join(', ') + ((p.authors || []).length > 4 ? ' and others' : '');
      if (who) metaEl.append(h('span', null, who));
      if (p.url) metaEl.append(h('a', { href: p.url, target: '_blank', rel: 'noopener' }, p.url.replace(/^https?:\/\//, '')));
      if (p.n_words) metaEl.append(h('span', null, `${fmtNum(p.n_words)} words · about ${Math.max(1, Math.round(p.n_words / 230))} min to read`));
    } else if (s.source) metaEl.append(h('span', null, s.source));
    const busy = s.status === 'fetching' || Object.values(s.guides).some((g) => BUSY.includes(g.state));
    statusEl.className = 'st-status ' + (s.status === 'failed' ? 'failed' : busy ? 'busy' : 'ready');
    setText(statusEl, s.status === 'fetching' ? 'getting the paper' : s.status === 'failed' ? 'could not open the paper' : busy ? 'the guides are reading' : 'ready to read');
    clear(headActs);
    if (s.status === 'ready') {
      const saveBtn = h('button.btn.ghost.sm', {
        title: 'Save analyzed paper to box & cloud archive',
        onclick: async () => {
          saveBtn.disabled = true;
          try {
            const r = await post(`/api/studies/${enc(s.id)}/save`);
            const li = list.find((x) => x.id === s.id);
            if (li && r.in_cloud) { li.in_cloud = true; renderRail(); }
            toast(r.in_cloud ? 'Paper saved to cloud archive' : 'Paper saved on this box');
          } catch (err) { toast('Could not save', { sub: err.message, tone: 'coral' }); }
          finally { saveBtn.disabled = false; }
        },
      }, icon('check', 13), 'Save');
      headActs.append(
        saveBtn,
        h('button.btn.ghost.sm', { title: 'Download full analysis as Markdown', onclick: () => openExportUrl(`/api/studies/${enc(s.id)}/export.md?download=1`) }, 'Markdown'),
        h('button.btn.ghost.sm', { title: 'Open offline HTML report', onclick: () => openExportUrl(`/api/studies/${enc(s.id)}/export.html`) }, icon('eye', 13), 'HTML'));
    }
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
    for (const p of paper.paras) {
      if (p.sec !== sec) { sec = p.sec; const t = (paper.sections[sec] || {}).title; if (t) paperEl.append(h('h2.st-sec', null, t)); }
      const table = p.kind === 'p' && /^\|/.test(p.text);
      const node = h(p.kind === 'h' ? 'h3' : table ? 'pre' : 'p', { class: `st-p${p.kind === 'h' ? ' st-sub' : ''}${table ? ' st-table' : ''}`, 'data-i': p.i, 'data-kind': p.kind });
      paintPara(node, p.text);
      paperEl.append(node);
    }
  }

  // ---------- polling while the guides read ----------
  function schedule() {
    clearTimeout(pollT);
    const s = study;
    if (!s || !active) return;
    const busy = s.status === 'fetching' || Object.values(s.guides).some((g) => BUSY.includes(g.state));
    if (busy) pollT = setTimeout(refresh, 2000);
  }
  async function refresh() {
    const id = currentId;
    if (!id) return;
    try {
      const s = await get(`/api/studies/${enc(id)}`);
      if (id !== currentId) return;
      const wasReady = study && study.status === 'ready';
      study = s;
      if (s.status === 'ready' && (!paper || !wasReady)) await loadPaper(id);
      renderHead();
      const li = list.find((x) => x.id === id);
      if (li) { li.status = s.status; li.title = s.title; li.guides = Object.fromEntries(Object.entries(s.guides).map(([k, v]) => [k, v.state])); renderRail(); }
    } catch (e) { if (e.status === 404) { open(null); return; } }
    schedule();
  }
  async function loadPaper(id) {
    try {
      const p = await get(`/api/studies/${enc(id)}/paper`);
      if (id === currentId) {
        paper = p;
        if (p.explains && typeof p.explains === 'object') {
          for (const [k, v] of Object.entries(p.explains)) {
            const idx = Number(k);
            if (Number.isFinite(idx) && typeof v === 'string') explains.set(idx, v);
          }
        }
        renderPaper();
      }
    } catch { /* not ready yet */ }
  }
  async function runGuide(gid) {
    try { study = await post(`/api/studies/${enc(currentId)}/guides/${gid}/run`); renderHead(); schedule(); } catch (e) { toast('Could not start ' + G[gid].name, { sub: e.message, tone: 'coral' }); }
  }

  async function open(id) {
    closeTour();
    currentId = id; study = null; paper = null; explains.clear();
    try { localStorage.setItem('sabha.study', id || ''); } catch { /* ignore */ }
    renderRail();
    hero.hidden = !!id; session.hidden = !id;
    clear(paperEl); clear(cardsEl);
    if (!id) return;
    scroller.scrollTop = 0;
    await refresh();
    if (!paper && study && study.status === 'fetching') renderPaper();
  }

  // ---------- the floating window ----------
  let mark = null;           // { i } of the paragraph whose text is split around a <mark>
  let raf = 0;
  const narrow = () => innerWidth < 1100;

  function unmark() {
    if (mark) { const p = paraEl(mark.i); if (p) paintPara(p, paper.paras[mark.i].text); mark = null; }
    for (const f of paperEl.querySelectorAll('.st-focus')) { f.classList.remove('st-focus'); f.removeAttribute('data-hue'); }
  }
  const paraEl = (i) => paperEl.querySelector(`.st-p[data-i="${i}"]`);

  function spot(at, hue) {
    unmark();
    if (!at || !paper || !paper.paras[at.i]) return null;
    const p = paraEl(at.i);
    if (!p) return null;
    p.classList.add('st-focus'); p.setAttribute('data-hue', hue);
    if (at.s != null && at.e > at.s) {
      paintPara(p, paper.paras[at.i].text, at.s, at.e);
      mark = { i: at.i };
    }
    bring(p);
    return p;
  }
  function bring(target) {
    const r = target.getBoundingClientRect(), sr = scroller.getBoundingClientRect();
    const top = r.top - sr.top + scroller.scrollTop - scroller.clientHeight * (narrow() ? 0.08 : 0.26);
    scroller.scrollTo({ top: Math.max(0, top), behavior: 'smooth' });
  }

  function drawWire() {
    raf = 0;
    if (!tour || win.hidden) return;
    raf = requestAnimationFrame(drawWire);
    const marks = paperEl.querySelectorAll('.st-hl');
    const target = marks[marks.length - 1] || paperEl.querySelector('.st-focus');
    const hide = () => { wirePath.setAttribute('d', ''); wireDot.setAttribute('cx', -10); };
    if (!target || narrow()) return hide();
    const rects = target.getClientRects();
    const r = rects[rects.length - 1] || target.getBoundingClientRect();
    const w = win.getBoundingClientRect(), sr = scroller.getBoundingClientRect(), o = wire.getBoundingClientRect();
    if (r.bottom < sr.top + 8 || r.top > sr.bottom - 8) return hide();
    const sx = w.left - 4 - o.left, sy = w.top + 38 - o.top;   // in the wire's own box, which sits under the top bar
    const ex = Math.min(r.right + 10 - o.left, sx - 40), ey = r.top + r.height / 2 - o.top;
    if (ex >= sx - 20) return hide();
    const dx = sx - ex;
    wirePath.setAttribute('d', `M${sx},${sy} C${sx - dx * 0.45},${sy} ${ex + dx * 0.35},${ey} ${ex},${ey}`);
    wireDot.setAttribute('cx', ex); wireDot.setAttribute('cy', ey);
  }

  function frame(gid, sub, body, foot, askFor, last = false) {
    const meta = G[gid];
    const closeBtn = h('button.btn.ghost.icon.st-x', { title: 'Close (Esc)', onclick: closeTour }, icon('x', 15));
    win.setAttribute('data-hue', meta.hue);
    win.setAttribute('aria-label', `${meta.name}, ${meta.role.toLowerCase()}`);
    const askIn = h('input.st-ask-in', { placeholder: `Ask ${meta.name} about this…`, 'aria-label': `Ask ${meta.name}` });
    const askOut = h('div.st-ask-out');
    const send = async (q) => {
      q = (q || askIn.value).trim();
      if (!q) return;
      askIn.value = '';
      const box = h('div.st-answer', null, h('div.st-q', null, q), h('div.st-think', null, h('i'), h('i'), h('i')));
      askOut.append(box);
      box.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
      try {
        const r = await post(`/api/studies/${enc(currentId)}/ask`, { guide: gid, question: q, ...askFor() });
        box.lastChild.replaceWith(md(r.answer));
      } catch (e) { box.lastChild.replaceWith(h('div.st-err', null, e.message)); }
    };
    askIn.addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); send(); } });
    const qs = gid === 'atlas' && last ? ((study.guides.atlas.extra || {}).questions || []) : [];
    const inner = h('div.st-win-body.scroll', null, h('div.st-stop', null, body), askOut);
    win.replaceChildren(
      h('div.st-win-glow'),
      h('div.st-win-head', null, h('span.st-glyph', null, glyph(gid, 18)),
        h('div.st-win-names', null, h('div.st-win-name', null, meta.name), h('div.micro.st-win-sub', null, sub)), closeBtn),
      inner,
      h('div.st-win-foot', null, foot),
      h('div.st-ask', null, qs.length ? h('div.st-sugs', null, qs.map((q) => h('button.st-sug', { onclick: () => send(q) }, q))) : null,
        h('div.st-ask-row', null, askIn, h('button.btn.ghost.icon.sm', { title: 'Ask', onclick: () => send() }, icon('send', 14)))));
    win.hidden = false;
    session.classList.add('st-touring');
    inner.scrollTop = 0;
    if (!raf) raf = requestAnimationFrame(drawWire);
    renderCards();
  }

  function openTour(gid, idx = 0) {
    if (gid === 'lantern') { openLantern(firstPara(mark ? mark.i : null)); return; }
    const g = study && study.guides[gid];
    if (!g || !(g.tour || []).length) return;
    tour = { gid, idx: Math.max(0, Math.min(idx, g.tour.length - 1)) };
    showStop();
  }

  function showStop() {
    const gid = tour.gid, meta = G[gid], stops = study.guides[gid].tour, k = tour.idx, s = stops[k];
    spot(s.at, meta.hue);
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
      k === stops.length - 1);
  }

  function step(d) {
    if (!tour) return;
    if (tour.gid === 'lantern') { const j = d > 0 ? nextPara(tour.i) : prevPara(tour.i); if (j != null) openLantern(j); return; }
    const n = tour.idx + d, len = study.guides[tour.gid].tour.length;
    if (n < 0) return;
    if (n >= len) { closeTour(); return; }
    tour.idx = n; showStop();
  }

  // ---------- Lantern ----------
  const isP = (i) => paper && paper.paras[i] && paper.paras[i].kind === 'p';
  function firstPara(from) { if (from != null && isP(from)) return from; return paper ? (paper.paras.find((p) => p.kind === 'p') || {}).i ?? 0 : 0; }
  function nextPara(i) { for (let j = i + 1; paper && j < paper.paras.length; j++) if (isP(j)) return j; return null; }
  function prevPara(i) { for (let j = i - 1; j >= 0; j--) if (isP(j)) return j; return null; }

  async function openLantern(i) {
    if (!paper) return;
    i = firstPara(i);
    tour = { gid: 'lantern', i };
    const total = paper.paras.filter((p) => p.kind === 'p').length;
    const k = paper.paras.slice(0, i + 1).filter((p) => p.kind === 'p').length;
    const secTitle = (paper.sections[paper.paras[i].sec] || {}).title || '';
    spot({ i }, 'sun');
    const slot = h('div.st-lantern');
    const jump = h('select.st-jump', { 'aria-label': 'Jump to a section', onchange: (e) => { const f = +e.target.value; openLantern(firstPara(nextPara(f - 1) ?? f)); } },
      paper.sections.map((s, n) => h('option', { value: s.first, selected: n === paper.paras[i].sec }, s.title)));
    const back = h('button.btn.ghost.sm', { disabled: prevPara(i) == null, onclick: () => step(-1) }, chev('l'), 'Back');
    const next = nextPara(i) != null
      ? h('button.btn.brand.sm.st-next', { onclick: () => step(1) }, 'Next', chev('r'))
      : h('button.btn.brand.sm.st-next', { onclick: closeTour }, 'Done', icon('check', 14));
    const bar = h('div.st-lbar', null, h('i', { style: { width: `${(100 * k / Math.max(1, total)).toFixed(1)}%` } }));
    frame('lantern', `paragraph ${k} of ${total}${secTitle ? ' · ' + secTitle : ''}`, [bar, slot], [jump, h('span.spacer'), back, next], () => ({ i }));
    const have = explains.get(i);
    if (have) { slot.append(md(have)); return; }
    slot.append(h('div.st-think.big', null, h('i'), h('i'), h('i')), h('div.micro.dim', null, 'Lantern is reading this paragraph'));
    try {
      const r = await post(`/api/studies/${enc(currentId)}/explain`, { i });
      explains.set(i, r.text);
      if (tour && tour.gid === 'lantern' && tour.i === i) slot.replaceChildren(md(r.text));
    } catch (e) {
      if (tour && tour.gid === 'lantern' && tour.i === i) slot.replaceChildren(h('div.st-err', null, e.message), h('button.btn.sm.ghost', { onclick: () => openLantern(i) }, 'Try again'));
    }
  }

  function closeTour() {
    endPeek();
    tour = null;
    win.hidden = true;
    session.classList.remove('st-touring');
    unmark();
    wirePath.setAttribute('d', ''); wireDot.setAttribute('cx', -10);
    cancelAnimationFrame(raf); raf = 0;
    if (study) renderCards();
  }

  addEventListener('keydown', (e) => {
    if (!active || !tour || e.ctrlKey || e.metaKey || e.altKey) return;
    if (e.target && (e.target.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(e.target.tagName))) return;
    if (e.key === 'ArrowRight') { e.preventDefault(); step(1); }
    else if (e.key === 'ArrowLeft') { e.preventDefault(); step(-1); }
    else if (e.key === 'Escape') { e.preventDefault(); closeTour(); }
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
  });
  return {
    el,
    setActive(on) {
      active = on;
      if (on) {
        loadList();
        const m = location.hash.match(/^#\/council\/(st_\w+)/);
        if (m && m[1] && m[1] !== currentId) { open(m[1]); return; }
        if (currentId) refresh(); else requestAnimationFrame(() => srcIn.focus());
      }
      else { clearTimeout(pollT); if (tour) closeTour(); }
    },
  };
}
