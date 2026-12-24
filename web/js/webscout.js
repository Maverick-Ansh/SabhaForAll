// SOTA Web Scout workspace:
//   - Collapsible Saved-Searches Sidebar (local + HF Cloud mirror, search filter, 1-tap Sync, two-tap Delete)
//   - Multi-round Deep Search & 1-tap Autonomous Watch composer
//   - 4 Guided Lenses:
//       1) Guide Tour  (Atlas Verdict · Vernier Prices & Numbers · Lantern Sources · Horizon Gaps & Next Moves)
//       2) Report      (Full grounded Markdown with citations)
//       3) Prices & Sources (Normalized price comparison bars + verified offers + clickable source cards)
//       4) See Map     (Interactive visual constellation graph: Goal -> Offers & Sources, pan/zoom, tap to inspect,
//                       press-and-hold peek on empty canvas, phone-clean with no blocking legend)

import { h, icon, clear, copyText } from './dom.js';
import { get, post, del, getToken, enc } from './api.js';
import { md } from './md.js';
import { toast } from './notify.js';

const SIDE_KEY = 'sabha.webscout.rail';
const ACTIVE_KEY = 'sabha.webscout.active';
const DRAFT_KEY = 'sabha.webscout.draft';

const MODE_LABELS = {
  shopping: 'Price Scout',
  tech: 'Tech & AI',
  news: 'News',
  general: 'Research',
};

const GUIDE_STOPS = [
  { id: 'atlas', name: 'Atlas', sub: 'Verdict & Overview', color: 'var(--sky)' },
  { id: 'vernier', name: 'Vernier', sub: 'Prices & Numbers', color: 'var(--mint)' },
  { id: 'lantern', name: 'Lantern', sub: 'Sources & Evidence', color: 'var(--lilac)' },
  { id: 'horizon', name: 'Horizon', sub: 'Gaps & Next Moves', color: 'var(--sun)' },
];

function relTime(ts) {
  if (!ts) return '';
  const d = Math.max(0, Math.round(Date.now() / 1000 - ts));
  if (d < 45) return 'just now';
  if (d < 3600) return `${Math.round(d / 60)}m ago`;
  if (d < 86400) return `${Math.round(d / 3600)}h ago`;
  return `${Math.round(d / 86400)}d ago`;
}

function fmtPrice(o) {
  if (!o) return '';
  if (o.price_raw) return String(o.price_raw);
  if (o.price != null) return `${o.currency || ''} ${Number(o.price).toLocaleString()}`.trim();
  return '';
}

function splitExecutive(report) {
  const txt = String(report || '').trim();
  if (!txt) return { lead: '', bullets: [], rest: '' };
  const blocks = txt.split(/\n{2,}/).map((b) => b.trim()).filter(Boolean);
  const leadParts = [];
  for (const b of blocks) {
    if (b.startsWith('|')) break;
    leadParts.push(b);
    if (leadParts.length >= 2) break;
  }
  const bullets = txt
    .split('\n')
    .filter((l) => /^\s*[-*•]\s+/.test(l))
    .map((l) => l.replace(/^\s*[-*•]\s+/, '').trim())
    .slice(0, 6);
  return { lead: leadParts.join('\n\n') || txt.slice(0, 600), bullets, rest: txt };
}

function makeArmedDelete(label, armedLabel, onConfirm, cls = 'ws-del-btn') {
  let armed = false;
  let timer = 0;
  const btn = h('button', {
    type: 'button',
    class: cls,
    title: 'Delete saved search (tap twice to confirm)',
    onclick: async (e) => {
      e.stopPropagation();
      if (!armed) {
        armed = true;
        btn.classList.add('armed');
        clear(btn);
        btn.append(armedLabel);
        clearTimeout(timer);
        timer = setTimeout(() => {
          armed = false;
          btn.classList.remove('armed');
          clear(btn);
          btn.append(label);
        }, 4200);
        return;
      }
      clearTimeout(timer);
      armed = false;
      btn.disabled = true;
      try {
        await onConfirm();
      } finally {
        btn.disabled = false;
      }
    },
  }, label);
  return btn;
}

export function createWebScout({ onTurnIntoWatch } = {}) {
  let runs = [];
  let cloud = {};
  let activeId = null;
  let activeRec = null;
  let lens = 'guide'; // guide | report | prices | map
  let guideStep = 0;
  let filter = '';
  let running = false;
  let pollTimer = 0;
  let syncing = false;
  let railCollapsed = false;
  try {
    railCollapsed = localStorage.getItem(SIDE_KEY) === 'closed';
  } catch {}
  let cleanupMap = null;

  const isNarrow = () => matchMedia('(max-width: 860px)').matches;
  const el = h('div.ws-shell');

  // ---------- Collapsible Saved-Searches Sidebar ----------
  const railScrim = h('div.ws-scrim', { onclick: () => closeDrawer() });
  const railSearch = h('input.ws-rail-search', {
    type: 'search',
    placeholder: 'Filter saved searches…',
    'aria-label': 'Filter saved searches',
    oninput: (e) => { filter = e.target.value; paintRail(); },
  });
  const syncBtn = h('button.ws-icon-btn', {
    type: 'button',
    title: 'Sync saved searches with HF Cloud',
    onclick: () => doSync(),
  }, icon('refresh', 13), h('span', null, 'Sync'));
  const newBtn = h('button.ws-new-btn', {
    type: 'button',
    onclick: () => {
      activeId = null;
      activeRec = null;
      closeDrawer();
      paintRail();
      paintStage();
      qInput.focus();
    },
  }, icon('plus', 14), 'New search');
  const railCloud = h('div.ws-rail-cloud');
  const railList = h('div.ws-rail-list');
  const railFoldBtn = h('button.ws-icon-btn', {
    type: 'button',
    title: 'Collapse saved searches sidebar',
    onclick: () => (isNarrow() ? closeDrawer() : setCollapsed(true)),
  }, icon('panel', 14));

  const rail = h(
    'aside.ws-rail',
    { 'aria-label': 'Saved web searches' },
    h('div.ws-rail-head', null,
      h('span.ws-rail-title', null, icon('search', 14), 'Saved Scout'),
      h('div.ws-rail-acts', null, syncBtn, railFoldBtn),
    ),
    newBtn,
    railSearch,
    railCloud,
    railList,
  );

  function applyRail() {
    el.classList.toggle('ws-rail-closed', railCollapsed && !isNarrow());
    if (!isNarrow()) el.classList.remove('ws-drawer-open');
  }
  function setCollapsed(v) {
    if (isNarrow()) { if (v) closeDrawer(); return; }
    railCollapsed = v;
    try { localStorage.setItem(SIDE_KEY, v ? 'closed' : 'open'); } catch {}
    applyRail();
  }
  function openDrawer() { el.classList.add('ws-drawer-open'); }
  function closeDrawer() { el.classList.remove('ws-drawer-open'); }
  addEventListener('resize', applyRail);
  applyRail();

  // ---------- Composer bar ----------
  const qInput = h('input.ws-q', {
    placeholder: 'Search best prices, compare products, or deep-research anything…',
    'aria-label': 'Web Scout query',
    oninput: () => { try { sessionStorage.setItem(DRAFT_KEY, qInput.value); } catch {} },
    onkeydown: (e) => { if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); runSearch(); } },
  });
  try {
    const savedDraft = sessionStorage.getItem(DRAFT_KEY);
    if (savedDraft) qInput.value = savedDraft;
  } catch {}
  const modeSel = h('select.ws-sel', { 'aria-label': 'Search mode' },
    h('option', { value: '' }, 'Auto'),
    h('option', { value: 'shopping' }, 'Best Price'),
    h('option', { value: 'tech' }, 'Tech & AI'),
    h('option', { value: 'news' }, 'News'),
    h('option', { value: 'general' }, 'General'),
  );
  const depthSel = h('select.ws-sel', { 'aria-label': 'Search depth' },
    h('option', { value: 'deep' }, 'Deep (2-round)'),
    h('option', { value: 'quick' }, 'Quick (1-round)'),
    h('option', { value: 'persistent' }, '∞ Persistent (until Stop)'),
  );
  const runBtn = h('button.ws-btn.primary', { type: 'button', onclick: () => runSearch() }, icon('search', 14), 'Deep Search');
  const stopBtn = h('button.ws-btn.danger', {
    type: 'button',
    hidden: true,
    title: 'Stop persistent Web Scout & synthesize everything found so far',
    onclick: async () => {
      stopBtn.disabled = true;
      try {
        const ep = activeId ? `/api/web-research/${enc(activeId)}/stop` : '/api/web-research/stop';
        await post(ep, {});
        toast('Stopping after this round & writing final report…');
      } catch (e) {
        toast('Could not stop', { sub: e.message, tone: 'err' });
        stopBtn.disabled = false;
      }
    },
  }, icon('stop', 13), 'Stop');
  const watchBtn = h('button.ws-btn', { type: 'button', onclick: () => createWatchFromComposer() }, icon('bell', 14), 'Auto-Watch');
  const railOpenCount = h('span.ws-count-pill', null, '0');
  const railOpenBtn = h('button.ws-btn.ws-rail-open', {
    type: 'button',
    title: 'Show saved searches sidebar',
    onclick: () => (isNarrow() ? openDrawer() : setCollapsed(!railCollapsed)),
  }, icon('panel', 14), 'Saved', railOpenCount);

  const composer = h(
    'div.ws-composer',
    null,
    h('div.ws-comp-row', null, railOpenBtn, qInput),
    h('div.ws-comp-ctrl', null, modeSel, depthSel, runBtn, stopBtn, watchBtn),
  );

  const stage = h('div.ws-stage');
  const main = h('div.ws-main', null, composer, stage);
  el.append(railScrim, rail, main);

  // ---------- Data operations ----------
  async function loadList({ autoOpenFirst = false } = {}) {
    try {
      const res = await get('/api/web-research');
      runs = res.runs || [];
      cloud = res.cloud || {};
      railOpenCount.textContent = String(runs.length);
      paintRail();
      let savedId = null;
      try { savedId = localStorage.getItem(ACTIVE_KEY); } catch {}
      if (!activeId && savedId && runs.some((r) => r.id === savedId)) {
        await openRun(savedId);
      } else if (autoOpenFirst && !activeId && runs.length) {
        await openRun(runs[0].id);
      } else if (!activeRec) {
        paintStage();
      }
    } catch (e) {
      toast('Could not load saved searches', { sub: e.message || String(e), tone: 'err' });
    }
  }

  async function doSync() {
    if (syncing) return;
    syncing = true;
    syncBtn.disabled = true;
    try {
      const res = await post('/api/web-research/sync', {});
      runs = res.runs || [];
      cloud = res.cloud || {};
      railOpenCount.textContent = String(runs.length);
      paintRail();
      toast('Web Scout synced', { sub: `${runs.length} saved search${runs.length === 1 ? '' : 'es'}` });
    } catch (e) {
      toast('Cloud sync failed', { sub: e.message || String(e), tone: 'err' });
    } finally {
      syncing = false;
      syncBtn.disabled = false;
    }
  }

  function stopPolling() {
    if (pollTimer) { clearInterval(pollTimer); pollTimer = 0; }
  }

  function startPolling(id) {
    stopPolling();
    if (!id) return;
    stopBtn.hidden = false;
    stopBtn.disabled = false;
    pollTimer = setInterval(async () => {
      if (activeId !== id) { stopPolling(); return; }
      try {
        const fresh = await get('/api/web-research/' + enc(id));
        activeRec = fresh;
        paintStage();
        if (fresh.status !== 'running') {
          stopPolling();
          running = false;
          runBtn.disabled = false;
          watchBtn.disabled = false;
          stopBtn.hidden = true;
          await loadList({ autoOpenFirst: false });
          toast('∞ Persistent Web Scout complete', {
            sub: `${fresh.stats?.rounds || 1} rounds · ${fresh.stats?.pages_read || 0} pages · ${fresh.stop_reason || 'done'}`,
          });
        }
      } catch {}
    }, 2500);
  }

  async function openRun(id) {
    if (!id) return;
    stopPolling();
    activeId = id;
    try { localStorage.setItem(ACTIVE_KEY, id); } catch {}
    closeDrawer();
    paintRail();
    stage.replaceChildren(h('div.ws-loading', null, h('span.ws-spin'), 'Loading saved search…'));
    try {
      activeRec = await get('/api/web-research/' + enc(id));
      guideStep = 0;
      paintRail();
      paintStage();
      if (activeRec.status === 'running') {
        startPolling(id);
      } else {
        stopBtn.hidden = true;
      }
    } catch (e) {
      toast('Could not open search', { sub: e.message || String(e), tone: 'err' });
      activeId = null;
      activeRec = null;
      paintStage();
    }
  }

  async function deleteRun(id) {
    try {
      await del('/api/web-research/' + enc(id));
      runs = runs.filter((r) => r.id !== id);
      railOpenCount.textContent = String(runs.length);
      if (activeId === id) {
        activeId = runs[0]?.id || null;
        activeRec = null;
        if (activeId) await openRun(activeId);
        else paintStage();
      }
      paintRail();
      toast('Search removed', { sub: 'Deleted from box and cloud index.' });
    } catch (e) {
      toast('Delete failed', { sub: e.message || String(e), tone: 'err' });
    }
  }

  async function runSearch(overrideQuery, overrideMode) {
    if (running) return;
    const query = (overrideQuery != null ? overrideQuery : qInput.value).trim();
    if (!query) {
      toast('Enter a search query first.');
      qInput.focus();
      return;
    }
    const mode = overrideMode != null ? overrideMode : modeSel.value;
    const depth = depthSel.value || 'deep';
    running = true;
    runBtn.disabled = true;
    watchBtn.disabled = true;
    stopBtn.hidden = depth !== 'persistent';
    stopBtn.disabled = false;
    stage.replaceChildren(
      h('div.ws-loading.ws-running-card', null,
        h('div.ws-spin'),
        h('div.ws-run-title', null, `${depth === 'persistent' ? '∞ Persistent Scouting: ' : 'Scouting: '}${query}`),
        h('div.ws-run-sub', null, depth === 'persistent'
          ? 'Running continuous deep search → critic gap-fill → new angles round after round until you press Stop…'
          : 'Planning angles → multi-engine RRF search → live page & JSON-LD price extraction → critic gap-fill → grounded synthesis…'),
      ),
    );
    try {
      const rec = await post('/api/web-research', {
        query,
        mode: mode || '',
        depth,
        max_rounds: depth === 'persistent' ? 40 : (depth === 'quick' ? 1 : 2),
      });
      activeRec = rec;
      activeId = rec.id;
      try { localStorage.setItem(ACTIVE_KEY, rec.id); sessionStorage.removeItem(DRAFT_KEY); } catch {}
      guideStep = 0;
      qInput.value = '';
      await loadList({ autoOpenFirst: false });
      paintStage();
      if (rec.status === 'running') {
        toast('∞ Persistent Web Scout running', { sub: 'Live dossier updates every round. Press Stop anytime.' });
        startPolling(rec.id);
        return;
      }
      toast('Web Scout saved', { sub: `${rec.stats?.pages_read || 0} pages · ${rec.stats?.offers_found || 0} verified prices` });
    } catch (e) {
      toast('Web Scout failed', { sub: e.message || String(e), tone: 'err' });
      paintStage();
    } finally {
      if (!activeRec || activeRec.status !== 'running') {
        running = false;
        runBtn.disabled = false;
        watchBtn.disabled = false;
        stopBtn.hidden = true;
      }
    }
  }

  async function createWatchFromComposer() {
    const goal = qInput.value.trim();
    if (!goal) {
      toast('Enter a goal to watch first.');
      qInput.focus();
      return;
    }
    if (onTurnIntoWatch) {
      await onTurnIntoWatch({ goal, mode: modeSel.value || '' });
      qInput.value = '';
    }
  }

  async function downloadMd(rec) {
    try {
      const headers = getToken() ? { Authorization: 'Bearer ' + getToken(), 'X-Sabha-Token': getToken() } : {};
      const res = await fetch(`/api/web-research/${enc(rec.id)}/export.md?download=1`, { headers });
      if (!res.ok) throw new Error(`${res.status} ${res.statusText}`);
      const blob = await res.blob();
      const url = URL.createObjectURL(blob);
      const safe = (rec.query || rec.id).replace(/[^a-z0-9._-]+/gi, '_').slice(0, 50) || rec.id;
      h('a', { href: url, download: `${safe}-scout.md` }).click();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    } catch (e) {
      toast('Download failed', { sub: e.message || String(e), tone: 'err' });
    }
  }

  // ---------- Render Saved-Searches Rail ----------
  function paintRail() {
    const q = filter.trim().toLowerCase();
    const list = runs.filter((r) => !q || `${r.query} ${r.mode} ${r.summary}`.toLowerCase().includes(q));
    railOpenCount.textContent = String(runs.length);
    railCloud.replaceChildren(
      h('span.ws-cloud-dot' + (cloud.linked || cloud.repo ? '.on' : '')),
      h('span', null, cloud.repo ? `HF Cloud · ${runs.length} saved` : `${runs.length} saved on box`),
    );
    clear(railList);
    if (!list.length) {
      railList.append(h('div.ws-empty-rail', null, runs.length ? 'No saved searches match your filter.' : 'Every Deep Search is saved here & synced to HF Cloud so nothing goes to waste.'));
      return;
    }
    for (const r of list) {
      const st = r.stats || {};
      const isAct = r.id === activeId;
      const cloudOnly = r.in_cloud && r.on_box === false;
      const priceText = r.top_offer ? fmtPrice(r.top_offer) : '';
      const delBtn = makeArmedDelete(icon('x', 13), 'delete?', () => deleteRun(r.id), 'ws-item-del');
      const item = h(
        'div',
        {
          class: 'ws-item' + (isAct ? ' active' : ''),
          role: 'button',
          tabindex: '0',
          onclick: () => openRun(r.id),
          onkeydown: (e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); openRun(r.id); } },
        },
        h('div.ws-item-top', null,
          h('div.ws-item-q', { title: r.query }, r.query || r.id),
          delBtn,
        ),
        h('div.ws-item-meta', null,
          h('span.ws-pill', null, MODE_LABELS[r.mode] || r.mode || 'Research'),
          priceText ? h('span.ws-pill.price', null, priceText) : h('span.ws-meta-t', null, `${st.pages_read || 0}p · ${st.urls_scanned || 0}u`),
          cloudOnly ? h('span.ws-pill.cloud', null, 'cloud') : r.in_cloud ? h('span.ws-pill.cloud', null, 'synced') : null,
          r.created_ts ? h('span.ws-meta-t.ws-time', null, relTime(r.created_ts)) : null,
        ),
      );
      railList.append(item);
    }
  }

  // ---------- Render Active Stage ----------
  function paintStage() {
    if (cleanupMap) { cleanupMap(); cleanupMap = null; }
    clear(stage);

    if (!activeRec) {
      const examples = [
        ['Best price Sony WH-1000XM5 in India', 'shopping'],
        ['Compare MacBook Air M4 16GB deals India', 'shopping'],
        ['Latest open-source world models 2026 benchmarks', 'tech'],
        ['Best budget 4K USB-C monitors under ₹30,000', 'shopping'],
      ];
      stage.append(
        h('div.ws-welcome', null,
          h('div.ws-welcome-ico', null, icon('compass', 28)),
          h('h3', null, 'Web Scout · Persistent Deep Research & Price Maps'),
          h('p.ws-muted', null, 'Runs multi-engine search, reads live pages & JSON-LD prices, checks gaps, saves to sidebar + HF Cloud, and builds an interactive Guide Tour + See Map.'),
          h('div.ws-examples', null,
            ...examples.map(([q, m]) =>
              h('button.ws-ex-chip', {
                type: 'button',
                onclick: () => { qInput.value = q; modeSel.value = m; runSearch(q, m); },
              }, icon('spark', 13), q),
            ),
          ),
        ),
      );
      return;
    }

    const rec = activeRec;
    const st = rec.stats || {};
    const offers = rec.offers || [];
    const sources = rec.sources || [];
    const topOffer = offers[0] || null;

    // Header bar
    const watchRecBtn = h('button.ws-btn.sm.primary', {
      type: 'button',
      title: 'Turn this saved search into an autonomous adaptive Ira Watch',
      onclick: async () => {
        if (!onTurnIntoWatch) return;
        const target = topOffer?.price != null ? String(Math.floor(Number(topOffer.price) * 0.95)) : '';
        await onTurnIntoWatch({ goal: rec.query, mode: rec.mode || '', target_price: target });
      },
    }, icon('bell', 13), 'Auto-Watch');

    const copyBtn = h('button.ws-btn.sm', {
      type: 'button',
      onclick: async () => {
        await copyText(rec.report || '');
        toast('Report copied (.md)');
      },
    }, icon('copy', 13), 'Copy');

    const dlBtn = h('button.ws-btn.sm', {
      type: 'button',
      onclick: () => downloadMd(rec),
    }, icon('file', 13), '.md');

    const headDelBtn = makeArmedDelete(
      [icon('trash', 13), 'Delete'],
      'Tap again to delete',
      () => deleteRun(rec.id),
      'ws-btn sm ws-del-head',
    );

    const audit = rec.decision_audit || null;
    const rejTotal = (audit ? ((audit.pre_dropped || 0) + (audit.rejected_useless || 0)) : (st.pages_rejected || 0));
    const head = h('div.ws-head', null,
      h('div.ws-head-main', null,
        h('div.ws-head-title-row', null,
          h('h2.ws-title', null, rec.query || rec.id),
          rec.status === 'running' ? h('span.ws-pill.price', null, `∞ Running · R${st.rounds || 0}`) : null,
          h('span.ws-pill', null, MODE_LABELS[rec.mode] || rec.mode || 'Research'),
          audit?.intent ? h('span.ws-pill.head', null, `Head · ${audit.intent.replace(/_/g, ' ')}`) : null,
          audit?.neural_head_used ? h('span.ws-pill.head', null, 'Neural Gate') : null,
          audit?.online_head?.updates >= 15 ? h('span.ws-pill.head', null, `Calibrated (${audit.online_head.updates})`) : null,
          rec.persistent_state?.counts?.frontier_remaining ? h('span.ws-pill.head', null, `Frontier: ${rec.persistent_state.counts.frontier_remaining}`) : null,
          rec.in_cloud ? h('span.ws-pill.cloud', null, 'HF Cloud') : null,
        ),
        h('div.ws-stats', null,
          `${st.rounds || 1} round${(st.rounds || 1) === 1 ? '' : 's'} · ${st.urls_scanned || sources.length} URLs · ${st.pages_read || 0} high-signal pages${rejTotal ? ` · ${rejTotal} useless filtered` : ''}${audit?.local_index_hits ? ` · ${audit.local_index_hits} local-index` : ''} · ${offers.length} verified price${offers.length === 1 ? '' : 's'}${st.elapsed_s ? ` · ${st.elapsed_s}s` : ''}${st.engines?.length ? ` · ${st.engines.join(', ')}` : ''}`,
        ),
      ),
      h('div.ws-head-acts', null, watchRecBtn, copyBtn, dlBtn, headDelBtn),
    );

    // 4 Guided Lens tabs
    const lensItems = [
      ['guide', 'Guide Tour', 'compass'],
      ['report', 'Report', 'log'],
      ['prices', `Prices & Sources (${offers.length + sources.length})`, 'layers'],
      ['map', 'See Map', 'orbit'],
    ];
    const lensBar = h('div.ws-lenses', { role: 'tablist' },
      ...lensItems.map(([id, label, ic]) =>
        h('button', {
          type: 'button',
          role: 'tab',
          'aria-selected': String(lens === id),
          class: 'ws-lens-btn' + (lens === id ? ' on' : ''),
          onclick: () => { lens = id; paintStage(); },
        }, icon(ic, 14), label),
      ),
    );

    const body = h('div.ws-body');
    if (lens === 'guide') body.append(buildGuideView(rec));
    else if (lens === 'report') body.append(h('div.ws-report-card', null, md(rec.report || 'No report text saved.')));
    else if (lens === 'prices') body.append(buildPricesSourcesView(rec));
    else if (lens === 'map') {
      const m = buildSeeMap(rec);
      body.append(m.el);
      cleanupMap = m.destroy;
    }

    stage.append(head, lensBar, body);
  }

  // ---------- Lens 1: Guided Tour (Atlas / Vernier / Lantern / Horizon) ----------
  function buildGuideView(rec) {
    const offers = rec.offers || [];
    const sources = rec.sources || [];
    const queries = rec.queries_run || [];
    const gaps = rec.gaps_checked || [];
    const parsed = splitExecutive(rec.report);
    const stop = GUIDE_STOPS[guideStep] || GUIDE_STOPS[0];

    const stepStrip = h('div.ws-guide-strip', null,
      ...GUIDE_STOPS.map((s, idx) =>
        h('button', {
          type: 'button',
          class: 'ws-guide-pill' + (idx === guideStep ? ' on' : ''),
          style: { '--g-col': s.color },
          onclick: () => { guideStep = idx; paintStage(); },
        },
        h('span.ws-g-num', null, String(idx + 1)),
        h('span.ws-g-name', null, s.name),
        h('span.ws-g-sub', null, s.sub)),
      ),
    );

    const card = h('div.ws-guide-card', { style: { '--g-col': stop.color } });
    card.append(
      h('div.ws-guide-kicker', null, `${stop.name} · ${stop.sub}`),
    );

    if (stop.id === 'atlas') {
      if (offers.length) {
        const best = offers[0];
        const hi = offers.length > 1 ? offers[offers.length - 1] : null;
        const saveDelta = hi && hi.price > best.price ? `${best.currency || ''} ${Math.round(hi.price - best.price).toLocaleString()} lower than highest seen` : '';
        card.append(
          h('div.ws-best-hero', null,
            h('div.ws-best-tag', null, 'LOWEST VERIFIED PRICE'),
            h('div.ws-best-row', null,
              h('div.ws-best-price', null, fmtPrice(best)),
              h('div.ws-best-info', null,
                h('div.ws-best-merch', null, best.merchant || 'Verified merchant'),
                h('div.ws-best-title', null, best.title || rec.query),
                h('div.ws-best-meta', null,
                  best.in_stock === false ? 'Out of stock' : 'In stock / active',
                  best.rating ? ` · ★ ${best.rating}${best.review_count ? ` (${best.review_count})` : ''}` : '',
                  saveDelta ? ` · ${saveDelta}` : '',
                ),
              ),
              best.url ? h('a.ws-btn.sm.primary', { href: best.url, target: '_blank', rel: 'noopener' }, 'Open deal ↗') : null,
            ),
          ),
        );
      }
      card.append(h('div.ws-guide-prose', null, md(parsed.lead || 'No summary extracted.')));
      if (queries.length) {
        card.append(
          h('div.ws-guide-subhead', null, `Search angles investigated (${queries.length})`),
          h('div.ws-chips', null, ...queries.map((q) => h('span.ws-chip', null, q))),
        );
      }
    } else if (stop.id === 'vernier') {
      if (offers.length) {
        card.append(h('div.ws-guide-subhead', null, `Verified Price Ladder (${offers.length} offers)`));
        card.append(buildPriceBars(offers));
      } else {
        card.append(h('p.ws-muted', null, 'No structured price offers were detected for this query — showing key takeaways & numbers from the synthesis instead.'));
      }
      if (parsed.bullets.length) {
        card.append(
          h('div.ws-guide-subhead', null, 'Key verified points'),
          h('ul.ws-bullets', null, ...parsed.bullets.map((b) => h('li', null, b))),
        );
      }
    } else if (stop.id === 'lantern') {
      card.append(h('div.ws-guide-subhead', null, `Verified High-Signal Sources (${sources.length})`));
      if (!sources.length) {
        card.append(h('p.ws-muted', null, 'No high-utility live sources captured for this query. Try broadening the keywords or running Fresh Deep Scout.'));
      } else {
        card.append(buildSourceCards(sources));
      }
      const rej = buildDecisionHeadAudit(rec.decision_audit);
      if (rej) card.append(rej);
    } else if (stop.id === 'horizon') {
      card.append(h('div.ws-guide-subhead', null, 'Critic Gap-Fill & Verification'));
      if (gaps.length) {
        card.append(h('ul.ws-bullets', null, ...gaps.map((g) => h('li', null, g))));
      } else {
        card.append(h('p.ws-muted', null, 'Round 1 coverage passed the critic check with no major blind spots detected (or ran in Quick 1-round mode).'));
      }
      card.append(
        h('div.ws-guide-subhead', null, 'Next moves'),
        h('div.ws-next-grid', null,
          h('button.ws-next-card', {
            type: 'button',
            onclick: async () => {
              if (!onTurnIntoWatch) return;
              const best = offers[0];
              const target = best?.price != null ? String(Math.floor(Number(best.price) * 0.95)) : '';
              await onTurnIntoWatch({ goal: rec.query, mode: rec.mode || '', target_price: target });
            },
          }, icon('bell', 18), h('strong', null, 'Turn into Autonomous Watch'), h('span', null, 'Let Ira adaptively re-check & ping you only on price drops or new breakthroughs.')),
          h('button.ws-next-card', {
            type: 'button',
            onclick: () => runSearch(rec.query, rec.mode || ''),
          }, icon('refresh', 18), h('strong', null, 'Run Fresh Deep Scout'), h('span', null, 'Re-fetch live pages right now and save a fresh snapshot.')),
          h('button.ws-next-card', {
            type: 'button',
            onclick: () => { lens = 'map'; paintStage(); },
          }, icon('orbit', 18), h('strong', null, 'Open Interactive See Map'), h('span', null, 'Explore merchants, prices, and sources visually as a constellation.')),
        ),
      );
    }

    const navFoot = h('div.ws-guide-foot', null,
      h('button.ws-btn', {
        type: 'button',
        disabled: guideStep <= 0,
        onclick: () => { if (guideStep > 0) { guideStep--; paintStage(); } },
      }, icon('chev-left', 14), 'Back'),
      h('div.ws-dots', null,
        ...GUIDE_STOPS.map((s, i) => h('button', {
          type: 'button',
          class: 'ws-dot' + (i === guideStep ? ' on' : ''),
          'aria-label': s.name,
          onclick: () => { guideStep = i; paintStage(); },
        })),
      ),
      h('button.ws-btn.primary', {
        type: 'button',
        disabled: guideStep >= GUIDE_STOPS.length - 1,
        onclick: () => { if (guideStep < GUIDE_STOPS.length - 1) { guideStep++; paintStage(); } },
      }, 'Next', icon('chev-right', 14)),
    );

    return h('div.ws-guide-wrap', null, stepStrip, card, navFoot);
  }

  // ---------- Lens 3: Prices & Sources ----------
  function buildPriceBars(offers) {
    const prices = offers.map((o) => Number(o.price)).filter((n) => Number.isFinite(n) && n > 0);
    const maxP = prices.length ? Math.max(...prices) : 1;
    const minP = prices.length ? Math.min(...prices) : 0;
    return h('div.ws-offers-list', null,
      ...offers.map((o, idx) => {
        const p = Number(o.price);
        const pct = Number.isFinite(p) && maxP > 0 ? Math.max(14, Math.round((p / maxP) * 100)) : 50;
        const isBest = idx === 0 && Number.isFinite(p) && p === minP;
        return h('div', { class: 'ws-offer-row' + (isBest ? ' best' : '') },
          h('div.ws-offer-head', null,
            h('div.ws-offer-left', null,
              isBest ? h('span.ws-pill.price', null, 'BEST') : null,
              h('strong.ws-offer-merch', null, o.merchant || 'Store'),
              h('span.ws-offer-title', null, o.title || ''),
            ),
            h('div.ws-offer-right', null,
              h('span.ws-offer-price', null, fmtPrice(o)),
              o.url ? h('a.ws-link-btn', { href: o.url, target: '_blank', rel: 'noopener' }, 'Open ↗') : null,
            ),
          ),
          h('div.ws-bar-track', null, h('div.ws-bar-fill', { style: { width: pct + '%' } })),
          h('div.ws-offer-foot', null,
            o.in_stock === false ? 'Out of stock' : 'In stock',
            o.verified_via ? ` · via ${o.verified_via}` : '',
            o.rating ? ` · ★ ${o.rating}` : '',
          ),
        );
      }),
    );
  }

  function buildSourceCards(sources) {
    return h('div.ws-sources-grid', null,
      ...sources.map((s) => {
        const pct = s.utility != null ? Math.round(Number(s.utility) * 100) : null;
        const vcls = s.verdict === 'high_value' ? 'hv' : s.verdict === 'usable' ? 'us' : '';
        return h('a.ws-src-card', { href: s.url || '#', target: '_blank', rel: 'noopener' },
          h('div.ws-src-top', null,
            h('span.ws-src-num', null, `[${s.n || '•'}]`),
            h('span.ws-src-dom', null, s.domain || ''),
            s.date ? h('span.ws-src-date', null, s.date) : null,
            pct != null ? h('span', { class: `ws-pill ws-util ${vcls}` }, `${pct}% ${s.verdict === 'high_value' ? 'high-value' : s.verdict || ''}`.trim()) : null,
            s.via ? h('span.ws-pill', null, s.via) : null,
          ),
          h('div.ws-src-title', null, s.title || s.url),
          s.snippet ? h('div.ws-src-snip', null, s.snippet) : null,
        );
      }),
    );
  }

  function buildDecisionHeadAudit(audit) {
    if (!audit) return null;
    const samples = audit.rejected_samples || [];
    const preN = audit.pre_dropped || 0;
    const postN = audit.rejected_useless || 0;
    if (!preN && !postN && !samples.length) return null;
    return h('details.ws-audit-box', null,
      h('summary.ws-audit-sum', null,
        h('span.ws-audit-dot', null),
        `Front-Head Decision Model filtered ${preN + postN} useless/low-value candidate${preN + postN === 1 ? '' : 's'} `,
        h('span.ws-muted', null, `(${preN} pre-fetch · ${postN} post-fetch · ${audit.kept_high_value || 0} high-value kept)`),
      ),
      samples.length ? h('div.ws-audit-list', null,
        ...samples.map((r) => h('div.ws-audit-row', null,
          h('span', { class: `ws-pill ws-stage ${r.stage === 'post_fetch' ? 'post' : 'pre'}` }, r.stage === 'post_fetch' ? 'post-fetch' : 'pre-fetch'),
          h('strong.ws-audit-dom', null, r.domain || ''),
          h('span.ws-audit-rsn', null, String(r.reason || 'useless').replace(/_/g, ' ')),
          r.utility != null ? h('span.ws-audit-sc', null, `${Math.round(Number(r.utility) * 100)}%`) : null,
        )),
      ) : null,
    );
  }

  function buildPricesSourcesView(rec) {
    const offers = rec.offers || [];
    const sources = rec.sources || [];
    const auditBox = buildDecisionHeadAudit(rec.decision_audit);
    return h('div.ws-ps-wrap', null,
      offers.length
        ? h('div.ws-section', null, h('h3.ws-sec-title', null, `Verified Prices (${offers.length})`), buildPriceBars(offers))
        : null,
      h('div.ws-section', null,
        h('h3.ws-sec-title', null, `Verified High-Signal Sources (${sources.length})`),
        sources.length ? buildSourceCards(sources) : h('p.ws-muted', null, 'No sources recorded for this search.'),
      ),
      auditBox ? h('div.ws-section', null, auditBox) : null,
    );
  }

  // ---------- Lens 4: Interactive See Map (Canvas Constellation) ----------
  function buildSeeMap(rec) {
    const offers = (rec.offers || []).slice(0, 10);
    const sources = (rec.sources || []).slice(0, 12);
    const queries = (rec.queries_run || []).slice(0, 6);

    const wrap = h('div.ws-map-wrap');
    const canvas = h('canvas.ws-map-canvas');
    const insp = h('div.ws-map-insp', { hidden: true });
    let showLegend = false;
    let isFull = false;

    const legend = h('div.ws-map-legend', { hidden: true },
      h('span', null, h('i', { style: { background: '#60a5fa' } }), 'Goal'),
      h('span', null, h('i', { style: { background: '#34d399' } }), 'Verified Price'),
      h('span', null, h('i', { style: { background: '#c084fc' } }), 'Source'),
      h('span', null, h('i', { style: { background: '#fbbf24' } }), 'Search Angle'),
    );

    const toolbar = h('div.ws-map-tools', null,
      h('button.ws-btn.sm', { type: 'button', onclick: () => { cam = { x: 0, y: 0, s: 1 }; draw(); } }, 'Reset'),
      h('button.ws-btn.sm', {
        type: 'button',
        onclick: () => { showLegend = !showLegend; legend.hidden = !showLegend; },
      }, 'Legend'),
      h('button.ws-btn.sm', {
        type: 'button',
        onclick: () => {
          isFull = !isFull;
          wrap.classList.toggle('full', isFull);
          requestAnimationFrame(resize);
        },
      }, 'Full'),
    );

    wrap.append(canvas, toolbar, legend, insp);

    // Build radial graph nodes & edges
    const nodes = [];
    const edges = [];
    const goalNode = {
      id: 'goal', kind: 'goal', x: 0, y: 0, r: 28,
      label: (rec.query || 'Goal').slice(0, 32),
      sub: `${offers.length} prices · ${sources.length} sources`,
      color: '#60a5fa',
      data: { title: rec.query, sub: `Mode: ${rec.mode || 'general'} · ${rec.stats?.urls_scanned || 0} URLs scanned` },
    };
    nodes.push(goalNode);

    const offerCount = offers.length;
    offers.forEach((o, i) => {
      const ang = -Math.PI * 0.78 + (offerCount === 1 ? 0.5 : i / Math.max(1, offerCount - 1)) * Math.PI * 1.56;
      const rad = 148 + (i % 2) * 26;
      const node = {
        id: 'of_' + i, kind: 'offer',
        x: Math.cos(ang) * rad, y: Math.sin(ang) * rad,
        r: i === 0 ? 22 : 17,
        best: i === 0,
        label: fmtPrice(o) || o.merchant || 'Offer',
        sub: o.merchant || '',
        color: i === 0 ? '#10b981' : '#34d399',
        data: {
          title: o.title || o.merchant,
          sub: `${o.merchant || ''} · ${fmtPrice(o)} · ${o.in_stock === false ? 'Out of stock' : 'In stock'}`,
          url: o.url || '',
        },
      };
      nodes.push(node);
      edges.push([goalNode, node, i === 0 ? 'rgba(16,185,129,0.75)' : 'rgba(52,211,153,0.42)']);
    });

    const srcCount = sources.length;
    sources.forEach((s, i) => {
      const startAng = offerCount ? Math.PI * 0.22 : -Math.PI * 0.5;
      const span = offerCount ? Math.PI * 1.56 : Math.PI * 2;
      const ang = startAng + (i / Math.max(1, srcCount)) * span;
      const rad = (offerCount ? 235 : 175) + (i % 2) * 24;
      const node = {
        id: 'src_' + i, kind: 'source',
        x: Math.cos(ang) * rad, y: Math.sin(ang) * rad,
        r: 14,
        label: `[${s.n || i + 1}] ${(s.domain || '').replace(/^www\./, '').slice(0, 18)}`,
        sub: s.date || s.via || '',
        color: '#c084fc',
        data: { title: s.title || s.domain, sub: s.snippet || s.domain || '', url: s.url || '' },
      };
      nodes.push(node);
      edges.push([goalNode, node, 'rgba(192,132,252,0.3)']);
    });

    queries.forEach((q, i) => {
      const ang = -Math.PI * 0.5 + (i / Math.max(1, queries.length)) * Math.PI * 2;
      const rad = 86;
      const node = {
        id: 'q_' + i, kind: 'query',
        x: Math.cos(ang) * rad, y: Math.sin(ang) * rad,
        r: 9,
        label: q.slice(0, 20),
        sub: 'angle',
        color: '#fbbf24',
        data: { title: 'Search angle', sub: q },
      };
      nodes.push(node);
      edges.push([goalNode, node, 'rgba(251,191,36,0.28)']);
    });

    let cam = { x: 0, y: 0, s: 1 };
    let selected = offers.length ? nodes[1] : goalNode;
    let dragging = false;
    let moved = false;
    let downPt = { x: 0, y: 0 };
    let startCam = { x: 0, y: 0 };
    let peekTimer = 0;

    function showInsp(node) {
      selected = node;
      if (!node) { insp.hidden = true; return; }
      insp.hidden = false;
      insp.replaceChildren(
        h('div.ws-insp-top', null,
          h('strong', null, node.data.title || node.label),
          h('button.ws-icon-btn', { type: 'button', onclick: () => { selected = null; insp.hidden = true; draw(); } }, icon('x', 13)),
        ),
        node.data.sub ? h('div.ws-insp-sub', null, node.data.sub) : null,
        node.data.url ? h('a.ws-btn.sm.primary', { href: node.data.url, target: '_blank', rel: 'noopener' }, 'Open live link ↗') : null,
      );
    }

    function toWorld(cx, cy) {
      const rect = canvas.getBoundingClientRect();
      return {
        x: (cx - rect.left - rect.width / 2 - cam.x) / cam.s,
        y: (cy - rect.top - rect.height / 2 - cam.y) / cam.s,
      };
    }

    function hitNode(wx, wy) {
      for (let i = nodes.length - 1; i >= 0; i--) {
        const n = nodes[i];
        const dx = wx - n.x, dy = wy - n.y;
        if (dx * dx + dy * dy <= (n.r + 10) * (n.r + 10)) return n;
      }
      return null;
    }

    function draw() {
      const rect = canvas.getBoundingClientRect();
      if (!rect.width || !rect.height) return;
      const dpr = Math.min(2, window.devicePixelRatio || 1);
      if (canvas.width !== Math.round(rect.width * dpr) || canvas.height !== Math.round(rect.height * dpr)) {
        canvas.width = Math.round(rect.width * dpr);
        canvas.height = Math.round(rect.height * dpr);
      }
      const ctx = canvas.getContext('2d');
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      ctx.clearRect(0, 0, rect.width, rect.height);

      ctx.save();
      ctx.translate(rect.width / 2 + cam.x, rect.height / 2 + cam.y);
      ctx.scale(cam.s, cam.s);

      // Subtle orbit rings
      ctx.strokeStyle = 'rgba(148,163,184,0.12)';
      ctx.lineWidth = 1;
      for (const rr of [90, 165, 245]) {
        ctx.beginPath();
        ctx.arc(0, 0, rr, 0, Math.PI * 2);
        ctx.stroke();
      }

      // Edges
      for (const [a, b, col] of edges) {
        ctx.strokeStyle = col;
        ctx.lineWidth = b.best ? 2.2 : 1.2;
        ctx.beginPath();
        ctx.moveTo(a.x, a.y);
        ctx.quadraticCurveTo((a.x + b.x) * 0.5 + (b.y - a.y) * 0.08, (a.y + b.y) * 0.5 - (b.x - a.x) * 0.08, b.x, b.y);
        ctx.stroke();
      }

      // Nodes
      for (const n of nodes) {
        const isSel = selected && selected.id === n.id;
        ctx.beginPath();
        ctx.arc(n.x, n.y, n.r, 0, Math.PI * 2);
        ctx.fillStyle = n.color;
        ctx.globalAlpha = n.kind === 'query' ? 0.78 : 0.92;
        ctx.fill();
        ctx.globalAlpha = 1;
        if (isSel || n.best) {
          ctx.strokeStyle = isSel ? '#ffffff' : '#fde047';
          ctx.lineWidth = isSel ? 2.6 : 2;
          ctx.stroke();
        }
        // Labels
        if (n.kind !== 'query' || cam.s > 1.15 || isSel) {
          ctx.font = n.kind === 'goal' ? '600 12px system-ui, sans-serif' : '500 11px system-ui, sans-serif';
          ctx.textAlign = 'center';
          ctx.fillStyle = '#e2e8f0';
          ctx.fillText(n.label, n.x, n.y + n.r + 14);
          if (n.sub && n.kind !== 'query') {
            ctx.font = '400 10px system-ui, sans-serif';
            ctx.fillStyle = 'rgba(226,232,240,0.65)';
            ctx.fillText(n.sub.slice(0, 24), n.x, n.y + n.r + 26);
          }
        }
      }
      ctx.restore();
    }

    function resize() {
      const rect = canvas.getBoundingClientRect();
      if (rect.width && rect.width < 520 && cam.s === 1) {
        cam.s = Math.max(0.58, rect.width / 560);
      }
      draw();
    }

    const onDown = (e) => {
      if (e.button && e.button !== 0) return;
      dragging = true;
      moved = false;
      downPt = { x: e.clientX, y: e.clientY };
      startCam = { x: cam.x, y: cam.y };
      const w = toWorld(e.clientX, e.clientY);
      const hit = hitNode(w.x, w.y);
      clearTimeout(peekTimer);
      if (!hit) {
        // Hold on empty canvas to peek unobstructed map on phone
        peekTimer = setTimeout(() => { if (dragging && !moved) wrap.classList.add('ws-peeking'); }, 180);
      }
    };
    const onMove = (e) => {
      if (!dragging) return;
      const dx = e.clientX - downPt.x;
      const dy = e.clientY - downPt.y;
      if (Math.abs(dx) + Math.abs(dy) > 5) {
        moved = true;
        clearTimeout(peekTimer);
        wrap.classList.remove('ws-peeking');
      }
      cam.x = startCam.x + dx;
      cam.y = startCam.y + dy;
      draw();
    };
    const onUp = (e) => {
      clearTimeout(peekTimer);
      wrap.classList.remove('ws-peeking');
      if (!dragging) return;
      dragging = false;
      if (!moved) {
        const w = toWorld(e.clientX, e.clientY);
        const hit = hitNode(w.x, w.y);
        showInsp(hit);
        draw();
      }
    };
    const onWheel = (e) => {
      e.preventDefault();
      const f = e.deltaY < 0 ? 1.12 : 0.89;
      cam.s = Math.max(0.45, Math.min(2.6, cam.s * f));
      draw();
    };

    canvas.addEventListener('pointerdown', onDown);
    window.addEventListener('pointermove', onMove);
    window.addEventListener('pointerup', onUp);
    window.addEventListener('pointercancel', onUp);
    canvas.addEventListener('wheel', onWheel, { passive: false });
    window.addEventListener('resize', resize);

    requestAnimationFrame(() => {
      showInsp(selected);
      resize();
    });

    return {
      el: wrap,
      destroy() {
        clearTimeout(peekTimer);
        canvas.removeEventListener('pointerdown', onDown);
        window.removeEventListener('pointermove', onMove);
        window.removeEventListener('pointerup', onUp);
        window.removeEventListener('pointercancel', onUp);
        canvas.removeEventListener('wheel', onWheel);
        window.removeEventListener('resize', resize);
      },
    };
  }

  return {
    el,
    async activate(runId = null) {
      await loadList({ autoOpenFirst: !runId });
      if (runId) await openRun(runId);
    },
    openRun,
    refresh: () => loadList({ autoOpenFirst: false }),
  };
}
