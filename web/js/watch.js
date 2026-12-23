// Watch mode: roster | orbit stage | stream, with the session timeline along the bottom.
import { h, icon, setText, clear } from './dom.js';
import { subscribe, getState, agents, agentById, missions, setUI, agentRate, setResearchAgents, setExtraAgents, synthCodexJob } from './store.js';
import { hueOf, fmtNum, truncate, tone } from './format.js';
import { createOrbit } from './orbit.js';
import { createStream } from './stream.js';
import { createTimeline } from './timeline.js';
import { makeResizable } from './resize.js';
import { openComposerModal } from './composer.js';
import { get } from './api.js';
import { nav } from './nav.js';
import { lotusGlyph } from './lotus.js';

// Research runs in its own process (sabha/research/run.py), not as crew missions, so Watch polls its overview and
// shows each research agent (one per track) in the roster and on the orbit's outer band.
const R_POLL_MS = 4000;
const R_STEP = { fetch: 'fetching', gate: 'checking', map: 'reading', reduce: 'writing the card', verify: 'checking quotes',
  scouting: 'searching', consolidating: 'folding cards into claims', report: 'writing its report' };
function rStation(s) {
  if (!s) return 'think';
  if (s.kind === 'worker') return s.step === 'fetch' ? 'web' : 'files';
  return s.step === 'scouting' ? 'web' : 'think';
}
function rNow(a) {
  const s = (a.now || [])[0];
  if (!s) return a.retired ? `retired after wave ${a.retired}` : a.state === 'saturated' ? 'searches ran dry' : 'waiting for papers';
  const what = R_STEP[s.step] || s.step || 'working';
  const more = a.now.length > 1 ? ` (+${a.now.length - 1})` : '';
  return s.kind === 'worker' ? `${what} · ${s.title || s.paper || ''}${more}` : `${what}${s.query ? ' · ' + s.query : ''}${more}`;
}

function agentStatus(agentId) {
  const ms = missions().filter((m) => m.agent_id === agentId);
  if (ms.some((m) => m.status === 'awaiting_approval')) return 'needs';
  if (ms.some((m) => m.status === 'running' || m.status === 'planning')) return 'running';
  const last = ms.sort((a, b) => (b.ended_ts || b.created_ts || 0) - (a.ended_ts || a.created_ts || 0))[0];
  if (last && last.status === 'failed') return 'failed';
  return 'idle';
}
// A stat rolls to its new value instead of jumping.
const calm = matchMedia('(prefers-reduced-motion: reduce)');
function countTo(el, to) {
  const from = el._n || 0;
  el._n = to;
  cancelAnimationFrame(el._raf);
  if (from === to || calm.matches || document.hidden) { setText(el, fmtNum(to)); return; }
  const t0 = performance.now();
  const step = (ts) => {
    const k = Math.min(1, Math.max(0, (ts - t0) / 700)), e = 1 - Math.pow(1 - k, 3);
    setText(el, fmtNum(Math.round(from + (to - from) * e)));
    if (k < 1) el._raf = requestAnimationFrame(step);
  };
  el._raf = requestAnimationFrame(step);
}
const STATUS_WORD = { needs: 'needs you', running: 'in session', failed: 'failed', idle: 'idle' };

export function createWatch() {
  const rows = new Map(); // agentId|'*' -> refs
  const rosterList = h('div.roster-list');
  const cxLabel = h('div.panel-label.micro', { hidden: true }, 'code codex');
  const cxList = h('div.roster-list');
  const dkLabel = h('div.panel-label.micro', { hidden: true }, 'desk');
  const dkList = h('div.roster-list');
  const rLabel = h('div.panel-label.micro', { hidden: true }, 'research');
  const rList = h('div.roster-list');
  const roster = h('aside.roster.scroll', null, h('div.panel-label.micro', null, 'the council'), rosterList, cxLabel, cxList, dkLabel, dkList, rLabel, rList);
  let rData = null, cxData = null, dkData = null, rTimer = 0, rBusy = 0, cxBusy = 0, dkBusy = 0, cxSteps = 0, dkSteps = 0;

  const canvas = h('canvas.orbit-canvas', { 'aria-label': 'Agents in orbit around the mission pool', role: 'img' });
  const stat = (label) => { const v = h('div.stat-v.display.italic', null, '0'); return { el: h('div.stat', null, v, h('div.micro', null, label)), v }; };
  const stats = { running: stat('Running'), steps: stat('Steps'), tools: stat('Tool calls'), tokens: stat('Tokens') };
  const focusChip = h('button.chip.focus-chip', { hidden: true, onclick: () => focus(null) });
  const bfCount = h('span.bf-entry-cnt', { hidden: true });
  const bfEntry = h('button.bf-entry-pill', {
    title: 'Enter BattleField: glass-box agent telemetry, model energy & discomfort, and ADITI SWM forensics',
    onclick: () => nav.openBattlefield(),
  }, h('span.bf-entry-dot'), h('span.bf-entry-txt', null, 'seeTheBattleField'), bfCount, icon('chev-right', 13));
  const refreshBfPill = () => {
    get('/api/battlefield/state').then((st) => {
      const n = (st && st.runs && st.runs.length) || 0;
      const liveN = (st && st.runs || []).filter((r) => r.status === 'running').length;
      if (liveN > 0) { setText(bfCount, `${liveN} live`); bfCount.hidden = false; bfEntry.classList.add('live'); }
      else if (n > 0) { setText(bfCount, `${n}`); bfCount.hidden = false; bfEntry.classList.remove('live'); }
      else { bfCount.hidden = true; bfEntry.classList.remove('live'); }
    }).catch(() => {});
  };
  const empty = h('div.stage-empty', { hidden: true },
    h('div.qe-mark', { 'aria-hidden': 'true' }, lotusGlyph(28)),
    h('div.qe-text', null, h('div.qe-title', null, 'The sabha is quiet.'),
      h('div.qe-sub', null, 'Give an agent a task and watch it plan, search and build, right here.')),
    h('button.btn.brand', { onclick: () => openComposerModal() }, icon('plus', 15), 'Give it a task'));
  const stage = h('section.stage', null,
    h('div.orbit-wrap', null, canvas),
    h('div.stage-top', null, focusChip),
    bfEntry,
    h('div.stage-stats', null, Object.values(stats).map((s) => s.el)),
    empty);

  let timeline = null;
  const stream = createStream({ onLive: () => timeline && timeline.clearReplay() });
  timeline = createTimeline({ onJump: (seq) => stream.jumpTo(seq) });
  const streamPanel = h('section.stream-panel', null, stream.el);
  const tlPanel = h('section.tl-panel', null, timeline.el);
  const el = h('div.view.watch', { 'data-view': 'watch' }, roster, stage, streamPanel, tlPanel);
  makeResizable(el, streamPanel);

  const orbit = createOrbit(canvas, { onFocus: (id) => focus(id), onResearch: () => nav.go('research') });

  // ---------- research, code codex & desk (polled) ----------
  let rTlAt = 0;
  async function pollAll() {
    refreshBfPill();
    await Promise.all([pollResearch(), pollCodex(), pollDesk()]);
  }
  async function pollCodex() {
    try { cxData = await get('/api/codex'); } catch { cxData = null; }
    paintCodex();
  }
  function paintCodex() {
    const list = (cxData && cxData.jobs) || [];
    const running = list.filter((j) => j.status === 'running' || j.status === 'queued');
    const focusJob = running[0] || list[0] || null;
    for (const j of running) synthCodexJob(j);
    clear(cxList);
    if (!focusJob) {
      cxLabel.hidden = true;
      cxBusy = 0; cxSteps = 0;
      setExtraAgents('cx:', {});
      orbit.setExternal('cx:', []);
      refreshAllRow(); renderStats();
      return;
    }
    const isRun = running.length > 0;
    cxLabel.hidden = false;
    const ag = focusJob.agents || {};
    const a1 = ag.line_explainer || {};
    const a2 = ag.architect || {};
    const c = focusJob.counts || {};
    const a1Run = a1.status === 'running';
    const a2Run = a2.status === 'running';
    cxBusy = (a1Run ? 1 : 0) + (a2Run ? 1 : 0);
    cxSteps = Math.ceil((c.lines_done || 0) / 36) + (c.blocks || 0) + (c.multiblocks || 0);

    const reg = {
      'cx:vyakhya': { id: 'cx:vyakhya', name: a1.name || 'Vyakhya', hue: 'sky', role: 'LOC Explainer' },
      'cx:rachana': { id: 'cx:rachana', name: a2.name || 'Rachana', hue: 'lilac', role: 'Multi-Pass Architect' },
    };
    setExtraAgents('cx:', reg);

    orbit.setExternal('cx:', isRun ? [
      { id: 'cx:vyakhya', name: a1.name || 'Vyakhya', hue: 'sky', kind: 'code codex', working: a1Run,
        now: `${a1.detail || a1.status || 'idle'} (${c.lines_done || 0}/${c.lines_total || 0} LOC)`, station: 'files' },
      { id: 'cx:rachana', name: a2.name || 'Rachana', hue: 'lilac', kind: 'code codex', working: a2Run,
        now: `${a2.detail || a2.status || 'idle'} (${c.blocks || 0} blocks · ${c.multiblocks || 0} multi-blocks)`, station: 'think' },
    ] : []);

    const head = row('cx:*', { hue: 'sky' });
    head.btn.classList.add('all');
    setText(head.name, 'Code Codex');
    setText(head.role, truncate(focusJob.title || focusJob.id, 46));
    setText(head.now, `${c.lines_done || 0}/${c.lines_total || 0} LOC · ${c.blocks || 0} blocks · ${c.multiblocks || 0} multi-blocks`);
    setText(head.statEl, isRun ? 'live' : focusJob.status);
    head.btn.dataset.status = isRun ? 'running' : focusJob.status === 'failed' ? 'failed' : 'idle';
    cxList.appendChild(head.btn);

    const r1 = row('cx:vyakhya', { hue: 'sky' });
    setText(r1.name, a1.name || 'Vyakhya');
    setText(r1.role, 'LOC Explainer');
    setText(r1.now, a1.detail || a1.status || 'idle'); r1.now.title = a1.detail || '';
    setText(r1.statEl, `${c.lines_done || 0}/${c.lines_total || 0}`);
    r1.btn.dataset.status = a1Run ? 'running' : 'idle';
    r1.btn.classList.toggle('active', getState().ui.focusAgent === 'cx:vyakhya');
    cxList.appendChild(r1.btn);

    const r2 = row('cx:rachana', { hue: 'lilac' });
    setText(r2.name, a2.name || 'Rachana');
    setText(r2.role, a2.pass ? `Pass ${a2.pass}/3` : 'Architect');
    setText(r2.now, a2.detail || a2.status || 'idle'); r2.now.title = a2.detail || '';
    setText(r2.statEl, `${c.blocks || 0} blk`);
    r2.btn.dataset.status = a2Run ? 'running' : 'idle';
    r2.btn.classList.toggle('active', getState().ui.focusAgent === 'cx:rachana');
    cxList.appendChild(r2.btn);

    refreshAllRow();
    renderStats();
  }

  async function pollDesk() {
    try { dkData = await get('/api/desk'); } catch { dkData = null; }
    paintDesk();
  }
  function paintDesk() {
    const jobs = ((dkData && dkData.jobs) || []).filter((j) => j.status === 'running' || j.status === 'planning' || j.status === 'orienting');
    clear(dkList);
    dkLabel.hidden = !jobs.length;
    dkBusy = jobs.length;
    dkSteps = jobs.reduce((acc, j) => acc + ((j.counts && j.counts.done) || 0) + ((j.counts && j.counts.findings) || 0), 0);
    const reg = {};
    const orbs = [];
    for (const j of jobs) {
      const id = 'dk:' + j.id;
      reg[id] = { id, name: truncate(j.goal || j.id, 28), hue: 'mint', role: 'Desk job' };
      orbs.push({ id, name: truncate(j.goal || j.id, 28), hue: 'mint', kind: 'desk', working: true, now: j.status, station: 'files' });
      const r = row(id, { hue: 'mint' });
      setText(r.name, truncate(j.goal || 'Desk job', 34));
      setText(r.role, j.status);
      setText(r.now, `${(j.counts && j.counts.findings) || 0} findings · ${(j.counts && j.counts.done) || 0} tasks done`);
      r.btn.dataset.status = 'running';
      dkList.appendChild(r.btn);
    }
    setExtraAgents('dk:', reg);
    orbit.setExternal('dk:', orbs);
    refreshAllRow();
    renderStats();
  }

  async function pollResearch() {
    if (!getState().system || !getState().system.research) { rData = null; paintResearch(); return; }
    try { rData = await get('/api/research'); } catch { rData = null; }
    paintResearch();
    if (Date.now() - rTlAt > 10000) {  // the timeline's research lanes: every 10 s is plenty
      rTlAt = Date.now();
      try { timeline.setResearch(await get('/api/research/timeline')); } catch { /* an older hub: no lanes */ }
    }
  }
  function paintResearch() {
    const d = rData;
    const running = !!(d && d.run && d.run.running && d.mission);
    const list = running ? (d.agents || []).filter((a) => !a.retired) : [];
    const reg = { 'r:team': { id: 'r:team', name: 'Research', hue: 'lilac', role: 'the research run' } };
    for (const a of (d && d.agents) || []) reg['r:' + a.id] = { id: 'r:' + a.id, name: a.name.replace(/^Track \d+:\s*/, ''), hue: a.hue, role: 'research' };
    setResearchAgents(reg);
    rBusy = list.filter((a) => a.now && a.now.length).length;
    orbit.setResearch(list.map((a) => ({ id: 'r:' + a.id, name: a.name, hue: a.hue, working: !!(a.now && a.now.length),
      now: rNow(a), station: rStation((a.now || [])[0]) })));
    rLabel.hidden = !running;
    clear(rList);
    if (running) {
      const m = d.mission, w = m.waves || {}, st = m.stats || {};
      const head = row('r:*', { hue: 'lilac' });
      head.btn.classList.add('all');
      setText(head.name, 'Research');
      setText(head.role, truncate(m.title || m.id, 60));
      const team = (d.team || []).map((t) => t.step).filter(Boolean);
      setText(head.now, (w.on ? `wave ${w.n}${team.length ? ' · ' + team[0] : ''} · ` : '') + `${st.cards || 0} papers · ${st.per_hour || 0}/h`);
      setText(head.statEl, st.left_m != null ? `${st.left_m}m left` : '');
      head.btn.dataset.status = 'running';
      rList.appendChild(head.btn);
      for (const a of list) {
        const r = row('r:' + a.id, { hue: a.hue });
        setText(r.name, a.name.replace(/^Track \d+:\s*/, ''));
        setText(r.role, `${a.counts.carded} card${a.counts.carded === 1 ? '' : 's'}`);
        setText(r.now, rNow(a)); r.now.title = rNow(a);
        r.btn.dataset.status = a.now && a.now.length ? 'running' : 'idle';
        rList.appendChild(r.btn);
      }
    }
    refreshAllRow();
    renderStats();
  }

  function focus(id) {
    setUI({ focusAgent: id || null, focusMission: null });
  }

  // ---------- roster ----------
  function row(id, a) {
    const ring = h('span.r-ring');
    const orb = h('span.r-orb', null, h('span.r-core'), ring);
    const name = h('span.r-name.ellipsis');
    const role = h('span.r-role.ellipsis');
    const now = h('div.r-now.ellipsis');
    const statEl = h('span.r-stat');
    const btn = h('button', { class: 'r-row' + (id === '*' ? ' all' : ''), 'data-hue': id === '*' ? 'sun' : hueOf(a), onclick: () => {
      const sid = String(id);
      if (sid.startsWith('r:')) nav.go('research');
      else if (sid === 'cx:*') nav.go('codex');
      else if (sid.startsWith('dk:')) nav.go('desk');
      else focus(sid === '*' ? null : sid);
    } },
      orb, h('div.r-text', null, h('div.r-top', null, name, role), now), statEl);
    return { btn, name, role, now, statEl, ring };
  }
  function renderRoster() {
    clear(rosterList); rows.clear();
    const all = row('*');
    setText(all.name, 'Everyone'); setText(all.role, 'the whole floor');
    rows.set('*', all); rosterList.appendChild(all.btn);
    for (const a of agents()) {
      const r = row(a.id, a);
      setText(r.name, a.name); setText(r.role, a.role || '');
      rows.set(a.id, r); rosterList.appendChild(r.btn);
    }
    if (!agents().length) rosterList.appendChild(h('div.empty-note', null, 'No one is seated yet. Open Crew to add an agent.'));
    refreshAll();
  }
  function refreshRow(id) {
    const r = rows.get(id);
    if (!r) return;
    const st = getState();
    const s = agentStatus(id);
    r.btn.dataset.status = s;
    const act = st.act.agents[id];
    const m = missions().find((x) => x.agent_id === id && (x.status === 'running' || x.status === 'planning'));
    setText(r.now, act && act.now ? truncate(act.now, 120) : STATUS_WORD[s]);
    r.now.title = act && act.now ? act.now : '';
    const rate = agentRate(id);
    setText(r.statEl, rate > 0.5 ? `${Math.round(rate)} tok/s` : m && m.stats && m.stats.steps ? `step ${m.stats.steps}` : '');
    r.btn.classList.toggle('active', st.ui.focusAgent === id);
  }
  function refreshAllRow() {
    const r = rows.get('*');
    if (!r) return;
    const ms = missions();
    const run = ms.filter((m) => tone(m.status) === 'running').length;
    const need = ms.filter((m) => m.status === 'awaiting_approval').length;
    r.btn.dataset.status = need ? 'needs' : run ? 'running' : 'idle';
    const rr = rData && rData.run && rData.run.running ? ` · research: ${rBusy} of ${(rData.agents || []).filter((a) => !a.retired).length} busy` : '';
    const cx = cxBusy ? ` · codex: ${cxBusy} running` : '';
    const dk = dkBusy ? ` · desk: ${dkBusy} running` : '';
    if ((rr || cx || dk) && !run && !need) r.btn.dataset.status = 'running';
    setText(r.now, (run || need ? `${run} running${need ? ` · ${need} need${need === 1 ? 's' : ''} you` : ''}` : (rr || cx || dk) ? 'active' : ms.length ? 'all quiet' : 'nothing yet') + cx + dk + rr);
    setText(r.statEl, '');
    r.btn.classList.toggle('active', !getState().ui.focusAgent);
  }
  function refreshAll() { for (const id of rows.keys()) id === '*' ? refreshAllRow() : refreshRow(id); }

  // ---------- stage ----------
  function renderStats() {
    const f = getState().ui.focusAgent;
    const ms = missions().filter((m) => !f || m.agent_id === f);
    let steps = 0, tools = 0, tok = 0;
    for (const m of ms) { const s = m.stats || {}; steps += s.steps || 0; tools += s.tool_calls || 0; tok += (s.prompt_tokens || 0) + (s.completion_tokens || 0); }
    countTo(stats.running.v, ms.filter((m) => tone(m.status) === 'running').length + (f ? 0 : rBusy + cxBusy + dkBusy));
    countTo(stats.steps.v, steps + (f ? 0 : cxSteps + dkSteps));
    countTo(stats.tools.v, tools);
    countTo(stats.tokens.v, tok);
    const anyActive = missions().length > 0 || !!(rData && rData.run && rData.run.running) || cxBusy > 0 || dkBusy > 0 || ((cxData && cxData.jobs && cxData.jobs.length) > 0);
    empty.hidden = anyActive || !getState().ready;
    stage.classList.toggle('quiet', !empty.hidden);  // the empty card takes the place of the stats (all zero then)
  }
  function renderFocus() {
    const { focusAgent: f, focusMission: fm } = getState().ui;
    const a = f && agentById(f);
    const m = fm && getState().missions[fm];
    focusChip.hidden = !a && !m;
    if (a || m) {
      clear(focusChip);
      focusChip.dataset.hue = hueOf(a);
      focusChip.append(h('span.dot'), m ? `Following “${truncate(m.title || m.prompt, 48)}”` : `Focused on ${a.name}`, icon('x', 12));
    }
    stream.setScope(m ? { mission: fm } : { agent: f || null });
  }

  subscribe('reset', () => { renderRoster(); renderStats(); renderFocus(); if (active) pollAll(); });  // the snapshot says whether research is on
  subscribe('agents', () => { renderRoster(); renderFocus(); });
  subscribe('codex', (ev) => {
    if (ev && ev.data && ev.data.job) {
      if (!cxData) cxData = { jobs: [] };
      const j = ev.data.job;
      const list = (cxData.jobs || []).filter((x) => x.id !== j.id);
      list.unshift(j);
      cxData.jobs = list;
      paintCodex();
    } else if (active) {
      pollCodex();
    }
  });
  subscribe('missions', ({ mission }) => { renderStats(); if (mission) refreshRow(mission.agent_id); refreshAllRow(); });
  subscribe('activity', (ev) => { if (ev && ev.agent_id) refreshRow(ev.agent_id); else refreshAll(); });
  subscribe('ui', () => { refreshAll(); paintCodex(); renderStats(); renderFocus(); });
  setInterval(() => { if (active) refreshAll(); }, 2500);

  let active = false;
  return {
    el,
    setActive(on) {
      active = on; orbit.setActive(on); timeline.setVisible(on);
      clearInterval(rTimer); rTimer = 0;
      if (on) { refreshAll(); pollAll(); rTimer = setInterval(() => { if (!document.hidden) pollAll(); }, R_POLL_MS); }
    },
  };
}
