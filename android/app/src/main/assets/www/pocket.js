// Sabha Pocket — 100% Offline Android Reader for `.sabha` Paper + Lantern + Code Codex bundles.
import { h, icon, clear } from './shared/dom.js';
import { md } from './shared/md.js';
import { createConstellation } from './shared/constellation.js';

const app = document.getElementById('app');
const toastHost = document.getElementById('toast-host');
const Native = window.SabhaNative || null;

const BLOCK_HUES = ['#A78BFA', '#52A9FF', '#3DD68C', '#FFB224', '#FF6BB5', '#2DD4BF'];

let bundles = [];
let homeFilter = 'all';
let homeQuery = '';
let importing = false;
let activeCleanup = null;
let backHandler = null;
let zenOn = false;

// Apply persisted light/dark scheme (set both data-scheme & data-theme for constellation.js)
const savedScheme = localStorage.getItem('sabha_pocket_scheme') || 'dark';
document.documentElement.setAttribute('data-scheme', savedScheme);
document.documentElement.setAttribute('data-theme', savedScheme);

function toggleScheme() {
  const cur = document.documentElement.getAttribute('data-scheme') === 'light' ? 'dark' : 'light';
  document.documentElement.setAttribute('data-scheme', cur);
  document.documentElement.setAttribute('data-theme', cur);
  localStorage.setItem('sabha_pocket_scheme', cur);
  window.dispatchEvent(new Event('sabha-theme'));
}

const PK_ICONS = {
  back: 'M15 18l-6-6 6-6',
  folder: 'M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z',
  share: 'M18 5a3 3 0 1 0-2.83 4l-6.34 3.17a3 3 0 1 0 0 3.66l6.34 3.17a3 3 0 1 0 .9-1.79l-6.34-3.17a3.1 3.1 0 0 0 0-.08l6.34-3.17A3 3 0 0 0 18 5z',
  wrap: 'M4 6h16M4 12h13a3 3 0 0 1 0 6h-5M15 15l-3 3 3 3',
};
function pkIcon(name, size = 16) {
  const d = PK_ICONS[name];
  if (!d) return icon(name, size);
  return h('svg', {
    width: size, height: size, viewBox: '0 0 24 24', fill: 'none',
    stroke: 'currentColor', 'stroke-width': '1.9', 'stroke-linecap': 'round', 'stroke-linejoin': 'round',
  }, h('path', { d }));
}

function copyToClipboard(text, label = 'Copied') {
  if (Native && Native.copyText) {
    Native.copyText(text);
    if (label) toast(label);
    return;
  }
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(text).then(() => toast(label)).catch(() => toast('Copy failed'));
  } else {
    toast('Clipboard unavailable');
  }
}

function shareTextNative(text) {
  if (Native && Native.shareText) {
    Native.shareText(text);
  } else {
    copyToClipboard(text, 'Copied to clipboard');
  }
}

function toast(msg) {
  const el = h('div.pk-toast', null, msg);
  toastHost.appendChild(el);
  setTimeout(() => el.remove(), 2600);
}

function setZen(on) {
  zenOn = !!on;
  document.body.classList.toggle('pk-zen', zenOn);
  if (Native && Native.setImmersive) {
    try { Native.setImmersive(zenOn); } catch { /* ignore */ }
  }
}

function fmtBytes(n) {
  if (!n || n <= 0) return '';
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(0)} KB`;
  return `${(n / (1024 * 1024)).toFixed(1)} MB`;
}

function enc(x) { return encodeURIComponent(String(x || '')); }

function persistState(uid, stateObj) {
  if (!Native || !Native.saveState) return;
  try { Native.saveState(uid, JSON.stringify(stateObj)); } catch { /* ignore */ }
}

async function fetchJson(url) {
  const r = await fetch(url);
  if (!r.ok) throw new Error(`HTTP ${r.status}`);
  return r.json();
}

// Native Android hooks (called from MainActivity)
window.__sabhaBack = () => {
  if (backHandler) return !!backHandler();
  return false;
};
window.__sabhaImporting = (flag) => {
  importing = !!flag;
  if (importing) toast('Importing .sabha bundle…');
};
window.__sabhaImported = async (uid) => {
  importing = false;
  if (Native && Native.consumePendingImport) Native.consumePendingImport();
  await refreshLibrary();
  if (uid) openBundle(uid);
};
window.__sabhaImportError = (msg) => {
  importing = false;
  toast(msg || 'Could not import .sabha');
};

async function refreshLibrary() {
  try {
    const res = await fetchJson('/api/bundles');
    bundles = Array.isArray(res.bundles) ? res.bundles : [];
  } catch {
    bundles = [];
  }
}

function leaveReader() {
  if (activeCleanup) {
    try { activeCleanup(); } catch { /* ignore */ }
    activeCleanup = null;
  }
  backHandler = null;
  setZen(false);
}

// =========================================================================
// 1. OFFLINE LIBRARY HOME
// =========================================================================
function renderHome() {
  leaveReader();
  const topbar = h('header.pk-topbar', null,
    h('div.pk-home-brand', null, h('span.pk-home-logo', null, '✦'), h('span', null, 'Sabha Pocket')),
    h('span.pk-spacer'),
    h('button.pk-btn.ghost.icon', { title: 'Toggle theme', onclick: () => { toggleScheme(); renderHome(); } }, icon('sun', 15)),
    h('button.pk-btn.brand.sm', {
      title: 'Import .sabha file from phone storage',
      onclick: () => Native ? Native.pickBundle() : toast('Run inside Sabha Pocket APK to import files'),
    }, icon('plus', 14), 'Import'));

  const searchIn = h('input.pk-input', {
    type: 'search',
    placeholder: 'Search offline papers & code…',
    value: homeQuery,
    oninput: (e) => { homeQuery = e.target.value; renderList(); },
  });

  const filters = h('div.pk-filter-row', null,
    [['all', 'All'], ['study', 'Papers'], ['codex', 'Code Codex']].map(([id, lbl]) =>
      h('button', {
        class: 'pk-chip' + (homeFilter === id ? ' on' : ''),
        onclick: () => { homeFilter = id; renderHome(); },
      }, lbl)));

  const listEl = h('div.pk-list');
  function renderList() {
    clear(listEl);
    const q = homeQuery.trim().toLowerCase();
    const shown = bundles.filter((b) => {
      if (homeFilter !== 'all' && b.kind !== homeFilter) return false;
      if (!q) return true;
      return `${b.title || ''} ${b.subtitle || ''}`.toLowerCase().includes(q);
    });
    if (!shown.length) {
      listEl.appendChild(h('div.pk-empty', null,
        h('div', { style: { fontSize: '30px' } }, bundles.length ? '🔎' : '🏮'),
        h('h2', null, bundles.length ? 'No matching bundles' : 'Your offline Sabha shelf is empty'),
        h('p', null, bundles.length
          ? 'Try another search or switch filter.'
          : 'Download any Paper or Code Codex as a .sabha file from Sabha, send it to your phone, and read anywhere with zero internet.'),
        !bundles.length ? h('div.pk-empty-steps', null,
          h('div', null, h('b', null, '1. In Sabha: '), 'Click ', h('b', null, '.sabha'), ' on any paper (optional: Pack all Lantern first) or Code Codex.'),
          h('div', null, h('b', null, '2. On your phone: '), 'Tap the ', h('b', null, '.sabha'), ' file in WhatsApp / Telegram / Downloads — or tap Import below.'),
          h('div', null, h('b', null, '3. Read offline: '), 'Original PDF + Lantern + Guides, or GitHub-style code + Line-by-line + SeeEverything!')) : null,
        h('button.pk-btn.brand', {
          onclick: () => Native ? Native.pickBundle() : toast('Run inside Sabha Pocket APK'),
        }, icon('plus', 15), 'Import .sabha file')));
      return;
    }

    for (const b of shown) {
      const st = b.stats || {};
      const isStudy = b.kind === 'study';
      const statBits = isStudy
        ? [
          st.pages ? `${st.pages} pages` : null,
          st.explained ? `${st.explained}/${st.paras || st.explained} Lantern` : (st.paras ? `${st.paras} paras` : null),
          st.regions ? `${st.regions} spotlights` : null,
          fmtBytes(b.size_bytes),
        ].filter(Boolean)
        : [
          st.files ? `${st.files} files` : `${st.cells || 0} cells`,
          st.explained_lines ? `${st.explained_lines} line notes` : null,
          st.blocks ? `${st.blocks} blocks` : null,
          st.relations ? `${st.relations} links` : null,
          fmtBytes(b.size_bytes),
        ].filter(Boolean);

      const resumeHint = isStudy && b.state && b.state.last_page
        ? `Page ${b.state.last_page}`
        : (!isStudy && b.state && b.state.last_file ? b.state.last_file.split('/').pop() : '');

      let armDel = false;
      const delBtn = h('button.pk-btn.ghost.icon.sm', {
        title: 'Delete offline bundle',
        onclick: async (e) => {
          e.stopPropagation();
          if (!armDel) {
            armDel = true;
            delBtn.style.color = 'var(--pk-coral)';
            toast('Tap trash again to remove from phone');
            setTimeout(() => { armDel = false; delBtn.style.color = ''; }, 3000);
            return;
          }
          if (Native && Native.deleteBundle) Native.deleteBundle(b.uid);
          await refreshLibrary();
          renderList();
          toast('Removed from phone');
        },
      }, icon('trash', 14));

      listEl.appendChild(h('article.pk-card', { onclick: () => openBundle(b.uid) },
        h('div.pk-card-top', null,
          h('span', { class: `pk-card-badge ${isStudy ? 'study' : 'codex'}` }, isStudy ? 'Paper' : 'Codex'),
          h('div.pk-card-title', null, b.title || b.uid),
          delBtn),
        b.subtitle ? h('div.pk-card-sub.pk-ellipsis', null, b.subtitle) : null,
        h('div.pk-card-stats', null, statBits.map((t) => h('span', null, t))),
        resumeHint ? h('div.pk-card-foot', null, h('span.pk-micro', null, `Resume · ${resumeHint}`)) : null));
    }
  }
  renderList();

  const body = h('div.pk-home-body.pk-scroll', null, h('div.pk-search-row', null, searchIn), filters, listEl);
  const fab = h('button.pk-fab', {
    onclick: () => Native ? Native.pickBundle() : toast('Run inside Sabha Pocket APK'),
  }, icon('plus', 17), 'Import .sabha');

  clear(app);
  app.append(topbar, body, fab);
}

async function openBundle(uid) {
  toast('Opening offline bundle…');
  try {
    const payload = await fetchJson(`/api/bundles/${enc(uid)}/data`);
    if (payload.manifest && payload.manifest.kind === 'study') {
      openPaperReader(payload);
    } else if (payload.manifest && payload.manifest.kind === 'codex') {
      openCodexReader(payload);
    } else {
      toast('Unknown bundle type');
    }
  } catch (e) {
    toast(`Could not open bundle: ${e.message}`);
  }
}

// =========================================================================
// 2. OFFLINE PAPER + LANTERN READER
// =========================================================================
function openPaperReader(bundle) {
  leaveReader();
  const uid = bundle.uid;
  const st = bundle.study || {};
  const paper = bundle.paper || { sections: [], paras: [] };
  const explains = bundle.explains || {};
  const regions = Array.isArray(bundle.regions) ? bundle.regions : [];
  const localState = { ...(bundle.state || {}) };
  const hasPdf = !!(bundle.manifest && bundle.manifest.has_pdf && (paper.page_count || 0) > 0);

  let mode = hasPdf ? (localState.mode || 'pdf') : 'reflow';
  let lanternOn = false;
  let activeGuide = null; // null | { kind: 'lantern', i } | { kind: 'region', r } | { kind: 'tour', gid, idx }
  let docked = false;
  let curPage = Math.max(1, Math.min(paper.page_count || 1, Number(localState.last_page) || 1));
  let pdfZoom = 1.0;
  let reflowSurface = localState.surface || 'dark';
  let reflowSize = localState.size || 'md';
  let drawerMode = null; // null | 'sections' | 'guides' | 'search'

  const readableParas = (paper.paras || []).filter((p) => p.kind === 'p' || p.kind === 'eq' || p.kind === 'fig');
  const paraById = new Map((paper.paras || []).map((p) => [p.i, p]));
  const pageRecs = [];
  let pageIo = null;
  let saveTimer = 0;

  function saveLocal() {
    clearTimeout(saveTimer);
    saveTimer = setTimeout(() => {
      localState.last_page = curPage;
      localState.mode = mode;
      localState.surface = reflowSurface;
      localState.size = reflowSize;
      persistState(uid, localState);
    }, 350);
  }

  // Topbar + Subbar
  const pgLabel = h('span.pk-micro');
  const lanternSw = h('button.pk-switch', { onclick: toggleLantern },
    h('span', null, 'Lantern'), h('span.pk-sw-track', null, h('i.pk-sw-thumb')));
  const zenBtn = h('button.pk-btn.ghost.icon.sm', { title: 'Zen mode', onclick: () => setZenMode(true) }, icon('expand', 14));
  const topbar = h('header.pk-topbar', null,
    h('button.pk-btn.ghost.icon.sm', { title: 'Library', onclick: async () => { await refreshLibrary(); renderHome(); } }, pkIcon('back', 18)),
    h('div.pk-topbar-title.pk-ellipsis', null, (st.paper && st.paper.title) || bundle.manifest.title || 'Paper'),
    lanternSw,
    zenBtn);

  const subbar = h('div.pk-subbar');
  const stage = h('div.pk-paper-stage');
  const pdfScroll = h('div.pk-pdf-scroll');
  const pdfPagesEl = h('div.pk-pdf-pages');
  pdfScroll.appendChild(pdfPagesEl);

  const reflowScroll = h('div.pk-reflow-scroll.pk-scroll', { hidden: true });
  const reflowCol = h('div.pk-reflow-col');
  reflowScroll.appendChild(reflowCol);

  const sheet = h('aside.pk-sheet', { hidden: true });
  const dock = h('div.pk-dock', { hidden: true });
  const drawerBg = h('div.pk-drawer-bg', { hidden: true, onclick: (e) => { if (e.target === drawerBg) closeDrawer(); } });
  const zenPill = h('div.pk-zen-pill', { hidden: true });

  stage.append(pdfScroll, reflowScroll);

  function setZenMode(on) {
    setZen(on);
    renderZenPill();
  }

  function renderZenPill() {
    if (!zenOn) { zenPill.hidden = true; return; }
    zenPill.replaceChildren(
      hasPdf && mode === 'pdf' ? h('span.pk-micro', { style: { padding: '0 6px' } }, `p.${curPage}/${paper.page_count}`) : null,
      h('button', {
        class: 'pk-switch' + (lanternOn ? ' on' : ''),
        onclick: toggleLantern,
      }, h('span', null, 'Lantern'), h('span.pk-sw-track', null, h('i.pk-sw-thumb'))),
      h('button.pk-btn.ghost.sm', { onclick: () => setZenMode(false) }, icon('x', 13), 'Exit Zen'));
    zenPill.hidden = false;
  }

  function renderSubbar() {
    pgLabel.textContent = hasPdf ? `${curPage} / ${paper.page_count}` : `${readableParas.length} paras`;
    lanternSw.classList.toggle('on', lanternOn);
    stage.classList.toggle('lantern-on', lanternOn);
    subbar.replaceChildren(
      hasPdf ? h('button.pk-btn.sm', {
        class: mode === 'pdf' ? 'pk-btn sm sun' : 'pk-btn sm ghost',
        onclick: () => switchMode('pdf'),
      }, 'Paper') : null,
      h('button.pk-btn.sm', {
        class: mode === 'reflow' ? 'pk-btn sm sun' : 'pk-btn sm ghost',
        onclick: () => switchMode('reflow'),
      }, 'Reflow'),
      h('button.pk-btn.ghost.sm', { onclick: () => openDrawer('sections') }, 'Sections'),
      h('button.pk-btn.ghost.sm', { onclick: () => openDrawer('guides') }, 'Guides'),
      h('button.pk-btn.ghost.sm', { onclick: () => openDrawer('search') }, icon('search', 12), 'Find'),
      h('span.pk-spacer'),
      mode === 'pdf' && hasPdf ? h('button.pk-btn.ghost.icon.sm', { onclick: () => setZoom(pdfZoom - 0.15) }, '−') : null,
      mode === 'pdf' && hasPdf ? h('button.pk-btn.ghost.icon.sm', { onclick: () => setZoom(pdfZoom + 0.15) }, '+') : null,
      mode === 'reflow' ? h('button.pk-btn.ghost.sm', {
        onclick: () => {
          const order = ['dark', 'sepia', 'paper'];
          reflowSurface = order[(order.indexOf(reflowSurface) + 1) % order.length];
          applyReflowPrefs();
          saveLocal();
        },
      }, reflowSurface) : null,
      mode === 'reflow' ? h('button.pk-btn.ghost.sm', {
        onclick: () => {
          const order = ['sm', 'md', 'lg'];
          reflowSize = order[(order.indexOf(reflowSize) + 1) % order.length];
          applyReflowPrefs();
          saveLocal();
        },
      }, 'Aa') : null,
      pgLabel);
    if (zenOn) renderZenPill();
  }

  function setZoom(z) {
    pdfZoom = Math.max(0.75, Math.min(2.2, +z.toFixed(2)));
    pdfPagesEl.style.setProperty('--pk-pdf-w', `${Math.round(pdfZoom * 100)}%`);
  }

  function applyReflowPrefs() {
    reflowScroll.dataset.surface = reflowSurface;
    reflowCol.dataset.size = reflowSize;
  }

  function switchMode(next) {
    mode = next;
    pdfScroll.hidden = mode !== 'pdf';
    reflowScroll.hidden = mode !== 'reflow';
    if (mode === 'pdf' && hasPdf) buildPdfPages();
    if (mode === 'reflow') buildReflow();
    renderSubbar();
    saveLocal();
  }

  // ---------- Native PdfRenderer pages ----------
  function loadPdfPage(rec) {
    if (!rec || rec.loaded) return;
    rec.loaded = true;
    const w = Math.min(1800, Math.max(1080, Math.round((window.innerWidth || 400) * Math.min(2.6, window.devicePixelRatio || 2))));
    rec.img.onload = () => rec.wrap.classList.add('loaded');
    rec.img.src = `/api/bundles/${enc(uid)}/page/${rec.page}.jpg?w=${w}`;
  }

  function buildPdfPages() {
    if (pageRecs.length || !hasPdf) return;
    const total = paper.page_count || 1;
    const sizes = Array.isArray(paper.page_sizes) ? paper.page_sizes : [];
    const parasByPage = new Map();
    for (const p of readableParas) {
      if (!p.page || !Array.isArray(p.bbox) || p.bbox.length !== 4) continue;
      if (!parasByPage.has(p.page)) parasByPage.set(p.page, []);
      parasByPage.get(p.page).push(p);
    }
    const regionsByPage = new Map();
    for (const r of regions) {
      if (!r.page || !Array.isArray(r.bbox) || r.bbox.length !== 4) continue;
      if (!regionsByPage.has(r.page)) regionsByPage.set(r.page, []);
      regionsByPage.get(r.page).push(r);
    }

    const frag = document.createDocumentFragment();
    for (let pg = 1; pg <= total; pg++) {
      const sz = sizes[pg - 1];
      const aspect = (Array.isArray(sz) && sz[0] > 0 && sz[1] > 0) ? `${sz[0]} / ${sz[1]}` : '612 / 792';
      const img = h('img.pk-pdf-img', { alt: `Page ${pg}`, decoding: 'async' });
      const hits = h('div.pk-pdf-hits');
      for (const p of (parasByPage.get(pg) || [])) {
        const [x0, y0, x1, y1] = p.bbox;
        const hasExp = !!explains[String(p.i)];
        hits.appendChild(h('button', {
          class: 'pk-pdf-hit' + (hasExp ? ' has-exp' : ''),
          style: {
            left: `${Math.max(0, x0 * 100).toFixed(2)}%`,
            top: `${Math.max(0, y0 * 100).toFixed(2)}%`,
            width: `${Math.min(100, Math.max(2, (x1 - x0) * 100)).toFixed(2)}%`,
            height: `${Math.min(100, Math.max(1.5, (y1 - y0) * 100)).toFixed(2)}%`,
          },
          onclick: (e) => { e.stopPropagation(); openLanternPara(p.i); },
        }));
      }
      for (const r of (regionsByPage.get(pg) || [])) {
        const [x0, y0, x1, y1] = r.bbox;
        hits.appendChild(h('button.pk-pdf-region-pin', {
          style: {
            left: `${Math.max(0, x0 * 100).toFixed(2)}%`,
            top: `${Math.max(0, y0 * 100).toFixed(2)}%`,
            width: `${Math.min(100, Math.max(4, (x1 - x0) * 100)).toFixed(2)}%`,
            height: `${Math.min(100, Math.max(3, (y1 - y0) * 100)).toFixed(2)}%`,
          },
          onclick: (e) => { e.stopPropagation(); openRegionCard(r); },
        }, h('span', null, r.kind === 'figure' ? '🏮 Figure' : '🏮 Spotlight')));
      }
      const hl = h('div.pk-pdf-hl', { hidden: true });
      const wrap = h('div.pk-pdf-page', { 'data-page': String(pg), style: { aspectRatio: aspect } },
        img, hits, hl, h('span.pk-pdf-pgbadge', null, String(pg)));
      pageRecs.push({ page: pg, wrap, img, hl, loaded: false });
      frag.appendChild(wrap);
    }
    pdfPagesEl.appendChild(frag);

    if ('IntersectionObserver' in window) {
      pageIo = new IntersectionObserver((entries) => {
        for (const en of entries) {
          if (!en.isIntersecting) continue;
          const pg = Number(en.target.dataset.page);
          loadPdfPage(pageRecs[pg - 1]);
        }
      }, { root: pdfScroll, rootMargin: '700px 0px' });
      for (const r of pageRecs) pageIo.observe(r.wrap);
    }
    scrollToPdfPage(curPage, null, false);
  }

  let pgRaf = 0;
  pdfScroll.addEventListener('scroll', () => {
    if (pgRaf || !pageRecs.length) return;
    pgRaf = requestAnimationFrame(() => {
      pgRaf = 0;
      const cr = pdfScroll.getBoundingClientRect();
      const midY = cr.top + cr.height * 0.35;
      let best = curPage, bestD = Infinity;
      for (const r of pageRecs) {
        const rr = r.wrap.getBoundingClientRect();
        if (rr.top <= midY && rr.bottom >= midY) { best = r.page; break; }
        const d = Math.abs((rr.top + rr.bottom) / 2 - midY);
        if (d < bestD) { bestD = d; best = r.page; }
      }
      if (best !== curPage) {
        curPage = best;
        pgLabel.textContent = `${curPage} / ${paper.page_count}`;
        if (zenOn) renderZenPill();
        saveLocal();
      }
    });
  }, { passive: true });

  function scrollToPdfPage(pg, bbox = null, smooth = true) {
    if (!pageRecs.length) return;
    pg = Math.max(1, Math.min(pageRecs.length, Number(pg) || 1));
    curPage = pg;
    const rec = pageRecs[pg - 1];
    loadPdfPage(rec);
    if (pageRecs[pg - 2]) loadPdfPage(pageRecs[pg - 2]);
    if (pageRecs[pg]) loadPdfPage(pageRecs[pg]);
    const cr = pdfScroll.getBoundingClientRect();
    const wr = rec.wrap.getBoundingClientRect();
    let top = wr.top - cr.top + pdfScroll.scrollTop - 8;
    if (Array.isArray(bbox) && bbox.length === 4 && wr.height > 40) {
      top += wr.height * ((bbox[1] + bbox[3]) * 0.5) - cr.height * 0.24;
    }
    pdfScroll.scrollTo({ top: Math.max(0, top), behavior: smooth ? 'smooth' : 'auto' });
    renderSubbar();
    saveLocal();
  }

  function highlightPdf(pg, bbox, shouldScroll = true) {
    for (const r of pageRecs) r.hl.hidden = true;
    if (!pg || !pageRecs[pg - 1]) return;
    const rec = pageRecs[pg - 1];
    if (Array.isArray(bbox) && bbox.length === 4) {
      const [x0, y0, x1, y1] = bbox;
      rec.hl.hidden = false;
      rec.hl.style.left = `${Math.max(0, (x0 - 0.008) * 100).toFixed(2)}%`;
      rec.hl.style.top = `${Math.max(0, (y0 - 0.005) * 100).toFixed(2)}%`;
      rec.hl.style.width = `${Math.min(100, Math.max(3, (x1 - x0 + 0.016) * 100)).toFixed(2)}%`;
      rec.hl.style.height = `${Math.min(100, Math.max(2, (y1 - y0 + 0.01) * 100)).toFixed(2)}%`;
    }
    if (shouldScroll) scrollToPdfPage(pg, bbox, true);
  }

  // ---------- Reflow view ----------
  let reflowBuilt = false;
  function buildReflow() {
    applyReflowPrefs();
    if (reflowBuilt) return;
    reflowBuilt = true;
    clear(reflowCol);
    reflowCol.appendChild(h('h1', null, (st.paper && st.paper.title) || bundle.manifest.title || 'Paper'));
    if (st.paper && st.paper.abstract) {
      reflowCol.appendChild(h('div.pk-sec-card', null, h('div.pk-micro', null, 'Abstract'), h('p', null, st.paper.abstract)));
    }
    let lastSec = -1;
    for (const p of (paper.paras || [])) {
      if (p.sec !== lastSec) {
        lastSec = p.sec;
        const secT = (paper.sections[lastSec] || {}).title;
        if (secT) reflowCol.appendChild(h('h2', null, secT));
      }
      if (p.kind === 'fig' && p.img) {
        const fig = h('figure.pk-reflow-fig', { 'data-i': String(p.i), onclick: () => openLanternPara(p.i) },
          h('img', { src: `/api/bundles/${enc(uid)}/asset/${enc(p.img)}`, alt: p.caption || 'Figure', loading: 'lazy' }),
          p.caption ? h('figcaption', null, p.caption) : null);
        reflowCol.appendChild(fig);
        continue;
      }
      if (p.kind === 'h') continue;
      const hasExp = !!explains[String(p.i)];
      reflowCol.appendChild(h('div', {
        class: 'pk-reflow-p' + (hasExp ? ' has-exp' : ''),
        'data-i': String(p.i),
        onclick: () => openLanternPara(p.i),
      }, p.text));
    }
  }

  // ---------- Lantern / Region / Guide Bottom Sheet ----------
  function detectCurPdfPage() {
    if (!pageRecs.length) return curPage;
    const cr = pdfScroll.getBoundingClientRect();
    const midY = cr.top + cr.height * 0.34;
    let best = curPage, bestD = Infinity;
    for (const r of pageRecs) {
      const rr = r.wrap.getBoundingClientRect();
      if (rr.top <= midY && rr.bottom >= midY) return r.page;
      const d = Math.abs((rr.top + rr.bottom) * 0.5 - midY);
      if (d < bestD) { bestD = d; best = r.page; }
    }
    return best;
  }

  function firstParaOnPage(pg) {
    if (!readableParas.length) return 0;
    const onPg = readableParas.filter((p) => p.page === pg);
    if (onPg.length) {
      const rec = pageRecs[pg - 1];
      if (rec) {
        const cr = pdfScroll.getBoundingClientRect();
        const wr = rec.wrap.getBoundingClientRect();
        if (wr.height > 40) {
          const frac = Math.max(0, Math.min(1, (cr.top + cr.height * 0.30 - wr.top) / wr.height));
          let best = onPg[0], bestD = Infinity;
          for (const p of onPg) {
            if (!Array.isArray(p.bbox) || p.bbox.length !== 4) continue;
            const d = Math.abs((p.bbox[1] + p.bbox[3]) * 0.5 - frac);
            if (d < bestD) { bestD = d; best = p; }
          }
          return best.i;
        }
      }
      return onPg[0].i;
    }
    const withPage = readableParas.filter((p) => Number(p.page) > 0);
    if (withPage.length) {
      let best = withPage[0], bestD = Infinity;
      for (const p of withPage) {
        const d = Math.abs(p.page - pg);
        if (d < bestD) { bestD = d; best = p; }
      }
      return best.i;
    }
    const totalPgs = Math.max(1, paper.page_count || 1);
    const frac = Math.max(0, Math.min(1, (pg - 1) / Math.max(1, totalPgs - 1)));
    return readableParas[Math.min(readableParas.length - 1, Math.round(frac * (readableParas.length - 1)))].i;
  }

  function visibleReflowPara() {
    const sr = reflowScroll.getBoundingClientRect();
    const targetY = sr.top + sr.height * 0.28;
    let bestIdx = null, bestD = Infinity;
    for (const elP of reflowCol.querySelectorAll('[data-i]')) {
      const r = elP.getBoundingClientRect();
      const idx = Number(elP.dataset.i);
      if (!Number.isFinite(idx)) continue;
      if (r.top <= targetY && r.bottom >= targetY) return idx;
      const d = Math.abs((r.top + r.bottom) * 0.5 - targetY);
      if (d < bestD) { bestD = d; bestIdx = idx; }
    }
    return bestIdx != null ? bestIdx : (readableParas[0]?.i ?? 0);
  }

  function toggleLantern() {
    if (lanternOn && activeGuide && activeGuide.kind === 'lantern') {
      closeSheet();
      return;
    }
    lanternOn = true;
    docked = false;
    if (hasPdf && mode === 'pdf') {
      curPage = detectCurPdfPage();
      openLanternPara(firstParaOnPage(curPage), { keepPosition: true });
    } else {
      openLanternPara(visibleReflowPara(), { keepPosition: true });
    }
  }

  function openLanternPara(idx, opts = {}) {
    const p = paraById.get(idx) || readableParas[0];
    if (!p) return;
    lanternOn = true;
    docked = false;
    activeGuide = { kind: 'lantern', i: p.i };
    const shouldScroll = !opts.keepPosition;
    if (mode === 'pdf' && p.page) highlightPdf(p.page, p.bbox || null, shouldScroll);
    if (mode === 'reflow') {
      for (const el of reflowCol.querySelectorAll('.pk-reflow-p.active')) el.classList.remove('active');
      const el = reflowCol.querySelector(`[data-i="${p.i}"]`);
      if (el) {
        el.classList.add('active');
        if (shouldScroll) el.scrollIntoView({ block: 'center', behavior: 'smooth' });
      }
    }
    renderSheet();
    renderSubbar();
  }

  function openRegionCard(r) {
    docked = false;
    activeGuide = { kind: 'region', r };
    if (mode === 'pdf' && r.page) highlightPdf(r.page, r.bbox || null);
    renderSheet();
    renderSubbar();
  }

  function openGuideTour(gid, idx = 0) {
    const g = (st.guides || {})[gid];
    if (!g || !(g.tour || []).length) { toast(`${gid} was not packed in this bundle`); return; }
    docked = false;
    lanternOn = false;
    activeGuide = { kind: 'tour', gid, idx: Math.max(0, Math.min(idx, g.tour.length - 1)) };
    const stop = g.tour[activeGuide.idx];
    if (stop && stop.at && paraById.has(stop.at.i)) {
      const p = paraById.get(stop.at.i);
      if (mode === 'pdf' && p.page) highlightPdf(p.page, p.bbox || null);
    }
    renderSheet();
    renderSubbar();
  }

  function closeSheet() {
    activeGuide = null;
    lanternOn = false;
    docked = false;
    sheet.hidden = true;
    dock.hidden = true;
    for (const r of pageRecs) r.hl.hidden = true;
    renderSubbar();
  }

  function renderSheet() {
    if (!activeGuide) { sheet.hidden = true; dock.hidden = true; return; }
    if (docked) {
      sheet.hidden = true;
      let label = 'Lantern';
      if (activeGuide.kind === 'lantern') {
        const pos = readableParas.findIndex((x) => x.i === activeGuide.i);
        label = `Lantern · ${pos + 1}/${readableParas.length}`;
      } else if (activeGuide.kind === 'region') {
        label = `Spotlight · p.${activeGuide.r.page || '?'}`;
      } else if (activeGuide.kind === 'tour') {
        label = `${activeGuide.gid} · ${activeGuide.idx + 1}`;
      }
      dock.replaceChildren(
        h('button.pk-btn.sun.sm', { onclick: () => { docked = false; renderSheet(); } }, '🏮 ', label),
        h('span.pk-spacer'),
        activeGuide.kind === 'lantern' ? h('button.pk-btn.ghost.sm', { onclick: () => stepLantern(-1) }, '‹') : null,
        activeGuide.kind === 'lantern' ? h('button.pk-btn.ghost.sm', { onclick: () => stepLantern(1) }, '›') : null,
        h('button.pk-btn.ghost.icon.sm', { onclick: closeSheet }, icon('x', 14)));
      dock.hidden = false;
      return;
    }
    dock.hidden = true;

    let title = 'Lantern';
    let subtitle = '';
    const bodyNodes = [];
    const footNodes = [];

    if (activeGuide.kind === 'lantern') {
      const pos = readableParas.findIndex((x) => x.i === activeGuide.i);
      const p = readableParas[pos] || readableParas[0];
      const secT = (paper.sections[p.sec] || {}).title || '';
      subtitle = `${pos + 1} / ${readableParas.length}${p.page ? ` · p.${p.page}` : ''}${secT ? ` · ${secT}` : ''}`;
      if (p.img) {
        bodyNodes.push(h('img.pk-sheet-crop', { src: `/api/bundles/${enc(uid)}/asset/${enc(p.img)}`, alt: p.caption || '' }));
      }
      const exp = explains[String(p.i)];
      if (exp) {
        bodyNodes.push(md(exp));
      } else {
        bodyNodes.push(h('div.pk-sec-card', null,
          h('div.pk-micro', null, 'Not pre-packed in this .sabha'),
          h('p', { style: { marginTop: '6px' } }, 'Tip: In Sabha on desktop/Colab, click Guides → "Pack all" before downloading .sabha to include every paragraph offline.'),
          h('p', { style: { fontSize: '12px', opacity: '0.8' } }, (p.text || '').slice(0, 320))));
      }
      const secSel = h('select.pk-sheet-select', {
        onchange: (e) => {
          const first = Number(e.target.value);
          const next = readableParas.find((x) => x.i >= first) || readableParas[0];
          if (next) openLanternPara(next.i);
        },
      }, (paper.sections || []).map((s, si) => h('option', { value: String(s.first), selected: si === p.sec }, s.title)));
      footNodes.push(
        secSel,
        h('span.pk-spacer'),
        h('button.pk-btn.ghost.sm', { disabled: pos <= 0, onclick: () => stepLantern(-1) }, '‹ Back'),
        h('button.pk-btn.sun.sm', { disabled: pos >= readableParas.length - 1, onclick: () => stepLantern(1) }, 'Next ›'));
    } else if (activeGuide.kind === 'region') {
      const r = activeGuide.r;
      title = r.kind === 'figure' ? 'Lantern · Figure' : 'Lantern · Spotlight';
      subtitle = `Page ${r.page || '?'}${r.caption ? ` · ${r.caption.slice(0, 60)}` : ''}`;
      if (r.img) {
        bodyNodes.push(h('img.pk-sheet-crop', { src: `/api/bundles/${enc(uid)}/asset/${enc(r.img)}`, alt: r.caption || 'Spotlight' }));
      }
      bodyNodes.push(md(r.text || ''));
      footNodes.push(
        h('span.pk-micro', null, 'Saved offline spotlight'),
        h('span.pk-spacer'),
        h('button.pk-btn.sun.sm', { onclick: () => openLanternPara(firstParaOnPage(r.page || 1)) }, 'Walk page ›'));
    } else if (activeGuide.kind === 'tour') {
      const gid = activeGuide.gid;
      const stops = (st.guides[gid] && st.guides[gid].tour) || [];
      const k = activeGuide.idx;
      const s = stops[k] || {};
      title = gid.charAt(0).toUpperCase() + gid.slice(1);
      subtitle = `${k + 1} / ${stops.length}`;
      bodyNodes.push(h('h3', { style: { margin: '0 0 8px', fontSize: '15px' } }, s.title || title));
      if (s.kind === 'value') {
        bodyNodes.push(h('div.pk-sec-card', null,
          h('div', { style: { fontSize: '20px', fontWeight: '700', color: 'var(--pk-sun)' } }, s.value || ''),
          h('div', null, s.what || ''),
          s.compare ? h('div.pk-micro', { style: { marginTop: '4px' } }, `vs ${s.compare}`) : null));
      }
      if (s.say) bodyNodes.push(md(s.say));
      if (s.items && s.items.length) {
        bodyNodes.push(h('ul', { style: { paddingLeft: '18px', margin: '6px 0' } },
          s.items.map((it) => h('li', null, typeof it === 'string' ? it : (it.limit ? `${it.limit} → ${it.fix}` : (it.title || JSON.stringify(it)))))));
      }
      footNodes.push(
        h('span.pk-spacer'),
        h('button.pk-btn.ghost.sm', { disabled: k <= 0, onclick: () => openGuideTour(gid, k - 1) }, '‹ Back'),
        h('button.pk-btn.sun.sm', { disabled: k >= stops.length - 1, onclick: () => openGuideTour(gid, k + 1) }, 'Next ›'));
    }

    const head = h('div.pk-sheet-head', null,
      h('div', { style: { minWidth: 0, flex: 1 } },
        h('div', { style: { fontWeight: '700', fontSize: '13.5px', color: 'var(--pk-sun)' } }, title),
        h('div.pk-micro.pk-ellipsis', null, subtitle)),
      h('button.pk-btn.ghost.icon.sm', { title: 'Lower', onclick: () => { docked = true; renderSheet(); } }, '▾'),
      h('button.pk-btn.ghost.icon.sm', { title: 'Close', onclick: closeSheet }, icon('x', 14)));

    // Swipe down on sheet header to dock!
    let sy = null;
    head.addEventListener('touchstart', (e) => { if (e.touches.length === 1) sy = e.touches[0].clientY; }, { passive: true });
    head.addEventListener('touchmove', (e) => {
      if (sy != null && e.touches.length === 1 && e.touches[0].clientY - sy > 36) { sy = null; docked = true; renderSheet(); }
    }, { passive: true });

    sheet.replaceChildren(
      h('div.pk-sheet-handle'),
      head,
      h('div.pk-sheet-body.pk-scroll', null, ...bodyNodes),
      h('div.pk-sheet-foot', null, ...footNodes));
    sheet.hidden = false;
  }

  function stepLantern(delta) {
    if (!activeGuide || activeGuide.kind !== 'lantern') return;
    const pos = readableParas.findIndex((x) => x.i === activeGuide.i);
    const next = readableParas[pos + delta];
    if (next) openLanternPara(next.i);
  }

  // ---------- Drawers (Sections / Guides / Offline Search) ----------
  function closeDrawer() { drawerMode = null; drawerBg.hidden = true; }
  function openDrawer(kind) {
    drawerMode = kind;
    const body = h('div.pk-drawer-body.pk-scroll');
    let title = 'Sections';
    if (kind === 'sections') {
      title = `Sections (${(paper.sections || []).length})`;
      for (const s of (paper.sections || [])) {
        const p = paraById.get(s.first) || readableParas.find((x) => x.i >= s.first);
        body.appendChild(h('button.pk-tree-file', {
          onclick: () => {
            closeDrawer();
            if (mode === 'pdf' && p && p.page) scrollToPdfPage(p.page, p.bbox || null, true);
            else if (p) openLanternPara(p.i);
          },
        }, h('span.pk-ellipsis', null, s.title), p && p.page ? h('span.pk-tree-badge', null, `p.${p.page}`) : null));
      }
    } else if (kind === 'guides') {
      title = 'Offline Guides';
      const nExp = Object.keys(explains).length;
      body.appendChild(h('div.pk-sec-card', null,
        h('h3', null, '🏮 Lantern'),
        h('p', null, `${nExp} of ${readableParas.length} passages & ${regions.length} spotlight regions stored offline.`),
        h('button.pk-btn.sun.sm', { onclick: () => { closeDrawer(); toggleLantern(); } }, 'Open Lantern')));
      for (const [gid, lbl, desc] of [
        ['atlas', 'Atlas', 'Big picture & walkthrough'],
        ['vernier', 'Vernier', 'Measured numbers & benchmarks'],
        ['horizon', 'Horizon', 'Research ideas & follow-ups'],
      ]) {
        const g = (st.guides || {})[gid] || {};
        const n = (g.tour || []).length;
        body.appendChild(h('div.pk-sec-card', null,
          h('h3', null, lbl),
          h('p', null, n ? `${n} stops stored offline — ${desc}` : 'Not generated before export'),
          n ? h('button.pk-btn.brand.sm', { onclick: () => { closeDrawer(); openGuideTour(gid, 0); } }, `Open ${lbl}`) : null));
      }
      if (regions.length) {
        body.appendChild(h('div.pk-micro', { style: { margin: '10px 4px 6px' } }, `Saved Spotlights (${regions.length})`));
        for (const r of regions) {
          body.appendChild(h('button.pk-tree-file', {
            onclick: () => { closeDrawer(); openRegionCard(r); },
          }, h('span.pk-ellipsis', null, r.caption || `${r.kind} on page ${r.page}`), h('span.pk-tree-badge', null, `p.${r.page}`)));
        }
      }
    } else if (kind === 'search') {
      title = 'Search Paper Offline';
      const resBox = h('div', { style: { marginTop: '10px', display: 'flex', flexDirection: 'column', gap: '8px' } });
      const inp = h('input.pk-input', {
        placeholder: 'Search text or Lantern explanations…',
        oninput: (e) => {
          clear(resBox);
          const q = e.target.value.trim().toLowerCase();
          if (q.length < 2) return;
          let count = 0;
          for (const p of readableParas) {
            const exp = explains[String(p.i)] || '';
            const hay = `${p.text || ''} ${exp}`.toLowerCase();
            if (!hay.includes(q)) continue;
            count++;
            resBox.appendChild(h('div.pk-sec-card', {
              style: { cursor: 'pointer', marginBottom: 0 },
              onclick: () => { closeDrawer(); openLanternPara(p.i); },
            },
              h('div.pk-micro', null, p.page ? `Page ${p.page}` : `Para ${p.i}`),
              h('p', { style: { margin: '4px 0 0' } }, (p.text || '').slice(0, 150) + '…')));
            if (count >= 25) break;
          }
          if (!count) resBox.appendChild(h('div.pk-micro', null, 'No matches'));
        },
      });
      body.append(inp, resBox);
      setTimeout(() => inp.focus(), 50);
    }

    drawerBg.replaceChildren(h('div.pk-drawer', null,
      h('div.pk-drawer-head', null,
        h('strong', { style: { flex: 1 } }, title),
        h('button.pk-btn.ghost.icon.sm', { onclick: closeDrawer }, icon('x', 15))),
      body));
    drawerBg.hidden = false;
  }

  backHandler = () => {
    if (drawerMode) { closeDrawer(); return true; }
    if (zenOn) { setZenMode(false); return true; }
    if (activeGuide && !docked) { docked = true; renderSheet(); return true; }
    if (activeGuide) { closeSheet(); return true; }
    refreshLibrary().then(renderHome);
    return true;
  };

  activeCleanup = () => {
    if (pageIo) pageIo.disconnect();
    clearTimeout(saveTimer);
  };

  clear(app);
  app.append(topbar, subbar, stage, sheet, dock, drawerBg, zenPill);
  switchMode(mode);
}

// =========================================================================
// 3. OFFLINE CODE CODEX READER (GitHub-style + Line-by-Line + SeeEverything)
// =========================================================================

// Lightweight pure-JS GitHub syntax highlighter
const PY_KW = new Set(['def','class','return','if','elif','else','for','while','in','not','and','or','is','None','True','False','import','from','as','try','except','finally','raise','with','yield','lambda','pass','break','continue','async','await','global','nonlocal','assert','del']);
const JS_KW = new Set(['function','const','let','var','return','if','else','for','while','of','in','class','new','this','try','catch','finally','throw','async','await','import','export','from','default','switch','case','break','continue','true','false','null','undefined','typeof','void']);
const BI_KW = new Set(['len','range','print','int','float','str','list','dict','set','tuple','bool','enumerate','zip','map','filter','sum','min','max','abs','isinstance','super','type','open','Path','torch','nn','np','pd','self','cls','console','Math','Array','Object','Promise','Map','Set']);

function highlightLine(code, lang = '') {
  const kws = /js|ts|java|kt|go|rs|c|cpp/.test(lang) ? JS_KW : PY_KW;
  const out = [];
  const re = /(#.*$|\/\/.*$|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|\b\d+(?:\.\d+)?\b|\b[A-Za-z_][A-Za-z0-9_]*\b)/gm;
  let last = 0, m;
  while ((m = re.exec(code)) !== null) {
    if (m.index > last) out.push(code.slice(last, m.index));
    const tok = m[0];
    if (tok.startsWith('#') || tok.startsWith('//')) out.push(h('span.tok-com', null, tok));
    else if (tok[0] === '"' || tok[0] === "'") out.push(h('span.tok-str', null, tok));
    else if (/^\d/.test(tok)) out.push(h('span.tok-num', null, tok));
    else if (kws.has(tok)) out.push(h('span.tok-kw', null, tok));
    else if (BI_KW.has(tok)) out.push(h('span.tok-bi', null, tok));
    else if (code[re.lastIndex] === '(') out.push(h('span.tok-fn', null, tok));
    else out.push(tok);
    last = re.lastIndex;
  }
  if (last < code.length) out.push(code.slice(last));
  return out.length ? out : [' '];
}

function openCodexReader(bundle) {
  leaveReader();
  const uid = bundle.uid;
  const art = bundle.artifact || {};
  const doc = art.doc || art.document || { cells: [] };
  const repo = doc.repo || art.repo || null;
  const cells = doc.cells || [];
  const files = (repo && repo.files) || doc.files || [];
  const isRepo = files.length > 0;
  const lex = art.line_explanations || {};
  const blocks = art.blocks || [];
  const mbs = art.multiblocks || [];
  const rels = art.relations || [];

  // Normalize lines of any cell: supports real Sabha `cell.lines = [{n, text}]` AND legacy `cell.source`
  function cellLinesOf(cell) {
    if (Array.isArray(cell.lines) && cell.lines.length) {
      const base = Number(cell.start_line || cell.lines[0].n || 1);
      return cell.lines.map((l, idx) => ({
        n: Number(l.n ?? (base + idx)),
        localN: Number(l.local_n ?? (idx + 1)),
        text: typeof l.text === 'string' ? l.text : String(l.raw || ''),
      }));
    }
    const raw = typeof cell.source === 'string' ? cell.source : (typeof cell.code === 'string' ? cell.code : '');
    if (!raw) return [];
    const base = Number(cell.start_line || 1);
    return raw.split('\n').map((text, idx) => ({ n: base + idx, localN: idx + 1, text }));
  }

  function cellPathOf(cell) {
    return cell.path || cell.file_path || cell.label || '';
  }

  function lineExpOf(cell, lnObj) {
    // Primary real Sabha schema: flat `lex[String(lnObj.n)] = { short, detail, why }`
    const flat = lex[String(lnObj.n)];
    if (flat) {
      if (typeof flat === 'string') return { short: '', detail: flat };
      if (flat.short || flat.detail || flat.explanation || flat.text || flat.summary) {
        return {
          short: flat.short || '',
          detail: flat.detail || flat.explanation || flat.text || flat.summary || '',
          why: flat.why || '',
        };
      }
    }
    // Fallback nested schema `lex[String(cell.index)][String(lnObj.localN)]`
    const nested = lex[String(cell.index)];
    if (nested && typeof nested === 'object') {
      const hit = nested[String(lnObj.localN)] || nested[String(lnObj.n)];
      if (typeof hit === 'string') return { short: '', detail: hit };
      if (hit && typeof hit === 'object') {
        return { short: hit.short || '', detail: hit.detail || hit.explanation || hit.text || '', why: hit.why || '' };
      }
    }
    return null;
  }

  // Merge locally persisted reading state (seen, page_marks, extra offline notes, last_file)
  const localState = { ...(bundle.state || {}) };
  const seenBlocks = new Set([...((art.seen && art.seen.blocks) || []), ...((localState.seen && localState.seen.blocks) || [])]);
  const seenCells = new Set([...((art.seen && art.seen.cells) || []), ...((localState.seen && localState.seen.cells) || [])].map(Number));
  let pageMarks = Array.isArray(localState.page_marks) ? [...localState.page_marks] : [...(art.page_marks || [])];
  let notes = Array.isArray(localState.notes) ? [...localState.notes] : [...(art.notes || [])];

  let activeTab = 'code'; // code | overview | relations | see | ideas
  let explainMode = true; // true = Explain ON, false = pure GitHub mode
  let wrapLines = true; // true = GitHub Mobile wrapped lines (silky vertical scroll), false = horizontal scroll
  let selRange = null; // { cellIndex, startIdx, endIdx, lineObjs, rowEls }
  let currentFile = localState.last_file || (isRepo ? (files[0] && files[0].path) : null);
  let searchQ = '';
  let drawerOpen = false;
  let constellationInst = null;
  const openLines = new Set(); // "cellIdx:lineNo"
  const openBlocks = new Set();

  function syncArtState() {
    art.seen = { blocks: [...seenBlocks], cells: [...seenCells] };
    art.page_marks = pageMarks;
    art.notes = notes;
    localState.seen = art.seen;
    localState.page_marks = pageMarks;
    localState.notes = notes;
    localState.last_file = currentFile;
    persistState(uid, localState);
    if (constellationInst) {
      constellationInst.setSeen(art.seen);
      constellationInst.setMarks(pageMarks);
    }
  }

  function toggleSeenBlock(bid) {
    if (seenBlocks.has(bid)) seenBlocks.delete(bid); else seenBlocks.add(bid);
    syncArtState();
  }

  function toggleMark(spec) {
    const idx = pageMarks.findIndex((m) => m.key === spec.key);
    if (idx >= 0) pageMarks.splice(idx, 1);
    else pageMarks.unshift({ ...spec, ts: Date.now() / 1000 });
    syncArtState();
  }

  const explainSw = h('button.pk-switch.brand', {
    onclick: () => { explainMode = !explainMode; clearLineSelection(); renderTopbar(); renderBody(); },
  }, h('span', null, 'Explain'), h('span.pk-sw-track', null, h('i.pk-sw-thumb')));

  const topbar = h('header.pk-topbar');
  const tabsEl = h('nav.pk-tabs');
  const bodyHost = h('div.pk-codex-body');
  const drawerBg = h('div.pk-drawer-bg', { hidden: true, onclick: (e) => { if (e.target === drawerBg) closeFileDrawer(); } });
  const zenPill = h('div.pk-zen-pill', { hidden: true });

  // Zero-rebuild GitHub Mobile line selection highlight & top bar updater (< 0.5ms!)
  function applySelectionHighlight() {
    if (!selRange) return;
    const lo = Math.min(selRange.startIdx, selRange.endIdx ?? selRange.startIdx);
    const hi = Math.max(selRange.startIdx, selRange.endIdx ?? selRange.startIdx);
    const rows = selRange.rowEls;
    for (let i = 0; i < rows.length; i++) {
      const r = rows[i];
      if (!r) continue;
      const on = i >= lo && i <= hi;
      if (r.classList.contains('sel') !== on) r.classList.toggle('sel', on);
    }
  }

  function clearLineSelection() {
    if (!selRange) return;
    for (const r of selRange.rowEls) { if (r) r.classList.remove('sel'); }
    selRange = null;
    renderTopbar();
  }

  function selectedCodeText() {
    if (!selRange) return { text: '', label: '' };
    const lo = Math.min(selRange.startIdx, selRange.endIdx ?? selRange.startIdx);
    const hi = Math.max(selRange.startIdx, selRange.endIdx ?? selRange.startIdx);
    const loLn = selRange.lineObjs[lo] ? (isRepo ? selRange.lineObjs[lo].localN : selRange.lineObjs[lo].n) : (lo + 1);
    const hiLn = selRange.lineObjs[hi] ? (isRepo ? selRange.lineObjs[hi].localN : selRange.lineObjs[hi].n) : (hi + 1);
    const label = hi > lo ? `Lines ${loLn} to ${hiLn}` : `Line ${loLn}`;
    const text = selRange.lineObjs.slice(lo, hi + 1).map((l) => l.text).join('\n');
    return { text, label };
  }

  function handleGitHubLineTap(cellIndex, idx, lineObjs, rowEls) {
    if (selRange && selRange.cellIndex !== cellIndex) {
      clearLineSelection();
    }
    if (!selRange) {
      // 1st tap: select single line (GitHub Mobile: "Line 19")
      selRange = { cellIndex, startIdx: idx, endIdx: null, lineObjs, rowEls };
      applySelectionHighlight();
      renderTopbar();
      return;
    }
    if (selRange.endIdx == null) {
      if (idx === selRange.startIdx) {
        clearLineSelection();
        return;
      }
      // 2nd tap after scrolling: extend range ("Lines 44 to 58")!
      selRange.endIdx = idx;
      applySelectionHighlight();
      renderTopbar();
      return;
    }
    // 3rd tap: start a fresh selection at this new line
    for (const r of selRange.rowEls) { if (r) r.classList.remove('sel'); }
    selRange = { cellIndex, startIdx: idx, endIdx: null, lineObjs, rowEls };
    applySelectionHighlight();
    renderTopbar();
  }

  function renderTopbar() {
    explainSw.classList.toggle('on', explainMode);
    if (selRange) {
      const { text, label } = selectedCodeText();
      topbar.className = 'pk-topbar pk-sel-bar';
      topbar.replaceChildren(
        h('button.pk-btn.ghost.icon', { title: 'Clear selection', onclick: clearLineSelection }, icon('x', 19)),
        h('div.pk-sel-title.pk-ellipsis', null, label),
        h('button.pk-btn.ghost.icon', {
          title: `Share ${label}`,
          onclick: () => shareTextNative(text),
        }, pkIcon('share', 19)),
        h('button.pk-btn.ghost.icon', {
          title: `Copy ${label}`,
          onclick: () => { copyToClipboard(text, `Copied ${label}`); clearLineSelection(); },
        }, icon('copy', 19)));
      return;
    }
    topbar.className = 'pk-topbar';
    topbar.replaceChildren(
      h('button.pk-btn.ghost.icon.sm', { title: 'Library', onclick: async () => { await refreshLibrary(); renderHome(); } }, pkIcon('back', 18)),
      isRepo ? h('button.pk-btn.ghost.icon.sm', { title: 'Files', onclick: () => openFileDrawer() }, pkIcon('folder', 17)) : null,
      h('div.pk-topbar-title.pk-ellipsis', null, art.title || bundle.manifest.title || 'Code Codex'),
      explainSw,
      h('button.pk-btn.ghost.icon.sm', { title: 'Zen mode', onclick: () => setZenMode(true) }, icon('expand', 14)));
  }

  function setZenMode(on) {
    setZen(on);
    tabsEl.hidden = on;
    renderZenPill();
  }

  function renderZenPill() {
    if (!zenOn) { zenPill.hidden = true; return; }
    zenPill.replaceChildren(
      h('button', {
        class: 'pk-switch brand' + (explainMode ? ' on' : ''),
        onclick: () => { explainMode = !explainMode; renderZenPill(); renderBody(); },
      }, h('span', null, 'Explain'), h('span.pk-sw-track', null, h('i.pk-sw-thumb'))),
      h('button.pk-btn.ghost.sm', { onclick: () => setZenMode(false) }, icon('x', 13), 'Exit Zen'));
    zenPill.hidden = false;
  }

  function renderHeader() {
    renderTopbar();
    const tabs = [
      ['code', 'Code', isRepo ? files.length : cells.length],
      ['see', 'SeeEverything', blocks.length || null],
      ['overview', 'Overview', mbs.length || null],
      ['relations', 'Relations', rels.length || null],
      ['ideas', 'Ideas', notes.length || null],
    ];
    tabsEl.replaceChildren(...tabs.map(([id, lbl, cnt]) => h('button', {
      class: 'pk-tab' + (activeTab === id ? ' on' : ''),
      onclick: () => { clearLineSelection(); activeTab = id; renderHeader(); renderBody(); },
    }, lbl, cnt ? h('span.pk-tab-cnt', null, String(cnt)) : null)));
  }

  // ---------- Collapsible GitHub file tree drawer ----------
  const openDirs = new Set();
  function closeFileDrawer() { drawerOpen = false; drawerBg.hidden = true; }
  function openFileDrawer() {
    drawerOpen = true;
    // Build nested folder tree
    const root = { dirs: new Map(), files: [] };
    for (const f of files) {
      const parts = (f.path || '').split('/');
      let node = root;
      for (let i = 0; i < parts.length - 1; i++) {
        const d = parts[i];
        if (!node.dirs.has(d)) node.dirs.set(d, { name: d, path: parts.slice(0, i + 1).join('/'), dirs: new Map(), files: [] });
        node = node.dirs.get(d);
      }
      node.files.push(f);
    }
    if (currentFile && currentFile.includes('/')) {
      const ps = currentFile.split('/');
      for (let i = 1; i < ps.length; i++) openDirs.add(ps.slice(0, i).join('/'));
    }

    const listEl = h('div.pk-drawer-body.pk-scroll');
    function paintTree(node, depth) {
      for (const d of [...node.dirs.values()].sort((a, b) => a.name.localeCompare(b.name))) {
        const isOpen = openDirs.has(d.path);
        listEl.appendChild(h('button.pk-tree-dir', {
          style: { paddingLeft: `${8 + depth * 14}px` },
          onclick: () => { if (isOpen) openDirs.delete(d.path); else openDirs.add(d.path); openFileDrawer(); },
        }, h('span', null, isOpen ? '▾' : '▸'), h('span', null, d.name)));
        if (isOpen) paintTree(d, depth + 1);
      }
      for (const f of [...node.files].sort((a, b) => a.path.localeCompare(b.path))) {
        const name = f.path.split('/').pop();
        listEl.appendChild(h('button', {
          class: 'pk-tree-file' + (f.path === currentFile ? ' on' : ''),
          style: { paddingLeft: `${12 + depth * 14}px` },
          onclick: () => {
            currentFile = f.path;
            activeTab = 'code';
            closeFileDrawer();
            syncArtState();
            renderHeader();
            renderBody();
          },
        }, h('span.pk-ellipsis', null, name), h('span.pk-tree-badge', null, `${f.lines || 0}L`)));
      }
    }
    paintTree(root, 0);

    drawerBg.replaceChildren(h('div.pk-drawer', null,
      h('div.pk-drawer-head', null,
        h('strong', { style: { flex: 1 } }, `Files (${files.length})`),
        h('button.pk-btn.ghost.icon.sm', { onclick: closeFileDrawer }, icon('x', 15))),
      listEl));
    drawerBg.hidden = false;
  }

  // ---------- Jump to block from SeeEverything / Overview / Relations ----------
  function jumpToBlock(bid) {
    const b = blocks.find((x) => x.id === bid);
    if (!b) return;
    const targetPath = b.file_path || b.cell_label || (cells[b.cell_index] ? cellPathOf(cells[b.cell_index]) : '');
    if (isRepo && targetPath) currentFile = targetPath;
    activeTab = 'code';
    openBlocks.add(b.id);
    renderHeader();
    renderBody();
    setTimeout(() => {
      const el = bodyHost.querySelector(`[data-blk="${CSS.escape(b.id)}"]`);
      if (el) el.scrollIntoView({ block: 'start', behavior: 'smooth' });
    }, 60);
  }

  // ---------- Render Body ----------
  function renderBody() {
    if (constellationInst) {
      try { constellationInst.destroy(); } catch { /* ignore */ }
      constellationInst = null;
    }
    clear(bodyHost);

    if (activeTab === 'code') renderCodeTab();
    else if (activeTab === 'see') renderSeeTab();
    else if (activeTab === 'overview') renderOverviewTab();
    else if (activeTab === 'relations') renderRelationsTab();
    else if (activeTab === 'ideas') renderIdeasTab();
  }

  function renderCodeTab() {
    const fileEntry = isRepo ? files.find((f) => f.path === currentFile) : null;
    const shownCells = isRepo
      ? (fileEntry && Array.isArray(fileEntry.cells) && fileEntry.cells.length
        ? fileEntry.cells.map((ci) => cells.find((c) => Number(c.index) === Number(ci))).filter(Boolean)
        : cells.filter((c) => cellPathOf(c) === currentFile))
      : cells;

    const blocksByCell = new Map();
    for (const b of blocks) {
      const ci = Number(b.cell_index);
      if (!blocksByCell.has(ci)) blocksByCell.set(ci, []);
      blocksByCell.get(ci).push(b);
    }
    const blockColor = new Map();
    blocks.forEach((b, idx) => blockColor.set(b.id, BLOCK_HUES[idx % BLOCK_HUES.length]));

    const sub = h('div.pk-subbar', null,
      isRepo ? h('button.pk-btn.sm', { onclick: openFileDrawer }, pkIcon('folder', 14), h('span.pk-ellipsis', { style: { maxWidth: '150px' } }, currentFile || 'Choose file')) : null,
      h('input.pk-input', {
        style: { height: '28px', fontSize: '12px', flex: '1 1 90px' },
        placeholder: 'Filter…',
        value: searchQ,
        oninput: (e) => { searchQ = e.target.value; clearLineSelection(); paintCells(); },
      }),
      h('button', {
        class: 'pk-btn sm ' + (wrapLines ? 'ghost' : 'brand'),
        title: wrapLines ? 'Switch to horizontal single-line scroll' : 'Wrap long lines like GitHub Mobile',
        onclick: () => {
          wrapLines = !wrapLines;
          for (const sc of scroll.querySelectorAll('.pk-code-scroller')) sc.classList.toggle('nowrap', !wrapLines);
          renderBody();
        },
      }, pkIcon('wrap', 13), wrapLines ? 'Wrap' : 'Scroll'),
      explainMode ? h('button.pk-btn.ghost.sm', {
        onclick: () => {
          const keys = [];
          for (const c of shownCells) {
            for (const lnObj of cellLinesOf(c)) {
              if (lineExpOf(c, lnObj)) keys.push(`${c.index}:${lnObj.n}`);
            }
          }
          const anyOpen = keys.some((k) => openLines.has(k));
          for (const k of keys) { if (anyOpen) openLines.delete(k); else openLines.add(k); }
          paintCells();
        },
      }, 'All notes') : null);

    const scroll = h('div.pk-code-scroll.pk-scroll');

    async function hydrateLazyCells(targetCells) {
      const lazyOnes = targetCells.filter((c) => c && c._lazy && !c._loading);
      if (!lazyOnes.length) return false;
      for (const c of lazyOnes) c._loading = true;
      await Promise.all(lazyOnes.map(async (c) => {
        try {
          const full = await fetchJson(`/api/bundles/${enc(uid)}/cell/${enc(c.index)}`);
          if (full && !full.error) {
            Object.assign(c, full);
            c._lazy = false;
          }
        } catch { /* ignore */ } finally {
          c._loading = false;
        }
      }));
      return true;
    }

    function paintCells() {
      clear(scroll);
      selRange = null;
      renderTopbar();
      const q = searchQ.trim().toLowerCase();
      if (!shownCells.length) {
        scroll.appendChild(h('div.pk-empty', null,
          h('p', null, 'No code lines stored for this file.'),
          h('p', { style: { fontSize: '12px', opacity: '0.78' } }, 'Tip: Re-download this .sabha from Sabha (mega-repos now auto-hydrate all source files).')));
        return;
      }
      if (shownCells.some((c) => c && c._lazy)) {
        scroll.appendChild(h('div.pk-empty', null, h('p', null, 'Loading file…')));
        hydrateLazyCells(shownCells).then(() => paintCells());
        return;
      }

      for (const cell of shownCells) {
        const lineObjs = cellLinesOf(cell);
        const lang = (cell.language || doc.language || '').toLowerCase();
        const isMd = cell.cell_type === 'markdown' || lang === 'markdown';
        if (isMd) {
          const mdText = lineObjs.map((l) => l.text).join('\n');
          if (q && !mdText.toLowerCase().includes(q)) continue;
          scroll.appendChild(h('div.pk-cell', null, h('div.pk-md-cell', null, md(mdText))));
          continue;
        }
        const cellBlocks = blocksByCell.get(Number(cell.index)) || [];

        const blockAtLine = new Map();
        const blockStart = new Map();
        const minN = lineObjs.length ? lineObjs[0].n : 1;
        const maxN = lineObjs.length ? lineObjs[lineObjs.length - 1].n : 1;
        for (const b of cellBlocks) {
          const s = Math.max(minN, Number(b.start_line || minN));
          const e = Math.min(maxN, Number(b.end_line || maxN));
          if (!blockStart.has(s)) blockStart.set(s, b);
          for (let ln = s; ln <= e; ln++) blockAtLine.set(ln, b);
        }

        const headerLbl = cell.execution_count != null
          ? `In [${cell.execution_count}]:`
          : (cellPathOf(cell) ? cellPathOf(cell).split('/').pop() : `Cell ${cell.index + 1}`);
        const nExp = lineObjs.reduce((acc, l) => acc + (lineExpOf(cell, l) ? 1 : 0), 0);
        const cellCard = h('div.pk-cell', null,
          h('div.pk-cell-head', null,
            h('strong', null, headerLbl),
            h('span', null, `${lineObjs.length} lines`),
            explainMode && nExp ? h('span.pk-card-badge.codex', null, `${nExp} notes`) : null,
            h('button.pk-btn.ghost.sm', {
              style: { marginLeft: 'auto', height: '24px', padding: '0 8px' },
              title: 'Copy entire file/cell code',
              onclick: () => copyToClipboard(lineObjs.map((l) => l.text).join('\n'), `Copied ${headerLbl} (${lineObjs.length} lines)`),
            }, icon('copy', 12), 'Copy')));

        const rowEls = new Array(lineObjs.length);
        const scrollerEl = h('div', { class: 'pk-code-scroller' + (wrapLines ? '' : ' nowrap') });
        const frag = document.createDocumentFragment();
        let chunkEl = null;
        let chunkCount = 0;

        const ensureChunk = () => {
          if (!chunkEl || chunkCount >= 60) {
            chunkEl = h('div.pk-code-chunk.pk-code-lines');
            frag.appendChild(chunkEl);
            chunkCount = 0;
          }
        };

        for (let idx = 0; idx < lineObjs.length; idx++) {
          const lnObj = lineObjs[idx];
          const ln = lnObj.n;
          const displayLn = isRepo ? lnObj.localN : lnObj.n;
          const lineText = lnObj.text;
          const exp = lineExpOf(cell, lnObj);
          const expJoined = exp ? [exp.short ? `**${exp.short}**` : '', exp.detail, exp.why].filter(Boolean).join('\n\n') : '';
          if (q && !lineText.toLowerCase().includes(q) && !expJoined.toLowerCase().includes(q)) continue;

          const blk = blockAtLine.get(ln);
          const hue = (explainMode && blk) ? blockColor.get(blk.id) : 'transparent';

          if (explainMode && blockStart.has(ln)) {
            chunkEl = null;
            const b = blockStart.get(ln);
            const bSummary = [
              b.core_purpose || b.summary,
              b.how && `**How:** ${b.how}`,
              b.codebase_role && `**Role:** ${b.codebase_role}`,
              b.purpose && `**Purpose:** ${b.purpose}`,
              b.why && `**Why:** ${b.why}`,
            ].filter(Boolean).join('\n\n');
            const summaryEl = bSummary ? h('div.pk-blk-summary', {
              hidden: !openBlocks.has(b.id),
              style: { '--blk-hue': blockColor.get(b.id) },
            }, md(bSummary)) : null;

            const doneBtn = h('button.pk-btn.ghost.icon.sm', {
              style: { color: seenBlocks.has(b.id) ? 'var(--pk-mint)' : '' },
              onclick: () => {
                toggleSeenBlock(b.id);
                doneBtn.style.color = seenBlocks.has(b.id) ? 'var(--pk-mint)' : '';
              },
            }, icon('check', 13));
            const markBtn = h('button.pk-btn.ghost.icon.sm', {
              style: { color: pageMarks.some((m) => m.key === `blk:${b.id}`) ? 'var(--pk-sun)' : '' },
              onclick: () => {
                toggleMark({ key: `blk:${b.id}`, block_id: b.id, cell_index: b.cell_index, label: `${b.id} ${b.title}` });
                markBtn.style.color = pageMarks.some((m) => m.key === `blk:${b.id}`) ? 'var(--pk-sun)' : '';
              },
            }, icon('bookmark', 12));

            frag.appendChild(h('div.pk-blk-bar', {
              'data-blk': b.id,
              style: { '--blk-hue': blockColor.get(b.id) },
            },
              doneBtn,
              markBtn,
              h('span.pk-blk-id', null, b.id),
              h('span.pk-blk-title', {
                style: { cursor: 'pointer' },
                onclick: () => {
                  if (!summaryEl) return;
                  const nextOpen = summaryEl.hidden;
                  summaryEl.hidden = !nextOpen;
                  if (nextOpen) openBlocks.add(b.id); else openBlocks.delete(b.id);
                },
              }, b.title || b.id),
              h('button.pk-btn.ghost.icon.sm', {
                title: `Copy ${b.id} code`,
                onclick: (e) => {
                  e.stopPropagation();
                  const bLines = lineObjs.filter((x) => x.n >= Number(b.start_line || 0) && x.n <= Number(b.end_line || 999999));
                  copyToClipboard(bLines.map((x) => x.text).join('\n'), `Copied ${b.id} (${bLines.length} lines)`);
                },
              }, icon('copy', 12)),
              h('span.pk-micro', null, `L${b.start_line}-L${b.end_line}`)));
            if (summaryEl) frag.appendChild(summaryEl);
          }

          ensureChunk();
          const lineKey = `${cell.index}:${ln}`;
          let expNode = null;
          const chevEl = explainMode ? h('span.pk-loc-chev', null, expJoined ? (openLines.has(lineKey) ? '▾' : '▸') : '') : null;

          const toggleLineExp = () => {
            if (!expJoined) return;
            if (expNode && expNode.isConnected) {
              expNode.remove();
              expNode = null;
              openLines.delete(lineKey);
              row.classList.remove('open');
              if (chevEl) chevEl.textContent = '▸';
            } else {
              expNode = h('div.pk-loc-exp', { style: { '--blk-hue': hue } }, md(expJoined));
              row.insertAdjacentElement('afterend', expNode);
              openLines.add(lineKey);
              row.classList.add('open');
              if (chevEl) chevEl.textContent = '▾';
            }
          };

          const gutterEl = h('span.pk-loc-gutter', {
            onclick: (e) => {
              e.stopPropagation();
              handleGitHubLineTap(cell.index, idx, lineObjs, rowEls);
            },
          }, String(displayLn), chevEl);

          const row = h('div', {
            class: 'pk-loc' + (explainMode && expJoined ? ' has-exp' : '') + (openLines.has(lineKey) ? ' open' : ''),
            style: { '--blk-hue': hue },
            onclick: () => {
              if (selRange || !explainMode || !expJoined) {
                handleGitHubLineTap(cell.index, idx, lineObjs, rowEls);
              } else {
                toggleLineExp();
              }
            },
          },
            gutterEl,
            h('span.pk-loc-code', null, ...highlightLine(lineText, lang)));
          rowEls[idx] = row;
          chunkEl.appendChild(row);
          if (explainMode && expJoined && openLines.has(lineKey)) {
            expNode = h('div.pk-loc-exp', { style: { '--blk-hue': hue } }, md(expJoined));
            chunkEl.appendChild(expNode);
          }
          chunkCount++;
        }

        scrollerEl.appendChild(frag);
        cellCard.appendChild(scrollerEl);

        if (cell.output || (cell.rich_outputs && cell.rich_outputs.length)) {
          const outBox = h('div.pk-out');
          if (cell.rich_outputs && cell.rich_outputs.length) {
            for (const ro of cell.rich_outputs) {
              if (ro.kind === 'image' && ro.data_url) outBox.appendChild(h('img', { src: ro.data_url, alt: 'Output' }));
              else if (ro.text) outBox.appendChild(h('pre', null, ro.text));
            }
          } else if (cell.output) {
            outBox.appendChild(h('pre', null, cell.output));
          }
          cellCard.appendChild(outBox);
        }

        scroll.appendChild(cellCard);
      }
    }

    paintCells();
    bodyHost.append(sub, scroll);
  }

  function renderSeeTab() {
    if (!blocks.length) {
      bodyHost.appendChild(h('div.pk-empty', null,
        h('h2', null, 'No SeeEverything map yet'),
        h('p', null, 'This Codex was downloaded in Browse mode before Rachana mapped its blocks.')));
      return;
    }
    const host = h('div.pk-se-host');
    bodyHost.appendChild(host);
    // Offline keyword matcher so "Ask the map" works 100% offline!
    const offlineAsk = async (query) => {
      const terms = query.toLowerCase().split(/\s+/).filter((t) => t.length >= 2);
      const scored = [];
      for (const b of blocks) {
        const hay = `${b.id} ${b.title || ''} ${b.core_purpose || b.summary || ''} ${b.codebase_role || ''} ${b.cell_label || b.file_path || ''}`.toLowerCase();
        let sc = 0;
        for (const t of terms) if (hay.includes(t)) sc += 2;
        if (sc > 0) scored.push({ sc, b });
      }
      scored.sort((a, b) => b.sc - a.sc);
      const hits = scored.slice(0, 10).map(({ b }) => ({
        id: b.id, title: b.title || b.id,
        why: (b.core_purpose || b.summary || b.codebase_role || '').slice(0, 140),
        where: `${b.cell_label || b.file_path || `cell ${b.cell_index}`} L${b.start_line || 1}`,
      }));
      return {
        q: query, via: 'local',
        answer: hits.length ? `Offline search matched ${hits.length} block(s) in this bundle.` : 'No blocks matched those words offline.',
        hits,
      };
    };

    constellationInst = createConstellation({
      art,
      onJumpBlock: (bid) => jumpToBlock(bid),
      onJumpCell: (ci) => {
        const c = cells.find((x) => Number(x.index) === Number(ci));
        if (c && isRepo && cellPathOf(c)) currentFile = cellPathOf(c);
        activeTab = 'code';
        renderHeader();
        renderBody();
      },
      onToggleSeen: (spec) => {
        if (spec && spec.block_id) toggleSeenBlock(spec.block_id);
        else if (typeof spec === 'string') toggleSeenBlock(spec);
      },
      onToggleMark: (spec) => toggleMark(spec),
      ask: offlineAsk,
    });
    host.appendChild(constellationInst.el);
  }

  function renderOverviewTab() {
    const scroll = h('div.pk-code-scroll.pk-scroll');
    if (art.architecture) {
      scroll.appendChild(h('div.pk-sec-card', null,
        h('div.pk-micro', null, 'Architecture'),
        md(typeof art.architecture === 'string' ? art.architecture : (art.architecture.summary || JSON.stringify(art.architecture)))));
    }
    if (!mbs.length) {
      scroll.appendChild(h('div.pk-empty', null, h('p', null, 'No multi-block systems mapped in this bundle.')));
    } else {
      for (const mb of mbs) {
        const kids = (mb.block_ids || []).map((bid) => blocks.find((b) => b.id === bid)).filter(Boolean);
        const mbDesc = mb.core_purpose || mb.summary || mb.architecture_role || '';
        scroll.appendChild(h('div.pk-sec-card', null,
          h('div.pk-micro', null, mb.id || 'System'),
          h('h3', null, mb.title || mb.name || mb.id),
          mbDesc ? h('p', null, mbDesc) : null,
          mb.key_outcomes ? h('p', { style: { fontSize: '12px', color: 'var(--pk-mint)' } }, mb.key_outcomes) : null,
          h('div', { style: { display: 'flex', flexWrap: 'wrap', gap: '6px' } },
            kids.map((b) => h('button.pk-btn.sm', { onclick: () => jumpToBlock(b.id) }, `${b.id} · ${(b.title || '').slice(0, 26)}`)))));
      }
    }
    bodyHost.appendChild(scroll);
  }

  function renderRelationsTab() {
    const scroll = h('div.pk-code-scroll.pk-scroll');
    if (!rels.length) {
      scroll.appendChild(h('div.pk-empty', null, h('p', null, 'No cross-block relations in this bundle.')));
    } else {
      for (const r of rels) {
        const fromId = r.from || r.source || '';
        const toId = r.to || r.target || '';
        scroll.appendChild(h('div.pk-sec-card', null,
          h('div.pk-rel-row', null,
            h('button.pk-btn.sm', { onclick: () => jumpToBlock(fromId) }, fromId),
            h('span.pk-rel-tag', null, r.kind || 'links'),
            h('button.pk-btn.sm', { onclick: () => jumpToBlock(toId) }, toId)),
          r.why || r.label ? h('p', { style: { margin: 0 } }, r.why || r.label) : null));
      }
    }
    bodyHost.appendChild(scroll);
  }

  function renderIdeasTab() {
    const scroll = h('div.pk-code-scroll.pk-scroll');
    const ta = h('textarea.pk-input', {
      style: { height: '74px', padding: '10px', resize: 'vertical', width: '100%' },
      placeholder: 'Write an offline idea or note on your phone…',
    });
    const addBtn = h('button.pk-btn.brand.sm', {
      style: { marginTop: '8px' },
      onclick: () => {
        const txt = ta.value.trim();
        if (!txt) return;
        notes.unshift({ id: `loc_${Date.now().toString(36)}`, kind: 'idea', text: txt, label: currentFile || 'Phone note', ts: Date.now() / 1000 });
        ta.value = '';
        syncArtState();
        renderHeader();
        renderBody();
        toast('Saved note offline');
      },
    }, icon('plus', 13), 'Save offline note');

    scroll.appendChild(h('div.pk-sec-card', null, ta, addBtn));
    for (const n of notes) {
      scroll.appendChild(h('div.pk-sec-card', null,
        h('div.pk-micro', null, `${n.kind || 'note'}${n.label ? ` · ${n.label}` : ''}`),
        h('div', { style: { marginTop: '6px' } }, md(n.text || ''))));
    }
    bodyHost.appendChild(scroll);
  }

  backHandler = () => {
    if (selRange) { clearLineSelection(); return true; }
    if (drawerOpen) { closeFileDrawer(); return true; }
    if (zenOn) { setZenMode(false); return true; }
    if (activeTab !== 'code') { activeTab = 'code'; renderHeader(); renderBody(); return true; }
    refreshLibrary().then(renderHome);
    return true;
  };

  activeCleanup = () => {
    if (constellationInst) { try { constellationInst.destroy(); } catch { /* ignore */ } constellationInst = null; }
  };

  clear(app);
  app.append(topbar, tabsEl, bodyHost, drawerBg, zenPill);
  renderHeader();
  renderBody();
}

// =========================================================================
// Boot
// =========================================================================
(async function boot() {
  await refreshLibrary();
  const pending = Native && Native.consumePendingImport ? Native.consumePendingImport() : '';
  if (pending) {
    openBundle(pending);
  } else {
    renderHome();
  }
})();
