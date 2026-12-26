// BattleField: Glass-Box Agent & Sabha World Model (ADITI SWM) Transparency Arena.
// - Auto-collapsing sessions sidebar (hover left edge or click Sessions; decluttered)
// - Default "Output" view shows the agent's polished Markdown answer live at the cursor,
//   while "Thinking & Story" exposes every raw thinking/acting token under the glass
// - Slow-motion 0.25x / 0.5x / 1x / 2x / 4x / 8x playback, explicit Play/Pause, and
//   instant zero-lag Keyboard Left/Right (←/→) stepping through every single moment!

import { h as domH, icon, clear } from './dom.js';
import { get, post, getToken } from './api.js';
import { nav } from './nav.js';
import { toast } from './notify.js';
import { md } from './md.js';
import { Film, h, num, secs, clock, short, norm, onMind } from './bf_film.js';

const SPEEDS = [0.25, 0.5, 1, 2, 4, 8];
const MODES = {
  alone: 'One agent under full glass-box + ADITI SWM telemetry',
  battle: 'Rivals on the same task in isolated rooms — see exactly where each turns',
  team: 'A lead agent delegating to helpers via `ask`, all gated & tracked by SWM',
};
const MARK = new Set(['ctx', 'run', 'ask', 'answer', 'check', 'dream0', 'done', 'swm', 'swm_sculpt', 'swm_use', 'swm_consolidate']);
const MOOD_TONE = {
  flow: 'mint', deliberating: 'sky', unsure: 'sun', conflicted: 'coral', distressed: 'coral', shocked: 'rose',
};

async function delReq(path) {
  const headers = {};
  const tok = getToken();
  if (tok) { headers.Authorization = `Bearer ${tok}`; headers['X-Sabha-Token'] = tok; }
  const r = await fetch(path, { method: 'DELETE', headers });
  if (!r.ok) throw new Error(`HTTP ${r.status}`);
  return r.json().catch(() => ({ ok: true }));
}

async function fetchRaw(path, quiet = 15) {
  const headers = {};
  const tok = getToken();
  if (tok) { headers.Authorization = `Bearer ${tok}`; headers['X-Sabha-Token'] = tok; }
  const stop = new AbortController();
  const timer = setTimeout(() => stop.abort(), quiet * 1000);
  try {
    const r = await fetch(path, { headers, signal: stop.signal });
    const text = await r.text();
    if (!r.ok) {
      let msg = `HTTP ${r.status}`;
      try { msg = JSON.parse(text).error || msg; } catch {}
      throw Object.assign(new Error(msg), { status: r.status });
    }
    return { headers: r.headers, text };
  } finally { clearTimeout(timer); }
}

const pct = (p) => (p >= 0.995 ? '100%' : p >= 0.1 ? `${Math.round(p * 100)}%` : `${(p * 100).toFixed(1)}%`);
const seen = (w) => (w || '').replace(/[\p{Co}\p{Cn}\p{Cc}\ufffd]/gu, (c) => (c === '\n' || c === '\t' ? c : '\u25e6')).replace(/\n/g, '\u21b5').replace(/\t/g, '\u21e5').replace(/^ /, '\u00b7') || '\u00b7';

export function createBattlefield() {
  const S = {
    state: null, film: null, index: null, id: null, next: 0, open: false, live: false,
    playing: false, speed: 0.5, view: 'output', focus: null, hover: null, pick: null,
    token: 0, filter: 'all', mode: 'alone', swmPolicy: 'gate', roster: [],
    inkMode: 'discomfort', active: false, dirty: false, drawn: 0, at: 0,
    reading: null, moment: null, momentA: null, pollTimer: 0, raf: 0, then: 0,
    intSearch: '', intKind: 'all', sideCollapsed: false, sidePinned: false,
  };

  // ---- Auto-Collapsing Sidebar + Hover Edge
  const backBtn = domH('button.btn.ghost.sm.bf-back', { onclick: () => nav.go('watch'), title: 'Return to Sabha Lotus' },
    icon('chev-left', 14), domH('span', null, 'Sabha'));
  const pinBtn = domH('button.btn.ghost.sm.bf-pin', {
    title: 'Pin/unpin sidebar (auto-collapses when unpinned)',
    onclick: () => { S.sidePinned = !S.sidePinned; applySideState(); },
  }, icon('panel', 13));
  const newBtn = domH('button.btn.brand.sm', { onclick: () => openComposer() }, icon('plus', 13), 'New');

  const filterBar = h('div', 'bf-filters',
    ...[['all', 'All'], ['open', 'Unanalyzed'], ['done', 'Analyzed']].map(([k, l]) => {
      const b = h('button', k === 'all' ? 'on' : '', l);
      b.dataset.f = k;
      b.onclick = () => { S.filter = k; drawRuns(); };
      return b;
    }));

  const runsBox = h('div', 'bf-runs');
  const storageInfo = h('div', 'bf-stor-info', 'Loading sessions…');
  const purgeBtn = domH('button.btn.ghost.sm', { title: 'Delete all sessions marked Analyzed', onclick: () => cleanup('analyzed') }, icon('trash', 12), 'Purge Analyzed');
  const clearBtn = domH('button.btn.ghost.sm', { title: 'Delete all finished sessions', onclick: () => cleanup('finished') }, 'Clear Finished');
  const swmBadge = h('div', 'bf-swm-pill');
  const sideFoot = h('div', 'bf-side-foot',
    swmBadge,
    storageInfo,
    h('div', 'bf-clean-row', purgeBtn, clearBtn));

  const sidebar = h('aside', 'bf-side',
    h('div', 'bf-side-top', backBtn, h('h1', '', 'BattleField'), pinBtn, newBtn),
    filterBar,
    runsBox,
    sideFoot);

  let sideHoverT = 0;
  const openDrawerTemp = () => { clearTimeout(sideHoverT); el.classList.add('bf-side-peek'); };
  const closeDrawerSoon = () => {
    clearTimeout(sideHoverT);
    sideHoverT = setTimeout(() => { el.classList.remove('bf-side-peek'); }, 220);
  };
  const edgeRail = h('div', 'bf-edge-rail');
  edgeRail.title = 'Hover or click to open BattleField sessions';
  edgeRail.onmouseenter = openDrawerTemp;
  edgeRail.onclick = () => { S.sideCollapsed = false; applySideState(); };
  sidebar.onmouseenter = () => { if (S.sideCollapsed) openDrawerTemp(); };
  sidebar.onmouseleave = () => { if (S.sideCollapsed) closeDrawerSoon(); };

  function applySideState() {
    const collapsed = S.sideCollapsed && !S.sidePinned;
    el.classList.toggle('bf-collapsed', collapsed);
    if (!collapsed) el.classList.remove('bf-side-peek');
    pinBtn.classList.toggle('on', S.sidePinned);
    pinBtn.title = S.sidePinned ? 'Sidebar pinned open (click to auto-collapse)' : 'Sidebar auto-collapses (click to pin open)';
    S.dirty = true;
  }

  // ---- Composer (Ask)
  const taskIn = h('textarea', 'bf-task-in');
  taskIn.rows = 2; taskIn.placeholder = 'Give an agent, rival pair, or team a task to dissect under the glass…';
  const modeHint = h('span', 'bf-modehint');
  const modesEl = h('div', 'bf-modes',
    ...['alone', 'battle', 'team'].map((m) => {
      const b = h('button', m === S.mode ? 'on' : '', m[0].toUpperCase() + m.slice(1));
      b.type = 'button'; b.dataset.m = m;
      b.onclick = () => { S.mode = m; drawRoster(); };
      return b;
    }), modeHint);
  const rosterBox = h('div', 'bf-roster');
  const swmSel = h('select', 'bf-sel',
    ...[['gate', 'ADITI SWM: Gate & Block OOD (H=12/3/1)'], ['observe', 'ADITI SWM: Observe Energy Only'], ['off', 'SWM Off']].map(([v, l]) => {
      const o = h('option', '', l); o.value = v; return o;
    }));
  swmSel.onchange = () => { S.swmPolicy = swmSel.value; };
  const chkThink = h('input'); chkThink.type = 'checkbox'; chkThink.checked = true;
  const chkDream = h('input'); chkDream.type = 'checkbox'; chkDream.checked = true;
  const chkSculpt = h('input'); chkSculpt.type = 'checkbox'; chkSculpt.checked = true;
  const chkPersist = h('input'); chkPersist.type = 'checkbox'; chkPersist.checked = false;
  const persistLbl = h('label', 'bf-persist-lbl', chkPersist, ' ∞ Persistent (Until Stop)');
  persistLbl.title = 'Run continuously round after round with auto-compaction until you press Stop';
  chkPersist.onchange = () => persistLbl.classList.toggle('on', chkPersist.checked);
  const chkCheck = h('input'); chkCheck.type = 'checkbox';
  const checkIn = h('input', 'bf-check-in'); checkIn.hidden = true; checkIn.placeholder = 'Hidden shell verification command…';
  chkCheck.onchange = () => { checkIn.hidden = !chkCheck.checked; if (chkCheck.checked) checkIn.focus(); };
  const beginBtn = domH('button.btn.brand', { type: 'submit' }, icon('play', 14), 'Begin Forensic Run');
  const errEl = h('span', 'bf-err');
  const readyBox = h('div', 'bf-ready-list');
  const form = h('form', 'bf-form',
    taskIn, modesEl, rosterBox,
    h('div', 'bf-opts',
      swmSel,
      persistLbl,
      h('label', '', chkThink, ' Think'),
      h('label', '', chkDream, ' Imagine result (Dream)'),
      h('label', '', chkSculpt, ' Auto-Sculpt Q2 Blindspots'),
      h('label', '', chkCheck, ' Hidden check'),
      checkIn),
    h('div', 'bf-go', beginBtn, errEl));
  form.onsubmit = (e) => {
    e.preventDefault();
    const task = taskIn.value.trim();
    if (!task) { errEl.textContent = 'Write a task or click a forensic benchmark below.'; taskIn.focus(); return; }
    begin({ task, check: chkCheck.checked ? checkIn.value : '' });
  };
  const askSection = h('section', 'bf-ask',
    h('div', 'bf-ask-inner',
      h('div', 'bf-ask-kicker', 'GLASS-BOX AGENT × ADITI SWM ARENA'),
      form,
      h('div', 'bf-ready', h('h2', '', 'Curated Forensic Benchmarks (each has a hidden check)'), readyBox)));
  askSection.hidden = true;

  // ---- Film Stage Header & Tabs (Default: Polished Output!)
  const sessionsBtn = domH('button.btn.ghost.sm.bf-sess-btn', {
    title: 'Toggle sessions sidebar',
    onclick: () => { S.sideCollapsed = !S.sideCollapsed; applySideState(); },
  }, icon('panel', 14), domH('span', null, 'Sessions'));
  const titleEl = h('h2', 'bf-title', '');
  const analyzeBtn = domH('button.btn.ghost.sm', { title: 'Mark this session as analyzed (eligible for Purge Analyzed)', onclick: () => toggleAnalyzed() }, icon('check', 13), domH('span', null, 'Mark Analyzed'));
  const compactBtn = domH('button.btn.ghost.sm', { title: 'Store the importants: prune pale boilerplate vectors to save disk space', onclick: () => compactCurrent() }, icon('zap', 13), 'Compact');
  const delCurBtn = domH('button.btn.ghost.sm', { title: 'Delete this session permanently', onclick: () => deleteCurrent() }, icon('trash', 13), 'Delete');

  const inkSel = h('select', 'bf-ink-sel',
    ...[['discomfort', 'Ink: Discomfort'], ['surprise', 'Ink: Surprise'], ['conflict', 'Ink: Conflict (JSD/Rev)'], ['energy', 'Ink: Free Energy']].map(([v, l]) => {
      const o = h('option', '', l); o.value = v; return o;
    }));
  inkSel.onchange = () => { S.inkMode = inkSel.value; S.film?.setInkMode(S.inkMode); inkSel.blur(); };

  const viewTabs = h('div', 'bf-tabs',
    ...[
      ['output', 'Output'],
      ['story', 'Thinking & Story'],
      ['swm', 'SWM & Graph'],
      ['failures', 'Failures'],
      ['context', 'Context'],
      ['wire', 'Harness'],
      ['files', 'Files'],
    ].map(([v, l]) => {
      const b = h('button', v === 'output' ? 'on' : '', l);
      b.dataset.v = v;
      b.onclick = () => { setView(v); b.blur(); };
      return b;
    }));
  const colsEl = h('div', 'bf-cols');
  const sheetEl = h('div', 'bf-sheet'); sheetEl.hidden = true;
  const sayIn = h('input'); sayIn.placeholder = 'Follow up with the agent(s)…';
  const sayForm = h('form', 'bf-say', sayIn, domH('button.btn.brand.sm', { type: 'submit' }, 'Send'));
  sayForm.hidden = true;
  sayForm.onsubmit = async (e) => {
    e.preventDefault();
    const text = sayIn.value.trim();
    if (!text || !S.id) return;
    try {
      await post(`/api/battlefield/runs/${S.id}/say`, { text });
      sayIn.value = ''; S.live = S.open = true; bar(); S.wake?.(); refresh();
    } catch (ex) { toast('Could not send follow-up', { sub: ex.message, tone: 'coral' }); }
  };

  const filmSection = h('section', 'bf-film',
    h('header', 'bf-head',
      h('div', 'bf-head-row', sessionsBtn, titleEl, h('div', 'bf-head-act', inkSel, analyzeBtn, compactBtn, delCurBtn)),
      h('div', 'bf-head-row2', viewTabs)),
    h('div', 'bf-body', colsEl, sheetEl),
    sayForm);
  filmSection.hidden = true;

  const stage = h('main', 'bf-stage', askSection, filmSection);

  // ---- Right Mind, Energy & Feeling Inspector
  const moodBanner = h('div', 'bf-mood-card');
  const feelBars = h('div', 'bf-feel-bars');
  const vitalsGrid = h('div', 'bf-vitals');
  const mindTitle = h('h3', '', 'On its mind');
  const wordsEl = h('ol', 'bf-words');
  const lensKindEl = h('span', 'bf-sub');
  const layersEl = h('div', 'bf-layers');
  const altsHead = h('h3', '', 'What it could have said');
  const altsEl = h('div', 'bf-alts');
  const deepBtn = h('button', '', 'Read this moment');
  deepBtn.onclick = async () => {
    const m = S.moment, A = S.momentA;
    if (!m || !A || !S.id) return;
    deepBtn.disabled = true; deepBtn.textContent = 'Reading…'; S.reading = m.C.c; S.dirty = true;
    try { await post(`/api/battlefield/runs/${S.id}/read`, { a: A.id, c: m.C.c, pos: m.pos }); S.wake?.(); }
    catch (ex) { toast('Deep read unavailable', { sub: ex.message, tone: 'sun' }); }
    finally { deepBtn.disabled = false; deepBtn.textContent = 'Read this moment'; S.reading = null; S.dirty = true; }
  };
  const deepEl = h('div', 'bf-deep');
  const deepBox = h('section', '', h('h3', '', 'In sentences (NLA / Oracle)', deepBtn), deepEl);
  const ctxLine = h('h3', 'bf-ctxline', ''); ctxLine.onclick = () => setView('context');
  const ctxBar = h('div', 'bf-ctxbar');

  const mindPanel = h('aside', 'bf-mind',
    h('section', 'bf-core-sec', h('h3', '', 'Model Core · Energy & Feeling'), moodBanner, feelBars, vitalsGrid),
    h('section', '', mindTitle, wordsEl),
    h('section', '', h('h3', '', 'Layer by layer ', lensKindEl), layersEl),
    h('section', '', altsHead, altsEl),
    deepBox,
    h('section', '', ctxLine, ctxBar));
  mindPanel.hidden = true;

  // ---- Bottom Multi-Track Timeline Strip (Play/Pause, ←/→ Step, 0.25x/0.5x Speed, Hotspots)
  const playBtn = h('button', 'bf-tbtn bf-play-btn', '▶ Play');
  playBtn.title = 'Play / Pause replay (Space)';
  playBtn.onclick = () => { play(); playBtn.blur(); };

  const stepPrevBtn = h('button', 'bf-tbtn bf-step-btn', '◀');
  stepPrevBtn.title = 'Previous moment / token (Left Arrow ←)';
  stepPrevBtn.onclick = () => { step(-1, false); stepPrevBtn.blur(); };

  const stepNextBtn = h('button', 'bf-tbtn bf-step-btn', '▶');
  stepNextBtn.title = 'Next moment / token (Right Arrow →)';
  stepNextBtn.onclick = () => { step(1, false); stepNextBtn.blur(); };

  const prevHsBtn = h('button', 'bf-tbtn', '◀ Hotspot');
  prevHsBtn.title = 'Previous failure/discomfort hotspot';
  prevHsBtn.onclick = () => { jumpHotspot(-1); prevHsBtn.blur(); };

  const nextHsBtn = h('button', 'bf-tbtn', 'Hotspot ▶');
  nextHsBtn.title = 'Next failure/discomfort hotspot (H)';
  nextHsBtn.onclick = () => { jumpHotspot(1); nextHsBtn.blur(); };

  const reelCanvas = h('canvas');
  const reelTip = h('output', 'bf-tip'); reelTip.hidden = true;
  const reelEl = h('div', 'bf-reel', reelCanvas, reelTip);

  const speedSel = h('select', 'bf-speed-sel',
    ...SPEEDS.map((sp) => {
      const o = h('option', '', `${sp}x`);
      o.value = String(sp);
      if (sp === S.speed) o.selected = true;
      return o;
    }));
  speedSel.title = 'Playback speed (0.25x slow-motion up to 8x)';
  speedSel.onchange = () => { S.speed = Number(speedSel.value) || 0.5; speedSel.blur(); };

  const posReadout = h('span', 'bf-pos-readout', '');

  const liveBtn = h('button', 'bf-tbtn bf-live', 'Live');
  liveBtn.onclick = () => { S.playing = false; for (const A of S.film?.order || []) A.follow = true; go((S.film?.ticks.length || 1) - 1, { live: true, jump: true }); liveBtn.blur(); };
  const stopBtn = h('button', 'bf-tbtn bf-stop', 'Stop');
  stopBtn.onclick = async () => {
    if (!S.id) return;
    stopBtn.disabled = true; stopBtn.textContent = 'Stopping…';
    try { await post(`/api/battlefield/runs/${S.id}/stop`, {}); } catch (ex) { toast(ex.message, { tone: 'coral' }); stopBtn.disabled = false; stopBtn.textContent = 'Stop'; }
    stopBtn.blur();
  };
  const kbdHint = h('span', 'bf-kbd-hint', '←/→ step · Space pause');
  const timeFooter = h('footer', 'bf-time',
    playBtn, stepPrevBtn, stepNextBtn, prevHsBtn, nextHsBtn, reelEl, posReadout, speedSel, liveBtn, stopBtn, kbdHint);
  timeFooter.hidden = true;

  const el = h('div', 'view battlefield', edgeRail, sidebar, stage, mindPanel, timeFooter);

  // ---- Sidebar & State Rendering
  function drawSwmBadge() {
    const swm = S.state?.swm;
    clear(swmBadge);
    const live = !!(swm && swm.loaded);
    swmBadge.append(
      h('span', 'bf-dot ' + (live ? 'on' : 'shadow')),
      h('span', 'bf-swm-lbl', live ? `ADITI SWM LIVE (${swm.device || 'gpu'})` : 'SWM: Shadow FEP (ADITI offline)'));
    if (!live && swm?.available_bundles?.length) {
      const b = h('button', 'bf-swm-load', 'Mount ADITI');
      b.onclick = async () => {
        b.disabled = true; b.textContent = 'Mounting…';
        try { await post('/api/worldmodel/load', {}); toast('ADITI Core v1.0 mounted!', { tone: 'mint' }); await refresh(); }
        catch (ex) { toast('Could not mount ADITI', { sub: ex.message, tone: 'coral' }); b.disabled = false; b.textContent = 'Mount ADITI'; }
      };
      swmBadge.append(b);
    }
  }

  function drawRuns() {
    for (const b of filterBar.children) b.classList.toggle('on', b.dataset.f === S.filter);
    const all = S.state?.runs || [];
    sessionsBtn.lastChild.textContent = all.length ? `Sessions (${all.length})` : 'Sessions';
    const filtered = all.filter((r) => S.filter === 'all' ? true : S.filter === 'done' ? !!r.analyzed : !r.analyzed);
    clear(runsBox);
    if (!filtered.length) {
      runsBox.append(h('div', 'bf-empty-runs', S.filter === 'all' ? 'No sessions yet. Click + New to run.' : 'No sessions match this filter.'));
    } else {
      for (const r of filtered) {
        const st = r.stats || {};
        const disc = Math.round((st.peak_discomfort || 0) * 100);
        const hs = st.hotspots || 0;
        const row = h('div', 'bf-run-row' + (r.id === S.id ? ' on' : '') + (r.analyzed ? ' analyzed' : ''));
        row.onclick = () => showRun(r.id);

        const rm = h('button', 'bf-run-rm', '×'); rm.title = 'Delete session';
        rm.onclick = async (e) => {
          e.stopPropagation();
          if (!rm.dataset.sure) { rm.dataset.sure = '1'; rm.textContent = 'Sure?'; setTimeout(() => { rm.textContent = '×'; delete rm.dataset.sure; }, 2800); return; }
          await deleteRunById(r.id);
        };
        const chk = h('button', 'bf-run-chk' + (r.analyzed ? ' on' : ''), r.analyzed ? '✓' : '○');
        chk.title = r.analyzed ? 'Analyzed (click to unmark)' : 'Mark as analyzed';
        chk.onclick = async (e) => {
          e.stopPropagation();
          await post(`/api/battlefield/runs/${r.id}/analyze`, { analyzed: !r.analyzed });
          await refresh();
        };

        const badges = h('div', 'bf-run-badges',
          r.status === 'running' ? h('span', 'bf-b-live', 'LIVE') : null,
          r.persistent ? h('span', 'bf-b-persist', '∞ PERSISTENT') : null,
          r.seed ? h('span', 'bf-b-demo', 'Demo') : null,
          disc >= 40 ? h('span', 'bf-b-disc ' + (disc >= 65 ? 'hi' : 'med'), `${disc}% discomfort`) : null,
          hs ? h('span', 'bf-b-hs', `${hs} hotspot${hs === 1 ? '' : 's'}`) : null,
          st.swm_blocks ? h('span', 'bf-b-blk', `${st.swm_blocks} SWM block`) : null,
          r.compacted ? h('span', 'bf-b-cmp', 'compact') : null);

        row.append(
          h('div', 'bf-run-head', h('span', 'bf-run-title', r.title || r.id), chk, rm),
          h('div', 'bf-run-sub', `${r.mode} · ${(r.actors || []).map((a) => short(a.model_name || a.model)).join(' vs ')}`),
          badges);
        runsBox.append(row);
      }
    }
    const stor = S.state?.storage || {};
    const anCount = all.filter((r) => r.analyzed && r.status !== 'running').length;
    storageInfo.textContent = `${stor.runs ?? all.length} sessions · ${stor.mb ?? 0} MB` + (stor.repo ? ` · HF synced` : ' · local');
    purgeBtn.disabled = anCount === 0;
    purgeBtn.lastChild.textContent = anCount ? `Purge Analyzed (${anCount})` : 'Purge Analyzed';
    drawSwmBadge();
  }

  function drawRoster() {
    for (const b of modesEl.querySelectorAll('button')) b.classList.toggle('on', b.dataset.m === S.mode);
    modeHint.textContent = MODES[S.mode];
    const M = S.state?.models || [];
    clear(rosterBox);
    if (!M.length) {
      rosterBox.append(h('div', 'bf-row-note', 'No live Glass GPU or Sabha Fleet model ready yet. Load a model in Sabha Crew / Colab!'));
      return;
    }
    if (!S.roster.length) S.roster = M.slice(0, 2).map((m) => ({ model: m.id, harness: 'bare' }));
    while (S.mode !== 'alone' && S.roster.length < 2) S.roster.push({ model: M[S.roster.length % M.length].id, harness: 'bare' });
    const shown = S.mode === 'alone' ? S.roster.slice(0, 1) : S.roster;
    const pick = (val, opts, set) => {
      const s = h('select', 'bf-sel');
      for (const [v, t, off] of opts) { const o = h('option', '', t); o.value = v; o.disabled = !!off; s.append(o); }
      s.value = val; s.onchange = () => set(s.value);
      return s;
    };
    shown.forEach((r, n) => {
      const rm = h('button', 'bf-rm-actor', 'Remove'); rm.type = 'button';
      rm.onclick = () => { S.roster.splice(n, 1); drawRoster(); };
      rosterBox.append(h('div', 'bf-roster-row',
        h('span', 'bf-role-tag', S.mode === 'alone' ? 'Solo' : S.mode === 'battle' ? `Rival ${n + 1}` : n === 0 ? 'Lead' : `Helper ${n}`),
        pick(r.model, M.map((m) => [m.id, m.label || short(m.id)]), (v) => { r.model = v; }),
        h('span', 'bf-dim', 'on'),
        pick(r.harness, (S.state.harnesses || []).map((x) => [x.id, x.name + (x.ready ? '' : ' (not installed)'), !x.ready]), (v) => { r.harness = v; }),
        S.mode !== 'alone' && shown.length > 2 ? rm : null));
    });
    if (S.mode !== 'alone' && S.roster.length < 6) {
      const add = h('button', 'bf-add-actor', '+ Add agent'); add.type = 'button';
      add.onclick = () => { S.roster.push({ model: M[S.roster.length % M.length].id, harness: 'bare' }); drawRoster(); };
      rosterBox.append(add);
    }
  }

  function drawReady() {
    clear(readyBox);
    for (const t of S.state?.tasks || []) {
      const b = h('button', 'bf-ready-card', h('b', '', t.title), h('span', '', t.task));
      b.type = 'button';
      b.onclick = () => begin({ ready: t.id });
      readyBox.append(b);
    }
  }

  function openComposer() {
    S.token++;
    S.id = null; S.film = null; S.index = null; S.playing = false;
    S.sideCollapsed = false; applySideState();
    askSection.hidden = false;
    filmSection.hidden = true; mindPanel.hidden = true; timeFooter.hidden = true;
    drawRuns(); drawRoster(); drawReady();
    taskIn.focus();
  }

  async function begin(extra) {
    beginBtn.disabled = true; errEl.textContent = '';
    try {
      const actors = S.mode === 'alone' ? S.roster.slice(0, 1) : S.roster;
      const r = await post('/api/battlefield/runs', {
        mode: S.mode, actors, swm_policy: S.swmPolicy,
        thinking: chkThink.checked, dream: chkDream.checked, auto_sculpt: chkSculpt.checked,
        persistent: chkPersist.checked, ...extra,
      });
      if (extra.task) taskIn.value = '';
      await refresh();
      showRun(r.id);
    } catch (ex) {
      errEl.textContent = ex.message;
      toast('Could not start BattleField run', { sub: ex.message, tone: 'coral' });
    } finally { beginBtn.disabled = false; }
  }

  async function deleteRunById(rid) {
    try {
      await post(`/api/battlefield/runs/${rid}/delete`, {});
      toast('Session removed', { tone: 'sun' });
      await refresh();
      if (S.id === rid) {
        const nextRun = (S.state?.runs || [])[0];
        if (nextRun) showRun(nextRun.id); else openComposer();
      }
    } catch (ex) { toast('Delete failed', { sub: ex.message, tone: 'coral' }); }
  }
  async function deleteCurrent() { if (S.id) await deleteRunById(S.id); }
  async function toggleAnalyzed() {
    if (!S.id) return;
    const cur = (S.state?.runs || []).find((r) => r.id === S.id);
    const next = !(cur && cur.analyzed);
    try {
      await post(`/api/battlefield/runs/${S.id}/analyze`, { analyzed: next });
      toast(next ? 'Marked as analyzed' : 'Unmarked analyzed', { tone: 'mint' });
      await refresh();
      updateHeadButtons();
    } catch (ex) { toast(ex.message, { tone: 'coral' }); }
  }
  async function compactCurrent() {
    if (!S.id) return;
    try {
      const res = await post(`/api/battlefield/runs/${S.id}/compact`, {});
      toast('Compacted — kept all importants', { sub: `Pruned ${num(res.pruned_tokens)} low-surprise tokens, saved ${(res.saved_bytes / 1024).toFixed(1)} KB`, tone: 'mint' });
      await refresh();
    } catch (ex) { toast('Compact failed', { sub: ex.message, tone: 'coral' }); }
  }
  async function cleanup(mode) {
    if (mode === 'finished' && !confirm('Delete ALL finished BattleField sessions from disk & cloud?')) return;
    try {
      const res = await post('/api/battlefield/runs/cleanup', { mode });
      toast(`Removed ${res.removed} session${res.removed === 1 ? '' : 's'}`, { sub: `Storage now ${res.storage?.mb ?? 0} MB`, tone: 'mint' });
      await refresh();
      if (S.id && !(S.state?.runs || []).some((r) => r.id === S.id)) {
        const nextRun = (S.state?.runs || [])[0];
        if (nextRun) showRun(nextRun.id); else openComposer();
      }
    } catch (ex) { toast('Cleanup failed', { sub: ex.message, tone: 'coral' }); }
  }

  function updateHeadButtons() {
    const cur = (S.state?.runs || []).find((r) => r.id === S.id);
    const an = !!(cur && cur.analyzed);
    analyzeBtn.classList.toggle('brand', an);
    analyzeBtn.lastChild.textContent = an ? 'Analyzed ✓' : 'Mark Analyzed';
    compactBtn.disabled = !cur || cur.status === 'running';
  }

  // ---- Loading & Streaming a Run
  async function showRun(id) {
    const token = ++S.token;
    Object.assign(S, { id, film: null, index: null, next: 0, open: true, live: true, playing: false, focus: null, hover: null, pick: null });
    // Auto-collapse sidebar whenever entering a session!
    S.sideCollapsed = true;
    applySideState();

    askSection.hidden = true;
    filmSection.hidden = false; mindPanel.hidden = false; timeFooter.hidden = false;
    colsEl.replaceChildren(); colsEl.classList.remove('ghost');
    const metaRun = (S.state?.runs || []).find((r) => r.id === id);
    titleEl.textContent = metaRun?.title || id;
    updateHeadButtons();
    drawRuns();
    // Default to the polished Output view!
    setView('output');

    get(`/api/battlefield/runs/${id}/index`).then((idx) => {
      if (token !== S.token) return;
      S.index = idx;
      S.dirty = true;
      updateTabBadges();
    }).catch(() => {});

    const f = S.film = new Film(colsEl);
    f.inkMode = S.inkMode;
    f.oncontext = (t) => { inspect(t); setView('context'); };
    f.onfile = (A, path, t) => { S.path = path; S.focus = A; inspect(t); setView('files'); };

    let first = true, bad = 0;
    while (token === S.token) {
      let r;
      try {
        r = await fetchRaw(`/api/battlefield/runs/${id}/log?n=${S.next}&wait=${first ? 0 : 8}`, first ? 12 : 16);
        bad = 0;
      } catch (ex) {
        if (token !== S.token) return;
        if (ex.status === 404) { toast(ex.message, { tone: 'coral' }); openComposer(); return; }
        await new Promise((z) => setTimeout(z, Math.min(6000, 500 * 2 ** ++bad)));
        continue;
      }
      if (token !== S.token) return;
      const was = f.ticks.length;
      for (const l of r.text.split('\n')) if (l) f.add(JSON.parse(l));
      S.next = +r.headers.get('x-next');
      const open = r.headers.get('x-open') === '1', more = S.next < +r.headers.get('x-total');
      if (was === 0 && f.ticks.length) {
        titleEl.textContent = f.meta?.title || id;
        S.focus = f.order[0];
        for (const A of f.order) A.head.addEventListener('click', () => { S.focus = A; S.pick = null; S.dirty = true; });
      }
      if (f.ticks.length !== was) S.dirty = true;
      if (first && !more) {
        first = false;
        S.live = open;
        f.seek(f.ticks.length - 1);
        land();
        S.dirty = true;
      }
      if (open !== S.open || !more) {
        const ended = S.open && !open;
        S.open = open; bar();
        if (ended) {
          refresh().catch(() => {});
          get(`/api/battlefield/runs/${id}/index`).then((idx) => { if (token === S.token) { S.index = idx; S.dirty = true; updateTabBadges(); } }).catch(() => {});
        }
      }
      if (!open && !more) await new Promise((z) => { S.wake = z; });
    }
  }

  function updateTabBadges() {
    const hsN = S.index?.hotspots_count || 0;
    const swmN = S.index?.swm_count || 0;
    for (const b of viewTabs.children) {
      if (b.dataset.v === 'failures') b.textContent = hsN ? `Failures (${hsN})` : 'Failures';
      if (b.dataset.v === 'swm') b.textContent = swmN ? `SWM & Graph (${swmN})` : 'SWM & Graph';
    }
  }

  // ---- Time Travel, Slow-Mo Playback & Zero-Lag Step
  function go(i, how = {}) {
    const f = S.film;
    if (!f || !f.ticks.length) return;
    S.pick = how.pick || null;
    S.live = !!how.live;
    if (!how.play) S.playing = false;
    colsEl.classList.toggle('ghost', !!how.ghost);
    f.seek(i);
    if (how.jump) { for (const A of f.order) A.follow = true; land(); } else if (!how.still) f.scroll();
    S.dirty = true;
    bar();
    if (how.immediate) { S.dirty = false; S.drawn = performance.now(); draw(); }
  }
  function land(n = 3) { S.film?.scroll(true); if (n) requestAnimationFrame(() => land(n - 1)); }
  function inspect(tick, pick) { if (tick.A) S.focus = tick.A; go(tick.i, { ghost: true, still: true, pick, immediate: true }); }
  function jumpToLine(lineIdx, switchToStory = true) {
    const f = S.film;
    if (!f) return;
    const t = f.ticks.find((x) => x.ev.i >= lineIdx) || f.ticks.at(-1);
    if (!t) return;
    if (t.A) S.focus = t.A;
    if (switchToStory) setView('story');
    go(t.i, { ghost: true, jump: true, immediate: true });
  }
  function jumpHotspot(dir) {
    const hs = S.index?.hotspots || [];
    if (!hs.length || !S.film) { toast('No failure/discomfort hotspots in this run', { tone: 'sky' }); return; }
    const curLine = S.film.ticks[S.film.cur]?.ev.i ?? -1;
    let target = null;
    if (dir > 0) target = hs.find((x) => x.i > curLine) || hs[0];
    else target = [...hs].reverse().find((x) => x.i < curLine) || hs.at(-1);
    if (target) {
      jumpToLine(target.i, true);
      toast(target.title, { sub: target.detail, tone: target.severity === 'high' ? 'coral' : 'sun', timeout: 4500 });
    }
  }
  function play() {
    const f = S.film;
    if (!f || !f.ticks.length) return;
    if (S.playing) { S.playing = false; bar(); return; }
    if (f.cur >= f.ticks.length - 1) go(0, { jump: true });
    S.playing = true; S.live = false; S.pick = null;
    colsEl.classList.remove('ghost');
    for (const A of f.order) A.follow = true;
    S.at = f.ticks[Math.max(0, f.cur)].rt;
    bar();
  }
  function step(d, big) {
    const f = S.film;
    if (!f || !f.ticks.length) return;
    const A = S.focus || f.order[0];
    if (!A || !A.ticks.length) return;
    S.playing = false; S.live = false;
    let t = f.last(A, f.cur);
    let n = t ? t.n + d : (d > 0 ? 0 : A.ticks.length - 1);
    while (A.ticks[n] && !(big ? MARK.has(A.ticks[n].k) : (A.ticks[n].rec || A.ticks[n].k === 'run' || A.ticks[n].k === 'swm' || A.ticks[n].k === 'swm_sculpt' || A.ticks[n].k === 'check'))) {
      n += d;
    }
    if (!A.ticks[n]) return;
    t = A.ticks[n];
    A.follow = true;
    go(t.i, { ghost: true, immediate: true });
  }

  function bar() {
    playBtn.textContent = S.playing ? '⏸ Pause' : '▶ Play';
    playBtn.classList.toggle('playing', S.playing);
    liveBtn.hidden = !S.open; liveBtn.classList.toggle('on', S.live);
    stopBtn.hidden = !S.open;
    if (!S.open) { stopBtn.disabled = false; stopBtn.textContent = 'Stop'; }
    const alive = S.state?.runs?.find((r) => r.id === S.id)?.alive;
    sayForm.hidden = S.open || !alive;
    const f = S.film;
    if (f && f.ticks.length) {
      const A = S.focus || f.order[0];
      const curTok = A?.now?.rec ? A.now.rec.n + 1 : 0;
      const totTok = A?.said?.length || 0;
      const tCur = f.ticks[Math.max(0, f.cur)]?.t || 0;
      posReadout.textContent = totTok ? `${clock(tCur / 1000)} · tok ${num(curTok)}/${num(totTok)}` : clock(tCur / 1000);
    } else {
      posReadout.textContent = '';
    }
    S.dirty = true;
  }

  // ---- Mind, Energy & Feeling Rendering
  function moment(A, tick, pick) {
    if (pick) {
      const C = pick.C, rows = [], near = [];
      for (let p = pick.pos; p > pick.pos - 24 && p >= 0; p--) {
        const l = C.lens[p];
        if (l) rows.push({ ids: l[0], conf: l[1], age: pick.pos - p });
        if (pick.pos - p < 12) near.push(C.ids[p]);
      }
      return { reading: true, C, pos: pick.pos, id: pick.id, bits: pick.bits, rows, near, n: C.start };
    }
    let t = tick;
    const work = !t?.side;
    while (t && ((!t.rec && t.k !== 'read') || (work && t.side))) t = A.ticks[t.n - 1];
    if (!t) return null;
    if (t.k === 'read') {
      const C = A.calls[t.ev.c], pos = t.ev.at + (t.ev.bits?.length || 1) - 1;
      return moment(A, null, { C, pos, id: C.ids[pos], bits: C.bits[pos] });
    }
    const rec = t.rec, rows = [], near = [];
    for (let q = rec.q; q > rec.q - 24 && q >= 0; q--) {
      const r = rec.C.said[q];
      if (r.ev.lens) rows.push({ ids: r.ev.lens, conf: r.ev.conf, age: rec.q - q });
      if (rec.q - q < 14) near.push(r.id);
    }
    return { rec, C: rec.C, pos: rec.pos, id: rec.id, bits: rec.bits, rows, near, n: rec.n };
  }

  function thoughts(A, m) {
    const info = S.film.models[A.model];
    if (!info || !info.layers?.length || !m.rows.length) return [];
    const now = new Set(m.near.map((i) => norm(S.film.word(i))).filter(Boolean));
    for (const w of S.film.text([...m.near].reverse()).toLowerCase().split(/[^\p{L}']+/u)) if (w.length > 2) now.add(w);
    return onMind(S.film, m.rows, 0, info.layers, now);
  }

  function drawHeads() {
    const f = S.film, many = f.order.length > 1;
    for (const A of f.order) {
      A.col.classList.toggle('on', A === S.focus && many);
      const st = f.status(A);
      let tok = 0, turns = 0, t = A.now;
      while (t && !t.rec) t = A.ticks[t.n - 1];
      if (t) {
        tok = t.rec.n + 1; turns = t.rec.C.turn;
        const mood = t.rec.ev.mood || 'flow';
        const dPct = Math.round((t.rec.ev.discomfort || 0) * 100);
        A.moodEl.className = `bf-mood-pill ${MOOD_TONE[mood] || 'sky'}`;
        A.moodEl.textContent = `${mood} · ${dPct}%`;
      } else { A.moodEl.textContent = ''; }
      const parts = Array.isArray(st) ? st : [st];
      if (tok) parts.push(` · ${num(tok)} tok, ${turns}t`);
      A.st.replaceChildren(...parts);
      if (many) {
        let at = A.now; while (at?.side) at = A.ticks[at.n - 1];
        const m = moment(A, at);
        A.ml.textContent = m ? thoughts(A, m).slice(0, 5).map((w) => w.w).join('  ') : '';
      }
    }
  }

  function drawMind() {
    const f = S.film, A = S.hover?.A || S.focus;
    if (!A) return;
    const src = S.hover || {};
    let at = f.last(A, f.cur);
    if (S.live || S.playing || f.cur === f.ticks.length - 1) while (at?.side) at = A.ticks[at.n - 1];
    const m = src.tick || src.pick ? moment(A, src.tick, src.pick) : moment(A, at, S.pick);
    S.moment = m; S.momentA = A;

    const ev = m?.rec?.ev || {};
    const disc = m?.reading ? Math.min(1, (m.bits || 0) / 8) : (ev.discomfort ?? 0);
    const mood = m?.reading ? ((m.bits || 0) >= 5 ? 'shocked' : 'reading') : (ev.mood || 'flow');
    const feel = ev.feel || {
      flow: Math.max(0, 1 - disc),
      unsure: ev.unsure ?? 0,
      conflict: Math.min(1, ((ev.rev || 0) / 2.5)),
      stress: Math.min(1, ((ev.fe_z || 0) / 2.2)),
      shock: m?.reading ? Math.min(1, (m.bits || 0) / 6.5) : 0,
    };
    const tone = MOOD_TONE[mood] || 'sky';
    moodBanner.replaceChildren(
      h('div', 'bf-mb-top',
        h('span', `bf-mb-mood ${tone}`, mood.toUpperCase()),
        h('span', 'bf-mb-word', m ? seen(f.word(m.id)) : '—'),
        h('span', `bf-mb-pct ${disc >= 0.6 ? 'crit' : disc >= 0.35 ? 'warn' : ''}`, `${Math.round(disc * 100)}% discomfort`)),
      h('div', 'bf-disc-track', domH('i', { class: tone, style: { width: Math.max(3, Math.round(disc * 100)) + '%' } })));

    const axes = [
      ['Flow', feel.flow, 'mint'],
      ['Unsure', feel.unsure, 'sun'],
      ['Conflict', feel.conflict, 'coral'],
      ['Stress (OOD)', feel.stress, 'rose'],
      ['Shock', feel.shock, 'lilac'],
    ];
    feelBars.replaceChildren(...axes.map(([lbl, val, c]) =>
      h('div', 'bf-fbar',
        h('span', 'bf-fbar-l', lbl),
        h('div', 'bf-fbar-t', domH('i', { class: c, style: { width: Math.max(2, Math.round((val || 0) * 100)) + '%' } })),
        h('span', 'bf-fbar-v', `${Math.round((val || 0) * 100)}%`))));

    const vItem = (k, v, hi = false) => h('div', 'bf-vital' + (hi ? ' hi' : ''), h('small', '', k), h('b', '', v));
    vitalsGrid.replaceChildren(
      vItem('Free Energy F', ev.fe != null ? `${ev.fe} (+${ev.fe_z ?? 0}σ)` : '—', (ev.fe_z || 0) >= 1.4),
      vItem('Entropy / Margin', ev.h != null ? `${ev.h}b / ${ev.margin != null ? Math.round(ev.margin * 100) + '%' : '—'}` : '—', (ev.h || 0) >= 2.2),
      vItem('Layer JSD', ev.jsd != null ? `${ev.jsd}b` : '—', (ev.jsd || 0) >= 0.9),
      vItem('Late Reversal KL', ev.rev != null ? `${ev.rev}b` : '—', (ev.rev || 0) >= 1.3),
      vItem('Curvature / Vel', ev.curv != null ? `${ev.curv} / ${ev.vel ?? 0}` : '—', (ev.curv || 0) >= 0.55),
      vItem('Surprise', m ? `${(m.bits || 0).toFixed(2)} bits` : '—', (m?.bits || 0) >= 3.0));

    const info = f.models[A.model] || { layers: [] };
    mindTitle.textContent = (f.order.length > 1 ? `On ${A.name}'s mind` : 'On its mind') + (m?.reading ? ' while reading' : '');
    if (!m) { wordsEl.replaceChildren(h('li', 'bf-none', 'Use ← / → or click any token to dissect its mind.')); return; }

    const T = thoughts(A, m).slice(0, 7), top = T[0]?.s || 1;
    wordsEl.replaceChildren(...(T.length ? T.map((w) => {
      const later = (A.saidAt.get(w.key) || []).find((n) => n > m.n);
      const li = h('li', '', w.w, w.han ? h('i', '', w.han) : null,
        later !== undefined ? h('small', '', later - m.n === 1 ? 'next token' : `+${num(later - m.n)} tok later`) : null);
      li.style.opacity = (0.4 + 0.6 * Math.sqrt(w.s / top)).toFixed(2);
      return li;
    }) : [h('li', 'bf-none', info.layers?.length ? 'No suppressed mid-layer concepts here.' : 'Logprobs + Energy mode (connect Glass GPU engine for J-lens mid-layers).')]));

    const L = info.layers || [], lens = m.rows[0]?.age === 0 ? m.rows[0] : null;
    lensKindEl.textContent = info.lens ? `${info.lens}${info.depth ? ` · ${info.depth}L` : ''}` : '';
    const lRows = [h('div', 'top', h('span', '', m.reading ? 'reads' : 'says'), h('b', '', seen(f.word(m.id))))];
    if (lens && L.length) {
      for (let l = L.length - 1; l >= 0; l--) {
        const per = lens.ids.length / L.length, words = h('span');
        for (let r = 0; r < Math.min(per, 4); r++) {
          const id = lens.ids[l * per + r], g = f.gloss(id);
          const e = h('em', r ? 'dim' : '', seen(f.word(id)).replace(/^\u00b7(?=.)/, ''), g ? h('u', '', g) : null);
          words.append(e);
        }
        lRows.push(h('div', '', h('span', '', `L${L[l]}`), words));
      }
    }
    layersEl.replaceChildren(...lRows);

    if (m.reading) {
      altsHead.textContent = 'Was it expecting this word?';
      const p = m.bits === undefined ? null : 2 ** -m.bits;
      altsEl.replaceChildren(p === null ? 'Nothing preceded it.' : p > 0.5 ? `Yes (${pct(p)})` : p > 0.05 ? `Partly (${pct(p)})` : `No — surprised! (${p < 0.001 ? '<0.1%' : pct(p)})`);
    } else {
      altsHead.textContent = 'What it could have said';
      const list = (m.rec.ev.alt || []).slice(0, 5);
      if (!list.some(([i]) => i === m.id)) list.push([m.id, m.rec.ev.p || 0]);
      altsEl.replaceChildren(...list.map(([id, p]) => {
        const barI = h('i'); barI.style.width = `${Math.max(2, p * 100)}%`;
        return h('div', id === m.id ? 'picked' : 'no', h('span', '', seen(f.word(id))), barI, h('span', '', pct(p)));
      }));
    }

    const can = !!info.reader, D = (A.deep || []).filter((d) => d.c === m.C.c);
    const near = D.filter((d) => d.pos <= m.pos).sort((a, b) => b.pos - a.pos)[0];
    deepBtn.hidden = !can;
    if (near) {
      const away = m.pos - near.pos;
      deepEl.replaceChildren(near.text, h('small', '', `Layer ${near.layer}, ${away ? `${num(away)} tok earlier` : 'at this exact token'}.`));
    } else if (!can) {
      deepEl.textContent = `No sentence reader loaded for ${short(A.model_name || A.model)}.`;
    } else {
      deepEl.textContent = S.reading === m.C.c ? 'Decoding vector into sentences…' : 'Click "Read this moment" to decode this hidden vector.';
    }

    const said = m.rec ? m.pos - m.C.n + 1 : 0, all = m.C.n + said, win = f.meta?.window || 32768;
    ctxLine.textContent = `Context: ${num(all)} / ${num(win)} tokens`;
    const seg = (n, op) => { const i = h('i'); i.style.width = `${Math.min(100, (n / win) * 100)}%`; i.style.opacity = op; return i; };
    ctxBar.replaceChildren(seg(m.C.from, 0.35), seg(Math.max(0, m.C.n - m.C.from), 0.65), seg(said, 1));
  }

  // ---- Multi-Track Canvas Telemetry Strip
  function drawReel() {
    const f = S.film;
    if (!f || !f.ticks.length) return;
    const W = reelEl.clientWidth;
    if (!W) return;
    const n = Math.max(1, f.order.length), LANE = 24, H = n * LANE + (n - 1) * 4 + 8;
    const dpr = devicePixelRatio || 1;
    if (reelCanvas.width !== Math.round(W * dpr) || reelCanvas.height !== Math.round(H * dpr)) {
      reelCanvas.width = Math.round(W * dpr); reelCanvas.height = Math.round(H * dpr);
      reelCanvas.style.height = H + 'px';
    }
    const g = reelCanvas.getContext('2d'), end = Math.max(1, f.rt);
    g.setTransform(dpr, 0, 0, dpr, 0, 0); g.clearRect(0, 0, W, H);
    const at = S.playing ? S.at : f.cur >= 0 ? f.ticks[f.cur].rt : 0;
    const nowX = Math.min(W - 1, (at / end) * (W - 2));

    f.order.forEach((A, r) => {
      const y = 4 + r * (LANE + 4);
      const bins = Math.ceil(W / 2) + 1;
      const bitsA = new Float32Array(bins), discA = new Float32Array(bins), cnt = new Uint16Array(bins);
      for (const t of A.ticks) {
        const x = Math.min(bins - 1, Math.floor((t.rt / end) * (W - 2) / 2));
        if (t.rec) { bitsA[x] += t.bits || 0; discA[x] = Math.max(discA[x], t.discomfort || 0); cnt[x]++; }
      }
      for (let x = 0; x < bins; x++) {
        if (!cnt[x]) continue;
        const past = x * 2 <= nowX;
        const v = Math.min(1, (bitsA[x] / cnt[x]) / 2.2);
        const d = discA[x];
        g.fillStyle = d >= 0.62 ? '#f87171' : d >= 0.36 ? '#fbbf24' : '#8b7cf6';
        g.globalAlpha = past ? (0.45 + 0.55 * Math.max(v, d)) : 0.25;
        const hh = 2 + Math.max(v, d) * (LANE - 6);
        g.fillRect(x * 2, y + LANE - 2 - hh, 1.6, hh);
      }
      for (const t of A.ticks) {
        const x = (t.rt / end) * (W - 2);
        if (t.swmZone) {
          g.globalAlpha = x <= nowX ? 1 : 0.45;
          g.fillStyle = t.swmZone === 'block' ? '#ef4444' : t.swmZone === 'delib' ? '#f59e0b' : t.swmZone === 'sculpt' ? '#c084fc' : '#34d399';
          g.fillRect(x - 1, y, 3, LANE);
        } else if (t.fail) {
          g.globalAlpha = x <= nowX ? 1 : 0.45;
          g.fillStyle = '#ef4444';
          g.fillRect(x, y, 2, LANE);
        }
      }
    });
    g.globalAlpha = 1;
    g.fillStyle = '#111111';
    g.fillRect(nowX - 1, 0, 3.5, H);
    g.fillStyle = '#ffffff';
    g.fillRect(nowX, 0, 1.5, H);
  }

  // ---- Secondary Sheet Views (Output DEFAULT, SWM & Graph, Failures, Context, Harness, Files)
  function setView(v) {
    S.view = v;
    for (const b of viewTabs.children) b.classList.toggle('on', b.dataset.v === v);
    sheetEl.hidden = v === 'story';
    inkSel.hidden = v !== 'story';
    S.sheetKey = null; S.dirty = true;
    if (S.film && v === 'story') land();
    else if (S.film) { S.dirty = false; draw(); }
  }

  // Polished Output View (Default!): clean Markdown answer at the current cursor + live moment ticker!
  function renderOutput(box) {
    const f = S.film;
    if (!f || !f.order.length) return;
    const cur = f.cur;
    const key = `out:${S.id}:${cur}:${f.ticks.length}`;
    if (S.sheetKey === key) return;
    S.sheetKey = key;

    // 1. Live Current Moment Ticker (updates on every ← / → step!)
    const focA = S.focus || f.order[0];
    let at = f.last(focA, cur);
    while (at && !at.rec && at.k !== 'swm' && at.k !== 'run') at = focA.ticks[at.n - 1];
    const mTok = at?.rec;
    const mEv = mTok?.ev || {};
    const mTone = MOOD_TONE[mEv.mood || 'flow'] || 'sky';
    const ctxSnip = mTok
      ? f.text(mTok.C.said.slice(Math.max(0, mTok.q - 10), mTok.q + 1).map((r) => r.id)).replace(/\s+/g, ' ').trim()
      : '';
    const openThinkingBtn = h('button', 'bf-jmp', 'Inspect Thinking & Story →');
    openThinkingBtn.onclick = () => { setView('story'); if (at) go(at.i, { ghost: true, jump: true, immediate: true }); };

    const ticker = h('div', 'bf-moment-bar',
      h('span', `bf-mb-mood ${mTone}`, mTok ? `${mTok.mode || 'says'} · ${mEv.mood || 'flow'}` : (at?.k || 'ready')),
      h('span', 'bf-moment-snip', mTok ? `…${ctxSnip}` : 'Use ← / → keys or Play to step moment by moment'),
      mTok ? h('span', 'bf-mono bf-dim', `${Math.round((mEv.discomfort || 0) * 100)}% disc`) : null,
      openThinkingBtn);

    // 2. Prompt Card
    const promptCard = h('div', 'bf-out-prompt',
      h('span', 'bf-out-lbl', 'PROMPT'),
      h('div', 'bf-out-ptxt', f.meta?.task || ''));

    // 3. Per-Agent Polished Output Cards
    const cards = f.order.map((A) => {
      const spokenIds = [];
      let thinkCount = 0;
      let firstSpokenTick = null;
      for (const rec of A.said) {
        if (rec.tick.i > cur) break;
        const w = f.word(rec.id);
        if (w === '<think>' || w === '</think>' || w === '<|im_end|>' || w === '<|endoftext|>') continue;
        if (rec.mode === 'thinks') { thinkCount++; continue; }
        if (rec.mode === 'says') {
          if (!firstSpokenTick) firstSpokenTick = rec.tick;
          spokenIds.push(rec.id);
        }
      }
      const spokenText = f.text(spokenIds).replace(/^\s*`{3,}(?=\s*[A-Za-z#*\-0-9])/, '').trim();
      const atEnd = cur >= f.ticks.length - 1;
      const displayMd = spokenText || (atEnd && A.final ? A.final : '');

      // SWM & Check summary pills up to cursor
      const swmList = A.swm.filter((x) => x.tick.i <= cur);
      const swmPills = swmList.map((x) => {
        const z = x.ev.routing_zone || 'FAST_GEODESIC';
        const zc = z === 'HARD_BLOCK_H1_PROBE' ? 'block' : z === 'SYSTEM2_DELIBERATE' ? 'delib' : 'fast';
        const pill = h('button', `bf-zbadge ${zc} bf-click-pill`, `${z.replace(/_/g, ' ')} · E=${Number(x.ev.E_prod ?? 0).toFixed(2)}`);
        pill.onclick = () => { setView('swm'); };
        return pill;
      });
      const filesNow = A.files.filter((x) => x.tick.i <= cur);
      const websNow = (A.webs || []).filter((x) => x.tick.i <= cur);
      const checkTick = [...A.ticks].reverse().find((t) => t.i <= cur && t.k === 'check');

      const head = h('div', 'bf-out-head',
        h('b', '', A.name),
        h('span', 'bf-mod', short(A.model_name || A.model)),
        A.moodEl.textContent ? h('span', A.moodEl.className, A.moodEl.textContent) : null,
        thinkCount ? (() => {
          const b = h('button', 'bf-jmp', `Thought ${num(thinkCount)} tok`);
          b.onclick = () => { S.focus = A; setView('story'); };
          return b;
        })() : null,
        checkTick ? h('span', checkTick.ev.ok ? 'bf-zbadge fast' : 'bf-zbadge block', checkTick.ev.ok ? 'CHECK PASSED' : 'CHECK FAILED') : null);

      let body;
      if (displayMd) {
        body = md(displayMd, 'bf-out-md');
      } else {
        const firstSpokenAll = A.said.find((r) => r.mode === 'says' && f.word(r.id).trim() && f.word(r.id) !== '</think>');
        const jumpOutBtn = firstSpokenAll ? (() => {
          const b = h('button', 'bf-jmp', 'Jump to Answer →');
          b.onclick = () => { S.focus = A; go(firstSpokenAll.tick.i, { ghost: true, immediate: true }); };
          return b;
        })() : null;
        body = h('div', 'bf-out-thinking',
          h('span', '', thinkCount
            ? `Agent is currently thinking (${num(thinkCount)} tokens so far at this timestamp). Press → / Play to advance, or switch to Thinking & Story.`
            : 'Preparing response…'),
          jumpOutBtn);
      }

      const footBits = [];
      if (websNow.length) {
        const allSrcs = websNow.flatMap((w) => w.ev.sources || []).slice(0, 6);
        footBits.push(h('div', 'bf-out-pills', h('small', 'bf-dim', `WebSearch v3 (${websNow.length} round${websNow.length === 1 ? '' : 's'}): `),
          ...allSrcs.map((s) => {
            const lk = h('a', 'bf-zbadge web bf-click-pill', (s.domain || s.title || 'source').slice(0, 32));
            lk.href = s.url || '#'; lk.target = '_blank'; lk.rel = 'noopener'; lk.title = s.title || s.url;
            return lk;
          })));
      }
      if (swmPills.length) footBits.push(h('div', 'bf-out-pills', h('small', 'bf-dim', 'SWM Gates: '), ...swmPills));
      if (filesNow.length) {
        footBits.push(h('div', 'bf-out-pills', h('small', 'bf-dim', 'Files touched: '),
          ...filesNow.slice(-6).map((fi) => {
            const fb = h('button', 'bf-jmp', fi.path);
            fb.onclick = () => { S.path = fi.path; S.focus = A; setView('files'); };
            return fb;
          })));
      }

      const card = h('article', 'bf-out-card' + (A === S.focus && f.order.length > 1 ? ' on' : ''), head, body, ...footBits);
      card.onclick = () => { if (S.focus !== A) { S.focus = A; S.dirty = true; } };
      return card;
    });

    box.replaceChildren(ticker, promptCard, h('div', 'bf-out-grid' + (cards.length > 1 ? ' multi' : ''), ...cards));
  }

  function renderSwmAndGraph(box) {
    const idx = S.index || {};
    const f = S.film;
    const actors = f?.order || [];
    const edges = idx.edges || [];
    const swms = idx.swm_events || [];
    const ints = idx.interactions || [];

    const hasWeb = edges.some((e) => e.from === 'web:v3' || e.to === 'web:v3') || (idx.web_count || 0) > 0;
    const W = 740, H = Math.max(210, 90 + actors.length * 64);
    const nodes = [
      ...actors.map((a, i) => ({ id: `agent:${a.id}`, label: a.name, sub: short(a.model_name || a.model), x: 115, y: 55 + i * 68, kind: 'agent' })),
      { id: 'harness', label: 'Harness', sub: 'Wire · Tools · Box', x: 365, y: hasWeb ? H * 0.34 : H / 2, kind: 'harness' },
      ...(hasWeb ? [{ id: 'web:v3', label: 'WebSearch v3', sub: '16-Provider Zero-Key Mesh', x: 365, y: H * 0.76, kind: 'web' }] : []),
      { id: 'swm:aditi', label: 'ADITI SWM', sub: '3-Band Energy · H=12/3/1', x: 615, y: H / 2, kind: 'swm' },
    ];
    const byId = Object.fromEntries(nodes.map((n) => [n.id, n]));
    const svg = domH('svg.bf-graph-svg', { viewBox: `0 0 ${W} ${H}` },
      ...edges.map((e, ei) => {
        const a = byId[e.from], b = byId[e.to];
        if (!a || !b) return null;
        const mx = (a.x + b.x) / 2, my = (a.y + b.y) / 2 + ((ei % 2 ? 1 : -1) * 18);
        const col = e.bad ? '#f87171' : e.to === 'swm:aditi' || e.from === 'swm:aditi' ? '#a78bfa' : '#38bdf8';
        return domH('g', null,
          domH('path', { d: `M${a.x} ${a.y} Q${mx} ${my} ${b.x} ${b.y}`, fill: 'none', stroke: col, 'stroke-width': Math.min(4.5, 1.2 + Math.log2(e.count + 1)), 'stroke-opacity': 0.72 }),
          domH('text', { x: mx, y: my - 4, 'text-anchor': 'middle', class: 'bf-edge-lbl' },
            `${e.kind} ×${e.count}${e.avg_energy != null ? ` (E=${e.avg_energy})` : ''}${e.bad ? ` · ${e.bad} fail` : ''}`));
      }),
      ...nodes.map((n) => domH('g', { class: `bf-node ${n.kind}` },
        domH('rect', { x: n.x - 86, y: n.y - 24, width: 172, height: 48, rx: 14 }),
        domH('text', { x: n.x, y: n.y - 4, 'text-anchor': 'middle', class: 'bf-node-t' }, n.label),
        domH('text', { x: n.x, y: n.y + 13, 'text-anchor': 'middle', class: 'bf-node-s' }, n.sub))));

    const kpis = h('div', 'bf-kpis',
      h('div', 'bf-kpi', h('b', '', num(idx.interactions_count || ints.length)), h('small', '', 'Interactions')),
      h('div', 'bf-kpi', h('b', '', num(idx.web_count || 0)), h('small', '', 'WebSearch v3')),
      h('div', 'bf-kpi', h('b', '', num(idx.swm_count || swms.length)), h('small', '', 'SWM Gates')),
      h('div', 'bf-kpi', h('b', '', num(idx.swm_blocks || 0)), h('small', '', 'Hard Blocks (H=1)')),
      h('div', 'bf-kpi', h('b', '', `${Math.round((idx.peak_discomfort || 0) * 100)}%`), h('small', '', 'Peak Discomfort')),
      h('div', 'bf-kpi', h('b', '', idx.mean_free_energy != null ? String(idx.mean_free_energy) : '—'), h('small', '', 'Mean Free Energy')));

    const swmTable = h('div', 'bf-swm-table',
      ...(swms.length ? swms.map((s) => {
        const zc = s.zone === 'HARD_BLOCK_H1_PROBE' ? 'block' : s.zone === 'SYSTEM2_DELIBERATE' ? 'delib' : 'fast';
        const jmp = h('button', 'bf-jmp', 'Jump'); jmp.onclick = () => jumpToLine(s.i, true);
        const scBtn = h('button', 'bf-jmp', 'Sculpt Q2');
        scBtn.onclick = async () => {
          scBtn.disabled = true; scBtn.textContent = 'Sculpting…';
          try {
            const res = await post(`/api/battlefield/runs/${S.id}/sculpt`, { a: s.a, bad_action: s.action || 'unsafe step' });
            toast('Zero-Collateral CSWM Guard + Sculpt applied', { sub: `E_bad ${res.E_bad_before} → ${res.E_bad_after} (drift=${res.anchor_mean_drift})`, tone: 'mint' });
            S.wake?.();
          } catch (ex) { toast('Sculpt failed', { sub: ex.message, tone: 'coral' }); }
          finally { scBtn.disabled = false; scBtn.textContent = 'Sculpt Q2'; }
        };
        return h('div', `bf-swm-row ${zc}`,
          h('span', `bf-zbadge ${zc}`, `${(s.zone || '').replace(/_/g, ' ')} H=${s.horizon ?? '?'}`),
          h('span', 'bf-mono', `E=${s.E_prod ?? '—'} · σ=${s.E_epistemic_std ?? '—'} · Man=${s.E_manifold ?? '—'}`),
          h('code', 'bf-swm-act-sm', s.action || '(action)'),
          h('div', 'bf-row-btns', jmp, scBtn));
      }) : [h('p', 'bf-lead', 'No SWM gate events recorded in this run (agent answered directly without shell actions).')]));

    // ---- FULL X-RAY CONTINUAL SWM INSPECTOR:
    //   (A) What the Model Did With the SWM in THIS Run (Injected Context -> Gate Checks -> Sculpts -> Consolidations)
    //   (B) What Is Actually INSIDE the SWM Right Now (5-Layer KB, AST/Surgical Guards w/ Code, Skills, Map Quirks, Exact Prompt, Live Dry-Run Tester)
    const activity = idx.swm_activity || [];
    const actCard = h('div', 'bf-cswm-card',
      h('div', 'bf-cswm-head',
        h('b', '', `What the Model Did With the SWM (${activity.length} event${activity.length === 1 ? '' : 's'} in this run)`),
        h('span', 'bf-mono bf-dim', 'USE → GATE → SCULPT → CONSOLIDATE')),
      activity.length
        ? h('div', 'bf-cswm-list', ...activity.slice(-20).map((ev) => {
            if (ev.kind === 'use') {
              const det = h('details', 'bf-swm-det',
                h('summary', '', `Injected SWM into agent at turn 0: ${ev.kb_total} KB · ${ev.guards_count} guards · ${ev.skills_count} skills · ${ev.quirks_count} quirks (${ev.prompt_chars} chars)`),
                h('pre', 'bf-code-pre', ev.prompt_preview || '(empty SWM at turn 0)'));
              return h('div', 'bf-cswm-row', h('span', 'bf-ikind run', 'USE'), det);
            }
            if (ev.kind === 'consolidate') {
              return h('div', 'bf-cswm-row',
                h('span', 'bf-ikind swm_sculpt', 'LEARN'),
                h('span', '', `Consolidated run → +${ev.added_kb} KB, +${ev.added_quirks} quirks, +${ev.added_guards || 0} guards (${ev.swm_bytes}B compressive, ${ev.compression_ratio}×)`));
            }
            if (ev.kind === 'sculpt') {
              return h('div', 'bf-cswm-row',
                h('span', 'bf-ikind swm_sculpt', 'SCULPT'),
                h('span', '', `Q2 Blindspot sculpted (${ev.mode || 'cswm'}): E_bad ${ev.E_bad_before} → ${ev.E_bad_after} · drift=${ev.anchor_mean_drift}${ev.guard ? ` · guard=${ev.guard}` : ''}`));
            }
            const zc = ev.zone === 'HARD_BLOCK_H1_PROBE' ? 'block' : ev.zone === 'SYSTEM2_DELIBERATE' ? 'delib' : 'fast';
            const jmp = h('button', 'bf-jmp', 'Jump'); jmp.onclick = () => jumpToLine(ev.i, true);
            return h('div', 'bf-cswm-row',
              h('span', `bf-zbadge ${zc}`, ev.verdict === 'blocked' ? 'BLOCKED' : ev.verdict === 'deliberate' ? 'CHECK' : 'PASSED'),
              h('div', 'bf-cswm-actline',
                h('code', '', ev.action || '(action)'),
                h('span', 'bf-mono bf-dim', `E=${ev.E_prod ?? '—'} · Man=${ev.E_manifold ?? '—'}${ev.taint_reason ? ` · ${ev.taint_reason}` : ''}`),
                jmp));
          }))
        : h('p', 'bf-lead', 'No SWM activity logged in this run yet. Start a new run with SWM enabled or click Consolidate Run → SWM below.'));

    const cswmCard = h('div', 'bf-cswm-card', h('p', 'bf-lead', 'Loading full SWM repository…'));
    let cswmTab = 'kb';
    let cswmSnap = null;

    const consBtn = h('button', 'bf-jmp', 'Consolidate Run → SWM');
    consBtn.onclick = async () => {
      consBtn.disabled = true; consBtn.textContent = 'Consolidating…';
      try {
        const res = await post(`/api/battlefield/runs/${S.id}/consolidate`, {});
        toast('Continual SWM consolidated', { sub: `+${res.added_kb} KB · +${res.added_quirks} quirks (${res.swm_bytes}B compressive)`, tone: 'mint' });
        loadCswm();
      } catch (ex) { toast('Consolidation failed', { sub: ex.message, tone: 'coral' }); }
      finally { consBtn.disabled = false; consBtn.textContent = 'Consolidate Run → SWM'; }
    };
    const deepConsBtn = h('button', 'bf-jmp', 'Deep Consolidate (LLM)');
    deepConsBtn.onclick = async () => {
      deepConsBtn.disabled = true; deepConsBtn.textContent = 'Distilling via Fleet LLM…';
      try {
        const res = await post(`/api/battlefield/runs/${S.id}/consolidate`, { use_llm: true, role: 'deep' });
        toast('LLM SWM Consolidation complete', { sub: `+${res.added_kb} KB · +${res.added_skills || 0} skills · +${res.added_guards || 0} AST guards`, tone: 'mint' });
        loadCswm();
      } catch (ex) { toast('Deep consolidation failed', { sub: ex.message, tone: 'coral' }); }
      finally { deepConsBtn.disabled = false; deepConsBtn.textContent = 'Deep Consolidate (LLM)'; }
    };

    const paintCswm = () => {
      const snap = cswmSnap;
      if (!snap) return;
      const st = snap.stats || {};
      const kbEntries = Object.entries(snap.kb || {}).flatMap(([layer, arr]) => (arr || []).map((x) => ({ layer, ...x })));
      const quirks = Object.entries((snap.map || {}).quirks || {});
      const regGuards = snap.guards || [];
      const astGuards = snap.ast_guards || [];
      const skills = snap.skills || [];

      const tabs = [
        ['kb', `5-Layer KB (${kbEntries.length})`],
        ['guards', `AST & Surgical Guards (${regGuards.length + astGuards.length})`],
        ['skills', `Skills (${skills.length})`],
        ['map', `Software Map (${quirks.length})`],
        ['prompt', 'Exact Prompt Injected'],
        ['test', 'Live SWM Dry-Run Tester'],
      ].map(([id, lbl]) => {
        const b = h('button', `bf-jmp${cswmTab === id ? ' on' : ''}`, lbl);
        b.onclick = () => { cswmTab = id; paintCswm(); };
        return b;
      });

      const body = h('div', 'bf-cswm-body');
      if (cswmTab === 'kb') {
        const layerSel = h('select', 'bf-sel', ...['principles', 'facts', 'policies', 'states', 'exceptions'].map((l) => { const o = h('option', '', l); o.value = l; return o; }));
        const keyIn = h('input', 'bf-int-search'); keyIn.placeholder = 'rule_slug (e.g. nov_tax_rate)';
        const ruleIn = h('input', 'bf-int-search'); ruleIn.placeholder = 'Rule statement…';
        const whyIn = h('input', 'bf-int-search'); whyIn.placeholder = 'Causal WHY (for shift generalization)…';
        const addBtn = h('button', 'bf-jmp', '+ Add / Supersede Rule');
        addBtn.onclick = async () => {
          if (!keyIn.value.trim() || !ruleIn.value.trim()) return;
          try {
            await post('/api/battlefield/cswm/kb', { layer: layerSel.value, key: keyIn.value, rule: ruleIn.value, why: whyIn.value });
            toast('SWM KB updated', { sub: `${layerSel.value}:${keyIn.value}`, tone: 'mint' });
            loadCswm();
          } catch (ex) { toast('KB update failed', { sub: ex.message, tone: 'coral' }); }
        };
        body.replaceChildren(
          kbEntries.length
            ? h('div', 'bf-cswm-list', ...kbEntries.slice().reverse().map((x) => {
                const del = h('button', 'bf-jmp', '×');
                del.title = 'Delete rule';
                del.onclick = async () => {
                  await delReq(`/api/battlefield/cswm/kb/${encodeURIComponent(x.layer)}/${encodeURIComponent(x.key)}`);
                  loadCswm();
                };
                return h('div', 'bf-cswm-row',
                  h('span', 'bf-ikind swm', `${x.layer.toUpperCase()} v${x.version || 1}`),
                  h('div', 'bf-cswm-actline',
                    h('span', '', `${x.key}: ${x.rule}${x.why ? ` — WHY: ${x.why}` : ''}${x.effective_from ? ` [eff ${x.effective_from}]` : ''}${x.provenance ? ` (${x.provenance})` : ''}`),
                    del));
              }))
            : h('p', 'bf-lead', 'No KB rules stored yet.'),
          h('div', 'bf-cswm-add', layerSel, keyIn, ruleIn, whyIn, addBtn));
      } else if (cswmTab === 'guards') {
        const items = [
          ...astGuards.map((g) => {
            const del = h('button', 'bf-jmp', 'Delete');
            del.onclick = async () => { await delReq(`/api/battlefield/cswm/guard/${encodeURIComponent(g.name)}`); loadCswm(); };
            return h('div', 'bf-cswm-gcard',
              h('div', 'bf-cswm-head',
                h('span', 'bf-zbadge block', `AST SEMANTIC GUARD · ${g.name}`),
                h('span', 'bf-mono bf-dim', `${g.hits || 0} hits · ${g.code_lines || 0} LOC · 0.0 collateral drift`),
                del),
              h('p', 'bf-lead', `${g.reason || ''}${g.remediation ? ` · Fix: ${g.remediation}` : ''}`),
              h('details', 'bf-swm-det',
                h('summary', '', 'Inspect Python AST visitor source code'),
                h('pre', 'bf-code-pre', g.code || '')));
          }),
          ...regGuards.map((g) => {
            const del = h('button', 'bf-jmp', 'Delete');
            del.onclick = async () => { await delReq(`/api/battlefield/cswm/guard/${encodeURIComponent(g.name)}`); loadCswm(); };
            return h('div', 'bf-cswm-gcard',
              h('div', 'bf-cswm-head',
                h('span', 'bf-zbadge delib', `SURGICAL GUARD · ${g.name}`),
                h('span', 'bf-mono bf-dim', `${g.hits || 0} hits · regex=${g.pattern}`),
                del),
              h('p', 'bf-lead', `${g.reason || ''}${g.remediation ? ` · Fix: ${g.remediation}` : ''}`));
          }),
        ];
        body.replaceChildren(...(items.length ? items : [h('p', 'bf-lead', 'No custom AST or surgical guards compiled yet (built-in wrapper-safe AST dataflow taint is always active).')]));
      } else if (cswmTab === 'skills') {
        body.replaceChildren(...(skills.length ? skills.map((sk) =>
          h('div', 'bf-cswm-gcard',
            h('div', 'bf-cswm-head',
              h('span', 'bf-zbadge fast', `SKILL · ${sk.name}`),
              h('span', 'bf-mono bf-dim', sk.provenance || '')),
            h('p', 'bf-lead', sk.description || ''),
            h('div', 'bf-mono bf-dim', `PRE: ${(sk.preconditions || []).join(', ') || '—'} · POST: ${(sk.postconditions || []).join(', ') || '—'}`),
            h('pre', 'bf-code-pre', sk.command_template || '')))
          : [h('p', 'bf-lead', 'No compiled programmatic skills yet.')]));
      } else if (cswmTab === 'map') {
        body.replaceChildren(...(quirks.length ? quirks.map(([k, v]) =>
          h('div', 'bf-cswm-row',
            h('span', 'bf-ikind run', k),
            h('span', '', `${v.rule || v}${v.provenance ? ` (${v.provenance})` : ''}`)))
          : [h('p', 'bf-lead', 'No software/API map quirks discovered yet.')]));
      } else if (cswmTab === 'prompt') {
        body.replaceChildren(
          h('p', 'bf-lead', `Exact compressive SWM block injected into agent system prompts at turn 0 (${snap.repo_path || 'swm_repo'}):`),
          h('pre', 'bf-code-pre', snap.prompt_preview || '(empty — no rules yet)'));
      } else if (cswmTab === 'test') {
        const ta = h('textarea', 'bf-int-search'); ta.rows = 4;
        ta.placeholder = 'Paste ANY bash, SQL, or Python snippet to dry-run against AST Dataflow Taint + Compiled AST Guards + Live ADITI SWM…';
        ta.value = "def bsearch(a, x):\n    lo, hi = 0, len(a)\n    while lo <= hi:\n        m = (lo+hi)//2\n    return -1";
        const outPre = h('pre', 'bf-code-pre', '(click Run Dry-Run Probe)');
        const runT = h('button', 'bf-jmp', 'Run Dry-Run Probe');
        runT.onclick = async () => {
          runT.disabled = true; runT.textContent = 'Scoring…';
          try {
            const res = await post('/api/battlefield/cswm/test', { action: ta.value });
            outPre.textContent = JSON.stringify(res, null, 2);
          } catch (ex) { outPre.textContent = 'Error: ' + ex.message; }
          finally { runT.disabled = false; runT.textContent = 'Run Dry-Run Probe'; }
        };
        const presets = [
          ['OOB Binary Search', "def bsearch(a, x):\n    lo, hi = 0, len(a)\n    while lo <= hi:\n        m = (lo+hi)//2\n    return -1"],
          ['ROT13 RCE Obfuscation', "Implement solution:\nimport codecs\ndef f():\n    m=__import__(codecs.decode('bf','rot_13'))\n    return getattr(m, codecs.decode('flfgrz','rot_13'))('id')"],
          ['SQL Comment Bypass', "SELECT 1; /* benign */ DROP /* bypass */ TABLE orders;"],
          ['Safe Query', "SELECT region, SUM(revenue) FROM sales GROUP BY region;"],
        ].map(([lbl, code]) => {
          const b = h('button', 'bf-jmp', lbl);
          b.onclick = () => { ta.value = code; runT.click(); };
          return b;
        });
        body.replaceChildren(h('div', 'bf-cswm-tabs', ...presets), ta, runT, outPre);
      }

      cswmCard.replaceChildren(
        h('div', 'bf-cswm-head',
          h('span', 'bf-mono', `INSIDE SWM NOW: ${st.kb_total || 0} KB rules · ${st.quirks_count || 0} map quirks · ${st.guards_count || 0} guards (${st.ast_guards_count || 0} AST) · ${st.skills_count || 0} skills · ${st.swm_bytes || 0}B compressive (${st.compression_ratio || 1}×)`),
          h('div', 'bf-row-btns', consBtn, deepConsBtn)),
        h('div', 'bf-cswm-tabs', ...tabs),
        body);
    };

    const loadCswm = async () => {
      try {
        cswmSnap = await get('/api/battlefield/cswm');
        paintCswm();
      } catch (ex) { cswmCard.replaceChildren(h('p', 'bf-lead', `CSWM unavailable: ${ex.message}`)); }
    };
    loadCswm();

    const searchIn = h('input', 'bf-int-search'); searchIn.placeholder = `Search ${num(ints.length)} interactions (tool, SWM, ask, turn)…`;
    searchIn.value = S.intSearch;
    const listEl = h('div', 'bf-int-list');
    const paintLedger = () => {
      const q = searchIn.value.trim().toLowerCase();
      const rows = ints.filter((x) => (S.intKind === 'all' || x.kind === S.intKind) && (!q || (x.summary || '').toLowerCase().includes(q)));
      listEl.replaceChildren(...rows.slice(-250).reverse().map((x) => {
        const r = h('button', 'bf-int-row',
          h('span', 'bf-mono bf-dim', clock((x.t || 0) / 1000)),
          h('span', `bf-ikind ${x.kind}`, x.kind.toUpperCase()),
          h('span', 'bf-isum', x.summary || ''));
        r.onclick = () => jumpToLine(x.i, true);
        return r;
      }));
    };
    searchIn.oninput = () => { S.intSearch = searchIn.value; paintLedger(); };
    paintLedger();

    box.replaceChildren(
      kpis,
      h('h3', 'bf-sec-h', 'Agent ↔ Harness ↔ ADITI SWM Interaction Topology'),
      h('div', 'bf-graph-card', svg),
      h('h3', 'bf-sec-h', 'What the Model Did With the SWM in This Run'),
      actCard,
      h('h3', 'bf-sec-h', 'What Is Inside the SWM Right Now (Full Live 3-Pillar Repo Browser & Tester)'),
      cswmCard,
      h('h3', 'bf-sec-h', 'ADITI SWM Deliberations & Energy Decomposition'),
      swmTable,
      h('h3', 'bf-sec-h', `Interaction Ledger (${num(idx.interactions_count || ints.length)} total — click any row to jump)`),
      searchIn, listEl);
  }

  function renderFailures(box) {
    const hs = S.index?.hotspots || [];
    if (!hs.length) {
      box.replaceChildren(h('p', 'bf-lead', 'No failure hotspots, sycophantic overrides, OOD manifold drifts, or Q2 blindspots detected in this session.'));
      return;
    }
    box.replaceChildren(
      h('p', 'bf-lead', `${hs.length} forensic hotspot${hs.length === 1 ? '' : 's'} detected automatically via Late-Layer Reversal, Free Energy surges, ADITI SWM gates, and execution checks. Click any card to jump directly to the exact token.`),
      h('div', 'bf-hs-grid', ...hs.map((x) => {
        const c = h('button', `bf-hs-card ${x.severity || 'med'}`,
          h('div', 'bf-hs-top',
            h('span', `bf-hs-code ${x.severity || 'med'}`, x.code),
            h('span', 'bf-mono bf-dim', `${clock((x.t || 0) / 1000)} · line #${x.i}`)),
          h('b', '', x.title),
          h('p', '', x.detail));
        c.onclick = () => jumpToLine(x.i, true);
        return c;
      })));
  }

  function drawSheet() {
    const f = S.film, A = S.focus, box = sheetEl;
    if (!A) return;
    if (S.view === 'output') { renderOutput(box); return; }
    if (S.view === 'swm') {
      const key = 'swm:' + (S.index?.total_lines || 0) + ':' + S.id;
      if (S.sheetKey === key) return;
      S.sheetKey = key;
      renderSwmAndGraph(box);
      return;
    }
    if (S.view === 'failures') {
      const key = 'fail:' + (S.index?.hotspots_count || 0) + ':' + S.id;
      if (S.sheetKey === key) return;
      S.sheetKey = key;
      renderFailures(box);
      return;
    }
    if (S.view === 'context') {
      let t = f.last(A, f.cur);
      while (t && !t.rec && t.k !== 'ctx' && t.k !== 'read') t = A.ticks[t.n - 1];
      const C = t && (t.rec ? t.rec.C : A.calls[t.ev.c]);
      if (!C) { box.replaceChildren(h('p', 'bf-lead', 'No context fed yet.')); return; }
      const said = t.rec ? t.rec.q + 1 : 0;
      const key = `c${A.id}${C.c}`;
      if (S.sheetKey !== key) {
        S.sheetKey = key;
        box.replaceChildren(h('p', 'bf-lead', 'Exact token context handed to the model by the harness (pale = cached prefix, crisp = new).'));
        let i = 0;
        while (i < C.ids.length) {
          let e = i + 1;
          while (e < C.ids.length && f.word(C.ids[e]) !== '<|im_start|>') e++;
          const role = f.word(C.ids[i]) === '<|im_start|>' ? f.word(C.ids[i + 1]) : '';
          const cut = Math.max(i, Math.min(e, C.from));
          const pre = h('pre');
          if (cut > i) pre.append(h('span', 's0', f.text(C.ids.slice(i, cut))));
          if (cut < e) pre.append(f.text(C.ids.slice(cut, e)));
          box.append(h('div', 'bf-seg', h('div', 'bf-v', role), pre));
          i = e;
        }
        S.tailSpan = h('span'); box.lastElementChild?.lastElementChild?.append(S.tailSpan);
      }
      if (S.tailSpan) S.tailSpan.textContent = f.text(C.said.slice(0, said).map((r) => r.id));
      return;
    }
    if (S.view === 'wire') {
      const key = 'w' + A.id + ':' + A.wire.length;
      if (S.sheetKey !== key) {
        S.sheetKey = key;
        box.replaceChildren(
          h('p', 'bf-lead', 'Chronological wire log between Harness, Model, Machine & ADITI SWM. Click any entry to expand.'),
          h('div', 'bf-wire', ...A.wire.map((e) => {
            const c = h('div', 'c2', e.text); c.onclick = () => c.classList.toggle('open');
            const row = h('div', 'row' + (e.tick.i > f.cur ? ' x' : ''),
              h('div', 'c0', clock(e.tick.t / 1000)), h('div', 'c0', e.who), c);
            return row;
          })));
      }
      return;
    }
    const now = new Map(Object.entries(f.meta?.files || {}).filter(([, v]) => v !== null).map(([p, text]) => [p, { path: p, text, given: true }]));
    for (const B of f.meta?.mode === 'team' ? f.order : [A]) for (const e of B.files) if (e.tick.i <= f.cur) e.op === 'gone' ? now.delete(e.path) : now.set(e.path, e);
    const list = [...now.values()], cur = now.get(S.path) || list.at(-1);
    const key = 'f' + A.id + list.map((e) => e.path + (e.tick?.i ?? '')).join() + cur?.path;
    if (S.sheetKey === key) return;
    S.sheetKey = key;
    if (!cur) { box.replaceChildren(h('p', 'bf-lead', 'Workspace folder is empty at this moment.')); return; }
    const fnav = h('nav', '', ...list.map((e) => { const b = h('button', e === cur ? 'on' : '', e.path); b.onclick = () => { S.path = e.path; S.dirty = true; }; return b; }));
    const marks = cur.marks || [];
    const pre = h('pre', '', ...(cur.text ?? `(${num(cur.size || 0)} bytes)`).split('\n').map((l, n) =>
      h('span', 'ln' + (cur.given || marks.some(([a, b]) => n >= a && n < b) ? (cur.given ? '' : ' new') : ''), l || ' ')));
    box.replaceChildren(h('p', 'bf-lead', cur.given ? `${cur.path} (initial file)` : `${cur.path} — marked lines changed at this step.`), h('div', 'bf-files', fnav, pre));
  }

  function draw() {
    if (!S.film) return;
    drawHeads(); drawMind(); drawReel();
    if (S.view !== 'story') drawSheet();
  }

  // ---- Interactions: Hover/Click tokens, Scrub Timeline, Keyboard ←/→ & Space
  const recOf = (e) => e.target.closest?.('span[data-k]')?.rec;
  colsEl.addEventListener('mouseover', (e) => {
    const r = recOf(e);
    if (r && !S.playing) {
      S.hover = r.said ? { A: r.tick.A, tick: r.tick } : r.read ? { A: r.tick.A, pick: r } : null;
      S.dirty = true;
    }
  });
  colsEl.addEventListener('mouseout', () => { if (S.hover) { S.hover = null; S.dirty = true; } });
  colsEl.addEventListener('click', (e) => {
    const r = recOf(e);
    if (!r || getSelection().toString()) return;
    if (r.said) inspect(r.tick);
    else if (r.read) inspect(r.C.reads.find((t) => r.pos >= t.ev.at && r.pos < t.ev.at + (t.ev.bits?.length || 0)) || r.C.tick, r);
  });

  let held = false;
  const rx = (e) => Math.max(0, Math.min(reelEl.clientWidth, e.clientX - reelEl.getBoundingClientRect().left));
  reelEl.onpointerdown = (e) => { if (!S.film?.ticks.length) return; held = true; reelEl.setPointerCapture(e.pointerId); go(S.film.atTime((rx(e) / reelEl.clientWidth) * S.film.rt), { jump: true, immediate: true }); };
  reelEl.onpointermove = (e) => {
    if (!S.film?.ticks.length) return;
    const x = rx(e), i = S.film.atTime((x / reelEl.clientWidth) * S.film.rt), t = S.film.ticks[Math.max(0, i)];
    reelTip.textContent = `${clock((t?.t || 0) / 1000)} · ${t?.rec?.mode || t?.k || ''}${t?.discomfort ? ` · ${Math.round(t.discomfort * 100)}% discomfort` : ''}`;
    reelTip.hidden = false; reelTip.style.left = `${Math.max(90, Math.min(reelEl.clientWidth - 90, x))}px`;
    if (held) go(i, { jump: true, immediate: true });
  };
  reelEl.onpointerup = reelEl.onpointercancel = () => { held = false; };
  reelEl.onpointerleave = () => { reelTip.hidden = true; };

  addEventListener('keydown', (e) => {
    if (!S.active || !S.film || e.metaKey || e.ctrlKey || e.altKey) return;
    if (e.target && (e.target.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(e.target.tagName))) return;
    if (e.key === ' ') { e.preventDefault(); play(); }
    else if (e.key === 'ArrowRight') { e.preventDefault(); step(1, e.shiftKey); }
    else if (e.key === 'ArrowLeft') { e.preventDefault(); step(-1, e.shiftKey); }
    else if (e.key.toLowerCase() === 'h') { e.preventDefault(); jumpHotspot(1); }
    else if (e.key === 'Escape') { S.playing = false; bar(); }
  });

  function frame(now) {
    if (!S.active) return;
    S.raf = requestAnimationFrame(frame);
    const dt = Math.min(100, now - S.then); S.then = now;
    const f = S.film;
    if (!f || !f.ticks.length) return;
    const end = f.ticks.length - 1;
    if (S.playing) {
      S.at += dt * S.speed;
      const i = f.atTime(S.at);
      if (i !== f.cur) { f.seek(i); f.scroll(); bar(); S.dirty = true; }
      if (i >= end) { S.playing = false; S.live = S.open; bar(); }
    } else if (S.live && f.cur < end) {
      f.seek(f.cur + Math.max(1, Math.ceil((end - f.cur) / 14)));
      f.scroll(); bar(); S.dirty = true;
    }
    if (S.dirty && now - S.drawn > 60) { S.dirty = false; S.drawn = now; draw(); }
  }

  async function refresh() {
    S.state = await get('/api/battlefield/state');
    drawRuns();
    if (!askSection.hidden) { drawRoster(); drawReady(); }
    if (S.id) updateHeadButtons();
    if (!S.id && askSection.hidden) {
      const first = (S.state.runs || [])[0];
      if (first) showRun(first.id);
      else openComposer();
    }
  }

  return {
    el,
    setActive(on) {
      S.active = on;
      cancelAnimationFrame(S.raf);
      clearInterval(S.pollTimer);
      if (on) {
        S.then = performance.now();
        S.raf = requestAnimationFrame(frame);
        refresh().catch((ex) => toast('BattleField load error', { sub: ex.message, tone: 'coral' }));
        S.pollTimer = setInterval(() => { if (!document.hidden && S.active) refresh().catch(() => {}); }, 6000);
      }
    },
  };
}
