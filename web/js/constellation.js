// SeeEverything: the code as a map you can read.
//
// Systems (Rachana's multi-blocks) are regions laid out in the order work flows through them, left to right; the
// blocks inside are cards in reading order. The Files view re-groups the same cards by the file they live in, and
// the cards glide between the two views. Nothing moves on its own: the layout is computed once, so a block is
// always where you left it.
//
// Zoom works like a map. Far out you read region names and thick arrows that bundle every link between two
// regions; closer in the block cards and their own links appear; closer still each card shows where it lives and
// what it does. Every change fades, nothing pops.
//
// Lines: the colour says what kind of link it is (data, call, setup, check, use), solid means the code itself
// shows the link, dashed means it is the model's reading. Click a block to trace what it gets and what it feeds.
// "Ask the map" sends a plain question to the model and lights up the blocks that answer it.

import { h, icon, clear, append } from './dom.js';

const HUE = { sky: '#52A9FF', mint: '#3DD68C', lilac: '#A78BFA', sun: '#FFB224', rose: '#FF6BB5', coral: '#FF6369' };
const HUES = Object.keys(HUE);
const KIND = {
  feeds: { group: 'data', verb: 'feeds' },
  invokes: { group: 'calls', verb: 'calls' },
  configures: { group: 'setup', verb: 'configures' },
  defines: { group: 'setup', verb: 'defines for' },
  patches: { group: 'setup', verb: 'patches' },
  evaluates: { group: 'checks', verb: 'evaluates' },
  validates: { group: 'checks', verb: 'validates' },
  reuses: { group: 'uses', verb: 'uses' },
  contrasts: { group: 'uses', verb: 'contrasts with' },
};
const GROUPS = [
  { id: 'data', label: 'Data flow', hue: 'sky' },
  { id: 'calls', label: 'Calls', hue: 'lilac' },
  { id: 'setup', label: 'Sets up', hue: 'sun' },
  { id: 'checks', label: 'Checks', hue: 'mint' },
  { id: 'uses', label: 'Uses', hue: 'rose' },
];
const GROUP_HUE = Object.fromEntries(GROUPS.map((g) => [g.id, HUE[g.hue]]));
const kindColor = (k) => GROUP_HUE[(KIND[k] || KIND.feeds).group];

// world units (1 = one CSS pixel at 100%)
const CW = 236, CH = 66, GX = 16, GY = 14, PAD = 20, HEAD = 70, LAYER_GAP = 150, STACK_GAP = 64;
const ZMIN = 0.06, ZMAX = 3.2;

const rgba = (hex, a) => {
  const n = parseInt(hex.slice(1), 16);
  return `rgba(${(n >> 16) & 255},${(n >> 8) & 255},${n & 255},${a})`;
};
const clamp = (x, a, b) => Math.max(a, Math.min(b, x));
const smooth = (a, b, x) => { const t = clamp((x - a) / (b - a), 0, 1); return t * t * (3 - 2 * t); };
const ease = (t) => (t < 0.5 ? 4 * t * t * t : 1 - Math.pow(-2 * t + 2, 3) / 2);
const hash = (s) => { let x = 0; for (let i = 0; i < s.length; i++) x = (x * 31 + s.charCodeAt(i)) | 0; return Math.abs(x); };
const baseName = (p) => (p || '').split(' · ')[0].split('/').pop();
const dirName = (p) => { const s = (p || '').split(' · ')[0]; const i = s.lastIndexOf('/'); return i > 0 ? s.slice(0, i) : ''; };

// ---------------------------------------------------------------- layout

// Regions in layers by the direction links mostly point (who feeds whom), isolated regions in a grid below.
function layoutRegions(regs, weights) {
  const ids = regs.map((r) => r.id);
  const byId = new Map(regs.map((r) => [r.id, r]));
  const out = new Map(ids.map((id) => [id, []]));
  const seen = new Set();
  for (const [key, w] of weights) {
    const [a, b] = key.split('>');
    if (seen.has(`${b}>${a}`) || a === b) continue;
    seen.add(key);
    const back = weights.get(`${b}>${a}`) || 0;
    if (w > back || (w === back && byId.get(a).order < byId.get(b).order)) out.get(a).push(b);
    else if (back) out.get(b).push(a);
  }
  // break cycles: depth-first in reading order, drop edges back onto the stack
  const state = new Map();
  const dag = new Map(ids.map((id) => [id, []]));
  const visit = (u) => {
    state.set(u, 1);
    for (const v of out.get(u)) {
      if (state.get(v) === 1) continue;
      dag.get(u).push(v);
      if (!state.get(v)) visit(v);
    }
    state.set(u, 2);
  };
  for (const id of ids) if (!state.get(id)) visit(id);
  const indeg = new Map(ids.map((id) => [id, 0]));
  for (const [, vs] of dag) for (const v of vs) indeg.set(v, indeg.get(v) + 1);
  const linked = new Set();
  for (const [u, vs] of dag) if (vs.length) { linked.add(u); vs.forEach((v) => linked.add(v)); }
  const layer = new Map(ids.map((id) => [id, 0]));
  const q = ids.filter((id) => indeg.get(id) === 0);
  const deg = new Map(indeg);
  while (q.length) {
    const u = q.shift();
    for (const v of dag.get(u)) {
      layer.set(v, Math.max(layer.get(v), layer.get(u) + 1));
      deg.set(v, deg.get(v) - 1);
      if (deg.get(v) === 0) q.push(v);
    }
  }
  const pos = new Map();
  const main = ids.filter((id) => linked.has(id));
  const lone = ids.filter((id) => !linked.has(id));
  let bottom = 0;
  if (main.length) {
    const nL = Math.max(...main.map((id) => layer.get(id))) + 1;
    const cols = Array.from({ length: nL }, () => []);
    main.forEach((id) => cols[layer.get(id)].push(id));
    const rank = new Map();
    let x = 0;
    cols.forEach((col, li) => {
      if (li > 0) {
        const preds = (id) => main.filter((u) => dag.get(u).includes(id) && rank.has(u)).map((u) => rank.get(u));
        col.sort((a, b) => {
          const pa = preds(a), pb = preds(b);
          const ma = pa.length ? pa.reduce((s, v) => s + v, 0) / pa.length : byId.get(a).order;
          const mb = pb.length ? pb.reduce((s, v) => s + v, 0) / pb.length : byId.get(b).order;
          return ma - mb || byId.get(a).order - byId.get(b).order;
        });
      } else col.sort((a, b) => byId.get(a).order - byId.get(b).order);
      const width = Math.max(...col.map((id) => byId.get(id).w));
      const total = col.reduce((s, id) => s + byId.get(id).h, 0) + STACK_GAP * (col.length - 1);
      let y = -total / 2;
      col.forEach((id, i) => {
        const r = byId.get(id);
        pos.set(id, { x: x + (width - r.w) / 2, y });
        rank.set(id, i);
        y += r.h + STACK_GAP;
        bottom = Math.max(bottom, y);
      });
      x += width + LAYER_GAP;
    });
  }
  if (lone.length) {
    const area = lone.reduce((s, id) => s + (byId.get(id).w + STACK_GAP) * (byId.get(id).h + STACK_GAP), 0);
    const maxW = Math.max(1400, Math.sqrt(area) * 1.7);
    let x = 0, y = main.length ? bottom + 140 : 0, rowH = 0;
    for (const id of lone) {
      const r = byId.get(id);
      if (x > 0 && x + r.w > maxW) { x = 0; y += rowH + STACK_GAP; rowH = 0; }
      pos.set(id, { x, y });
      x += r.w + STACK_GAP;
      rowH = Math.max(rowH, r.h);
    }
  }
  return pos;
}

function buildLens(groups, rels, blockGroup) {
  // groups: [{id, title, sub, color, blocks: [block], order}]
  const regs = groups.map((g) => {
    const n = g.blocks.length;
    const cols = n <= 5 ? 1 : n <= 14 ? 2 : n <= 30 ? 3 : Math.ceil(Math.sqrt(n / 3.2));
    const rows = Math.max(1, Math.ceil(n / cols));
    return { ...g, cols, rows, w: PAD * 2 + cols * CW + (cols - 1) * GX, h: HEAD + PAD + rows * CH + (rows - 1) * GY };
  });
  const weights = new Map();
  for (const r of rels) {
    const a = blockGroup.get(r.from), b = blockGroup.get(r.to);
    if (!a || !b || a === b) continue;
    weights.set(`${a}>${b}`, (weights.get(`${a}>${b}`) || 0) + 1);
  }
  const pos = layoutRegions(regs, weights);
  const place = new Map();
  for (const r of regs) {
    const p = pos.get(r.id) || { x: 0, y: 0 };
    r.x = p.x; r.y = p.y;
    r.blocks.forEach((b, i) => {
      const col = Math.floor(i / r.rows), row = i % r.rows;
      place.set(b.id, { x: r.x + PAD + col * (CW + GX), y: r.y + HEAD + row * (CH + GY) });
    });
  }
  return { regs, place, weights };
}

// ---------------------------------------------------------------- component

export function createConstellation({ art, search = '', initialFocus = null, onJumpBlock, onJumpCell, onAddIdea, onToggleSeen, onToggleMark, onSaveMapAnswer, ask }) {
  let A = art;
  let blocks = [], blockById = new Map(), cellsByIdx = new Map(), rels = [], mbs = [], mbById = new Map();
  let seenBlocks = new Set(), seenCells = new Set(), seenFiles = new Set();
  let markedKeys = new Set(), markedBlocks = new Set(), markedCells = new Set(), markedFiles = new Set();
  let lenses = { systems: null, files: null };
  let lens = 'systems';
  let lensT = 0;            // 0 systems, 1 files (animated)
  let lensAnim = null;
  let disp = new Map();     // block id -> display {x, y}
  let blockSys = new Map(), blockFile = new Map(), blockColor = new Map();
  let userMoved = false;    // until the user moves the map, a resize refits it

  let cam = { x: 0, y: 0, z: 0.6 };
  let goal = null;          // camera target {x, y, z} eased toward
  let fly = null;           // timed fly {from, to, t0, dur}
  let vel = null;           // pan inertia
  let hover = null;         // {kind:'block'|'region', id}
  let selected = null;      // {kind, id}
  let spotlight = null;     // {kind, id, until} temporary beacon when jumping from code
  let query = (search || '').trim().toLowerCase();
  let askHits = null;       // Map id -> rank (1..)
  let groupsOn = new Set(GROUPS.map((g) => g.id));
  let codeOnly = false;
  let marksOnly = false;
  let doneFilter = 'all';   // 'all' | 'done' | 'todo'
  let destroyed = false;
  let dirty = true;
  let raf = 0;
  let last = performance.now();
  let alphaMap = new Map(); // id -> eased alpha
  let pulse = 0;

  // ------------------------------------------------------------ data

  function syncSeen(s) {
    const raw = s || (A && A.seen) || {};
    seenBlocks = new Set((raw.blocks || []).map(String));
    seenCells = new Set((raw.cells || []).map(Number));
    seenFiles = new Set((raw.files || []).map(String));
    updateDonePill();
    if (marksOnly && !markedBlockIdSet().size) marksOnly = false;
    if (typeof legend !== 'undefined' && legend) renderLegend();
    dirty = true;
  }

  function syncMarks(list) {
    const arr = Array.isArray(list) ? list : ((A && A.page_marks) || []);
    markedKeys = new Set();
    markedBlocks = new Set();
    markedCells = new Set();
    markedFiles = new Set();
    for (const m of arr) {
      if (!m || !m.key) continue;
      markedKeys.add(String(m.key));
      if (m.block_id) markedBlocks.add(String(m.block_id));
      if (m.key.startsWith('cell:') && m.cell_index != null) markedCells.add(Number(m.cell_index));
      if (m.key.startsWith('file:') && m.file) markedFiles.add(String(m.file));
    }
    if (marksOnly && !markedBlockIdSet().size) marksOnly = false;
    if (typeof legend !== 'undefined' && legend) renderLegend();
    dirty = true;
  }

  function markedBlockIdSet() {
    const s = new Set(markedBlocks);
    for (const b of blocks) {
      if (markedCells.has(Number(b.cell_index))) s.add(b.id);
      const fp = (b.cell_label || '').split(' · ')[0];
      if (fp && markedFiles.has(fp)) s.add(b.id);
    }
    return s;
  }

  function isBlockMarked(id) { return markedBlocks.has(String(id)); }
  function isRegionMarked(r) {
    if (r.filePath && markedFiles.has(r.filePath)) return true;
    if ((r.cellIndices || []).some((ci) => markedCells.has(Number(ci)))) return true;
    return false;
  }

  function drawMarkBadge(cx, cy, size) {
    const w = size * 0.72, hh = size * 0.96;
    ctx.save();
    ctx.beginPath();
    ctx.moveTo(cx - w / 2, cy - hh / 2);
    ctx.lineTo(cx + w / 2, cy - hh / 2);
    ctx.lineTo(cx + w / 2, cy + hh / 2);
    ctx.lineTo(cx, cy + hh * 0.18);
    ctx.lineTo(cx - w / 2, cy + hh / 2);
    ctx.closePath();
    ctx.fillStyle = HUE.sun;
    ctx.fill();
    ctx.restore();
  }

  function isBlockDone(id) { return seenBlocks.has(String(id)); }

  function regionDoneStats(r) {
    const total = (r.blocks || []).length;
    const done = (r.blocks || []).filter((b) => seenBlocks.has(String(b.id))).length;
    const allDone = (total > 0 && done === total)
      || (r.filePath && seenFiles.has(r.filePath))
      || ((r.cellIndices || []).length > 0 && r.cellIndices.every((ci) => seenCells.has(Number(ci))));
    return { done, total, allDone };
  }

  function updateDonePill() {
    if (!donePill) return;
    const total = blocks.length;
    const done = blocks.filter((b) => seenBlocks.has(String(b.id))).length;
    if (total > 0 && done > 0) {
      donePill.hidden = false;
      donePill.classList.toggle('all', done >= total);
      donePill.textContent = `✓ ${done}/${total}`;
      donePill.title = `${done} of ${total} blocks marked done`;
    } else {
      donePill.hidden = true;
    }
  }

  function drawCheckBadge(cx, cy, rad, light) {
    ctx.save();
    ctx.beginPath();
    ctx.arc(cx, cy, rad, 0, Math.PI * 2);
    ctx.fillStyle = HUE.mint;
    ctx.fill();
    ctx.beginPath();
    ctx.moveTo(cx - rad * 0.42, cy + rad * 0.04);
    ctx.lineTo(cx - rad * 0.1, cy + rad * 0.36);
    ctx.lineTo(cx + rad * 0.46, cy - rad * 0.3);
    ctx.strokeStyle = light ? '#FFFFFF' : '#06150E';
    ctx.lineWidth = Math.max(1.6, rad * 0.24);
    ctx.lineCap = 'round';
    ctx.lineJoin = 'round';
    ctx.stroke();
    ctx.restore();
  }

  function ingest(next) {
    A = next;
    blocks = A.blocks || [];
    blockById = new Map(blocks.map((b) => [b.id, b]));
    cellsByIdx = new Map(((A.doc && A.doc.cells) || []).map((c) => [c.index, c]));
    rels = (A.relations || []).filter((r) => blockById.has(r.from) && blockById.has(r.to));
    mbs = A.multiblocks || [];
    mbById = new Map(mbs.map((m) => [m.id, m]));
    syncSeen(A.seen);
    syncMarks(A.page_marks);
    const isRepo = A.doc && A.doc.source_type === 'repo';
    // Systems lens (fallback while Pass 2 runs: one region per file / cell)
    let sysGroups;
    blockSys = new Map();
    if (mbs.length) {
      sysGroups = mbs.map((m, i) => ({
        id: 'S:' + m.id, raw: m, title: m.title, sub: m.core_purpose || '', color: HUE[m.hue] || HUE[HUES[i % 6]],
        blocks: (m.block_ids || []).map((id) => blockById.get(id)).filter(Boolean), order: m.start_line || i, tag: m.id,
      }));
      for (const g of sysGroups) for (const b of g.blocks) blockSys.set(b.id, g.id);
      const stray = blocks.filter((b) => !blockSys.has(b.id));
      if (stray.length) {
        sysGroups.push({ id: 'S:other', raw: null, title: 'Not yet in a system', sub: '', color: '#8A8A96', blocks: stray, order: 1e9, tag: '' });
        for (const b of stray) blockSys.set(b.id, 'S:other');
      }
    } else sysGroups = null;
    // Files lens: one region per file (repo) or per cell (notebook / PDF)
    const byFile = new Map();
    blockFile = new Map();
    for (const b of blocks) {
      const key = 'F:' + (b.cell_label || '').split(' · ')[0];
      if (!byFile.has(key)) byFile.set(key, []);
      byFile.get(key).push(b);
      blockFile.set(b.id, key);
    }
    const fileGroups = Array.from(byFile.entries()).map(([key, bl], i) => {
      const label = key.slice(2);
      const sysCol = bl.map((b) => blockSys.get(b.id)).find(Boolean);
      const cellIndices = Array.from(new Set(bl.map((b) => b.cell_index)));
      return {
        id: key, raw: null, filePath: label, cellIndices,
        title: isRepo ? baseName(label) : label, sub: isRepo ? dirName(label) : (cellsByIdx.get(bl[0].cell_index) || {}).title || '',
        color: HUE[HUES[hash(isRepo ? dirName(label) || label : label) % 6]], blocks: bl.sort((a, b) => a.start_line - b.start_line),
        order: bl[0].start_line || i, tag: isRepo ? '' : label, sysCol,
      };
    });
    lensBtns.files.textContent = isRepo ? 'Files' : 'Cells';
    if (!sysGroups) {
      sysGroups = fileGroups.map((g) => ({ ...g, id: 'S:' + g.id }));
      for (const g of sysGroups) for (const b of g.blocks) blockSys.set(b.id, g.id);
    }
    blockColor = new Map();
    for (const g of sysGroups) for (const b of g.blocks) blockColor.set(b.id, g.color);
    lenses.systems = buildLens(sysGroups, rels, blockSys);
    lenses.files = buildLens(fileGroups, rels, blockFile);
    const fresh = new Map();
    for (const b of blocks) {
      const p0 = lenses.systems.place.get(b.id), p1 = lenses.files.place.get(b.id);
      const old = disp.get(b.id);
      fresh.set(b.id, old ? { ...old, tx0: p0, tx1: p1 } : { x: p0.x, y: p0.y, tx0: p0, tx1: p1 });
    }
    disp = fresh;
    renderLegend();
    dirty = true;
  }

  // ------------------------------------------------------------ DOM

  const el = h('div.se-wrap');
  const canvas = h('canvas.se-canvas', { tabindex: '0', 'aria-label': 'Map of the code: drag to move, scroll to zoom' });
  const lensBtns = {
    systems: h('button.se-seg-b', { onclick: () => setLens('systems') }, 'Systems'),
    files: h('button.se-seg-b', { onclick: () => setLens('files') }, 'Files'),
  };
  const askIn = h('input.se-ask-in', {
    placeholder: 'Ask the map, e.g. which part controls the GPU?',
    onkeydown: (e) => { if (e.key === 'Enter') runAsk(); if (e.key === 'Escape') clearAsk(); },
    oninput: () => { askClear.hidden = !askIn.value; },
  });
  const askClear = h('button.se-ask-x', { hidden: true, title: 'Clear', onclick: () => clearAsk() }, icon('x', 13));
  const askGo = h('button.se-ask-go', { title: 'Ask', onclick: () => runAsk() }, icon('spark', 14));
  const zoomLbl = h('span.se-zoom-l', null, '60%');
  const donePill = h('span.se-done-pill', { hidden: true });
  const isPhone = () => matchMedia('(max-width: 760px)').matches;
  let legendOpen = !isPhone(); // hidden by default on phones so graphs stay 100% clear
  let fullScreen = false;
  const legendBtn = h('button', {
    class: 'se-ic wide' + (legendOpen ? ' on' : ''),
    title: 'Show or hide link legend',
    onclick: () => { legendOpen = !legendOpen; legend.hidden = !legendOpen; legendBtn.classList.toggle('on', legendOpen); },
  }, 'Legend');
  const fullBtn = h('button.se-ic.wide', {
    title: 'Expand map fullscreen',
    onclick: () => {
      fullScreen = !fullScreen;
      el.classList.toggle('se-full', fullScreen);
      fullBtn.classList.toggle('on', fullScreen);
      fullBtn.textContent = fullScreen ? 'Exit' : 'Full';
      setTimeout(() => { resize(); fitAll(true); }, 60);
    },
  }, 'Full');
  const bar = h('div.se-bar', null,
    h('div.se-seg', null, lensBtns.systems, lensBtns.files),
    h('div.se-ask', null, icon('search', 14), askIn, askClear, askGo),
    donePill,
    h('div.se-zoom', null,
      h('button.se-ic', { title: 'Zoom out (-)', onclick: () => zoomBy(1 / 1.5) }, '−'),
      zoomLbl,
      h('button.se-ic', { title: 'Zoom in (+)', onclick: () => zoomBy(1.5) }, '+'),
      h('button.se-ic.wide', { title: 'Fit everything (0)', onclick: () => fitAll() }, 'Fit'),
      legendBtn,
      fullBtn));
  const legend = h('div.se-legend', { hidden: !legendOpen });
  const hud = h('div.se-hud', null, 'Scroll or pinch to zoom · drag to move · click any cell or block for details & links');
  const mini = h('canvas.se-mini', { width: 180, height: 120, title: 'Overview: click to move there' });
  const insp = h('aside.se-insp', { hidden: true });
  const stage = h('div.se-stage', null, canvas, legend, hud, mini, insp);
  el.append(bar, stage);

  function renderLegend() {
    clear(legend);
    const counts = new Map();
    for (const r of rels) counts.set((KIND[r.kind] || KIND.feeds).group, (counts.get((KIND[r.kind] || KIND.feeds).group) || 0) + 1);
    const code = rels.filter((r) => r.src === 'code' || r.src === 'both').length;
    const mIds = markedBlockIdSet();
    const doneCnt = blocks.filter((b) => isBlockDone(b.id)).length;
    const todoCnt = Math.max(0, blocks.length - doneCnt);
    legend.append(
      h('div.se-lg-h', null, 'Links'),
      ...GROUPS.filter((g) => counts.get(g.id)).map((g) => h('button', {
        class: 'se-lg-k' + (groupsOn.has(g.id) ? '' : ' off'),
        title: 'Show or hide these links',
        onclick: () => { if (groupsOn.has(g.id)) groupsOn.delete(g.id); else groupsOn.add(g.id); renderLegend(); dirty = true; },
      }, h('i', { style: { background: HUE[g.hue] } }), g.label, h('b', null, String(counts.get(g.id))))),
      h('div.se-lg-sep'),
      h('button', { class: 'se-lg-k' + (codeOnly ? ' on' : ''), onclick: () => { codeOnly = !codeOnly; renderLegend(); dirty = true; } },
        h('i.solid'), 'Seen in the code', h('b', null, String(code))),
      h('div.se-lg-k.static', null, h('i.dash'), "The model's reading", h('b', null, String(rels.length - code))),
      h('div.se-lg-sep'),
      h('button', {
        class: 'se-lg-k se-lg-mark' + (marksOnly ? ' on' : '') + (!mIds.size ? ' off' : ''),
        title: mIds.size ? 'Highlight only your page-marked blocks & their links' : 'Bookmark any cell or block to filter page marks here',
        onclick: () => {
          marksOnly = !marksOnly;
          if (marksOnly) {
            doneFilter = 'all';
            selected = null;
            renderInsp();
            if (mIds.size) fitBlocks(Array.from(mIds), 1.15);
          } else {
            fitAll();
          }
          renderLegend();
          dirty = true;
        },
      }, h('span.se-lg-ico', null, icon('bookmark', 12)), 'Page marks', h('b', null, String(mIds.size))),
      h('button', {
        class: 'se-lg-k se-lg-done' + (doneFilter !== 'all' ? ' on' : ''),
        title: 'Cycle filter: Done only → Remaining only → All blocks',
        onclick: () => {
          doneFilter = doneFilter === 'all' ? 'done' : doneFilter === 'done' ? 'todo' : 'all';
          if (doneFilter !== 'all') marksOnly = false;
          renderLegend();
          dirty = true;
        },
      }, h('span.se-lg-ico', null, icon('check', 12)),
      doneFilter === 'todo' ? 'Remaining' : 'Done',
      h('b', null, doneFilter === 'todo' ? String(todoCnt) : `${doneCnt}/${blocks.length}`)));
  }

  // ------------------------------------------------------------ canvas & camera

  const ctx = canvas.getContext('2d');
  const mctx = mini.getContext('2d');
  let W = 900, H = 560, dpr = 1;
  function resize() {
    const r = stage.getBoundingClientRect();
    W = Math.max(280, r.width); H = Math.max(300, r.height);
    dpr = Math.min(2, window.devicePixelRatio || 1);
    canvas.width = Math.round(W * dpr); canvas.height = Math.round(H * dpr);
    canvas.style.width = W + 'px'; canvas.style.height = H + 'px';
    if (!userMoved && r.width > 0 && lenses.systems) fitAll(true);
    dirty = true;
  }
  const w2s = (x, y) => [(x - cam.x) * cam.z + W / 2, (y - cam.y) * cam.z + H / 2];
  const s2w = (sx, sy) => [(sx - W / 2) / cam.z + cam.x, (sy - H / 2) / cam.z + cam.y];

  function curRegs() {
    const a = lenses.systems ? lenses.systems.regs : [];
    const b = lenses.files ? lenses.files.regs : [];
    return lensT < 0.5 ? a : b;
  }
  function boundsOf(rects) {
    let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
    for (const r of rects) { x0 = Math.min(x0, r.x); y0 = Math.min(y0, r.y); x1 = Math.max(x1, r.x + r.w); y1 = Math.max(y1, r.y + r.h); }
    return x0 === Infinity ? null : { x0, y0, x1, y1 };
  }
  function fitRect(bb, maxZ = 1.1, instant = false) {
    if (!bb) return;
    // the inspector covers the right side on wide screens and the bottom half on phones
    const side = !insp.hidden && W > 760, sheet = !insp.hidden && !side;
    const padX = side ? 400 : 60, padY = sheet ? H * 0.55 + 40 : 90;
    const z = clamp(Math.min(Math.max(60, W - padX) / Math.max(80, bb.x1 - bb.x0), Math.max(60, H - padY) / Math.max(80, bb.y1 - bb.y0)), ZMIN, maxZ);
    const to = { x: (bb.x0 + bb.x1) / 2 + (side ? 170 / z : 0), y: (bb.y0 + bb.y1) / 2 + (sheet ? (H * 0.55) / 2 / z : -10 / z), z };
    if (instant) { cam = to; goal = null; fly = null; dirty = true; return; }   // instant fits keep userMoved as it was
    flyTo(to);
  }
  function fitAll(instant = false) {
    const regs = lens === 'systems' ? lenses.systems.regs : lenses.files.regs;
    fitRect(boundsOf(regs), 1.0, instant);
  }
  function fitBlocks(ids, maxZ = 1.25) {
    const rects = ids.map((id) => {
      const p = target(id);
      return p ? { x: p.x, y: p.y, w: CW, h: CH } : null;
    }).filter(Boolean);
    fitRect(boundsOf(rects), maxZ);
  }
  function flyTo(to, dur = 520) {
    goal = null; vel = null; userMoved = true;
    fly = { from: { ...cam }, to, t0: performance.now(), dur };
    dirty = true;
  }
  function zoomBy(f, sx = W / 2, sy = H / 2) {
    userMoved = true;
    const base = goal || cam;
    const z = clamp(base.z * f, ZMIN, ZMAX);
    // keep the world point under (sx, sy) fixed at the end of the zoom
    const wx = (sx - W / 2) / base.z + base.x, wy = (sy - H / 2) / base.z + base.y;
    goal = { x: wx - (sx - W / 2) / z, y: wy - (sy - H / 2) / z, z };
    fly = null; vel = null; dirty = true;
  }
  function target(id) {
    const d = disp.get(id);
    if (!d) return null;
    return lens === 'systems' ? d.tx0 : d.tx1;
  }

  function setLensInstant(next) {
    lens = next;
    lensT = next === 'files' ? 1 : 0;
    lensAnim = null;
    for (const k of Object.keys(lensBtns)) lensBtns[k].classList.toggle('on', k === lens);
    for (const d of disp.values()) {
      const p = next === 'files' ? d.tx1 : d.tx0;
      if (p) { d.x = p.x; d.y = p.y; }
    }
    dirty = true;
  }

  function setLens(next, { skipAutoFit = false } = {}) {
    if (next === lens) return;
    lens = next;
    lensAnim = { from: lensT, to: next === 'files' ? 1 : 0, t0: performance.now(), dur: 700 };
    for (const k of Object.keys(lensBtns)) lensBtns[k].classList.toggle('on', k === lens);
    if (selected && selected.kind === 'region') {
      selected = null;
      renderInsp();
    }
    dirty = true;
    if (!skipAutoFit) {
      setTimeout(() => { if (!selected) fitAll(); else if (selected.kind === 'block') fitBlocks(neighbors(selected.id)); }, 60);
    }
  }
  lensBtns.systems.classList.add('on');

  function findCellRegion(cellIndex, filePath) {
    const regs = (lenses.files && lenses.files.regs) || [];
    if (cellIndex != null) {
      const hit = regs.find((r) => (r.cellIndices || []).includes(Number(cellIndex)));
      if (hit) return hit;
    }
    if (filePath) {
      const norm = String(filePath).split(' · ')[0];
      const hit = regs.find((r) => r.filePath === norm || r.id === 'F:' + norm);
      if (hit) return hit;
    }
    return null;
  }

  function regionDepBounds(reg) {
    const regs = curRegs();
    const own = new Set(reg.blocks.map((b) => b.id));
    const depIds = new Set([reg.id]);
    for (const r of rels) {
      if (!visibleRel(r)) continue;
      if (own.has(r.from)) { const toR = regionOf(r.to); if (toR) depIds.add(toR); }
      if (own.has(r.to)) { const frR = regionOf(r.from); if (frR) depIds.add(frR); }
    }
    return boundsOf(regs.filter((x) => depIds.has(x.id)));
  }

  function focusTarget(spec, { instant = false } = {}) {
    if (!spec) return false;
    const bid = spec.blockId || spec.block_id;
    if (bid && blockById.has(bid)) {
      if (spec.lens === 'files') setLensInstant('files');
      select({ kind: 'block', id: bid });
      spotlight = { kind: 'block', id: bid, until: performance.now() + 2800 };
      const nb = neighbors(bid);
      if (instant) {
        const rects = nb.map((id) => { const p = target(id); return p ? { x: p.x, y: p.y, w: CW, h: CH } : null; }).filter(Boolean);
        fitRect(boundsOf(rects), 1.25, true);
        userMoved = true;
      } else {
        fitBlocks(nb, 1.25);
      }
      const b = blockById.get(bid);
      hud.textContent = `Focused ${b.id} · ${b.title} (${nb.length - 1} direct link${nb.length - 1 === 1 ? '' : 's'})`;
      return true;
    }
    const cidx = spec.cellIndex ?? spec.cell_index;
    const fp = spec.filePath || spec.file || '';
    const reg = findCellRegion(cidx, fp);
    if (reg) {
      if (instant || lens !== 'files') setLensInstant('files');
      select({ kind: 'region', id: reg.id });
      spotlight = { kind: 'region', id: reg.id, until: performance.now() + 2800 };
      const pad = 90;
      const bb = { x0: reg.x - pad, y0: reg.y - 60, x1: reg.x + reg.w + pad, y1: reg.y + reg.h + 60 };
      if (instant) {
        fitRect(bb, 1.05, true);
        userMoved = true;
      } else {
        fitRect(bb, 1.05, false);
      }
      hud.textContent = `Focused ${reg.title} · ${reg.blocks.length} block${reg.blocks.length === 1 ? '' : 's'} — click any block to trace individual links`;
      return true;
    }
    return false;
  }

  // ------------------------------------------------------------ focus sets

  function visibleRel(r) {
    if (!groupsOn.has((KIND[r.kind] || KIND.feeds).group)) return false;
    if (codeOnly && r.src !== 'code' && r.src !== 'both') return false;
    return true;
  }
  function neighbors(id) {
    const s = new Set([id]);
    for (const r of rels) if (visibleRel(r)) { if (r.from === id) s.add(r.to); if (r.to === id) s.add(r.from); }
    return Array.from(s);
  }
  function regionOf(id) { return (lensT < 0.5 ? blockSys : blockFile).get(id); }
  function matches(b) {
    if (!query) return true;
    return `${b.id} ${b.title} ${b.core_purpose || ''} ${b.codebase_role || ''} ${b.cell_label}`.toLowerCase().includes(query);
  }
  function zoomToBlock(id, { instant = false } = {}) {
    const p = disp.get(id) || target(id);
    if (!p) return;
    spotlight = { kind: 'block', id, until: performance.now() + 2800 };
    // Frame the clicked block up close (~1.05x zoom) offset slightly left of the inspector drawer
    const padX = CW * 0.9;
    const padY = CH * 1.4;
    const inspShift = !insp.hidden && W > 680 ? 150 : 0;
    const zTarget = clamp(Math.min((W - inspShift - 60) / (CW + padX * 2), (H - 80) / (CH + padY * 2)), 0.85, 1.35);
    const cx = p.x + CW / 2 + (inspShift / 2) / zTarget;
    const cy = p.y + CH / 2;
    if (instant) {
      cam = { x: cx, y: cy, z: zTarget };
      fly = null; goal = null; vel = null; userMoved = true; dirty = true;
    } else {
      fly = { from: { ...cam }, to: { x: cx, y: cy, z: zTarget }, t0: performance.now(), dur: 460 };
      goal = null; vel = null; userMoved = true; dirty = true;
    }
  }

  function focusState() {
    // returns {lit: Set|null, edges: Set|null} — explicit user click (selected) ALWAYS takes priority over askHits
    const f = selected;
    if (f && f.kind === 'block') {
      const lit = new Set([f.id]);
      const edges = new Set();
      for (const r of rels) {
        if (!visibleRel(r)) continue;
        if (r.from === f.id || r.to === f.id) { edges.add(r); lit.add(r.from); lit.add(r.to); }
      }
      return { lit, edges };
    }
    if (f && f.kind === 'region') {
      const own = new Set(blocks.filter((b) => regionOf(b.id) === f.id).map((b) => b.id));
      const lit = new Set(own);
      const edges = new Set();
      for (const r of rels) {
        if (!visibleRel(r)) continue;
        if (own.has(r.from) || own.has(r.to)) { edges.add(r); lit.add(r.from); lit.add(r.to); }
      }
      return { lit, edges, own };
    }
    if (askHits) {
      const lit = new Set(askHits.keys());
      return { lit, edges: new Set(rels.filter((r) => lit.has(r.from) && lit.has(r.to))) };
    }
    if (marksOnly) {
      const lit = markedBlockIdSet();
      const edges = new Set();
      for (const r of rels) {
        if (!visibleRel(r)) continue;
        if (lit.has(r.from) || lit.has(r.to)) edges.add(r);
      }
      return { lit, edges: edges.size ? edges : null };
    }
    if (doneFilter === 'done') {
      const lit = new Set(blocks.filter((b) => isBlockDone(b.id)).map((b) => b.id));
      return { lit, edges: null };
    }
    if (doneFilter === 'todo') {
      const lit = new Set(blocks.filter((b) => !isBlockDone(b.id)).map((b) => b.id));
      return { lit, edges: null };
    }
    if (query) return { lit: new Set(blocks.filter(matches).map((b) => b.id)), edges: null };
    return { lit: null, edges: null };
  }

  // ------------------------------------------------------------ drawing

  const fitCache = new Map();
  function fitText(text, maxW, font) {
    const key = font + '|' + maxW + '|' + text;
    let v = fitCache.get(key);
    if (v !== undefined) return v;
    ctx.font = font;
    if (ctx.measureText(text).width <= maxW) v = text;
    else {
      let lo = 0, hi = text.length;
      while (lo < hi) { const mid = (lo + hi + 1) >> 1; if (ctx.measureText(text.slice(0, mid) + '…').width <= maxW) lo = mid; else hi = mid - 1; }
      v = text.slice(0, lo) + '…';
    }
    if (fitCache.size > 6000) fitCache.clear();
    fitCache.set(key, v);
    return v;
  }
  function wrap2(text, maxW, font) {
    ctx.font = font;
    const words = (text || '').split(/\s+/);
    let l1 = '', i = 0;
    for (; i < words.length; i++) { const t = l1 ? l1 + ' ' + words[i] : words[i]; if (ctx.measureText(t).width > maxW) break; l1 = t; }
    const rest = words.slice(i).join(' ');
    return [l1, rest ? fitText(rest, maxW, font) : ''];
  }
  function rr(x, y, w, hh, r) {
    ctx.beginPath();
    ctx.roundRect(x, y, w, hh, r);
  }
  function edgePath(ax, ay, bx, by) {
    // from the right edge of a to the left edge of b (or around when b is behind a)
    const p1 = [ax + CW, ay + CH / 2], p2 = [bx, by + CH / 2];
    if (bx + CW / 2 < ax + CW / 2 - 10) { p1[0] = ax; p2[0] = bx + CW; }
    const dx = Math.max(60, Math.abs(p2[0] - p1[0]) * 0.5);
    const dir = p2[0] >= p1[0] ? 1 : -1;
    if (Math.abs(bx - ax) < CW * 0.6) { // same column: loop out to the right
      p1[0] = ax + CW; p2[0] = bx + CW;
      return [p1, [p1[0] + 70 + Math.abs(by - ay) * 0.15, p1[1]], [p2[0] + 70 + Math.abs(by - ay) * 0.15, p2[1]], p2];
    }
    return [p1, [p1[0] + dx * dir, p1[1]], [p2[0] - dx * dir, p2[1]], p2];
  }
  const bez = (P, t) => {
    const u = 1 - t;
    return [u * u * u * P[0][0] + 3 * u * u * t * P[1][0] + 3 * u * t * t * P[2][0] + t * t * t * P[3][0],
      u * u * u * P[0][1] + 3 * u * u * t * P[1][1] + 3 * u * t * t * P[2][1] + t * t * t * P[3][1]];
  };

  function frame(now) {
    if (destroyed) return;
    raf = requestAnimationFrame(frame);
    const dt = Math.min(0.05, (now - last) / 1000);
    last = now;
    let animating = false;

    if (fly) {
      const t = clamp((now - fly.t0) / fly.dur, 0, 1), e = ease(t);
      // zoom eases in log space so far jumps feel even
      const lz = Math.log(fly.from.z) + (Math.log(fly.to.z) - Math.log(fly.from.z)) * e;
      cam = { x: fly.from.x + (fly.to.x - fly.from.x) * e, y: fly.from.y + (fly.to.y - fly.from.y) * e, z: Math.exp(lz) };
      if (t >= 1) fly = null;
      animating = true;
    } else if (goal) {
      const k = 1 - Math.exp(-dt * 16);
      cam = { x: cam.x + (goal.x - cam.x) * k, y: cam.y + (goal.y - cam.y) * k, z: Math.exp(Math.log(cam.z) + (Math.log(goal.z) - Math.log(cam.z)) * k) };
      if (Math.abs(goal.z - cam.z) / goal.z < 0.002 && Math.hypot(goal.x - cam.x, goal.y - cam.y) * cam.z < 0.4) { cam = { ...goal }; goal = null; }
      animating = true;
    } else if (vel) {
      cam.x -= vel.x * dt; cam.y -= vel.y * dt;
      const k = Math.exp(-dt * 5.5);
      vel.x *= k; vel.y *= k;
      if (Math.hypot(vel.x, vel.y) * cam.z < 8) vel = null;
      animating = true;
    }
    if (lensAnim) {
      const t = clamp((now - lensAnim.t0) / lensAnim.dur, 0, 1);
      lensT = lensAnim.from + (lensAnim.to - lensAnim.from) * ease(t);
      if (t >= 1) { lensT = lensAnim.to; lensAnim = null; }
      animating = true;
    }
    // cards glide to their place in the current lens
    for (const d of disp.values()) {
      const tx = d.tx0.x + (d.tx1.x - d.tx0.x) * lensT, ty = d.tx0.y + (d.tx1.y - d.tx0.y) * lensT;
      const k = lensAnim ? 1 : 1 - Math.exp(-dt * 10);
      const nx = d.x + (tx - d.x) * k, ny = d.y + (ty - d.y) * k;
      if (Math.abs(nx - d.x) > 0.05 || Math.abs(ny - d.y) > 0.05) animating = true;
      d.x = nx; d.y = ny;
    }
    const fs = focusState();
    // eased highlight alphas
    const k = 1 - Math.exp(-dt * 14);
    for (const b of blocks) {
      const want = !fs.lit ? 1 : fs.lit.has(b.id) ? 1 : 0.16;
      const cur = alphaMap.has(b.id) ? alphaMap.get(b.id) : want;
      const nv = cur + (want - cur) * k;
      if (Math.abs(nv - want) > 0.004) animating = true;
      alphaMap.set(b.id, Math.abs(nv - want) < 0.004 ? want : nv);
    }
    if (fs.edges && fs.edges.size) { pulse = (pulse + dt * 0.55) % 1; animating = true; }
    if (spotlight) {
      if (now < spotlight.until) animating = true;
      else { spotlight = null; dirty = true; }
    }

    if (!dirty && !animating) return;
    dirty = false;
    draw(fs);
    drawMini();
    const zl = Math.round(cam.z * 100) + '%';
    if (zoomLbl.textContent !== zl) zoomLbl.textContent = zl;
  }

  function draw(fs) {
    const light = document.documentElement.dataset.scheme === 'light' || document.documentElement.dataset.theme !== 'dark';
    const cs = light ? getComputedStyle(document.documentElement) : null;
    const tv = (name, fb) => (cs && cs.getPropertyValue(name).trim()) || fb;
    const C = light
      ? {
        bg: tv('--paper', '#F8F7F4'),
        ink: tv('--ink', '#18181B'),
        dim: tv('--ink-2', '#4B4B55'),
        faint: 'rgba(9,9,11,.10)',
        card: tv('--card-solid', '#FDFCFA'),
        cardLine: tv('--line', 'rgba(9,9,11,.12)'),
        region: 'rgba(9,9,11,.025)',
        dot: 'rgba(9,9,11,.07)',
      }
      : { bg: '#060608', ink: '#F4F4F6', dim: '#9C9CA8', faint: 'rgba(255,255,255,.10)', card: '#101015', cardLine: 'rgba(255,255,255,.10)', region: 'rgba(255,255,255,.022)', dot: 'rgba(255,255,255,.05)' };
    const z = cam.z;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.fillStyle = C.bg;
    ctx.fillRect(0, 0, W, H);
    // dot grid, faded by zoom
    const gs = 48 * z;
    if (gs > 14) {
      ctx.fillStyle = C.dot;
      const ox = ((-cam.x * z + W / 2) % gs + gs) % gs, oy = ((-cam.y * z + H / 2) % gs + gs) % gs;
      for (let x = ox; x < W; x += gs) for (let y = oy; y < H; y += gs) ctx.fillRect(x, y, 1.3, 1.3);
    }
    ctx.setTransform(dpr * z, 0, 0, dpr * z, dpr * (W / 2 - cam.x * z), dpr * (H / 2 - cam.y * z));
    const vx0 = cam.x - W / 2 / z - 40, vx1 = cam.x + W / 2 / z + 40, vy0 = cam.y - H / 2 / z - 40, vy1 = cam.y + H / 2 / z + 40;
    const inView = (x, y, w, hh) => x + w > vx0 && x < vx1 && y + hh > vy0 && y < vy1;

    const cardA = smooth(0.13, 0.26, z);        // block cards appear
    const bundleA = 1 - smooth(0.2, 0.42, z);   // region-to-region arrows give way to block links
    const titleA = smooth(0.3, 0.45, z);        // titles readable
    const detailA = smooth(0.85, 1.1, z);       // purpose + path

    // regions of both lenses, cross-faded
    const layers = [[lenses.systems, 1 - lensT], [lenses.files, lensT]];
    for (const [L, a] of layers) {
      if (!L || a < 0.02) continue;
      for (const r of L.regs) {
        if (!inView(r.x, r.y, r.w, r.h)) continue;
        const isSel = selected && selected.kind === 'region' && selected.id === r.id;
        const isHov = hover && hover.kind === 'region' && hover.id === r.id;
        const dimR = fs.lit && !(fs.own && regionOf(r.blocks[0] && r.blocks[0].id) === r.id) && !r.blocks.some((b) => fs.lit.has(b.id));
        ctx.globalAlpha = a * (dimR ? 0.45 : 1);
        rr(r.x, r.y, r.w, r.h, 22);
        ctx.fillStyle = rgba(r.color, light ? 0.07 : 0.065);
        ctx.fill();
        ctx.lineWidth = (isSel ? 2.4 : isHov ? 1.8 : 1.2) / Math.max(0.35, z);
        ctx.strokeStyle = rgba(r.color, isSel ? 0.95 : isHov ? 0.7 : 0.38);
        ctx.stroke();
        if (spotlight && spotlight.kind === 'region' && spotlight.id === r.id) {
          const left = clamp((spotlight.until - performance.now()) / 2800, 0, 1);
          const wave = 0.5 + 0.5 * Math.sin(performance.now() * 0.011);
          const grow = (8 + wave * 12) / Math.max(0.45, z);
          ctx.save();
          ctx.globalAlpha = a * left * (0.45 + 0.45 * wave);
          rr(r.x - grow, r.y - grow, r.w + grow * 2, r.h + grow * 2, 26);
          ctx.lineWidth = 3.2 / Math.max(0.45, z);
          ctx.strokeStyle = r.color;
          ctx.stroke();
          ctx.restore();
          ctx.globalAlpha = a * (dimR ? 0.45 : 1);
        }
        // header band
        ctx.save();
        ctx.beginPath(); ctx.roundRect(r.x, r.y, r.w, HEAD - 14, [22, 22, 0, 0]); ctx.clip();
        ctx.fillStyle = rgba(r.color, light ? 0.10 : 0.10);
        ctx.fillRect(r.x, r.y, r.w, HEAD - 14);
        ctx.restore();
        // when zoomed far out, a solid fill reads as one shape
        if (cardA < 1) {
          ctx.globalAlpha = a * (1 - cardA) * (dimR ? 0.45 : 1);
          rr(r.x, r.y, r.w, r.h, 22);
          ctx.fillStyle = rgba(r.color, light ? 0.16 : 0.18);
          ctx.fill();
        }
        ctx.globalAlpha = a * (dimR ? 0.5 : 1);
        const rDone = regionDoneStats(r);
        const rMarked = isRegionMarked(r);
        if (z >= 0.3) {
          ctx.fillStyle = rDone.allDone ? HUE.mint : r.color;
          ctx.font = '600 11px ui-monospace, SFMono-Regular, Menlo, monospace';
          ctx.textBaseline = 'alphabetic';
          ctx.textAlign = 'left';
          const doneTxt = rDone.allDone ? ' · ✓ done' : rDone.done > 0 ? ` · ✓ ${rDone.done}/${rDone.total}` : '';
          const tag = (r.tag ? r.tag + ' · ' : '') + `${r.blocks.length} block${r.blocks.length === 1 ? '' : 's'}${doneTxt}`;
          ctx.fillText(tag, r.x + PAD, r.y + 22);
          ctx.fillStyle = C.ink;
          const f = '650 19px Inter, -apple-system, Segoe UI, sans-serif';
          ctx.font = f;
          const badgeSpace = (rDone.allDone ? 28 : 0) + (rMarked ? 24 : 0);
          ctx.fillText(fitText(r.title, r.w - PAD * 2 - badgeSpace, f), r.x + PAD, r.y + 46);
          if (rDone.allDone) drawCheckBadge(r.x + r.w - PAD - 6, r.y + 26, 10, light);
          if (rMarked) drawMarkBadge(r.x + r.w - PAD - (rDone.allDone ? 28 : 8), r.y + 26, 15);
        }
      }
    }

    // links
    const showAll = !fs.edges;
    const drawEdge = (r, hot) => {
      const a = disp.get(r.from), b = disp.get(r.to);
      if (!a || !b) return;
      const P = edgePath(a.x, a.y, b.x, b.y);
      const minx = Math.min(P[0][0], P[1][0], P[2][0], P[3][0]), maxx = Math.max(P[0][0], P[1][0], P[2][0], P[3][0]);
      const miny = Math.min(P[0][1], P[3][1]) - 60, maxy = Math.max(P[0][1], P[3][1]) + 60;
      if (!inView(minx, miny, maxx - minx, maxy - miny)) return;
      const col = kindColor(r.kind);
      const proven = r.src === 'code' || r.src === 'both';
      ctx.beginPath();
      ctx.moveTo(P[0][0], P[0][1]);
      ctx.bezierCurveTo(P[1][0], P[1][1], P[2][0], P[2][1], P[3][0], P[3][1]);
      ctx.setLineDash(proven ? [] : [7 / Math.max(0.5, z), 6 / Math.max(0.5, z)]);
      ctx.strokeStyle = col;
      ctx.lineWidth = (hot ? 2.4 : 1.25) / Math.max(0.45, z);
      ctx.stroke();
      ctx.setLineDash([]);
      // arrowhead at the target
      const q = bez(P, 0.985), tip = P[3];
      const ang = Math.atan2(tip[1] - q[1], tip[0] - q[0]);
      const s = (hot ? 9 : 7) / Math.max(0.55, z);
      ctx.beginPath();
      ctx.moveTo(tip[0], tip[1]);
      ctx.lineTo(tip[0] - s * Math.cos(ang - 0.42), tip[1] - s * Math.sin(ang - 0.42));
      ctx.lineTo(tip[0] - s * Math.cos(ang + 0.42), tip[1] - s * Math.sin(ang + 0.42));
      ctx.closePath();
      ctx.fillStyle = col;
      ctx.fill();
      if (hot) {
        const p = bez(P, pulse);
        ctx.beginPath();
        ctx.arc(p[0], p[1], 3.4 / Math.max(0.5, z), 0, Math.PI * 2);
        ctx.fillStyle = col;
        ctx.fill();
        if (z > 0.42) {
          const m = bez(P, 0.5);
          const lab = (KIND[r.kind] || KIND.feeds).verb;
          ctx.font = '600 10.5px Inter, -apple-system, sans-serif';
          const tw = ctx.measureText(lab).width + 12;
          rr(m[0] - tw / 2, m[1] - 9, tw, 18, 9);
          ctx.fillStyle = C.bg;
          ctx.fill();
          ctx.strokeStyle = col;
          ctx.lineWidth = 1 / Math.max(0.6, z);
          ctx.stroke();
          ctx.fillStyle = col;
          ctx.textAlign = 'center';
          ctx.textBaseline = 'middle';
          ctx.fillText(lab, m[0], m[1] + 0.5);
        }
      }
    };
    if (cardA > 0.02) {
      if (showAll) {
        const vis = rels.filter(visibleRel);
        const crowd = vis.length > 260 ? 0.05 : vis.length > 120 ? 0.09 : 0.16;
        ctx.globalAlpha = (1 - bundleA) * crowd * 2.4;
        for (const r of vis) drawEdge(r, false);
      } else {
        ctx.globalAlpha = 0.95;
        for (const r of fs.edges) if (visibleRel(r)) drawEdge(r, true);
      }
    }
    // region-to-region bundles, far out
    if (bundleA > 0.02) {
      const L = lensT < 0.5 ? lenses.systems : lenses.files;
      const byId = new Map(L.regs.map((r) => [r.id, r]));
      // with something picked, the region pairs its links join stay bright and the rest fade back
      let hotPairs = null;
      if (fs.edges) {
        hotPairs = new Set();
        for (const r of fs.edges) { const a = regionOf(r.from), b = regionOf(r.to); if (a && b && a !== b) { hotPairs.add(a + '>' + b); hotPairs.add(b + '>' + a); } }
      }
      for (const [key, n] of L.weights) {
        const [ia, ib] = key.split('>');
        const ra = byId.get(ia), rb = byId.get(ib);
        if (!ra || !rb) continue;
        const back = L.weights.get(`${ib}>${ia}`) || 0;
        if (back > n || (back === n && ia > ib)) continue;
        ctx.globalAlpha = bundleA * (lensAnim ? 0.4 : 0.85) * (!hotPairs || hotPairs.has(key) ? 1 : 0.12);
        const ax = ra.x + ra.w, ay = ra.y + ra.h / 2, bx = rb.x, by = rb.y + rb.h / 2;
        const fwd = bx >= ax;
        const P = fwd ? [[ax, ay], [ax + (bx - ax) / 2, ay], [bx - (bx - ax) / 2, by], [bx, by]]
          : [[ra.x + ra.w / 2, ra.y + ra.h], [ra.x + ra.w / 2, ra.y + ra.h + 160], [rb.x + rb.w / 2, rb.y + rb.h + 160], [rb.x + rb.w / 2, rb.y + rb.h]];
        ctx.beginPath();
        ctx.moveTo(P[0][0], P[0][1]);
        ctx.bezierCurveTo(P[1][0], P[1][1], P[2][0], P[2][1], P[3][0], P[3][1]);
        ctx.strokeStyle = rgba(ra.color, 0.75);
        ctx.lineWidth = Math.min(16, 2.2 + Math.sqrt(n + back) * 1.6) / z;
        ctx.lineCap = 'round';
        ctx.stroke();
        ctx.lineCap = 'butt';
        const q = bez(P, 0.97), tip = P[3];
        const ang = Math.atan2(tip[1] - q[1], tip[0] - q[0]);
        const s = 16 / z;
        ctx.beginPath();
        ctx.moveTo(tip[0], tip[1]);
        ctx.lineTo(tip[0] - s * Math.cos(ang - 0.5), tip[1] - s * Math.sin(ang - 0.5));
        ctx.lineTo(tip[0] - s * Math.cos(ang + 0.5), tip[1] - s * Math.sin(ang + 0.5));
        ctx.closePath();
        ctx.fillStyle = rgba(ra.color, 0.9);
        ctx.fill();
        const m = bez(P, 0.5);
        const lab = String(n + back);
        ctx.font = `700 ${12 / z}px Inter, -apple-system, sans-serif`;
        ctx.beginPath();
        ctx.arc(m[0], m[1], 13 / z, 0, Math.PI * 2);
        ctx.fillStyle = C.bg;
        ctx.fill();
        ctx.lineWidth = 1.5 / z;
        ctx.strokeStyle = rgba(ra.color, 0.9);
        ctx.stroke();
        ctx.fillStyle = C.ink;
        ctx.textAlign = 'center';
        ctx.textBaseline = 'middle';
        ctx.fillText(lab, m[0], m[1] + 0.5 / z);
      }
    }

    // block cards
    for (const b of blocks) {
      const d = disp.get(b.id);
      if (!d || !inView(d.x, d.y, CW, CH)) continue;
      const al = alphaMap.has(b.id) ? alphaMap.get(b.id) : 1;
      const isSel = selected && selected.kind === 'block' && selected.id === b.id;
      const isHov = hover && hover.kind === 'block' && hover.id === b.id;
      const isDone = isBlockDone(b.id);
      const isMarked = isBlockMarked(b.id);
      const rank = askHits ? askHits.get(b.id) : 0;
      const stripe = blockColor.get(b.id) || HUE.sky;   // a block keeps its system's colour in both views
      if (cardA < 0.98) {
        // far out: a block is a short coloured bar
        ctx.globalAlpha = al * (1 - cardA);
        ctx.fillStyle = isDone ? HUE.mint : stripe;
        rr(d.x, d.y + CH * 0.3, CW, CH * 0.4, 10);
        ctx.fill();
      }
      if (cardA < 0.02) continue;
      ctx.globalAlpha = al * cardA;
      if (rank || isSel) {
        ctx.save();
        ctx.shadowColor = rank ? HUE.sun : stripe;
        ctx.shadowBlur = 22;
        rr(d.x, d.y, CW, CH, 12);
        ctx.fillStyle = C.card;
        ctx.fill();
        ctx.restore();
      }
      rr(d.x, d.y, CW, CH, 12);
      ctx.fillStyle = C.card;
      ctx.fill();
      if (isDone) {
        ctx.fillStyle = rgba(HUE.mint, light ? 0.07 : 0.08);
        ctx.fill();
      }
      ctx.lineWidth = (isSel ? 2.2 : isHov ? 1.6 : isDone ? 1.35 : 1) / Math.max(0.5, z);
      ctx.strokeStyle = rank ? HUE.sun : isSel ? stripe : isDone ? rgba(HUE.mint, isHov ? 0.95 : 0.65) : isHov ? rgba(stripe, 0.8) : C.cardLine;
      ctx.stroke();
      if (spotlight && spotlight.kind === 'block' && spotlight.id === b.id) {
        const left = clamp((spotlight.until - performance.now()) / 2800, 0, 1);
        const wave = 0.5 + 0.5 * Math.sin(performance.now() * 0.012);
        const grow = (5 + wave * 8) / Math.max(0.5, z);
        ctx.save();
        ctx.globalAlpha = left * (0.5 + 0.5 * wave);
        rr(d.x - grow, d.y - grow, CW + grow * 2, CH + grow * 2, 16);
        ctx.lineWidth = 2.8 / Math.max(0.5, z);
        ctx.strokeStyle = stripe;
        ctx.stroke();
        ctx.restore();
      }
      ctx.save();
      ctx.beginPath(); ctx.roundRect(d.x, d.y, 5, CH, [12, 0, 0, 12]); ctx.clip();
      ctx.fillStyle = isDone ? HUE.mint : stripe;
      ctx.fillRect(d.x, d.y, 5, CH);
      ctx.restore();
      if (titleA > 0.02) {
        ctx.globalAlpha = al * cardA * titleA;
        ctx.textAlign = 'left';
        ctx.textBaseline = 'alphabetic';
        ctx.fillStyle = stripe;
        ctx.font = '600 10px ui-monospace, SFMono-Regular, Menlo, monospace';
        ctx.fillText(b.id, d.x + 15, d.y + 20);
        const idw = ctx.measureText(b.id).width;
        ctx.fillStyle = C.ink;
        const tf = '600 13px Inter, -apple-system, Segoe UI, sans-serif';
        ctx.font = tf;
        const titleMaxW = CW - 30 - idw - 8 - (isDone ? 20 : 0);
        ctx.fillText(fitText(b.title || '', Math.max(30, titleMaxW), tf), d.x + 15 + idw + 8, d.y + 20.5);
        if (detailA > 0.02) {
          ctx.globalAlpha = al * cardA * detailA;
          ctx.fillStyle = C.dim;
          const pf = '400 9.5px Inter, -apple-system, sans-serif';
          const [l1, l2] = wrap2(b.core_purpose || '', CW - 30, pf);
          ctx.font = pf;
          ctx.fillText(l1, d.x + 15, d.y + 36);
          ctx.fillText(l2, d.x + 15, d.y + 48.5);
          ctx.font = '500 8.5px ui-monospace, SFMono-Regular, Menlo, monospace';
          ctx.fillStyle = rgba(stripe, 0.85);
          const cell = cellsByIdx.get(b.cell_index);
          const off = cell && A.doc.source_type === 'repo' ? cell.start_line - 1 : 0;
          ctx.fillText(fitText(`${baseName(b.cell_label)} · L${b.start_line - off}–${b.end_line - off}`, CW - 30, ctx.font), d.x + 15, d.y + 60);
        } else if (z > 0.45) {
          ctx.fillStyle = C.dim;
          ctx.font = '400 10px Inter, -apple-system, sans-serif';
          ctx.fillText(fitText(b.core_purpose || '', CW - 30, ctx.font), d.x + 15, d.y + 42);
        }
      }
      if (isDone) {
        ctx.globalAlpha = al * cardA;
        drawCheckBadge(d.x + CW - (rank ? 26 : 14), d.y + 14, 8, light);
      }
      if (isMarked) {
        ctx.globalAlpha = al * cardA;
        drawMarkBadge(d.x + CW - (rank ? 26 : 14) - (isDone ? 18 : 0), d.y + 14, 13);
      }
      if (rank) {
        ctx.globalAlpha = 1;
        const rx = d.x + CW - 4, ry = d.y + 4, rad = 11 / Math.max(0.6, z);
        ctx.beginPath();
        ctx.arc(rx, ry, rad, 0, Math.PI * 2);
        ctx.fillStyle = HUE.sun;
        ctx.fill();
        ctx.fillStyle = '#111';
        ctx.font = `700 ${12 / Math.max(0.6, z)}px Inter, sans-serif`;
        ctx.textAlign = 'center';
        ctx.textBaseline = 'middle';
        ctx.fillText(String(rank), rx, ry + 0.5);
      }
    }

    // far out: region names in screen space so they stay readable at any zoom
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    if (z < 0.3) {
      const L = lensT < 0.5 ? lenses.systems : lenses.files;
      const a = 1 - smooth(0.2, 0.3, z);
      ctx.globalAlpha = a * (lensAnim ? 0.5 : 1);
      ctx.textAlign = 'center';
      ctx.textBaseline = 'middle';
      for (const r of L.regs) {
        const [sx, sy] = w2s(r.x + r.w / 2, r.y + r.h / 2);
        const sw = r.w * z;
        if (sx < -200 || sx > W + 200 || sy < -60 || sy > H + 60) continue;
        const rDone = regionDoneStats(r);
        const f = `650 ${clamp(sw / 9, 11, 17)}px Inter, -apple-system, sans-serif`;
        const t = fitText((rDone.allDone ? '✓ ' : '') + r.title, Math.max(70, sw + 60), f);
        ctx.font = f;
        const tw = ctx.measureText(t).width;
        ctx.fillStyle = C.bg;
        ctx.globalAlpha = a * 0.8;
        rr(sx - tw / 2 - 8, sy - 13, tw + 16, 26, 13);
        ctx.fill();
        ctx.globalAlpha = a;
        ctx.fillStyle = rDone.allDone ? HUE.mint : C.ink;
        ctx.fillText(t, sx, sy);
        ctx.font = '500 10.5px ui-monospace, monospace';
        ctx.fillStyle = rDone.allDone ? HUE.mint : r.color;
        const sub = `${r.blocks.length} block${r.blocks.length === 1 ? '' : 's'}${rDone.done > 0 ? ` · ✓ ${rDone.done}/${rDone.total}` : ''}`;
        ctx.fillText(sub, sx, sy + 22);
      }
    }
    ctx.globalAlpha = 1;
  }

  let miniView = null;
  function drawMini() {
    const L = lensT < 0.5 ? lenses.systems : lenses.files;
    if (!L || !L.regs.length) return;
    const bb = boundsOf(L.regs);
    const mw = mini.width, mh = mini.height;
    const s = Math.min((mw - 16) / (bb.x1 - bb.x0), (mh - 16) / (bb.y1 - bb.y0));
    const ox = (mw - (bb.x1 - bb.x0) * s) / 2, oy = (mh - (bb.y1 - bb.y0) * s) / 2;
    miniView = { bb, s, ox, oy };
    const light = document.documentElement.dataset.scheme === 'light' || document.documentElement.dataset.theme !== 'dark';
    const mcs = light ? getComputedStyle(document.documentElement) : null;
    mctx.clearRect(0, 0, mw, mh);
    mctx.fillStyle = light ? ((mcs && mcs.getPropertyValue('--card-solid').trim()) || 'rgba(255,255,255,.92)') : 'rgba(12,12,16,.88)';
    mctx.fillRect(0, 0, mw, mh);
    for (const r of L.regs) {
      mctx.fillStyle = rgba(r.color, 0.55);
      mctx.fillRect(ox + (r.x - bb.x0) * s, oy + (r.y - bb.y0) * s, Math.max(2, r.w * s), Math.max(2, r.h * s));
    }
    const [x0, y0] = s2w(0, 0), [x1, y1] = s2w(W, H);
    mctx.strokeStyle = light ? '#111' : '#fff';
    mctx.lineWidth = 1.2;
    mctx.strokeRect(ox + (x0 - bb.x0) * s, oy + (y0 - bb.y0) * s, (x1 - x0) * s, (y1 - y0) * s);
  }

  // ------------------------------------------------------------ hit testing

  function hit(sx, sy) {
    const [wx, wy] = s2w(sx, sy);
    if (cam.z >= 0.16) {
      for (let i = blocks.length - 1; i >= 0; i--) {
        const d = disp.get(blocks[i].id);
        if (d && wx >= d.x && wx <= d.x + CW && wy >= d.y && wy <= d.y + CH) return { kind: 'block', id: blocks[i].id };
      }
    }
    for (const r of curRegs()) {
      if (wx >= r.x && wx <= r.x + r.w && wy >= r.y && wy <= r.y + r.h) return { kind: 'region', id: r.id };
    }
    return null;
  }

  // ------------------------------------------------------------ input

  const pointers = new Map();
  let drag = null;
  let pinch = null;
  let moved = false;
  let downAt = 0;
  let peeking = false;
  function setPeek(on) {
    peeking = !!on;
    stage.classList.toggle('se-peeking', peeking);
  }
  canvas.addEventListener('wheel', (e) => {
    e.preventDefault();
    userMoved = true;
    const r = canvas.getBoundingClientRect();
    const dy = e.deltaMode === 1 ? e.deltaY * 16 : e.deltaY;
    if (e.ctrlKey || Math.abs(dy) >= Math.abs(e.deltaX)) {
      // wheel, vertical scroll or pinch: zoom around the pointer
      zoomBy(Math.exp(-dy * (e.ctrlKey ? 0.012 : 0.0022)), e.clientX - r.left, e.clientY - r.top);
    } else {
      // a sideways swipe on a trackpad: pan
      fly = null; goal = null; vel = null;
      cam.x += e.deltaX / cam.z; cam.y += dy / cam.z;
      dirty = true;
    }
  }, { passive: false });

  canvas.addEventListener('pointerdown', (e) => {
    canvas.focus({ preventScroll: true });
    canvas.setPointerCapture(e.pointerId);
    userMoved = true;
    pointers.set(e.pointerId, { x: e.clientX, y: e.clientY });
    fly = null; goal = null; vel = null;
    moved = false;
    downAt = performance.now();
    if (!insp.hidden) setPeek(true);
    if (pointers.size === 2) {
      const [p, q] = Array.from(pointers.values());
      pinch = { d: Math.hypot(p.x - q.x, p.y - q.y), z: cam.z, cx: (p.x + q.x) / 2, cy: (p.y + q.y) / 2, cam: { ...cam } };
      drag = null;
    } else {
      drag = { x: e.clientX, y: e.clientY, cx: cam.x, cy: cam.y, t: performance.now(), hist: [] };
    }
  });
  canvas.addEventListener('pointermove', (e) => {
    const r = canvas.getBoundingClientRect();
    if (pointers.has(e.pointerId)) pointers.set(e.pointerId, { x: e.clientX, y: e.clientY });
    if (pinch && pointers.size === 2) {
      const [p, q] = Array.from(pointers.values());
      const d = Math.hypot(p.x - q.x, p.y - q.y);
      const z = clamp(pinch.z * d / Math.max(10, pinch.d), ZMIN, ZMAX);
      const sx = pinch.cx - r.left, sy = pinch.cy - r.top;
      const wx = (sx - W / 2) / pinch.cam.z + pinch.cam.x, wy = (sy - H / 2) / pinch.cam.z + pinch.cam.y;
      const mx = (p.x + q.x) / 2 - pinch.cx, my = (p.y + q.y) / 2 - pinch.cy;
      cam = { x: wx - (sx - W / 2) / z - mx / z, y: wy - (sy - H / 2) / z - my / z, z };
      moved = true; dirty = true;
      return;
    }
    if (drag) {
      const dx = e.clientX - drag.x, dy = e.clientY - drag.y;
      if (Math.hypot(dx, dy) > 4) moved = true;
      if (moved) {
        cam.x = drag.cx - dx / cam.z; cam.y = drag.cy - dy / cam.z;
        drag.hist.push({ x: e.clientX, y: e.clientY, t: performance.now() });
        if (drag.hist.length > 6) drag.hist.shift();
        canvas.style.cursor = 'grabbing';
        dirty = true;
      }
      return;
    }
    const hv = hit(e.clientX - r.left, e.clientY - r.top);
    const key = hv ? hv.kind + hv.id : '';
    if (key !== (hover ? hover.kind + hover.id : '')) {
      hover = hv && hv.kind === 'block' ? hv : hv && hv.kind === 'region' && cam.z < 0.5 ? hv : hv ? { kind: 'none', id: hv.id } : null;
      if (hover && hover.kind === 'none') hover = null;
      dirty = true;
      canvas.style.cursor = hv ? 'pointer' : 'grab';
      paintHud(hv);
    }
  });
  const end = (e) => {
    const r = canvas.getBoundingClientRect();
    pointers.delete(e.pointerId);
    const wasPeeking = peeking;
    if (pointers.size === 0 && peeking) setPeek(false);
    if (pinch) { if (pointers.size < 2) pinch = null; return; }
    canvas.style.cursor = 'grab';
    if (drag && moved && drag.hist.length >= 2) {
      const a = drag.hist[0], b = drag.hist[drag.hist.length - 1];
      const dt = Math.max(16, b.t - a.t);
      if (performance.now() - b.t < 80) vel = { x: ((b.x - a.x) / dt) * 1000 / cam.z, y: ((b.y - a.y) / dt) * 1000 / cam.z };
    }
    const wasDrag = moved;
    const heldMs = performance.now() - downAt;
    drag = null;
    if (wasDrag || e.type === 'pointercancel') return;
    if (wasPeeking && heldMs >= 180) return; // held to peek at the graph: keep the inspector open when finger lifts
    const hv = hit(e.clientX - r.left, e.clientY - r.top);
    if (askHits && !hv) { clearAsk(); return; }
    select(hv);
  };
  canvas.addEventListener('pointerup', end);
  canvas.addEventListener('pointercancel', end);
  canvas.addEventListener('pointerleave', () => { if (hover) { hover = null; dirty = true; paintHud(null); } });
  canvas.addEventListener('dblclick', (e) => {
    const r = canvas.getBoundingClientRect();
    const hv = hit(e.clientX - r.left, e.clientY - r.top);
    if (hv && hv.kind === 'block') fitBlocks(neighbors(hv.id), 1.6);
    else if (hv && hv.kind === 'region') {
      const reg = curRegs().find((x) => x.id === hv.id);
      if (reg) fitRect({ x0: reg.x, y0: reg.y, x1: reg.x + reg.w, y1: reg.y + reg.h }, 1.3);
    } else zoomBy(1.8, e.clientX - r.left, e.clientY - r.top);
  });
  canvas.addEventListener('keydown', (e) => {
    if (e.key === '+' || e.key === '=') zoomBy(1.4);
    else if (e.key === '-' || e.key === '_') zoomBy(1 / 1.4);
    else if (e.key === '0') fitAll();
    else if (e.key === 'Escape') { if (askHits) clearAsk(); else select(null); }
    else if (e.key.startsWith('Arrow')) {
      const s = 120 / cam.z;
      goal = { ...(goal || cam), x: (goal || cam).x + (e.key === 'ArrowRight' ? s : e.key === 'ArrowLeft' ? -s : 0), y: (goal || cam).y + (e.key === 'ArrowDown' ? s : e.key === 'ArrowUp' ? -s : 0) };
      dirty = true;
    } else return;
    e.preventDefault();
  });
  mini.addEventListener('pointerdown', (e) => {
    const move = (ev) => {
      if (!miniView) return;
      const r = mini.getBoundingClientRect();
      const mx = (ev.clientX - r.left) * (mini.width / r.width), my = (ev.clientY - r.top) * (mini.height / r.height);
      goal = { x: miniView.bb.x0 + (mx - miniView.ox) / miniView.s, y: miniView.bb.y0 + (my - miniView.oy) / miniView.s, z: cam.z };
      fly = null; dirty = true;
    };
    move(e);
    const up = () => { removeEventListener('pointermove', move); removeEventListener('pointerup', up); };
    addEventListener('pointermove', move);
    addEventListener('pointerup', up);
  });

  function paintHud(hv) {
    if (hv && hv.kind === 'block') {
      const b = blockById.get(hv.id);
      const dm = isBlockDone(b.id) ? '✓ ' : '';
      hud.textContent = `${dm}${b.id} · ${b.title} — ${b.cell_label}  ·  click for links & Open in code`;
    } else if (hv && hv.kind === 'region') {
      const reg = curRegs().find((x) => x.id === hv.id);
      const rDone = reg ? regionDoneStats(reg) : { done: 0, total: 0, allDone: false };
      const dm = rDone.allDone ? '✓ ' : rDone.done > 0 ? `✓ ${rDone.done}/${rDone.total} · ` : '';
      hud.textContent = reg ? `${dm}${reg.title} · ${reg.blocks.length} block${reg.blocks.length === 1 ? '' : 's'}  ·  click for details & links` : '';
    } else hud.textContent = 'Scroll or pinch to zoom · drag to move · click any cell or block for details & links';
  }

  // ------------------------------------------------------------ inspector

  function select(hv) {
    selected = hv && (hv.kind === 'block' || hv.kind === 'region') ? hv : null;
    renderInsp();
    dirty = true;
  }

  function chipFor(id, extra, kindKey) {
    const b = blockById.get(id);
    if (!b) return null;
    const col = kindKey ? kindColor(kindKey) : HUE[b.hue] || HUE.sky;
    const done = isBlockDone(id);
    const marked = isBlockMarked(id);
    const mainBtn = h('button', {
      class: 'se-chip' + (done ? ' is-done' : ''),
      onclick: () => { select({ kind: 'block', id }); zoomToBlock(id); },
    }, done ? h('span.se-chip-chk', { title: 'Done' }, icon('check', 10)) : h('i', { style: { background: col } }), h('b', null, b.id), h('span', null, b.title), extra ? h('em', null, extra) : null);
    if (!onToggleMark) return mainBtn;
    const bmBtn = h('button', {
      class: 'se-hit-bm' + (marked ? ' on' : ''),
      title: marked ? `Bookmarked (${b.id}) — click to remove` : `Bookmark ${b.id} (${b.title}) to view later`,
      'aria-pressed': String(marked),
      onclick: (e) => {
        e.stopPropagation();
        onToggleMark({ key: `blk:${b.id}`, block_id: b.id, cell_index: b.cell_index, label: `${b.id} ${b.title}` });
      },
    }, icon('bookmark', 12));
    return h('div.se-hit-row', null, mainBtn, bmBtn);
  }

  function renderInsp() {
    clear(insp);
    if (askHits && lastAsk && !selected) { renderAsk(); return; }
    if (!selected) { insp.hidden = true; return; }
    insp.hidden = false;
    const backToAns = lastAsk ? h('button.se-back-ans', {
      type: 'button',
      title: 'Return to the map answer without losing it',
      onclick: () => { selected = null; renderAsk(); dirty = true; },
    }, '← Answer') : null;
    const close = h('button.se-insp-x', { title: 'Close', onclick: () => select(null) }, icon('x', 14));
    if (selected.kind === 'region') {
      const reg = curRegs().find((x) => x.id === selected.id);
      if (!reg) { insp.hidden = true; return; }
      const own = new Set(reg.blocks.map((b) => b.id));
      const outs = new Map(), ins = new Map();
      for (const r of rels) {
        const a = regionOf(r.from), b = regionOf(r.to);
        if (own.has(r.from) && !own.has(r.to)) outs.set(b, (outs.get(b) || 0) + 1);
        if (own.has(r.to) && !own.has(r.from)) ins.set(a, (ins.get(a) || 0) + 1);
      }
      const name = (rid) => { const x = curRegs().find((q) => q.id === rid); return x ? x.title : rid; };
      const raw = reg.raw;
      const isRepo = A.doc && A.doc.source_type === 'repo';
      const firstCellIdx = (reg.cellIndices && reg.cellIndices.length) ? reg.cellIndices[0] : (reg.blocks[0] ? reg.blocks[0].cell_index : null);
      const regCell = firstCellIdx != null ? cellsByIdx.get(firstCellIdx) : null;
      const rDone = regionDoneStats(reg);
      const regSeenPayload = () => {
        if (raw && raw.id) return { multiblock_id: raw.id, done: !rDone.allDone };
        if (isRepo && reg.filePath) return { file: reg.filePath, done: !rDone.allDone };
        if (firstCellIdx != null) return { cell_index: firstCellIdx, done: !rDone.allDone };
        return { block_ids: reg.blocks.map((b) => b.id), done: !rDone.allDone };
      };
      append(insp, [
        h('div.se-insp-hd', null,
          backToAns,
          h('span.se-tag', { style: { color: reg.color, borderColor: reg.color } }, reg.tag || (lens === 'files' ? (isRepo ? 'File' : 'Cell') : 'Group')),
          rDone.done > 0 ? h('span', { class: 'se-tag se-done-tag' + (rDone.allDone ? ' on' : '') }, rDone.allDone ? '✓ Done' : `✓ ${rDone.done}/${rDone.total}`) : null,
          close),
        h('h3', null, reg.title),
        reg.sub ? h('p.se-insp-p', null, raw ? raw.core_purpose || reg.sub : reg.sub) : null,
        raw && raw.architecture_role ? h('p.se-insp-p.dim', null, raw.architecture_role) : null,
        raw && raw.key_outcomes ? h('div.se-kv', null, h('b', null, 'Produces'), raw.key_outcomes) : null,
        h('div.se-acts', null,
          onJumpCell && firstCellIdx != null ? h('button.btn.brand.sm', {
            onclick: () => onJumpCell({ cellIndex: firstCellIdx, filePath: reg.filePath || '', region: reg }),
          }, isRepo && lens === 'files' ? 'Open file in code' : 'Open cell in code') : null,
          onToggleSeen ? h('button', {
            class: 'btn sm se-done-act' + (rDone.allDone ? ' on' : ' ghost'),
            onclick: () => onToggleSeen(regSeenPayload()),
          }, icon('check', 13), rDone.allDone ? 'Done' : 'Mark done') : null,
          onToggleMark && (reg.filePath || firstCellIdx != null) ? h('button', {
            class: 'btn sm se-mark-act' + (isRegionMarked(reg) ? ' on' : ' ghost'),
            onclick: () => onToggleMark(isRepo && reg.filePath
              ? { key: `file:${reg.filePath}`, file: reg.filePath, cell_index: firstCellIdx, label: reg.title }
              : { key: `cell:${firstCellIdx}`, cell_index: firstCellIdx, file: reg.filePath || '', label: reg.title }),
          }, icon('bookmark', 13), isRegionMarked(reg) ? 'Marked' : 'Page mark') : null,
          (ins.size || outs.size) ? h('button.btn.ghost.sm', {
            onclick: () => fitRect(regionDepBounds(reg), 1.05),
          }, 'Zoom to dependencies') : null,
          h('button.btn.ghost.sm', {
            onclick: () => fitRect({ x0: reg.x - 40, y0: reg.y - 30, x1: reg.x + reg.w + 40, y1: reg.y + reg.h + 30 }, 1.25),
          }, 'Center')),
        regCell && regCell.output ? h('div.se-sec', null,
          h('div.se-sec-h', null, `Cell Output (${regCell.output_lines || regCell.output.split('\n').length} lines)`),
          h('pre.se-code.se-out-code', null, regCell.output.slice(0, 2000) + (regCell.output.length > 2000 ? '\n…' : ''))) : null,
        ins.size ? h('div.se-sec', null, h('div.se-sec-h', null, `Gets from (${ins.size})`),
          ...Array.from(ins.entries()).sort((a, b) => b[1] - a[1]).map(([rid, n]) => h('button.se-chip.reg', { onclick: () => { select({ kind: 'region', id: rid }); const t = curRegs().find((q) => q.id === rid); if (t) fitRect({ x0: t.x - 60, y0: t.y - 40, x1: t.x + t.w + 60, y1: t.y + t.h + 40 }, 1.1); } }, h('span', null, name(rid)), h('em', null, `${n} link${n > 1 ? 's' : ''}`)))) : null,
        outs.size ? h('div.se-sec', null, h('div.se-sec-h', null, `Feeds into (${outs.size})`),
          ...Array.from(outs.entries()).sort((a, b) => b[1] - a[1]).map(([rid, n]) => h('button.se-chip.reg', { onclick: () => { select({ kind: 'region', id: rid }); const t = curRegs().find((q) => q.id === rid); if (t) fitRect({ x0: t.x - 60, y0: t.y - 40, x1: t.x + t.w + 60, y1: t.y + t.h + 40 }, 1.1); } }, h('span', null, name(rid)), h('em', null, `${n} link${n > 1 ? 's' : ''}`)))) : null,
        h('div.se-sec', null, h('div.se-sec-h', null, `Blocks (${reg.blocks.length})`), ...reg.blocks.map((b) => chipFor(b.id))),
      ]);
      return;
    }
    const b = blockById.get(selected.id);
    if (!b) { insp.hidden = true; return; }
    const cell = cellsByIdx.get(b.cell_index);
    const off = cell && A.doc.source_type === 'repo' ? cell.start_line - 1 : 0;
    const ins = rels.filter((r) => r.to === b.id && visibleRel(r));
    const outs = rels.filter((r) => r.from === b.id && visibleRel(r));
    const sys = mbById.get(b.multiblock_id);
    const code = cell ? cell.lines.filter((l) => l.n >= b.start_line && l.n <= b.end_line) : [];
    const src = (r) => (r.src === 'code' ? 'in the code' : r.src === 'both' ? 'in the code and the model' : "model's reading");
    const bDone = isBlockDone(b.id);
    const bMarked = isBlockMarked(b.id);
    append(insp, [
      h('div.se-insp-hd', null,
        backToAns,
        h('span.se-tag', { style: { color: HUE[b.hue] || HUE.sky, borderColor: HUE[b.hue] || HUE.sky } }, b.id),
        sys ? h('button.se-tag.link', { onclick: () => { setLens('systems'); select({ kind: 'region', id: 'S:' + sys.id }); } }, sys.title) : null,
        bDone ? h('span.se-tag.se-done-tag.on', null, '✓ Done') : null,
        bMarked ? h('span.se-tag.se-mark-tag.on', null, 'Page mark') : null,
        close),
      h('h3', null, b.title),
      h('div.se-where', null, `${b.cell_label} · lines ${b.start_line - off}–${b.end_line - off}`),
      h('p.se-insp-p', null, b.core_purpose || ''),
      b.codebase_role ? h('p.se-insp-p.dim', null, b.codebase_role) : null,
      h('div.se-acts', null,
        h('button.btn.brand.sm', { onclick: () => onJumpBlock && onJumpBlock(b.id) }, 'Open in code'),
        onToggleSeen ? h('button', {
          class: 'btn sm se-done-act' + (bDone ? ' on' : ' ghost'),
          onclick: () => onToggleSeen({ block_id: b.id, done: !bDone }),
        }, icon('check', 13), bDone ? 'Done' : 'Mark done') : null,
        onToggleMark ? h('button', {
          class: 'btn sm se-mark-act' + (bMarked ? ' on' : ' ghost'),
          onclick: () => onToggleMark({ key: `blk:${b.id}`, block_id: b.id, cell_index: b.cell_index, label: `${b.id} ${b.title}` }),
        }, icon('bookmark', 13), bMarked ? 'Marked' : 'Page mark') : null,
        onAddIdea ? h('button.btn.ghost.sm', { onclick: () => onAddIdea(b) }, '+ Write idea') : null,
        h('button.btn.ghost.sm', { onclick: () => fitBlocks(neighbors(b.id), 1.6) }, 'Zoom to its links')),
      ins.length ? h('div.se-sec', null, h('div.se-sec-h', null, `Gets from (${ins.length})`),
        ...ins.map((r) => h('div.se-rel', null, chipFor(r.from, (KIND[r.kind] || KIND.feeds).verb, r.kind), r.why ? h('div.se-why', null, r.why, h('span.se-src', null, ' · ' + src(r))) : null))) : null,
      outs.length ? h('div.se-sec', null, h('div.se-sec-h', null, `Feeds into (${outs.length})`),
        ...outs.map((r) => h('div.se-rel', null, chipFor(r.to, (KIND[r.kind] || KIND.feeds).verb, r.kind), r.why ? h('div.se-why', null, r.why, h('span.se-src', null, ' · ' + src(r))) : null))) : null,
      !ins.length && !outs.length ? h('p.se-insp-p.dim', null, 'No links to other blocks were found for this one.') : null,
      cell && cell.output ? h('div.se-sec', null,
        h('div.se-sec-h', null, `Cell Output (${cell.output_lines || cell.output.split('\n').length} lines)`),
        h('pre.se-code.se-out-code', null, cell.output.slice(0, 1800) + (cell.output.length > 1800 ? '\n…' : ''))) : null,
      code.length ? h('div.se-sec', null, h('div.se-sec-h', null, `Code (${code.length} lines)`),
        h('pre.se-code', null, code.slice(0, 18).map((l) => `${String(l.n - off).padStart(4)}  ${l.text}`).join('\n') + (code.length > 18 ? `\n   … ${code.length - 18} more lines` : ''))) : null,
    ]);
  }

  // ------------------------------------------------------------ ask the map

  let lastAsk = null;
  let asking = false;
  async function runAsk() {
    const q = askIn.value.trim();
    if (!q || asking || !ask) return;
    asking = true;
    askGo.classList.add('busy');
    insp.hidden = false;
    clear(insp);
    insp.append(h('div.se-insp-hd', null, h('span.se-tag', { style: { color: HUE.sun, borderColor: HUE.sun } }, 'Ask the map')),
      h('h3', null, q), h('div.se-thinking', null, h('i'), h('i'), h('i'), ' looking through the blocks'));
    try {
      const res = await ask(q);
      lastAsk = res;
      askHits = new Map((res.hits || []).map((x, i) => [x.id, i + 1]));
      selected = null;
      renderAsk();
      if (askHits.size) fitBlocks(Array.from(askHits.keys()), 1.15);
    } catch (e) {
      clear(insp);
      insp.append(h('div.se-insp-hd', null, h('span.se-tag', null, 'Ask the map'), h('button.se-insp-x', { onclick: () => clearAsk() }, icon('x', 14))),
        h('p.se-insp-p', null, (e && e.message) || 'The question could not be answered right now.'));
    } finally {
      asking = false;
      askGo.classList.remove('busy');
      dirty = true;
    }
  }
  function renderAsk() {
    clear(insp);
    insp.hidden = false;
    const res = lastAsk;
    const hits = res.hits || [];
    append(insp, [
      h('div.se-insp-hd', null,
        h('span.se-tag', { style: { color: HUE.sun, borderColor: HUE.sun } }, res.via === 'model' ? 'Answer' : 'Word matches'),
        onSaveMapAnswer ? h('button.se-ans-save', {
          type: 'button',
          title: 'Save this map answer & hits to Ideas so you never lose it',
          onclick: () => onSaveMapAnswer(res),
        }, icon('bookmark', 12), 'Save answer') : null,
        h('button.se-insp-x', { title: 'Clear', onclick: () => clearAsk() }, icon('x', 14))),
      h('h3', null, res.q),
      res.answer ? h('p.se-insp-p', null, res.answer) : null,
      hits.length ? h('div.se-sec', null, h('div.se-sec-h', null, `Where to look (${hits.length})`),
        ...hits.map((x, i) => {
          const blk = blockById.get(x.id);
          const marked = isBlockMarked(x.id);
          return h('div.se-rel', null,
            h('div.se-hit-row', null,
              h('button.se-chip.hit', {
                onclick: () => {
                  // Zoom right up close to the clicked block while keeping lastAsk alive for "← Answer"!
                  select({ kind: 'block', id: x.id });
                  zoomToBlock(x.id);
                },
              }, h('span.se-rank', null, String(i + 1)), h('b', null, x.id), h('span', null, x.title)),
              onToggleMark ? h('button', {
                class: 'se-hit-bm' + (marked ? ' on' : ''),
                title: marked ? `Bookmarked (${x.id}) — click to remove` : `Bookmark ${x.id} to view later without losing this answer`,
                'aria-pressed': String(marked),
                onclick: (e) => {
                  e.stopPropagation();
                  onToggleMark({
                    key: `blk:${x.id}`,
                    block_id: x.id,
                    cell_index: blk ? blk.cell_index : null,
                    label: `${x.id} ${x.title}`,
                  });
                },
              }, icon('bookmark', 12)) : null),
            h('div.se-why', null, x.why ? x.why + ' · ' : '', h('span.se-src', null, x.where)));
        })) : h('p.se-insp-p.dim', null, 'Nothing in the map matches that. Try other words.'),
    ]);
  }
  function clearAsk() {
    askHits = null; lastAsk = null;
    askIn.value = ''; askClear.hidden = true;
    renderInsp();
    dirty = true;
  }

  // ------------------------------------------------------------ lifecycle

  ingest(art);
  const ro = new ResizeObserver(() => resize());
  ro.observe(stage);
  requestAnimationFrame(() => {
    resize();
    if (!initialFocus || !focusTarget(initialFocus, { instant: true })) {
      fitAll(true);
    }
    raf = requestAnimationFrame(frame);
  });
  const themeObs = new MutationObserver(() => { dirty = true; });
  themeObs.observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme', 'data-scheme'] });
  const onThemeEv = () => { dirty = true; };
  addEventListener('sabha-theme', onThemeEv);

  return {
    el,
    setSearch(q) { query = (q || '').trim().toLowerCase(); dirty = true; },
    fit() { fitAll(false); },
    update(next) {
      const nb = (next.blocks || []).length, nr = (next.relations || []).length, nm = (next.multiblocks || []).length;
      if (nb === blocks.length && nr === (A.relations || []).length && nm === mbs.length) {
        A = next;
        syncSeen(next.seen);
        syncMarks(next.page_marks);
        if (selected) renderInsp();
        return;
      }
      ingest(next);
      if (selected) renderInsp();
    },
    setSeen(s) {
      if (A) A.seen = s;
      syncSeen(s);
      if (selected) renderInsp();
    },
    setMarks(m) {
      if (A) A.page_marks = m;
      syncMarks(m);
      if (selected || (askHits && lastAsk)) renderInsp();
    },
    flyToNode(id) { return focusTarget({ blockId: id }); },
    flyToCell(cellIndex, opts = {}) { return focusTarget({ cellIndex, filePath: opts.filePath || '' }); },
    flyToFile(filePath) { return focusTarget({ filePath }); },
    focusTarget(spec) { return focusTarget(spec); },
    destroy() {
      destroyed = true;
      cancelAnimationFrame(raf);
      ro.disconnect();
      themeObs.disconnect();
      removeEventListener('sabha-theme', onThemeEv);
    },
  };
}
