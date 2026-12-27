"""Standalone self-contained interactive HTML artifact exporter for Sabha Code Codex.

Produces one zero-dependency .html file that works offline on any phone or desktop browser:
  - Noir dark/light theme toggle
  - 3-level Hierarchy Navigator (Multi-Blocks -> Functional Brackets -> Code Cells / LOC)
  - Visual nested bracket rails on the left margin of code lines
  - Tappable triangle (▸ / ▾) beside EVERY line of code to reveal Agent 1's explanation without clutter
  - Tappable Block & Sub-Block cards with purpose, mechanism, output evidence & clickable relation jumps
  - Collapsible Execution Output drawers per cell
  - Instant search across code, line explanations, and brackets
"""

from __future__ import annotations

import html
import json


def render_html(art: dict) -> str:
    title = html.escape(str(art.get("title") or "Sabha Code Codex"))
    # Escape </script> safely inside embedded JSON
    payload = json.dumps(art, ensure_ascii=False).replace("</", "<\\/")
    return f"""<!doctype html>
<html lang="en" data-theme="dark">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>{title} — Sabha Code Codex</title>
<style>
:root[data-theme="dark"]{{
  --bg:#000000;--card:#0A0A0C;--card2:#111114;--ink:#F5F5F7;--ink2:#A1A1AA;--ink3:#6B6B75;
  --line:#1E1E23;--wash:rgba(255,255,255,.045);--code-bg:#070709;
  --sky:#52A9FF;--mint:#3DD68C;--lilac:#A78BFA;--sun:#FFB224;--rose:#FF6BB5;--coral:#FF6369;
  --accent:#F5F5F7;--on-accent:#000;
}}
:root[data-theme="light"]{{
  --bg:#F8F7F4;--card:#F3F2EE;--card2:#FDFCFA;--ink:#18181B;--ink2:#4B4B55;--ink3:#7A7A85;
  --line:#E4E1DA;--wash:rgba(24,24,27,.045);--code-bg:#F5F4F0;
  --sky:#2563EB;--mint:#059669;--lilac:#7C3AED;--sun:#D97706;--rose:#DB2777;--coral:#DC2626;
  --accent:#18181B;--on-accent:#FDFCFA;
}}
:root[data-theme="sepia"]{{
  --bg:#F4ECD8;--card:#EFE5CE;--card2:#FAF6EB;--ink:#382F2D;--ink2:#61534D;--ink3:#87776F;
  --line:#DDD0B5;--wash:rgba(56,47,45,.05);--code-bg:#F1E8D3;
  --sky:#346B96;--mint:#2D8A62;--lilac:#7B5EA7;--sun:#9C512C;--rose:#B84C76;--coral:#C24B3E;
  --accent:#382F2D;--on-accent:#FAF6EB;
}}
:root[data-theme="sage"]{{
  --bg:#EEF3EF;--card:#E8EFEA;--card2:#F8FBF9;--ink:#1F3026;--ink2:#485F51;--ink3:#71877A;
  --line:#D2DFD6;--wash:rgba(31,48,38,.05);--code-bg:#ECF2EE;
  --sky:#2D6F96;--mint:#2E8B57;--lilac:#6D5FA3;--sun:#B57B2A;--rose:#B84C76;--coral:#C24B3E;
  --accent:#1F3026;--on-accent:#F8FBF9;
}}
:root[data-theme="eink"]{{
  --bg:#ECEAE4;--card:#E7E4DD;--card2:#F6F5F0;--ink:#1A1A1A;--ink2:#4A4A46;--ink3:#73726C;
  --line:#D4D1C8;--wash:rgba(26,26,26,.05);--code-bg:#EAE7E0;
  --sky:#2B4C7E;--mint:#1F7A54;--lilac:#5B4E8A;--sun:#A8681C;--rose:#9E3B63;--coral:#B53A30;
  --accent:#1A1A1A;--on-accent:#F6F5F0;
}}
*{{box-sizing:border-box}}
body{{margin:0;background:var(--bg);color:var(--ink);font:14px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Inter,system-ui,sans-serif;-webkit-font-smoothing:antialiased}}
code,pre,.mono{{font-family:ui-monospace,"SF Mono",Consolas,monospace}}
.top{{position:sticky;top:0;z-index:30;display:flex;flex-wrap:wrap;gap:10px;align-items:center;justify-content:space-between;
  padding:10px 16px;background:var(--bg);border-bottom:1px solid var(--line)}}
.top h1{{margin:0;font-size:15px;font-weight:600;letter-spacing:-.02em}}
.top .sub{{font-size:12px;color:var(--ink2)}}
.bar{{display:flex;gap:8px;align-items:center;flex-wrap:wrap}}
.btn{{border:1px solid var(--line);background:var(--card2);color:var(--ink);padding:6px 11px;border-radius:999px;font-size:12px;cursor:pointer;font-weight:500}}
.btn:hover{{border-color:var(--ink3)}}
.btn.on{{background:var(--accent);color:var(--on-accent);border-color:var(--accent)}}
.search{{border:1px solid var(--line);background:var(--card2);color:var(--ink);padding:6px 12px;border-radius:999px;font-size:12px;width:190px;outline:none}}
.wrap{{display:grid;grid-template-columns:300px minmax(0,1fr);min-height:calc(100vh - 54px)}}
@media(max-width:920px){{.wrap{{grid-template-columns:1fr}}.side{{position:static!important;height:auto!important;border-right:none!important;border-bottom:1px solid var(--line)}}}}
.side{{position:sticky;top:53px;height:calc(100vh - 53px);overflow:auto;border-right:1px solid var(--line);padding:14px;background:var(--card)}}
.main{{padding:16px;max-width:1080px;width:100%;margin:0 auto}}
.sec-h{{font:600 11px/1.2 ui-monospace,monospace;text-transform:uppercase;letter-spacing:.08em;color:var(--ink3);margin:14px 0 8px}}
.arch{{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:14px 16px;margin-bottom:16px}}
.arch h2{{margin:0 0 6px;font-size:16px}}
.arch p{{margin:0;color:var(--ink2);font-size:13px}}
.mb-item{{border:1px solid var(--line);border-left:3px solid var(--h);border-radius:10px;margin-bottom:8px;background:var(--bg);overflow:hidden}}
.mb-hd{{display:flex;align-items:flex-start;gap:6px;padding:8px 10px;cursor:pointer;width:100%;background:none;border:none;color:var(--ink);text-align:left;font:inherit}}
.mb-hd:hover{{background:var(--wash)}}
.mb-body{{padding:0 10px 10px 22px;display:none}}
.mb-item.open>.mb-body{{display:block}}
.mb-meta{{font-size:11px;color:var(--ink2);margin:4px 0 8px}}
.blk-nav{{display:flex;align-items:center;gap:6px;width:100%;padding:5px 7px;margin:2px 0;border:none;border-radius:7px;background:none;color:var(--ink);cursor:pointer;text-align:left;font-size:12px}}
.blk-nav:hover{{background:var(--wash)}}
.dot{{width:7px;height:7px;border-radius:50%;flex:none;background:var(--h)}}
.pill{{display:inline-flex;align-items:center;gap:4px;font:500 10.5px/1.2 ui-monospace,monospace;padding:2px 7px;border-radius:999px;border:1px solid var(--line);color:var(--ink2)}}
.cell{{border:1px solid var(--line);border-radius:14px;background:var(--card);margin-bottom:18px;overflow:hidden}}
.cell-hd{{display:flex;flex-wrap:wrap;gap:8px;align-items:center;justify-content:space-between;padding:10px 14px;border-bottom:1px solid var(--line);background:var(--card2)}}
.cell-title{{font-weight:600;font-size:13px}}
.blk-banner{{border-top:1px solid var(--line);border-bottom:1px solid var(--line);border-left:4px solid var(--h);background:color-mix(in srgb,var(--h) 9%,var(--card));padding:7px 12px}}
.blk-btn{{display:flex;align-items:center;gap:8px;width:100%;background:none;border:none;color:var(--ink);cursor:pointer;text-align:left;padding:0;font:inherit}}
.blk-card{{margin-top:8px;padding:10px 12px;border-radius:10px;background:var(--bg);border:1px solid var(--line);font-size:12.5px;display:none}}
.blk-banner.open .blk-card{{display:block}}
.blk-grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:8px;margin-top:8px}}
.kv{{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:7px 9px}}
.kv b{{display:block;font:600 10px/1.2 ui-monospace,monospace;text-transform:uppercase;color:var(--ink3);margin-bottom:3px}}
.rel-btn{{display:inline-flex;align-items:center;gap:5px;margin:3px 4px 0 0;padding:4px 8px;border-radius:8px;border:1px solid var(--line);background:var(--card2);color:var(--ink);font-size:11.5px;cursor:pointer}}
.rel-btn:hover{{border-color:var(--sky)}}
.code-wrap{{background:var(--code-bg);overflow-x:auto}}
.loc-row{{display:grid;grid-template-columns:6px 42px 24px minmax(0,1fr);align-items:start;border-bottom:1px solid color-mix(in srgb,var(--line) 45%,transparent)}}
.loc-row.hl{{background:rgba(82,169,255,.16)}}
.rail{{height:100%;background:var(--h,transparent);opacity:.85}}
.ln{{padding:3px 6px 3px 4px;text-align:right;font:11px/1.55 ui-monospace,monospace;color:var(--ink3);user-select:none}}
.tri{{border:none;background:none;color:var(--ink3);cursor:pointer;padding:2px 0;font-size:12px;line-height:1.55;width:24px;height:24px;display:flex;align-items:center;justify-content:center;border-radius:5px}}
.tri:hover{{background:var(--wash);color:var(--ink)}}
.tri.open{{color:var(--sky)}}
.code{{padding:3px 10px 3px 2px;font:12.5px/1.55 ui-monospace,monospace;white-space:pre;tab-size:4}}
.loc-exp{{grid-column:2 / -1;margin:2px 10px 8px 6px;padding:8px 11px;border-radius:9px;background:var(--card);border:1px solid var(--line);border-left:3px solid var(--sky);font-size:12.5px}}
.loc-exp .sh{{font-weight:600;color:var(--ink);margin-bottom:3px}}
.loc-exp .dt{{color:var(--ink2)}}
.sub-strip{{padding:4px 12px 4px 48px;font-size:11.5px;color:var(--ink2);background:color-mix(in srgb,var(--h) 5%,var(--code-bg));border-top:1px dashed var(--line);border-left:3px solid var(--h)}}
.out-box{{border-top:1px solid var(--line);background:var(--card)}}
.out-btn{{display:flex;align-items:center;gap:8px;width:100%;padding:8px 14px;background:none;border:none;color:var(--ink2);font:500 12px/1.3 ui-monospace,monospace;cursor:pointer;text-align:left}}
.out-pre{{margin:0;padding:10px 14px;border-top:1px solid var(--line);font:11.5px/1.45 ui-monospace,monospace;color:var(--ink2);max-height:340px;overflow:auto;white-space:pre-wrap;word-break:break-word;display:none}}
.out-box.open .out-pre{{display:block}}
.flash{{animation:fl 1.4s ease}}
@keyframes fl{{0%{{box-shadow:0 0 0 2px var(--sky)}}100%{{box-shadow:none}}}}
.se-stage{{position:relative;background:var(--code-bg);border:1px solid var(--line);border-radius:14px;overflow:auto;min-height:460px;max-height:78vh;padding:20px}}
.se-board{{position:relative;display:inline-flex;gap:42px;align-items:flex-start;min-width:100%}}
.se-svg{{position:absolute;inset:0;pointer-events:none;overflow:visible;z-index:2}}
.se-edge{{fill:none;stroke:var(--ink3);stroke-width:1.4;opacity:.26;transition:opacity .15s,stroke .15s;pointer-events:stroke;cursor:pointer}}
.se-board.hv .se-edge{{opacity:.05}}
.se-edge.up{{stroke:var(--mint);stroke-width:2.4;opacity:.95!important;stroke-dasharray:6 4;animation:sefl 1.1s linear infinite}}
.se-edge.dn{{stroke:var(--sky);stroke-width:2.4;opacity:.95!important;stroke-dasharray:6 4;animation:sefl 1.1s linear infinite}}
.se-edge.ae{{stroke:var(--lilac);stroke-width:2.8;opacity:1!important}}
@keyframes sefl{{to{{stroke-dashoffset:-20}}}}
.se-col{{position:relative;z-index:3;width:248px;flex:none;background:var(--card);border:1px solid var(--line);border-top:3px solid var(--h);border-radius:12px;padding:11px;display:flex;flex-direction:column;gap:8px}}
.se-node{{position:relative;z-index:4;width:100%;padding:8px 10px;border-radius:10px;border:1px solid var(--line);border-left:3px solid var(--h);background:var(--bg);color:var(--ink);text-align:left;cursor:pointer;transition:opacity .15s,border-color .15s}}
.se-board.hv .se-node{{opacity:.26}}
.se-board.hv .se-node.hot,.se-board.hv .se-node.ru,.se-board.hv .se-node.rd{{opacity:1}}
.se-node.hot{{border-color:var(--h);box-shadow:0 0 0 2px color-mix(in srgb,var(--h) 55%,transparent)}}.se-node.ru{{border-color:var(--mint)}}.se-node.rd{{border-color:var(--sky)}}
.se-node.done{{border-color:color-mix(in srgb,var(--mint) 55%,var(--line));border-left-color:var(--mint);background:color-mix(in srgb,var(--mint) 7%,var(--bg))}}
.se-insp-panel{{margin-bottom:10px;padding:12px 14px;border-radius:12px;background:var(--card);border:1px solid var(--line);font-size:12.5px;line-height:1.45}}
.se-insp-panel .acts{{display:flex;flex-wrap:wrap;gap:6px;margin:8px 0}}
.se-pin-bar{{display:flex;flex-wrap:wrap;align-items:center;gap:8px;padding:8px 12px;margin-bottom:10px;border-radius:12px;background:var(--card);border:1px solid var(--line);font-size:12.5px}}
.done-chk{{width:20px;height:20px;border-radius:50%;border:1.5px solid var(--line);background:var(--bg);color:transparent;display:inline-flex;align-items:center;justify-content:center;cursor:pointer;font-size:11px;font-weight:700;flex:none;padding:0}}
.done-chk:hover{{border-color:var(--mint);color:color-mix(in srgb,var(--mint) 65%,transparent)}}
.done-chk.on{{border-color:var(--mint);background:var(--mint);color:#06150E}}
.done-badge{{display:inline-flex;align-items:center;justify-content:center;width:15px;height:15px;border-radius:50%;background:var(--mint);color:#06150E;font-size:10px;font-weight:700;flex:none}}
.cell.done{{border-color:color-mix(in srgb,var(--mint) 45%,var(--line))}}
.cell.marked{{border-color:color-mix(in srgb,var(--sun) 55%,var(--line));box-shadow:inset 3px 0 0 var(--sun)}}
.blk-banner.done{{border-left-color:var(--mint);background:color-mix(in srgb,var(--mint) 8%,var(--card))}}
.mark-btn{{width:20px;height:20px;border-radius:6px;border:1px solid transparent;background:none;color:var(--ink3);display:inline-flex;align-items:center;justify-content:center;cursor:pointer;font-size:12px;flex:none;padding:0}}
.mark-btn:hover{{border-color:var(--sun);color:var(--sun)}}
.mark-btn.on{{border-color:var(--sun);background:color-mix(in srgb,var(--sun) 18%,var(--bg));color:var(--sun)}}
.see-jump{{border:1px solid color-mix(in srgb,var(--lilac) 45%,var(--line));background:color-mix(in srgb,var(--lilac) 13%,var(--card));color:var(--lilac);padding:4px 10px;border-radius:999px;font-size:11.5px;font-weight:600;cursor:pointer;white-space:nowrap}}
.see-jump:hover{{border-color:var(--lilac);color:var(--ink);background:color-mix(in srgb,var(--lilac) 24%,var(--card))}}
</style>
</head>
<body>
<header class="top">
  <div>
    <h1 id="t-title"></h1>
    <div class="sub" id="t-sub"></div>
  </div>
  <div class="bar">
    <input class="search" id="q" placeholder="Search code, blocks, LOC...">
    <button class="btn" id="b-mark-jump" style="display:none;border-color:var(--sun);color:var(--sun)"></button>
    <button class="btn on" id="b-code">Code</button>
    <button class="btn" id="b-see">SeeEverything</button>
    <button class="btn" id="b-expand">Expand LOC</button>
    <button class="btn" id="b-collapse">Collapse all</button>
    <button class="btn" id="b-theme">Theme: Noir</button>
  </div>
</header>
<div class="wrap">
  <aside class="side" id="side"></aside>
  <main class="main" id="main"></main>
</div>
<script id="codex-data" type="application/json">{payload}</script>
<script>
const ART = JSON.parse(document.getElementById('codex-data').textContent);
const HUE = {{sky:'var(--sky)',mint:'var(--mint)',lilac:'var(--lilac)',sun:'var(--sun)',rose:'var(--rose)',coral:'var(--coral)'}};
const hueOf = h => HUE[h] || 'var(--sky)';
const esc = s => String(s||'').replace(/[&<>"]/g, c => ({{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}}[c]));
const openLoc = new Set();
const openBlk = new Set();
const openMb = new Set((ART.multiblocks||[]).map(m => m.id));
const SEEN_KEY = 'sabha.codex.export.seen.' + (ART.id || 'doc');
const MARK_KEY = 'sabha.codex.export.marks.' + (ART.id || 'doc');
let seenSaved = null, markSaved = null;
try {{ seenSaved = JSON.parse(localStorage.getItem(SEEN_KEY) || 'null'); }} catch {{ seenSaved = null; }}
try {{ markSaved = JSON.parse(localStorage.getItem(MARK_KEY) || 'null'); }} catch {{ markSaved = null; }}
const initSeen = seenSaved || ART.seen || {{}};
const seenBlocks = new Set((initSeen.blocks || []).map(String));
const seenCells = new Set((initSeen.cells || []).map(Number));
let pageMarks = Array.isArray(markSaved) ? markSaved : (Array.isArray(ART.page_marks) ? [...ART.page_marks] : []);
const saveSeen = () => {{
  try {{ localStorage.setItem(SEEN_KEY, JSON.stringify({{ blocks: Array.from(seenBlocks), cells: Array.from(seenCells) }})); }} catch {{}}
}};
const saveMarks = () => {{
  try {{ localStorage.setItem(MARK_KEY, JSON.stringify(pageMarks)); }} catch {{}}
}};
const isMarkedKey = k => pageMarks.some(m => m.key === k);
function toggleMarkItem(spec) {{
  if (isMarkedKey(spec.key)) pageMarks = pageMarks.filter(m => m.key !== spec.key);
  else pageMarks = [spec, ...pageMarks.filter(m => m.key !== spec.key)];
  saveMarks(); renderHeader(); renderMain();
}}
const blocksOfCell = ci => (ART.blocks || []).filter(b => b.cell_index === Number(ci));
const isCellDone = ci => {{
  const bs = blocksOfCell(ci);
  return seenCells.has(Number(ci)) || (bs.length > 0 && bs.every(b => seenBlocks.has(b.id)));
}};
function toggleBlockDone(bid) {{
  if (seenBlocks.has(bid)) seenBlocks.delete(bid); else seenBlocks.add(bid);
  const b = blockById.get(bid);
  if (b && b.cell_index != null) {{
    const bs = blocksOfCell(b.cell_index);
    if (bs.length && bs.every(x => seenBlocks.has(x.id))) seenCells.add(Number(b.cell_index));
    else seenCells.delete(Number(b.cell_index));
  }}
  saveSeen(); renderHeader(); renderSide(); renderMain();
}}
function toggleCellDone(ci) {{
  const n = Number(ci), want = !isCellDone(n);
  if (want) seenCells.add(n); else seenCells.delete(n);
  for (const b of blocksOfCell(n)) {{ if (want) seenBlocks.add(b.id); else seenBlocks.delete(b.id); }}
  saveSeen(); renderHeader(); renderSide(); renderMain();
}}
let query = '';
let mode = 'code';
let seeFocus = null; // {{ kind: 'cell'|'block', cellIndex, blockId }}
const hidePop = () => {{}};

const blockById = new Map((ART.blocks||[]).map(b => [b.id, b]));
const mbById = new Map((ART.multiblocks||[]).map(m => [m.id, m]));

function jumpBlock(bid) {{
  hidePop();
  seeFocus = null;
  mode = 'code';
  document.getElementById('b-code').classList.add('on');
  document.getElementById('b-see').classList.remove('on');
  openBlk.add(bid);
  renderMain();
  const el = document.getElementById('blk-' + bid);
  if (el) {{
    el.scrollIntoView({{behavior:'smooth', block:'center'}});
    el.classList.add('flash');
    setTimeout(() => el.classList.remove('flash'), 1500);
  }}
}}

function jumpCell(cellIdx) {{
  hidePop();
  seeFocus = null;
  mode = 'code';
  document.getElementById('b-code').classList.add('on');
  document.getElementById('b-see').classList.remove('on');
  renderMain();
  const el = document.getElementById('cell-' + cellIdx);
  if (el) {{
    el.scrollIntoView({{behavior:'smooth', block:'start'}});
    el.classList.add('flash');
    setTimeout(() => el.classList.remove('flash'), 1600);
  }}
}}

function jumpToSeeCell(cellIdx) {{
  seeFocus = {{ kind: 'cell', cellIndex: Number(cellIdx) }};
  mode = 'see';
  document.getElementById('b-see').classList.add('on');
  document.getElementById('b-code').classList.remove('on');
  renderMain();
}}

function jumpToSeeBlock(bid) {{
  seeFocus = {{ kind: 'block', blockId: bid }};
  mode = 'see';
  document.getElementById('b-see').classList.add('on');
  document.getElementById('b-code').classList.remove('on');
  renderMain();
}}

function renderHeader() {{
  document.getElementById('t-title').textContent = ART.title || 'Sabha Code Codex';
  const s = (ART.doc && ART.doc.stats) || {{}};
  const nDone = (ART.blocks || []).filter(b => seenBlocks.has(b.id)).length;
  const doneStr = nDone ? ` · ✓ ${{nDone}}/${{(ART.blocks||[]).length}} done` : '';
  document.getElementById('t-sub').textContent =
    `${{s.cells||0}} cells · ${{s.code_lines||0}} LOC · ${{(ART.blocks||[]).length}} brackets · ${{(ART.multiblocks||[]).length}} multi-blocks · ${{(ART.relations||[]).length}} links${{doneStr}}`;
  const mj = document.getElementById('b-mark-jump');
  if (mj) {{
    if (pageMarks.length) {{
      mj.style.display = 'inline-flex';
      mj.textContent = '🔖 ' + (pageMarks[0].label || pageMarks[0].key);
      mj.onclick = () => {{
        const m = pageMarks[0];
        if (m.block_id) jumpBlock(m.block_id);
        else if (m.cell_index != null) jumpCell(m.cell_index);
      }};
    }} else {{
      mj.style.display = 'none';
    }}
  }}
}}

function renderSide() {{
  const side = document.getElementById('side');
  let html = '<div class="sec-h">Hierarchy · Multi-Blocks → Blocks</div>';
  for (const mb of (ART.multiblocks || [])) {{
    const isOpen = openMb.has(mb.id);
    html += `<div class="mb-item ${{isOpen?'open':''}}" style="--h:${{hueOf(mb.hue)}}">
      <button class="mb-hd" data-mb="${{esc(mb.id)}}">
        <span>${{isOpen?'▾':'▸'}}</span>
        <div><div style="font-weight:600;font-size:12.5px">${{esc(mb.id)}} · ${{esc(mb.title)}}</div>
        <div style="font-size:11px;color:var(--ink3)">${{(mb.block_ids||[]).length}} brackets · L${{mb.start_line}}–L${{mb.end_line}}</div></div>
      </button>
      <div class="mb-body">
        <div class="mb-meta">${{esc(mb.core_purpose)}}</div>`;
    for (const bid of (mb.block_ids || [])) {{
      const b = blockById.get(bid);
      if (!b) continue;
      const done = seenBlocks.has(b.id);
      html += `<button class="blk-nav" data-jump="${{esc(b.id)}}" style="--h:${{hueOf(b.hue)}}">
        ${{done ? '<span class="done-badge" title="Done">✓</span>' : '<span class="dot"></span>'}}
        <span class="mono" style="color:var(--ink3);font-size:11px">${{esc(b.id)}}</span>
        <span style="flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${{esc(b.title)}}</span>
      </button>`;
    }}
    html += '</div></div>';
  }}
  side.innerHTML = html;
  side.querySelectorAll('[data-mb]').forEach(el => el.onclick = () => {{
    const id = el.dataset.mb;
    if (openMb.has(id)) openMb.delete(id); else openMb.add(id);
    renderSide();
  }});
  side.querySelectorAll('[data-jump]').forEach(el => el.onclick = () => jumpBlock(el.dataset.jump));
}}

function renderSee() {{
  hidePop();
  const main = document.getElementById('main');
  const mbs = (ART.multiblocks || []).length ? ART.multiblocks : [{{id:'ALL',title:'All Brackets',hue:'sky',core_purpose:'',block_ids:(ART.blocks||[]).map(b=>b.id)}}];
  const rels = ART.relations || [];
  let pinHtml = '';
  if (seeFocus) {{
    if (seeFocus.kind === 'cell') {{
      const cell = ((ART.doc && ART.doc.cells) || []).find(c => c.index === seeFocus.cellIndex);
      const lbl = cell ? `${{cell.label}} — ${{cell.title || ''}}` : `Cell ${{seeFocus.cellIndex}}`;
      pinHtml = `<div class="se-pin-bar"><span class="pill" style="border-color:var(--lilac);color:var(--lilac)">Focused Cell</span><strong>${{esc(lbl)}}</strong><span style="margin-left:auto;display:flex;gap:6px"><button class="btn" id="se-back-cell">← Back to cell</button><button class="btn" id="se-clr-pin">Show all</button></span></div>`;
    }} else if (seeFocus.kind === 'block') {{
      const fb = blockById.get(seeFocus.blockId);
      const lbl = fb ? `${{fb.id}} · ${{fb.title}}` : seeFocus.blockId;
      pinHtml = `<div class="se-pin-bar"><span class="pill" style="border-color:var(--lilac);color:var(--lilac)">Focused Block</span><strong>${{esc(lbl)}}</strong><span style="margin-left:auto;display:flex;gap:6px"><button class="btn" id="se-back-blk">← Back to code</button><button class="btn" id="se-clr-pin">Show all</button></span></div>`;
    }}
  }}
  let html = pinHtml + '<div id="se-insp-host"></div><div class="se-stage" id="se-stage"><div class="se-board" id="se-board"><svg class="se-svg" id="se-svg"></svg>';
  for (const mb of mbs) {{
    html += `<div class="se-col" style="--h:${{hueOf(mb.hue)}}"><div style="border-bottom:1px solid var(--line);padding-bottom:6px"><span class="pill" style="border-color:var(--h);color:var(--h)">${{esc(mb.id)}}</span> <strong style="font-size:12.5px">${{esc(mb.title)}}</strong></div>`;
    for (const bid of (mb.block_ids||[])) {{
      const b = blockById.get(bid); if (!b) continue;
      const up = rels.filter(r=>r.to===b.id).length, dn = rels.filter(r=>r.from===b.id).length;
      const done = seenBlocks.has(b.id);
      html += `<button class="se-node ${{done?'done':''}}" data-bid="${{esc(b.id)}}" style="--h:${{hueOf(b.hue)}}"><div style="display:flex;justify-content:space-between;align-items:center;gap:4px;font-size:11px"><span style="display:inline-flex;align-items:center;gap:5px"><span class="pill" style="border-color:var(--h);color:var(--h)">${{esc(b.id)}}</span>${{done?'<span class="done-badge" title="Done">✓</span>':''}}</span><span class="mono" style="color:var(--ink3)">${{esc(b.cell_label)}}</span></div><div style="font-weight:600;font-size:12px;margin:4px 0 3px">${{esc(b.title)}}</div><div class="mono" style="font-size:10.5px;color:var(--ink3)">L${{b.start_line}}–L${{b.end_line}} · ←${{up}} · ${{dn}}→</div></button>`;
    }}
    html += '</div>';
  }}
  html += '</div></div>';
  main.innerHTML = html;
  const board = document.getElementById('se-board');
  const svg = document.getElementById('se-svg');
  const inspHost = document.getElementById('se-insp-host');
  const nodes = new Map();
  board.querySelectorAll('[data-bid]').forEach(n => nodes.set(n.dataset.bid, n));
  const edges = [];
  const clr = () => {{ board.classList.remove('hv'); nodes.forEach(n=>n.classList.remove('hot','ru','rd')); edges.forEach(e=>e.el.classList.remove('up','dn','ae')); inspHost.innerHTML = ''; }};
  const posOf = el => {{ let x=0,y=0,c=el; while(c&&c!==board){{x+=c.offsetLeft;y+=c.offsetTop;c=c.offsetParent;}} return {{x,y,w:el.offsetWidth,h:el.offsetHeight}}; }};
  const renderClickDetail = () => {{
    if (!seeFocus || seeFocus.kind !== 'block') {{ inspHost.innerHTML = ''; return; }}
    const b = blockById.get(seeFocus.blockId);
    if (!b) {{ inspHost.innerHTML = ''; return; }}
    const done = seenBlocks.has(b.id);
    const ins = rels.filter(r => r.to === b.id), outs = rels.filter(r => r.from === b.id);
    inspHost.innerHTML = `<div class="se-insp-panel">
      <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
        <span class="pill" style="border-color:${{hueOf(b.hue)}};color:${{hueOf(b.hue)}}">${{esc(b.id)}}</span>
        <strong>${{esc(b.title)}}</strong>
        <span class="mono" style="font-size:11px;color:var(--ink3)">${{esc(b.cell_label)}} · L${{b.start_line}}–L${{b.end_line}}</span>
        <button class="btn" style="margin-left:auto" id="se-det-close">Close</button>
      </div>
      <div style="color:var(--ink2);margin-top:6px">${{esc(b.core_purpose)}}</div>
      ${{b.codebase_role ? `<div style="margin-top:4px;color:var(--ink2)">${{esc(b.codebase_role)}}</div>` : ''}}
      <div class="acts">
        <button class="btn on" id="se-det-open">Open in code</button>
        <button class="btn ${{done?'on':''}}" id="se-det-done">${{done?'✓ Done':'Mark done'}}</button>
      </div>
      ${{ins.length ? `<div style="margin-top:6px"><span class="mono" style="font-size:10.5px;color:var(--ink3)">GETS FROM (${{ins.length}}): </span>${{ins.map(r => `<button class="rel-btn" data-sel-blk="${{esc(r.from)}}">← ${{esc(r.kind)}} <b>${{esc(r.from)}}</b></button>`).join('')}}</div>` : ''}}
      ${{outs.length ? `<div style="margin-top:6px"><span class="mono" style="font-size:10.5px;color:var(--ink3)">FEEDS INTO (${{outs.length}}): </span>${{outs.map(r => `<button class="rel-btn" data-sel-blk="${{esc(r.to)}}">→ ${{esc(r.kind)}} <b>${{esc(r.to)}}</b></button>`).join('')}}</div>` : ''}}
    </div>`;
    document.getElementById('se-det-close').onclick = () => {{ seeFocus = null; renderSee(); }};
    document.getElementById('se-det-open').onclick = () => jumpBlock(b.id);
    document.getElementById('se-det-done').onclick = () => toggleBlockDone(b.id);
    inspHost.querySelectorAll('[data-sel-blk]').forEach(el => el.onclick = () => {{ seeFocus = {{ kind: 'block', blockId: el.dataset.selBlk }}; renderSee(); }});
  }};
  const applyPin = (scrollIt) => {{
    clr();
    if (!seeFocus) return;
    const hotIds = new Set();
    if (seeFocus.kind === 'cell') {{
      for (const b of (ART.blocks || [])) if (b.cell_index === seeFocus.cellIndex) hotIds.add(b.id);
    }} else if (seeFocus.kind === 'block' && nodes.has(seeFocus.blockId)) {{
      hotIds.add(seeFocus.blockId);
    }}
    if (!hotIds.size) return;
    board.classList.add('hv');
    let firstEl = null;
    hotIds.forEach(id => {{ const ne = nodes.get(id); if (ne) {{ ne.classList.add('hot'); if (!firstEl) firstEl = ne; }} }});
    edges.forEach(it => {{
      if (hotIds.has(it.r.to) && !hotIds.has(it.r.from)) {{ it.el.classList.add('up'); if (nodes.get(it.r.from)) nodes.get(it.r.from).classList.add('ru'); }}
      else if (hotIds.has(it.r.from) && !hotIds.has(it.r.to)) {{ it.el.classList.add('dn'); if (nodes.get(it.r.to)) nodes.get(it.r.to).classList.add('rd'); }}
      else if (hotIds.has(it.r.from) && hotIds.has(it.r.to)) {{ it.el.classList.add('ae'); }}
    }});
    renderClickDetail();
    if (scrollIt && firstEl) firstEl.scrollIntoView({{ behavior: 'smooth', block: 'center', inline: 'center' }});
  }};
  requestAnimationFrame(() => {{
    svg.setAttribute('viewBox', `0 0 ${{board.scrollWidth}} ${{board.scrollHeight}}`);
    svg.style.width = board.scrollWidth + 'px'; svg.style.height = board.scrollHeight + 'px';
    rels.forEach((r, idx) => {{
      const fe = nodes.get(r.from), te = nodes.get(r.to); if (!fe || !te) return;
      const a = posOf(fe), b = posOf(te), same = Math.abs(a.x - b.x) < 20;
      let d = '';
      if (same) {{ const s = idx%2===0?1:-1, x1=s>0?a.x+a.w:a.x, y1=a.y+a.h/2, x2=s>0?b.x+b.w:b.x, y2=b.y+b.h/2, g=(26+Math.min(44,Math.abs(y2-y1)*0.16))*s; d=`M ${{x1}} ${{y1}} C ${{x1+g}} ${{y1}}, ${{x2+g}} ${{y2}}, ${{x2}} ${{y2}}`; }}
      else {{ const rt = b.x > a.x, x1=rt?a.x+a.w:a.x, y1=a.y+a.h/2, x2=rt?b.x:b.x+b.w, y2=b.y+b.h/2, dx=Math.max(46,Math.abs(x2-x1)*0.42); d=`M ${{x1}} ${{y1}} C ${{rt?x1+dx:x1-dx}} ${{y1}}, ${{rt?x2-dx:x2+dx}} ${{y2}}, ${{x2}} ${{y2}}`; }}
      const p = document.createElementNS('http://www.w3.org/2000/svg', 'path');
      p.setAttribute('d', d); p.setAttribute('class', 'se-edge');
      p.onclick = () => {{ seeFocus = {{ kind: 'block', blockId: r.to }}; applyPin(true); }};
      edges.push({{el:p, r}}); svg.appendChild(p);
    }});
    if (seeFocus) applyPin(true);
    const backCell = document.getElementById('se-back-cell');
    if (backCell) backCell.onclick = () => jumpCell(seeFocus.cellIndex);
    const backBlk = document.getElementById('se-back-blk');
    if (backBlk) backBlk.onclick = () => jumpBlock(seeFocus.blockId);
    const clrPin = document.getElementById('se-clr-pin');
    if (clrPin) clrPin.onclick = () => {{ seeFocus = null; renderSee(); }};
  }});
  nodes.forEach((n, bid) => {{
    n.onclick = () => {{
      if (seeFocus && seeFocus.kind === 'block' && seeFocus.blockId === bid) {{ seeFocus = null; renderSee(); return; }}
      seeFocus = {{ kind: 'block', blockId: bid }};
      applyPin(false);
    }};
  }});
}}

function renderMain() {{
  if (mode === 'see') {{ renderSee(); return; }}
  hidePop();
  const main = document.getElementById('main');
  const q = query.trim().toLowerCase();
  let html = '';
  if (ART.architecture) {{
    html += `<section class="arch">
      <div class="sec-h" style="margin-top:0">Global Architecture · Agent 2 Multi-Pass Synthesis</div>
      <h2>${{esc(ART.architecture.headline)}}</h2>
      <p>${{esc(ART.architecture.summary)}}</p>
    </section>`;
  }}

  const blocksByCell = new Map();
  for (const b of (ART.blocks || [])) {{
    if (!blocksByCell.has(b.cell_index)) blocksByCell.set(b.cell_index, []);
    blocksByCell.get(b.cell_index).push(b);
  }}
  const lex = ART.line_explanations || {{}};

  for (const cell of ((ART.doc && ART.doc.cells) || [])) {{
    if (cell.cell_type === 'markdown') {{
      if (q && !(cell.markdown || '').toLowerCase().includes(q)) continue;
      html += `<article class="cell" id="cell-${{cell.index}}" style="padding:14px 18px"><pre style="margin:0;white-space:pre-wrap;font:13.5px/1.6 inherit;color:var(--ink)">${{esc(cell.markdown || '')}}</pre></article>`;
      continue;
    }}
    const cBlocks = blocksByCell.get(cell.index) || [];
    const blockStart = new Map(cBlocks.map(b => [b.start_line, b]));
    const blockForLine = n => cBlocks.find(b => n >= b.start_line && n <= b.end_line);
    const subStart = new Map();
    for (const b of cBlocks) {{
      for (const sb of (b.sub_blocks || [])) subStart.set(sb.start_line, {{sb, b}});
    }}

    if (q) {{
      const cellMatch = (cell.title||'').toLowerCase().includes(q)
        || cell.lines.some(l => l.text.toLowerCase().includes(q) || ((lex[String(l.n)]&&lex[String(l.n)].detail)||'').toLowerCase().includes(q))
        || cBlocks.some(b => (b.title + ' ' + b.core_purpose).toLowerCase().includes(q));
      if (!cellMatch) continue;
    }}

    const cBlockIds = new Set(cBlocks.map(b => b.id));
    const cLinks = (ART.relations || []).filter(r => cBlockIds.has(r.from) || cBlockIds.has(r.to)).length;
    const cDone = isCellDone(cell.index);
    const cMarked = isMarkedKey('cell:' + cell.index);
    html += `<article class="cell ${{cDone?'done':''}} ${{cMarked?'marked':''}}" id="cell-${{cell.index}}">
      <div class="cell-hd">
        <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap"><button class="done-chk ${{cDone?'on':''}}" data-done-cell="${{cell.index}}" title="${{cDone?'Marked done — click to uncheck':'Mark cell as done'}}">✓</button><button class="mark-btn ${{cMarked?'on':''}}" data-mark-cell="${{cell.index}}" data-mark-label="${{esc(cell.label + (cell.page_start ? ' · p.' + cell.page_start : ''))}}" title="${{cMarked?'Page marked — click to remove':'Page mark this cell'}}">🔖</button><span class="pill">${{esc(cell.label)}}</span> <span class="cell-title">${{esc(cell.title)}}</span></div>
        <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
          <span class="mono" style="font-size:11px;color:var(--ink3)">L${{cell.start_line}}–L${{cell.end_line}} · p.${{cell.page_start}}</span>
          <button class="see-jump" data-see-cell="${{cell.index}}" title="Jump directly to this cell in SeeEverything to see its dependencies">SeeEverything${{cLinks ? ` · ${{cLinks}}` : ''}} ↗</button>
        </div>
      </div><div class="code-wrap">`;

    for (const ln of cell.lines) {{
      const bStart = blockStart.get(ln.n);
      if (bStart) {{
        const isOpen = openBlk.has(bStart.id);
        const bDone = seenBlocks.has(bStart.id);
        const mb = mbById.get(bStart.multiblock_id);
        html += `<div class="blk-banner ${{isOpen?'open':''}} ${{bDone?'done':''}}" id="blk-${{esc(bStart.id)}}" style="--h:${{hueOf(bStart.hue)}}">
          <div style="display:flex;align-items:center;gap:8px">
          <button class="done-chk ${{bDone?'on':''}}" data-done-blk="${{esc(bStart.id)}}" title="${{bDone?'Marked done — click to uncheck':'Mark block as done'}}">✓</button>
          <button class="blk-btn" style="flex:1;min-width:0" data-blk="${{esc(bStart.id)}}">
            <span>${{isOpen?'▾':'▸'}}</span>
            <span class="pill" style="border-color:var(--h);color:var(--h)">${{esc(bStart.id)}}</span>
            <strong style="font-size:12.5px">${{esc(bStart.title)}}</strong>
            <span class="mono" style="font-size:11px;color:var(--ink3)">L${{bStart.start_line}}–L${{bStart.end_line}}</span>
            ${{mb ? `<span class="pill" style="margin-left:auto">${{esc(mb.id)}} · ${{esc(mb.title)}}</span>` : ''}}
          </button>
          <button class="see-jump" style="padding:2px 8px;font-size:11px" data-see-blk="${{esc(bStart.id)}}" title="Trace this block directly in SeeEverything">Map ↗</button>
          </div>
          <div class="blk-card">
            <div style="margin-bottom:6px"><strong>Core Purpose:</strong> ${{esc(bStart.core_purpose)}}</div>
            ${{bStart.codebase_role ? `<div style="margin-bottom:6px;color:var(--ink2)"><strong>Role in Codebase (Pass 2/3):</strong> ${{esc(bStart.codebase_role)}}</div>` : ''}}
            ${{bStart.how ? `<div style="margin-bottom:6px;color:var(--ink2)"><strong>Mechanism:</strong> ${{esc(bStart.how)}}</div>` : ''}}
            <div class="blk-grid">
              ${{(bStart.inputs||[]).length ? `<div class="kv"><b>Inputs</b>${{esc(bStart.inputs.join(', '))}}</div>` : ''}}
              ${{(bStart.outputs||[]).length ? `<div class="kv"><b>Outputs</b>${{esc(bStart.outputs.join(', '))}}</div>` : ''}}
              ${{bStart.output_evidence ? `<div class="kv"><b>Execution Output Link</b>${{esc(bStart.output_evidence)}}</div>` : ''}}
            </div>
            ${{((bStart.upstream||[]).length || (bStart.downstream||[]).length) ? `<div style="margin-top:8px">
              <div class="sec-h" style="margin:0 0 4px">Cross-Bracket Relationships</div>
              ${{(bStart.upstream||[]).map(r => `<button class="rel-btn" data-jump="${{esc(r.id)}}">← ${{esc(r.kind)}} from <b>${{esc(r.id)}}</b> (${{esc(r.title)}}): ${{esc(r.why)}}</button>`).join('')}}
              ${{(bStart.downstream||[]).map(r => `<button class="rel-btn" data-jump="${{esc(r.id)}}">→ ${{esc(r.kind)}} <b>${{esc(r.id)}}</b> (${{esc(r.title)}}): ${{esc(r.why)}}</button>`).join('')}}
            </div>` : ''}}
          </div>
        </div>`;
      }}

      const ss = subStart.get(ln.n);
      if (ss) {{
        html += `<div class="sub-strip" style="--h:${{hueOf(ss.b.hue)}}"><strong>${{esc(ss.sb.id||'')}} ${{esc(ss.sb.title)}}</strong> — ${{esc(ss.sb.purpose)}}</div>`;
      }}

      const blk = blockForLine(ln.n);
      const ex = lex[String(ln.n)];
      const hasText = ln.text.trim().length > 0;
      const isOpen = openLoc.has(ln.n);
      const hl = q && (ln.text.toLowerCase().includes(q) || (ex && ex.detail.toLowerCase().includes(q)));
      html += `<div class="loc-row ${{hl?'hl':''}}" style="--h:${{blk ? hueOf(blk.hue) : 'transparent'}}">
        <div class="rail"></div>
        <div class="ln">${{ln.n}}</div>
        ${{hasText && ex ? `<button class="tri ${{isOpen?'open':''}}" data-loc="${{ln.n}}" title="${{esc(ex.short)}}">${{isOpen?'▾':'▸'}}</button>` : '<div></div>'}}
        <div class="code">${{esc(ln.text || ' ')}}</div>
        ${{isOpen && ex ? `<div class="loc-exp"><div class="sh">${{esc(ex.short)}} <span class="pill">${{esc(ex.role)}}</span></div><div class="dt">${{esc(ex.detail)}}</div></div>` : ''}}
      </div>`;
    }}

    html += '</div>';
    if (cell.output) {{
      html += `<div class="out-box"><button class="out-btn" data-out="1">▸ Execution Output (${{cell.output_lines}} lines)</button><pre class="out-pre">${{esc(cell.output)}}</pre></div>`;
    }}
    html += '</article>';
  }}
  main.innerHTML = html;

  main.querySelectorAll('[data-loc]').forEach(el => el.onclick = () => {{
    const n = Number(el.dataset.loc);
    if (openLoc.has(n)) openLoc.delete(n); else openLoc.add(n);
    renderMain();
  }});
  main.querySelectorAll('[data-blk]').forEach(el => el.onclick = () => {{
    const id = el.dataset.blk;
    if (openBlk.has(id)) openBlk.delete(id); else openBlk.add(id);
    renderMain();
  }});
  main.querySelectorAll('[data-jump]').forEach(el => el.onclick = () => jumpBlock(el.dataset.jump));
  main.querySelectorAll('[data-see-cell]').forEach(el => el.onclick = () => jumpToSeeCell(el.dataset.seeCell));
  main.querySelectorAll('[data-see-blk]').forEach(el => el.onclick = e => {{ e.stopPropagation(); jumpToSeeBlock(el.dataset.seeBlk); }});
  main.querySelectorAll('[data-done-cell]').forEach(el => el.onclick = e => {{ e.stopPropagation(); toggleCellDone(el.dataset.doneCell); }});
  main.querySelectorAll('[data-done-blk]').forEach(el => el.onclick = e => {{ e.stopPropagation(); toggleBlockDone(el.dataset.doneBlk); }});
  main.querySelectorAll('[data-mark-cell]').forEach(el => el.onclick = e => {{ e.stopPropagation(); toggleMarkItem({{ key: 'cell:' + el.dataset.markCell, cell_index: Number(el.dataset.markCell), label: el.dataset.markLabel || ('Cell ' + el.dataset.markCell) }}); }});
  main.querySelectorAll('[data-out]').forEach(el => el.onclick = () => el.parentElement.classList.toggle('open'));
}}

document.getElementById('q').oninput = e => {{ query = e.target.value; renderMain(); }};
document.getElementById('b-code').onclick = () => {{ mode = 'code'; document.getElementById('b-code').classList.add('on'); document.getElementById('b-see').classList.remove('on'); renderMain(); }};
document.getElementById('b-see').onclick = () => {{ mode = 'see'; document.getElementById('b-see').classList.add('on'); document.getElementById('b-code').classList.remove('on'); renderMain(); }};
document.getElementById('b-expand').onclick = () => {{
  for (const k of Object.keys(ART.line_explanations || {{}})) openLoc.add(Number(k));
  renderMain();
}};
document.getElementById('b-collapse').onclick = () => {{ openLoc.clear(); openBlk.clear(); renderMain(); }};
const EXP_THEMES = [['dark','Noir'],['light','Daylight'],['sepia','Sepia'],['sage','Sage'],['eink','E-Ink']];
document.getElementById('b-theme').onclick = () => {{
  const r = document.documentElement;
  const idx = EXP_THEMES.findIndex(x => x[0] === r.dataset.theme);
  const next = EXP_THEMES[(idx + 1) % EXP_THEMES.length];
  r.dataset.theme = next[0];
  document.getElementById('b-theme').textContent = 'Theme: ' + next[1];
}};

renderHeader(); renderSide(); renderMain();
</script>
</body>
</html>"""
