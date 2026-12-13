// Nirmana: the workshop.
// Two focused modes:
//   1. Models — GPU vessels + direct Context/Remove/Try controls at the top, unified + Load a model
//      (supporting 1 big TP=2 27B swap or packing many small models), saved task-specific Model
//      Combinations, and multi-box fleet linking.
//   2. MakeYourWorkFlow — playful visual multi-agent canvas to pick models, wire Agent 1 -> Agent 2
//      with typed comms & feedback loops, press Play, and steer with live human feedback.

import { h, icon, setText, clear, autogrow, append } from './dom.js';
const fill = (el, ...kids) => append(clear(el), kids);
import { get, post, del, api } from './api.js';
import { subscribe } from './store.js';
import { fmtNum, fmtDur, truncate } from './format.js';
import { renderInto } from './md.js';
import { toast } from './notify.js';
import { createMakeYourWorkflow } from './workflow.js';
import { createFanFavourites } from './favorites.js';

const HUES = ['lilac', 'sky', 'mint', 'sun', 'coral', 'rose'];
const CTX_STEPS = [2048, 4096, 8192, 12288, 16384, 24576, 32768, 49152, 65536, 98304, 131072];
const STATUS = { ready: 'ready', starting: 'warming up', pending: 'waiting its turn', downloading: 'downloading', failed: 'failed', demo: 'demo' };
const gb = (x) => `${Number(x || 0).toFixed(x >= 10 ? 0 : 1)} GB`;
const tok = (n) => (n >= 1024 ? `${Math.round(n / 1024)}k` : String(n));
const snap = (v, max) => { let best = CTX_STEPS[0]; for (const c of CTX_STEPS) if (c <= max && Math.abs(c - v) <= Math.abs(best - v)) best = c; return best; };
const hueOf = (role, i) => ({ deep: 'lilac', reader: 'sky' }[role] || HUES[(i + 2) % HUES.length]);
const shortHf = (hf) => String(hf || '').split('/').pop();

export function createNirmana() {
  let pane = 'models', active = false, timer = 0, forge = null, combosData = null;
  let pendingFleet = null, pendingCombo = null;
  const el = h('section.view.nirmana');

  // ---------- header (3 clean tabs: Models | MakeYourWorkFlow | Fan Favourites) ----------
  const PANES = [['models', 'Models'], ['workflow', 'MakeYourWorkFlow'], ['favorites', 'Fan Favourites']];
  const segBtns = PANES.map(([p, lbl]) => h('button', { 'aria-pressed': String(p === pane), onclick: () => setPane(p) }, lbl));
  const head = h('header.nm-head', null,
    h('div.nm-title', null,
      h('h1', null, 'Nirmana'),
      h('p', null, 'Shape your GPUs into any model combo — one big 27B or a swarm of smaller models — wire playful workflows, or pick Fan Favourites.')),
    h('div.seg.nm-seg', { role: 'tablist' }, segBtns));

  const modelsEl = h('div.nm-pane.nm-models');
  const wfEl = h('div.nm-pane.nm-wf', { hidden: true });
  const favEl = h('div.nm-pane.nm-fav', { hidden: true });
  el.append(h('div.nm-scroll.scroll', null, head, modelsEl, wfEl, favEl));

  function setPane(p) {
    pane = p;
    segBtns.forEach((b, i) => b.setAttribute('aria-pressed', String(PANES[i][0] === p)));
    modelsEl.hidden = p !== 'models';
    wfEl.hidden = p !== 'workflow';
    favEl.hidden = p !== 'favorites';
    if (p === 'workflow') wfApi.show();
    if (p === 'favorites') favApi.show();
  }

  // =====================================================================================  MODELS (TOP-FOCUSED)
  const fleetBar = h('div.nm-fleet-bar');
  const vesselsEl = h('div.nm-vessels');
  const gridEl = h('div.nm-grid');
  const byEl = h('p.nm-by');
  const defaultEl = h('div.nm-default');
  const combosGrid = h('div.nm-combos-grid');
  const remoteEl = h('div.nm-remote');

  // ---------- linking boxes (multi-Kaggle fleet) ----------
  const linkIn = h('input.input.mono', { placeholder: 'https://....trycloudflare.com/#token=...  (link printed by the other box)' });
  const linkBtn = h('button.btn.brand.sm', { onclick: () => addBox() }, 'Link this box');
  const addForm = h('div.nm-addbox', { hidden: true }, linkIn, linkBtn);
  const cellEl = h('div.nm-joincell', { hidden: true });
  linkIn.addEventListener('keydown', (e) => { if (e.key === 'Enter') addBox(); });
  async function addBox() {
    const link = linkIn.value.trim();
    if (!link) return linkIn.focus();
    linkBtn.disabled = true; setText(linkBtn, 'Linking...');
    try {
      const b = await post('/api/boxes', { link });
      toast('Box linked', { sub: `${b.label}: ${(b.models || []).length} model(s) added.`, tone: 'mint', timeout: 7000 });
      linkIn.value = ''; addForm.hidden = true; refresh();
    } catch (e) { toast('Could not link the box', { sub: e.message, tone: 'coral', timeout: 9000 }); }
    linkBtn.disabled = false; setText(linkBtn, 'Link this box');
  }
  let cellKind = 'colab', cellStyle = 'short', cellLabel = '', cellRole = 'auto', inviteData = null;
  async function showCell(kind = cellKind, style = cellStyle) {
    cellKind = kind; cellStyle = style;
    const me = (location.origin || '').replace(/\/$/, '');
    try {
      const qs = new URLSearchParams({
        origin: me,
        kind,
        ...(cellLabel ? { label: cellLabel } : {}),
        ...(cellRole && cellRole !== 'auto' ? { role: cellRole } : {}),
      });
      inviteData = await get('/api/boxes/invite?' + qs.toString());
    } catch (e) {
      toast('Could not build join cell', { sub: e.message, tone: 'coral' });
      return;
    }
    const code = style === 'short' ? inviteData.one_liner : inviteData.cell;
    const labelIn = h('input.input.sm', {
      placeholder: `Node label (default: ${inviteData.next_label || 'Colab-T4-2'})`,
      value: cellLabel,
      onchange: () => { cellLabel = labelIn.value.trim(); showCell(cellKind, cellStyle); },
    });
    const roleSel = h('select.input.sm', {
      'aria-label': 'Worker role',
      onchange: () => { cellRole = roleSel.value; showCell(cellKind, cellStyle); },
    }, [
      ['auto', `Auto role (${inviteData.next_role || 'reader'})`],
      ['reader', 'reader (parallel fast/coder seat)'],
      ['deep', 'deep (extra heavy reasoning seat)'],
      ['m3', 'm3 (dedicated 3rd specialist)'],
      ['m4', 'm4 (dedicated 4th specialist)'],
    ].map(([v, t]) => h('option', { value: v, selected: v === cellRole }, t)));
    fill(cellEl,
      h('div.nm-cell-top', null,
        h('div.seg', null, ['colab', 'kaggle'].map((k) => h('button', { 'aria-pressed': String(k === kind), onclick: () => showCell(k, style) }, k === 'colab' ? 'Colab T4' : 'Kaggle'))),
        h('div.seg', null, [['short', '3-line (fast)'], ['full', 'Full cell']].map(([s, t]) => h('button', { 'aria-pressed': String(s === style), onclick: () => showCell(kind, s) }, t))),
        h('button.btn.brand.sm', { onclick: async () => {
          try { await navigator.clipboard.writeText(code); toast('Worker cell copied', { sub: `Paste into Colab Account #${inviteData.box_number || 2} and press Run.`, tone: 'mint' }); }
          catch { toast('Select the text and copy it', { tone: 'sun' }); }
        } }, icon('layers', 14), 'Copy 3-line cell'),
        kind === 'colab' && inviteData.colab_url ? h('a.btn.sm', { href: inviteData.colab_url, target: '_blank', rel: 'noopener' }, 'Open Worker in Colab ↗') : null,
        h('button.btn.ghost.sm', { onclick: async () => {
          if (!confirm('Rotate the worker join key? Existing boxes stay linked; old cells stop working.')) return;
          try { await post('/api/boxes/invite/rotate?origin=' + encodeURIComponent(me)); toast('Join key rotated', { tone: 'mint' }); showCell(kind, style); }
          catch (e) { toast('Could not rotate', { sub: e.message, tone: 'coral' }); }
        } }, 'Rotate key')),
      h('div.nm-cell-opts', null, labelIn, roleSel),
      h('p.micro', null, `Scoped worker token (branch: ${inviteData.branch}) · Auto-assigned ${inviteData.next_label} as role "${inviteData.next_role}" · Zero Colab secret popups.`),
      h('pre.mono.nm-cellcode', null, code));
    cellEl.hidden = false;
  }

  const topBarActions = h('div.nm-sec-actions', null,
    h('button.btn.brand.sm', { onclick: () => openLoad() }, icon('plus', 14), 'Load a model'),
    h('button.btn.sm', { onclick: () => openSaveCombo() }, icon('layers', 14), 'Save combo'));

  const boxSec = h('section.nm-sec', null,
    fleetBar,
    h('div.nm-sec-h', null,
      h('div.nm-sec-hl', null, h('h2', null, 'The box & active models'), byEl),
      topBarActions),
    vesselsEl,
    gridEl,
    defaultEl);

  const combosSec = h('section.nm-sec', null,
    h('div.nm-sec-h', null,
      h('div.nm-sec-hl', null, h('h2', null, 'Fleet defaults & task-specific model combinations'),
        h('p.nm-by', null, 'Auto-tuned defaults for your total pooled GPUs (1×, 2×, 3×, 4×+ Colab T4 or Kaggle) plus your saved task stacks.')),
      h('div.nm-sec-actions', null,
        h('button.btn.sm', { onclick: () => openSaveCombo() }, icon('plus', 14), 'Save current as combo'))),
    combosGrid);

  const remoteSec = h('section.nm-sec', null,
    h('div.nm-sec-h', null, h('h2', null, 'Pooled Colab & Kaggle boxes'),
      h('div.nm-sec-actions', null,
        h('button.btn.brand.sm', { onclick: () => { if (cellEl.hidden) showCell('colab'); else cellEl.hidden = true; } }, icon('plus', 14), 'Add Colab T4 account'),
        h('button.btn.sm', { onclick: () => { addForm.hidden = !addForm.hidden; if (!addForm.hidden) linkIn.focus(); } }, 'Link box by URL'))),
    cellEl, addForm,
    h('p.nm-by', null, "Pool 2, 3, or 4+ Google Colab T4 accounts (or Kaggle boxes) into one Sabha — models load-balance and fail over automatically."), remoteEl);

  subscribe('box', (ev) => {
    const d = ev.data || {}, b = d.box || {};
    if (d.what === 'down') toast(`Box down: ${b.label}`, { sub: 'Its models are skipped until it answers again.', tone: 'coral', timeout: 12000 });
    else if (d.what === 'up') toast(`Box back: ${b.label}`, { tone: 'mint' });
    else if (d.what === 'linked' || d.what === 'moved') toast(d.what === 'moved' ? `New link for ${b.label}` : `Box joined: ${b.label}`, { sub: b.base, tone: 'mint' });
    if (active) refresh();
  });

  // Put pooled remote boxes right near the top under Box 1 so all connected Colab/Kaggle GPUs are visible immediately!
  modelsEl.append(boxSec, remoteSec, combosSec);

  const cards = new Map();

  async function refresh() {
    try { forge = await get('/api/nirmana/forge'); }
    catch (e) { if (!forge) clear(vesselsEl).append(h('div.empty-note', null, e.message)); return; }
    paintFleetBar();
    paintVessels();
    paintGrid();
    wfApi.models(forge);
    if (!dflt) loadDefault(); else paintDefault();
    if (!combosData) loadCombos(); else paintCombos();
  }

  function paintFleetBar() {
    const fl = forge && forge.fleet;
    if (!fl) { clear(fleetBar); return; }
    const nodes = fl.nodes || [];
    const nodeChips = nodes.map((n, idx) => {
      const gCount = (n.gpus || []).length;
      const gVram = Math.round((n.gpus || []).reduce((a, g) => a + Number(g.mem_mb || 0), 0) / 1024);
      return h('span.nm-fleet-node', { class: (n.up ? 'up' : 'down') + ` hue-${hueOf(idx === 0 ? 'deep' : 'reader', idx)}` },
        h('span.nm-dot'),
        h('b', null, n.label || n.id),
        h('span.mono', null, gCount ? ` · ${gCount}× GPU (${gVram} GB)` : ' · coordinator'));
    });
    fill(fleetBar,
      h('div.nm-fleet-card.card', null,
        h('div.nm-fleet-top', null,
          h('div.nm-fleet-info', null,
            h('span.nm-fleet-eyebrow', null, fl.boxes_up > 1 ? `MULTI-BOX FLEET · ${fl.boxes_up} BOXES POOLED` : 'COMPUTE INVENTORY'),
            h('h3.nm-fleet-headline', null, fl.headline || `${fl.total_gpus} GPUs · ${fl.total_vram_gb} GB VRAM`),
            h('p.nm-fleet-tip', null, fl.scaling_tip || '')),
          h('div.nm-fleet-actions', null,
            h('button.btn.brand.sm', {
              onclick: () => {
                showCell('colab', 'short');
                remoteSec.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
              },
            }, icon('plus', 14), `+ Add Colab T4 (#${fl.next_box_number || 2})`))),
        nodeChips.length ? h('div.nm-fleet-nodes', null, nodeChips) : null));
  }

  // ---------- default setup strip ----------
  let dflt = null;
  async function loadDefault() {
    try { dflt = await get('/api/nirmana/default'); paintDefault(); } catch { /* ignore */ }
  }
  function paintDefault() {
    if (!dflt || !forge) return;
    const nowSig = (forge.servers || []).map((x) => `${x.role}=${x.hf || ''}`).sort().join('|');
    const wantSig = (dflt.servers || []).map((x) => `${x.role}=${x.hf || ''}`).sort().join('|');
    const same = !!nowSig && nowSig === wantSig;
    const btn = h('button.btn.sm' + (same ? '' : '.brand'), {
      disabled: same || !(forge.servers || []).length,
      onclick: async () => {
        btn.disabled = true;
        try {
          dflt = await api('POST', '/api/nirmana/default');
          toast('Default saved', { sub: dflt.in_github ? 'Every new box starts with this setup (synced to GitHub).' : (dflt.error || 'Saved on this box.'), tone: dflt.error ? 'sun' : 'mint', timeout: 7000 });
          paintDefault();
        } catch (e) { toast('Not saved', { sub: e.message, tone: 'coral' }); btn.disabled = false; }
      },
    }, same ? 'This is the default' : 'Make this setup the default');
    clear(defaultEl).append(
      h('div.nm-default-text', null,
        h('span.micro', null, 'new boxes start with'),
        h('div.nm-default-list', null, (dflt.servers || []).map((x) => h('span.nm-default-chip', null, h('b', null, x.role), ' ', x.label || shortHf(x.hf)))),
        h('span.nm-default-src', null, dflt.mine ? `your default${dflt.source ? ' · ' + dflt.source : ''}` : "Sabha's default")),
      btn);
  }

  // ---------- Task-Specific Model Combinations ----------
  async function loadCombos() {
    try { combosData = await get('/api/nirmana/combos'); paintCombos(); } catch { /* ignore */ }
  }

  function comboSig(servers) {
    return (servers || []).map((x) => `${x.role}=${x.hf}@${(x.gpus || []).join(',')}`).sort().join('|');
  }

  function normHf(hf) { return String(hf || '').trim().toLowerCase(); }

  function fleetPresetState(fp) {
    const assigns = fp.assignments || [];
    const total = assigns.length;
    const isPending = !!(pendingFleet && pendingFleet.id === fp.id);
    if (!forge || !total) {
      return isPending ? { kind: 'applying', ready: 0, total, details: [] } : { kind: 'idle', ready: 0, total, details: [] };
    }
    const byBox = new Map();
    byBox.set('local', forge.servers || []);
    for (const rb of (forge.remote || [])) {
      if (rb && rb.id) byBox.set(rb.id, rb.servers || []);
    }
    let matched = 0, ready = 0, failed = 0, busy = 0;
    const details = [];
    for (const a of assigns) {
      const srvs = byBox.get(a.box_id) || [];
      const hit = srvs.find((s) => s.role === a.role && normHf(s.hf) === normHf(a.hf))
        || srvs.find((s) => normHf(s.hf) === normHf(a.hf));
      if (!hit) {
        details.push({ box: a.box_label || a.box_id, role: a.role, status: isPending ? 'switching' : 'missing', detail: '' });
        continue;
      }
      matched++;
      const st = String(hit.status || 'starting').toLowerCase();
      if (st === 'ready' || st === 'demo') ready++;
      else if (st === 'failed' || st === 'down') failed++;
      else busy++;
      details.push({ box: a.box_label || a.box_id, role: a.role, status: st, detail: hit.detail || '' });
    }
    // Check that no box has an extra/different count than expected for this preset
    const expectedCounts = new Map();
    for (const a of assigns) expectedCounts.set(a.box_id, (expectedCounts.get(a.box_id) || 0) + 1);
    const exactMatch = matched === total && [...expectedCounts.entries()].every(([bid, cnt]) => (byBox.get(bid) || []).length === cnt);

    if (exactMatch) {
      if (isPending) pendingFleet = null;
      if (ready === total) return { kind: 'ready', ready, total, details };
      if (failed > 0 && busy === 0) return { kind: 'failed', ready, total, details };
      return { kind: 'progress', ready, total, details };
    }
    if (isPending) {
      if (Date.now() - pendingFleet.startedAt > 45000) pendingFleet = null;
      else return { kind: 'applying', ready, total, details };
    }
    return { kind: 'idle', ready, total, details };
  }

  function paintCombos() {
    clear(combosGrid);
    const fl = forge && forge.fleet;
    const fleetPresets = (fl && fl.presets) || [];
    const multiBox = fl && fl.boxes_up >= 2;
    const liveSig = forge ? comboSig(forge.servers) : '';
    const localServers = (forge && forge.servers) || [];

    // 1. Multi-box pooled Fleet Default Options (automatically shown whenever 2+ boxes are pooled!)
    if (multiBox && fleetPresets.length) {
      for (const fp of fleetPresets) {
        const st = fleetPresetState(fp);
        const inFlight = st.kind === 'applying' || st.kind === 'progress';
        const isReady = st.kind === 'ready';
        const btnLabel = st.kind === 'applying'
          ? `Applying to ${fp.boxes_used} boxes…`
          : st.kind === 'progress'
            ? `In progress (${st.ready}/${st.total} ready)`
            : isReady
              ? `Active across ${fp.boxes_used} boxes`
              : `Apply across ${fp.boxes_used} boxes`;
        const applyBtn = h('button.btn.sm' + (inFlight ? '.nm-btn-prog' : isReady ? '' : '.brand'), {
          disabled: inFlight || isReady,
          onclick: async () => {
            pendingFleet = { id: fp.id, title: fp.title, startedAt: Date.now() };
            paintCombos();
            try {
              const r = await post('/api/nirmana/fleet/apply', { preset_id: fp.id });
              const errTxt = (r.errors && r.errors.length) ? ` (${r.errors.length} box issue)` : '';
              toast(`Fleet switching: ${r.applied}${errTxt}`, { body: r.note, tone: errTxt ? 'sun' : 'mint', timeout: 8000 });
              await refresh();
            } catch (e) {
              pendingFleet = null;
              toast('Fleet switch failed', { body: e.message, tone: 'bad' });
              paintCombos();
            }
          },
        }, inFlight ? h('span.nm-dot.pulsing') : null, btnLabel);

        const statusLine = inFlight
          ? h('div.nm-combo-status.in-progress', null,
              h('div.nm-combo-status-row', null,
                h('span.nm-dot.pulsing'),
                h('span', null, st.kind === 'applying'
                  ? `Dispatching ${fp.title} across ${fp.boxes_used} boxes…`
                  : `Loading & warming up across ${fp.boxes_used} boxes · ${st.ready}/${st.total} ready`)),
              h('div.nm-prog', null, h('span', { style: { width: `${Math.max(12, Math.round((st.ready / Math.max(1, st.total)) * 100))}%` } })),
              h('div.nm-combo-perbox.mono', null, st.details.map((d) =>
                h('span.nm-perbox-pill', { class: `st-${d.status}` }, `${d.box}: ${d.status}`))))
          : isReady
            ? h('div.nm-combo-status.is-ready', null,
                h('span.nm-dot'),
                h('span', null, `Running across all ${fp.boxes_used} boxes (${st.ready}/${st.total} ready)`))
            : null;

        combosGrid.append(h('div.nm-combo-card.card.nm-fleet-preset' + (inFlight ? '.in-progress' : isReady ? '.on.is-ready' : ''), null,
          h('div.nm-combo-h', null,
            h('div.nm-combo-t', null,
              h('b', null, fp.title),
              h('span.nm-combo-tag.fleet', null, fp.badge || `${fp.total_gpus} GPUs`)),
            h('div.nm-combo-act', null, applyBtn)),
          statusLine,
          fp.why ? h('p.nm-combo-why', null, fp.why) : null,
          h('div.nm-combo-slots', null, (fp.assignments || []).map((a, idx) =>
            h('span.nm-default-chip', { class: `hue-${hueOf(a.role, idx)}` },
              h('b', null, `${a.box_label} · ${a.role}`), ' ', a.label || shortHf(a.hf),
              a.ctx ? h('span.mono', { style: 'opacity:.65' }, ` · ${tok(a.ctx)}`) : null)))));
      }
    }

    if (!combosData) return;

    const makeCard = (item, isSaved) => {
      const servers = item.servers || [];
      const activeCombo = !!liveSig && comboSig(servers) === liveSig;
      const isPending = !!(pendingCombo && pendingCombo.id === item.id && (Date.now() - pendingCombo.startedAt < 45000));
      if (activeCombo && isPending) pendingCombo = null;
      const readyN = activeCombo ? localServers.filter((s) => s.status === 'ready' || s.status === 'demo').length : 0;
      const localInProgress = isPending || (activeCombo && localServers.some((s) => s.status !== 'ready' && s.status !== 'demo' && s.status !== 'failed'));
      const localReady = activeCombo && !localInProgress;

      const btnTxt = isPending
        ? 'Applying…'
        : localInProgress
          ? `In progress (${readyN}/${localServers.length})`
          : localReady
            ? 'Active now'
            : 'Use combo';
      const applyBtn = h('button.btn.sm' + (localInProgress ? '.nm-btn-prog' : localReady ? '' : '.brand'), {
        disabled: localReady || localInProgress,
        onclick: async () => {
          pendingCombo = { id: item.id, startedAt: Date.now() };
          paintCombos();
          try {
            const payload = isSaved ? { combo_id: item.id } : { builtin_id: item.id };
            const r = await post('/api/nirmana/combos/apply', payload);
            toast(`Switching to ${r.applied}`, { body: r.note, tone: 'mint', timeout: 7000 });
            await refresh();
          } catch (e) {
            pendingCombo = null;
            toast('Switch failed', { body: e.message, tone: 'bad' });
            paintCombos();
          }
        },
      }, localInProgress ? h('span.nm-dot.pulsing') : null, btnTxt);

      const delBtn = isSaved ? h('button.btn.ghost.icon.sm', {
        title: 'Delete saved combination',
        onclick: async () => {
          if (!confirm(`Delete saved combo "${item.name}"?`)) return;
          try { await del('/api/nirmana/combos/' + item.id); toast('Combo removed', { body: item.name }); await loadCombos(); }
          catch (e) { toast('Could not delete', { body: e.message, tone: 'bad' }); }
        },
      }, icon('trash', 13)) : null;

      const localStatus = localInProgress
        ? h('div.nm-combo-status.in-progress', null,
            h('div.nm-combo-status-row', null,
              h('span.nm-dot.pulsing'),
              h('span', null, isPending ? 'Switching local box layout…' : `Starting models (${readyN}/${localServers.length} ready)…`)),
            h('div.nm-prog', null, h('span', { style: { width: `${Math.max(15, Math.round((readyN / Math.max(1, localServers.length)) * 100))}%` } })))
        : null;

      return h('div.nm-combo-card.card' + (localInProgress ? '.in-progress' : localReady ? '.on.is-ready' : ''), null,
        h('div.nm-combo-h', null,
          h('div.nm-combo-t', null,
            h('b', null, isSaved ? item.name : item.title),
            h('span.nm-combo-tag', { class: isSaved ? 'mine' : '' }, isSaved ? (item.task || 'Saved') : (multiBox ? 'Local box' : 'Ready'))),
          h('div.nm-combo-act', null, applyBtn, delBtn)),
        localStatus,
        (isSaved ? item.note : item.why) ? h('p.nm-combo-why', null, isSaved ? item.note : item.why) : null,
        h('div.nm-combo-slots', null, servers.map((s, idx) =>
          h('span.nm-default-chip', { class: `hue-${hueOf(s.role, idx)}` },
            h('b', null, `GPU ${(s.gpus || []).join('+')}`), ' ', s.label || shortHf(s.hf),
            s.ctx ? h('span.mono', { style: 'opacity:.65' }, ` · ${tok(s.ctx)}`) : null))));
    };

    const saved = combosData.saved || [];
    const builtin = combosData.builtin || [];
    for (const c of saved) combosGrid.append(makeCard(c, true));
    for (const p of builtin) combosGrid.append(makeCard(p, false));

    // When on a single 1x T4 box, show a clear scaling preview card so users know what +1/+2/+3 Colab T4 unlocks
    if (fl && fl.total_gpus === 1) {
      combosGrid.append(h('div.nm-combo-card.card.nm-scale-card', null,
        h('div.nm-combo-h', null,
          h('div.nm-combo-t', null,
            h('b', null, 'Unlock Multi-Colab Scaling (2×–4× T4)'),
            h('span.nm-combo-tag.fleet', null, '30 – 60 GB Pool')),
          h('div.nm-combo-act', null,
            h('button.btn.brand.sm', {
              onclick: () => {
                showCell('colab', 'short');
                remoteSec.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
              },
            }, icon('plus', 14), 'Add 2nd Colab T4'))),
        h('p.nm-combo-why', null, 'Attach a 2nd, 3rd, or 4th Colab T4 account in 10 seconds to unlock Dual 9B Balanced, Dual 14B (Architect + Coder), Triple 9B High-Throughput, or Quad 9B Fleet with automatic failover.')));
    }
  }

  function openSaveCombo() {
    const servers = (forge && forge.servers) || [];
    if (!servers.length) return toast('No models loaded', { body: 'Load at least one model first, then save it as a combo.', tone: 'sun' });
    const tasks = (combosData && combosData.tasks) || ['General', 'Coding', 'Deep Research', 'Multi-Agent Play', 'Fast Swarm', 'Paper Council', 'Custom'];
    const nameIn = h('input.input', { placeholder: 'e.g. Fast Coding Duo, Deep Paper 27B, 4x Agent Swarm…' });
    const taskSel = h('select.input', null, tasks.map((t) => h('option', { value: t }, t)));
    const noteIn = h('input.input', { placeholder: 'Optional note (when to use this combo)' });
    const close = () => { modal.classList.add('closing'); setTimeout(() => modal.remove(), 180); };
    const saveBtn = h('button.btn.brand', {
      onclick: async () => {
        const name = nameIn.value.trim();
        if (!name) { nameIn.focus(); return; }
        saveBtn.disabled = true;
        try {
          const r = await post('/api/nirmana/combos', { name, task: taskSel.value, note: noteIn.value.trim() });
          toast('Combo saved!', { body: r.in_github ? `"${name}" saved locally & synced to GitHub.` : `"${name}" saved on this box.`, tone: 'mint' });
          close();
          await loadCombos();
        } catch (e) { toast('Could not save combo', { body: e.message, tone: 'bad' }); saveBtn.disabled = false; }
      },
    }, 'Save combination');

    const modal = h('div.nm-sheet', { onclick: (e) => { if (e.target === modal) close(); } },
      h('div.nm-sheet-card.card.nm-combo-modal', { role: 'dialog', 'aria-label': 'Save model combination' },
        h('div.nm-sheet-h', null,
          h('div', null, h('h2', null, 'Save model combination'), h('p', null, 'Store this GPU layout for a specific task so you can switch back in one click anytime.')),
          h('button.btn.ghost.icon', { onclick: close }, icon('x', 18))),
        h('div.nm-combo-preview', null, servers.map((s) =>
          h('span.nm-default-chip', null, h('b', null, `${s.role} · GPU ${(s.gpus || []).join('+')}`), ' ', s.label || shortHf(s.hf), ` (${tok(s.ctx || 16384)})`))),
        h('label.nm-field', null, h('span.micro', null, 'Combo name'), nameIn),
        h('label.nm-field', null, h('span.micro', null, 'Task type'), taskSel),
        h('label.nm-field', null, h('span.micro', null, 'Note (optional)'), noteIn),
        h('div.nm-pd-go', null, h('button.btn.ghost', { onclick: close }, 'Cancel'), saveBtn)));
    document.body.append(modal);
    requestAnimationFrame(() => nameIn.focus());
  }

  function loop() { clearTimeout(timer); if (!active) return; refresh().finally(() => { timer = setTimeout(loop, document.hidden ? 9000 : 3000); }); }

  function paintVessels() {
    setText(byEl, forge.by ? forge.by.replace(/^Nirmana: /, 'Last change: ') : '');
    clear(vesselsEl);
    if (!forge.gpus.length) vesselsEl.append(h('div.empty-note', null, 'No GPU on this box. Models need a GPU session (Kaggle: GPU T4 x2).'));
    else drawVessels(vesselsEl, forge);
    paintRemote();
  }

  function paintRemote() {
    const boxes = forge.remote || [];
    clear(remoteEl);
    if (!boxes.length) remoteEl.append(h('div.empty-note', null, 'No other box yet. Start a new box (3-line worker cell) or add one by link.'));
    boxes.forEach((b, bi) => {
      const gpuTxt = b.gpus.length ? `${b.gpus.length}× ${b.gpus[0].name.replace(/NVIDIA |Tesla |-SXM4/g, '')}` : '';
      const total = b.gpus.reduce((a, g) => a + g.mem_mb, 0) / 1024;
      const rows = b.servers.map((s) => {
        const lv = s.live || {};
        const use = b.uses.find((u) => u.port === s.port);
        return h('div.nm-rrow', null,
          h('span.nm-dot', { class: `st-${s.status}` }),
          h('b', null, s.label || shortHf(s.hf)),
          h('span.nm-chip', null, `GPU ${(s.gpus || []).join('+')}`),
          h('span.micro', null, s.status === 'ready'
            ? `KV ${lv.kv_pct ?? 0}% · ${lv.running ?? 0} running · ${lv.gen_tps ?? 0} tok/s`
            : `${s.status}${s.detail ? ' · ' + String(s.detail).slice(0, 80) : ''}`),
          h('span.micro.nm-ruse', null, use ? `here: ${use.name}` : 'not used here'));
      });
      const vs = h('div.nm-vessels');
      if (b.ok && b.gpus.length) drawVessels(vs, b);
      const state = b.ok ? 'up' : (b.state === 'down' ? 'down' : 'no answer');
      remoteEl.append(h('div.nm-rbox.card', { class: `bx-${state.replace(' ', '-')}` },
        h('div.nm-v-top', null,
          h('span.nm-v-name', null, b.label || `Box ${bi + 2}${gpuTxt ? ' · ' + gpuTxt : ''}`),
          h('span.nm-rstate', null, h('span.nm-dot'), state),
          h('span.nm-v-chip.mono', null, b.ok ? `${total.toFixed(0)} GB` : b.error || 'unreachable'),
          b.id ? h('button.btn.ghost.sm', { onclick: async () => {
            try { const r = await post(`/api/boxes/${b.id}/update`, { hub: true }); toast(`Updated ${b.label || b.host}`, { sub: `${r.before || ''} -> ${r.after || ''}`, tone: 'mint' }); }
            catch (e) { toast('Update failed', { sub: e.message, tone: 'coral' }); }
          } }, 'Update') : null,
          b.id ? h('button.btn.sm', { onclick: async () => {
            if (!confirm(`Unlink ${b.label || b.host}?`)) return;
            try { await del('/api/boxes/' + b.id); refresh(); } catch (e) { toast('Not removed', { sub: e.message, tone: 'coral' }); }
          } }, 'Unlink') : null),
        h('p.micro.mono.nm-rhost', null, b.host + (b.via === 'joined' ? ' · joined by itself' : '')),
        vs, h('div.nm-rrows', null, rows.length ? rows : h('div.empty-note', null, b.ok ? 'No models on this box yet.' : 'This box does not answer.'))));
    });
  }

  function drawVessels(into, f) {
    for (const g of f.gpus) {
      const totalGb = g.mem_mb / 1024;
      const usedGb = (g.mem_used_mb || 0) / 1024;
      const on = f.servers.map((s, i) => [s, i]).filter(([s]) => (s.gpus || []).includes(g.index));
      const bands = on.map(([s, i]) => {
        const share = Number(s.util || 0);
        const w = Math.min(s.weights_gib / (s.tp || 1) / totalGb, share);
        return h('div.nm-band', { class: `hue-${hueOf(s.role, i)} st-${s.status}`, style: { flexGrow: String(Math.max(share, 0.04)) }, title: `${s.label}: ${Math.round(share * 100)}% of GPU ${g.index}` },
          h('div.nm-band-w', { style: { height: `${Math.round((w / Math.max(share, 0.01)) * 100)}%` } }),
          h('span.nm-band-l', null, `${s.label} (${s.role})`));
      });
      const free = Math.max(0.92 - (g.share || 0), 0);
      if (free > 0.05) bands.push(h('div.nm-band.free', { style: { flexGrow: String(free) } }, h('span.nm-band-l', null, 'free')));
      into.append(h('div.nm-vessel.card', null,
        h('div.nm-v-top', null,
          h('span.nm-v-name', null, `GPU ${g.index}`),
          h('span.nm-v-chip.mono', null, g.name.replace(/NVIDIA |Tesla /g, ''))),
        h('div.nm-v-glass', null, h('div.nm-v-stack', null, bands),
          h('div.nm-v-level', { style: { bottom: `${Math.min(usedGb / totalGb, 1) * 100}%` }, title: 'memory in use right now' })),
        h('div.nm-v-foot.mono', null,
          h('span', null, `${usedGb.toFixed(1)} / ${totalGb.toFixed(0)} GB`),
          h('span', null, g.util_pct != null ? `${Math.round(g.util_pct)}% busy` : ''),
          g.temp_c != null ? h('span', null, `${Math.round(g.temp_c)}°C`) : null)));
    }
  }

  // ---------- Active model cards directly in top section (direct Context + Remove + Try) ----------
  function paintGrid() {
    const seen = new Set();
    forge.servers.forEach((s, i) => {
      seen.add(s.role);
      let c = cards.get(s.role);
      if (!c || c.hf !== s.hf) { if (c) c.el.remove(); c = instrument(s, i); cards.set(s.role, c); }
      c.update(s, i);
    });
    for (const [role, c] of cards) if (!seen.has(role)) { c.el.remove(); cards.delete(role); }
    for (const s of forge.servers) gridEl.appendChild(cards.get(s.role).el);
    if (!forge.servers.length) {
      if (!gridEl.querySelector('.nm-load-tile')) gridEl.appendChild(loadTile);
    } else if (loadTile.parentNode) {
      loadTile.remove();
    }
  }

  const loadTile = h('button.nm-card.nm-load-tile', { onclick: () => openLoad() },
    h('span.nm-plus', null, icon('plus', 26, 1.4)), h('span.nm-load-t', null, 'Load your first model'),
    h('span.nm-load-s', null, 'Pick a 27B across both GPUs, dual 9B, or pack multiple small models'));

  function instrument(s0) {
    const orb = h('span.nm-orb');
    const name = h('div.nm-name');
    const hf = h('a.nm-hf.mono', { target: '_blank', rel: 'noopener' });
    const chips = h('div.nm-chips');
    const state = h('div.nm-state');
    const ctxVal = h('span.nm-ctx-v.mono');
    const range = h('input.nm-range', { type: 'range', min: '0', max: String(CTX_STEPS.length - 1), step: '1', 'aria-label': 'Context window' });
    const useBar = h('span.nm-use-fill');
    const useTxt = h('span.nm-use-t');
    const applyBtn = h('button.btn.brand.sm', { hidden: true, onclick: () => applyCtx() }, 'Apply');
    const revertBtn = h('button.btn.ghost.sm', { hidden: true, onclick: () => { pending = null; paintCtx(); } }, 'Keep');
    const ctxNote = h('div.nm-ctx-note');
    const tps = h('span.nm-m-v.mono');
    const run = h('span.nm-m-v.mono');
    const wait = h('span.nm-m-v.mono');
    const rmBtn = h('button.btn.ghost.sm.nm-rm', { onclick: () => askRemove() }, icon('trash', 14), 'Remove');
    const tryBtn = h('button.btn.ghost.sm', { onclick: () => toggleTry() }, icon('send', 14), 'Try');
    const swapBtn = h('button.btn.ghost.sm', { onclick: () => openLoad(s.gpus) }, icon('layers', 13), 'Swap');
    const tryBox = h('div.nm-try', { hidden: true });
    let s = s0, pending = null, confirmT = 0, tryApi = null;

    const el = h('article.nm-card.card.nm-card-compact', null,
      h('div.nm-card-h', null, orb, h('div.nm-id', null, name, hf), chips),
      h('div.nm-card-topctrl', null, state, h('div.nm-actions', null, tryBtn, swapBtn, rmBtn)),
      h('div.nm-ctx', null,
        h('div.nm-row', null, h('span.micro', null, 'context window'), ctxVal),
        range,
        h('div.nm-use', { title: 'KV cache in use right now' }, useBar),
        h('div.nm-row', null, useTxt, h('span.nm-ctx-act', null, revertBtn, applyBtn)),
        ctxNote),
      h('div.nm-metrics.nm-metrics-sm', null,
        h('div.nm-m', null, h('span.micro', null, 'tok / s'), tps),
        h('div.nm-m', null, h('span.micro', null, 'running'), run),
        h('div.nm-m', null, h('span.micro', null, 'waiting'), wait)),
      tryBox);

    range.addEventListener('input', () => {
      const max = s.ctx_fit || s.max_ctx;
      const v = snap(CTX_STEPS[+range.value], max);
      range.value = String(CTX_STEPS.indexOf(v));
      pending = v === s.ctx ? null : v;
      paintCtx();
    });

    function paintCtx() {
      const max = s.ctx_fit || s.max_ctx || 32768;
      const v = pending || s.ctx;
      range.max = String(Math.max(CTX_STEPS.filter((c) => c <= max).length - 1, 0));
      range.value = String(CTX_STEPS.indexOf(snap(v, max)));
      range.style.setProperty('--p', `${(+range.value / Math.max(+range.max, 1)) * 100}%`);
      setText(ctxVal, `${v.toLocaleString('en-US')} tokens`);
      applyBtn.hidden = revertBtn.hidden = !pending;
      setText(ctxNote, pending ? `Apply restarts ${s.label} at ${tok(pending)} context (~5 min on T4). Max fit: ${tok(max)}.`
        : `Fits up to ${tok(max)} tokens on GPU ${s.gpus.join('+')}.`);
    }

    async function applyCtx() {
      applyBtn.disabled = true;
      try { const r = await post(`/api/nirmana/models/${s.role}/ctx`, { ctx: pending }); toast('Context updated', { body: r.note }); pending = null; refresh(); }
      catch (e) { toast('Not applied', { body: e.message, tone: 'bad' }); } finally { applyBtn.disabled = false; }
    }

    function askRemove() {
      if (!rmBtn.classList.contains('armed')) {
        rmBtn.classList.add('armed'); rmBtn.lastChild.textContent = 'Confirm?';
        clearTimeout(confirmT); confirmT = setTimeout(() => { rmBtn.classList.remove('armed'); rmBtn.lastChild.textContent = 'Remove'; }, 3500);
        return;
      }
      clearTimeout(confirmT);
      rmBtn.disabled = true;
      del(`/api/nirmana/models/${s.role}`).then((r) => { toast(`${s.label} removed`, { body: r.note }); el.classList.add('leaving'); setTimeout(refresh, 300); })
        .catch((e) => { toast('Not removed', { body: e.message, tone: 'bad' }); rmBtn.disabled = false; });
    }

    function toggleTry() {
      if (!tryApi) { tryApi = tryPanel(() => s); tryBox.append(tryApi.el); }
      tryBox.hidden = !tryBox.hidden;
      if (!tryBox.hidden) tryApi.focus();
    }

    function update(next, i) {
      s = next;
      el.className = `nm-card card nm-card-compact hue-${hueOf(s.role, i)} st-${s.status}`;
      setText(name, s.label);
      hf.textContent = s.hf; hf.href = `https://huggingface.co/${s.hf}`;
      clear(chips).append(h('span.nm-chip', null, s.role), h('span.nm-chip', null, `GPU ${s.gpus.join('+')}`), h('span.nm-chip', null, gb(s.weights_gib)));
      const ready = s.status === 'ready' || s.status === 'demo';
      const el_s = !ready && s.secs ? s.secs : 0;
      const exp = Number(s.expect_s || 600);
      fill(state, h('span.nm-dot'), h('span', null, STATUS[s.status] || s.status),
        el_s ? h('span.nm-elapsed.mono', null, `${fmtDur(el_s, true)} / ~${Math.round(exp / 60)}m`) : null,
        el_s && s.status !== 'failed' ? h('span.nm-prog', null, h('span', { style: { width: `${Math.min(el_s / exp, 0.96) * 100}%` } })) : null,
        !ready && s.detail ? h('span.nm-detail.mono', null, truncate(s.detail, 120)) : null);
      if (!pending) paintCtx();
      const L = s.live || {};
      useBar.style.width = `${Math.min(L.kv_pct || 0, 100)}%`;
      setText(useTxt, ready ? (L.kv_pct != null ? `KV cache: ${(L.kv_pct || 0).toFixed(L.kv_pct < 10 ? 1 : 0)}%` : 'KV cache: idle') : 'starting…');
      setText(tps, L.gen_tps ? L.gen_tps.toFixed(0) : '0');
      setText(run, String(L.running || 0));
      setText(wait, String(L.waiting || 0));
      tryBtn.disabled = !s.model_id;
    }
    return { el, hf: s0.hf, update };
  }

  // ---------- try: one streamed prompt ----------
  const tries = new Map();
  function tryPanel(getS) {
    const ta = h('textarea.input.nm-try-in', { rows: 2, placeholder: 'Test this model directly… (Enter to send)' });
    const out = h('div.nm-try-out.md');
    const think = h('details.nm-think', { hidden: true }, h('summary', null, 'thinking'), h('div.nm-think-t'));
    const stats = h('div.nm-try-stats.mono');
    const go = h('button.btn.brand.sm', { onclick: () => send() }, 'Send');
    let buf = '', tb = '', raf = 0, tid = null;
    autogrow(ta, 140);
    ta.addEventListener('keydown', (e) => { if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); send(); } });
    async function send() {
      const p = ta.value.trim();
      if (!p || tid) return;
      buf = ''; tb = ''; clear(out); think.hidden = true; setText(stats, 'sending…'); go.disabled = true;
      try { const r = await post('/api/nirmana/try', { model_id: getS().model_id, prompt: p, max_tokens: 700 }); tid = r.try_id; tries.set(tid, apiObj); }
      catch (e) { setText(stats, e.message); go.disabled = false; }
    }
    const apiObj = {
      el: h('div', null, h('div.nm-try-row', null, ta, go), think, out, stats),
      focus: () => ta.focus(),
      piece(d) {
        if (d.text) buf += d.text;
        if (d.thinking) { tb += d.thinking; think.hidden = false; }
        if (d.done) {
          tries.delete(tid); tid = null; go.disabled = false;
          setText(stats, d.error ? `stopped: ${d.error}` : `TTFT ${fmtNum(d.ttft_ms)} ms · ${d.tps} tok/s · ${fmtNum(d.tokens)} tok · ${(d.ms / 1000).toFixed(1)} s`);
        } else if (!/tok\/s/.test(stats.textContent)) setText(stats, 'streaming…');
        if (!raf) raf = requestAnimationFrame(() => { raf = 0; renderInto(out, buf); setText(think.lastChild, tb); });
      },
    };
    return apiObj;
  }

  // ---------- unified Load / Swap / Pack sheet ----------
  let sheet = null;
  function openLoad(presetGpus = null) {
    if (sheet) return;
    let catalog = [], pick = null, gpusSel = [], ctx = 16384, filter = 'all', planT = 0, planSeq = 0, searchT = 0;
    const q = h('input.input', { placeholder: 'Search Hugging Face, or paste any owner/name or huggingface.co link', 'aria-label': 'Find a model' });
    const filterBar = h('div.nm-filters');
    const list = h('div.nm-pick-list.scroll');
    const detail = h('div.nm-pick-detail');
    const close = () => { sheet.classList.add('closing'); setTimeout(() => { sheet && sheet.remove(); sheet = null; }, 180); };
    sheet = h('div.nm-sheet', { onclick: (e) => { if (e.target === sheet) close(); } },
      h('div.nm-sheet-card.card', { role: 'dialog', 'aria-label': 'Load a model' },
        h('div.nm-sheet-h', null,
          h('div', null, h('h2', null, 'Load or swap a model'),
            h('p', null, 'Pack multiple small models on one GPU, swap a single GPU, or span 1 big 27B across both GPUs in one click.')),
          h('button.btn.ghost.icon', { 'aria-label': 'Close', onclick: close }, icon('x', 18))),
        h('div.nm-sheet-top', null, q, filterBar),
        h('div.nm-sheet-body', null, list, detail)));
    addEventListener('keydown', function esc(e) { if (e.key === 'Escape' && sheet) { close(); removeEventListener('keydown', esc); } });
    document.body.append(sheet);
    requestAnimationFrame(() => q.focus());

    const freeGpu = () => {
      if (presetGpus && presetGpus.length) return [...presetGpus];
      const g = (forge && forge.gpus) || [];
      const f = [...g].sort((a, b) => b.free_share - a.free_share)[0];
      return f ? [f.index] : [];
    };
    gpusSel = freeGpu();

    function paintFilters() {
      clear(filterBar);
      for (const [fid, flbl] of [['all', 'All'], ['small', 'Small / Multi-pack'], ['mid', '9B – 14B'], ['big', 'Big 27B+']]) {
        filterBar.append(h('button.btn.sm' + (filter === fid ? '.brand' : '.ghost'), {
          onclick: () => { filter = fid; paintFilters(); paintList(catalog, true); },
        }, flbl));
      }
    }
    paintFilters();

    get('/api/catalog').then((d) => { catalog = d.models || []; paintList(catalog, true); })
      .catch((e) => list.append(h('div.empty-note', null, e.message)));

    q.addEventListener('input', () => {
      clearTimeout(searchT);
      const v = q.value.trim();
      if (!v) { paintList(catalog, true); return; }
      searchT = setTimeout(async () => {
        const m = v.match(/(?:huggingface\.co|hf\.co)\/([\w.-]+\/[\w.-]+)/);
        const query = m ? m[1] : v;
        clear(list).append(h('div.empty-note', null, 'Searching Hugging Face…'));
        try {
          const r = await get('/api/catalog/search?q=' + encodeURIComponent(query));
          paintList(r.models || [], false);
          if (m || /^[\w.-]+\/[\w.-]+$/.test(query)) { if (r.models && r.models[0]) choose(r.models[0]); }
        } catch (e) { clear(list).append(h('div.empty-note', null, e.message)); }
      }, 350);
    });

    function paintList(ms, curated) {
      clear(list);
      let shown = ms;
      if (curated && filter !== 'all') {
        shown = ms.filter((m) => {
          const w = Number(m.weights_gib || 0);
          if (filter === 'small') return w <= 9.0 && /0\.8B|2B|4B|E2B/i.test(m.label || m.hf);
          if (filter === 'mid') return /9B|12B|14B/i.test(m.label || m.hf);
          if (filter === 'big') return w >= 15 || /20B|24B|26B|27B|30B|31B|35B|70B|120B|122B/i.test(m.label || m.hf);
          return true;
        });
      }
      if (curated) list.append(h('div.micro.nm-list-h', null, 'curated for this hardware'));
      if (!shown.length) list.append(h('div.empty-note', null, 'Nothing found. Try another query or paste owner/name.'));
      for (const m of shown) {
        const fit = (m.solo && m.solo.fits) || 'no';
        const tpTag = m.solo && m.solo.tp > 1 ? ` · ${m.solo.tp} GPUs` : '';
        list.append(h('button.nm-pick', { class: `fit-${fit}` + (pick && pick.hf === m.hf ? ' on' : ''), onclick: () => choose(m) },
          h('span.nm-pick-n', null, m.label),
          h('span.nm-pick-s.mono', null, `${gb(m.weights_gib)}${tpTag}${m.gated ? ' · gated' : ''}`),
          h('span.nm-pick-fit', null, { yes: 'fits', tight: 'tight', no: 'too big' }[fit])));
      }
    }

    function choose(m) {
      pick = m;
      // Auto-select multi-GPU layout when a big model like 27B needs TP=2!
      if (!presetGpus && m.solo && Array.isArray(m.solo.gpus) && m.solo.gpus.length > 1) {
        gpusSel = [...m.solo.gpus];
      } else if (!presetGpus && m.solo && m.solo.tp === 1 && gpusSel.length > 1) {
        gpusSel = freeGpu();
      }
      for (const b of list.children) b.classList && b.classList.toggle('on', b.firstChild && b.firstChild.textContent === m.label);
      paintDetail(null);
      plan();
    }

    function plan() {
      clearTimeout(planT);
      planT = setTimeout(async () => {
        const seq = ++planSeq;
        try {
          const p = await post('/api/nirmana/plan', { hf: pick.hf, gpus: gpusSel, ctx });
          if (seq === planSeq) paintDetail(p);
        } catch (e) { if (seq === planSeq) paintDetail({ fits: 'no', why: e.message }); }
      }, 140);
    }

    async function doLoad(replaceGpu) {
      try {
        const res = await post('/api/nirmana/load', { hf: pick.hf, gpus: gpusSel, ctx, replace_gpu: replaceGpu });
        const reb = (res.rebalanced && res.rebalanced.length) ? ` (auto-rebalanced ${res.rebalanced.join(', ')})` : '';
        toast(`${pick.label} loading as ${res.role}${reb}`, { body: res.note, tone: 'mint', timeout: 7000 });
        close();
        refresh();
      } catch (e) { toast('Not loaded', { body: e.message, tone: 'bad' }); }
    }

    function paintDetail(p) {
      clear(detail);
      if (!pick) {
        detail.append(h('div.nm-pick-empty', null,
          h('span.nm-plus', null, icon('layers', 28, 1.3)),
          'Pick a model on the left — 27B auto-spans both T4s, small models auto-pack together — or paste any Hugging Face repo above.'));
        return;
      }
      const g = (forge && forge.gpus) || [];
      const gpuBtns = g.map((x) => h('button.nm-gpu', {
        'aria-pressed': String(gpusSel.includes(x.index)),
        onclick: () => {
          gpusSel = gpusSel.includes(x.index) ? gpusSel.filter((i) => i !== x.index) : [...gpusSel, x.index].sort();
          if (!gpusSel.length) gpusSel = [x.index];
          paintDetail(p); plan();
        },
      }, h('b', null, `GPU ${x.index}`), h('span', null, `${Math.round(x.free_share * 100)}% free`)));

      const fit = (p && p.fits) || 'wait';
      const canReplace = p && p.fits_replace && p.fits_replace !== 'no' && (p.replace_roles || []).length > 0;
      const cap = (p && (fit !== 'no' ? p.ctx_fit : p.replace_ctx_fit)) || pick.max_ctx || 32768;
      ctx = Math.min(ctx, cap) || 2048;
      const r = h('input.nm-range', { type: 'range', min: '0', max: String(Math.max(CTX_STEPS.filter((c) => c <= cap).length - 1, 0)), step: '1', value: String(CTX_STEPS.indexOf(snap(ctx, cap))) });
      const rv = h('span.nm-ctx-v.mono', null, `${snap(ctx, cap).toLocaleString('en-US')} tokens`);
      r.style.setProperty('--p', `${(+r.value / Math.max(+r.max, 1)) * 100}%`);
      r.addEventListener('input', () => { ctx = CTX_STEPS[+r.value]; setText(rv, `${ctx.toLocaleString('en-US')} tokens`); r.style.setProperty('--p', `${(+r.value / Math.max(+r.max, 1)) * 100}%`); });
      r.addEventListener('change', () => plan());

      const gated = pick.gated && !(forge && forge.hf_token);
      const repNames = ((p && p.replace_roles) || []).map((x) => x.label).join(' + ');
      const rebList = (p && p.rebalance) || [];
      const effFit = fit !== 'no' ? fit : (canReplace ? p.fits_replace : 'no');
      const verdictHeadline = fit !== 'no'
        ? (rebList.length ? 'Packs alongside (auto-rebalance)' : { yes: 'Fits alongside', tight: 'Fits tightly', wait: 'Checking…' }[fit])
        : (canReplace ? `Ready to swap in (replaces ${repNames})` : 'Does not fit on selected GPU(s)');
      const verdictBody = !p ? '' : (fit !== 'no'
        ? `${p.why}${p.ctx_fit ? `. Max context: ${tok(p.ctx_fit)}.` : ''}`
        : (canReplace
          ? `${p.replace_why}${p.replace_ctx_fit ? `. Max context: ${tok(p.replace_ctx_fit)}.` : ''}${gpusSel.length > 1 ? ' Spans both GPUs (TP=2).' : ''}`
          : p.why));

      const btns = [];
      if (fit !== 'no' && fit !== 'wait') {
        const b = h('button.btn.brand', { onclick: async () => { b.disabled = true; await doLoad(false); b.disabled = false; } },
          icon('down', 15), rebList.length ? 'Pack alongside' : 'Load alongside');
        btns.push(b);
      }
      if (canReplace) {
        const b = h('button.btn' + (fit === 'no' ? '.brand' : '.ghost'), {
          onclick: async () => { b.disabled = true; await doLoad(true); b.disabled = false; },
        }, icon('zap', 14), `Swap in (replace ${repNames})`);
        btns.push(b);
      }
      if (!btns.length) {
        btns.push(h('button.btn.brand', { disabled: true }, 'Does not fit'));
      }

      fill(detail,
        h('div.nm-pd-h', null, h('h3', null, pick.label), h('a.mono', { href: `https://huggingface.co/${pick.hf}`, target: '_blank', rel: 'noopener' }, pick.hf)),
        h('p.nm-pd-note', null, pick.note || ''),
        h('div.nm-pd-facts', null,
          h('div', null, h('span.micro', null, 'weights'), h('b', null, gb(pick.weights_gib))),
          h('div', null, h('span.micro', null, 'reads up to'), h('b', null, `${tok(pick.max_ctx || 32768)} tokens`)),
          h('div', null, h('span.micro', null, 'family'), h('b', null, pick.family || 'other'))),
        h('div.micro', null, 'target GPU(s)'), h('div.nm-gpus', null, gpuBtns),
        h('div.nm-row', null, h('span.micro', null, 'context window'), rv), r,
        h('div', { class: `nm-verdict fit-${effFit}` }, h('b', null, verdictHeadline), h('span', null, verdictBody)),
        gated ? h('p.nm-warn', null, 'This repo is gated: accept its terms on Hugging Face and add HF_TOKEN.') : null,
        h('div.nm-pd-go', null, btns));
    }
    paintDetail(null);
  }

  // =====================================================================================  MAKEYOURWORKFLOW & FAN FAVOURITES
  const wfApi = createMakeYourWorkflow(wfEl);
  const favApi = createFanFavourites(favEl, {
    onOpenPlay(play, autoRun) {
      setPane('workflow');
      wfApi.loadPlay(play, autoRun);
    },
  });

  subscribe('nirmana', (ev) => {
    const d = ev.data || {};
    if (ev.type === 'nirmana.delta' && d.try_id) { const t = tries.get(d.try_id); if (t) t.piece(d); return; }
    if (ev.type.startsWith('nirmana.wf.')) wfApi.event(ev);
  });

  return {
    el,
    setActive(on) {
      active = on;
      if (on) { loop(); if (pane === 'workflow') wfApi.show(); if (pane === 'favorites') favApi.show(); }
      else clearTimeout(timer);
    },
  };
}
