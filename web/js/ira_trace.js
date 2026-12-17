// Live walk-through of what Ira is doing in this turn: every context read, model hop and tool call as a
// row that changes state in place (running → done / failed / waiting for approval), with real elapsed
// time. Only actual state transitions are shown: no invented milestones, no private reasoning.
//
// const trace = createTrace({ onStop, openRef }); bubble.append(trace.el);
// trace.apply(stepPayload)  trace.finish(state, metrics)  trace.destroy()

import { h } from './dom.js';

const GLYPH = { running: '', queued: '', waiting: '⏳', succeeded: '✓', partial: '◐', failed: '✕', cancelled: '–', launched: '↗' };
const fmt = (ms) => (ms < 1000 ? `${Math.max(0, Math.round(ms / 10) * 10)} ms` : `${(ms / 1000).toFixed(ms < 10000 ? 1 : 0)} s`);

export function createTrace({ onStop, openRef } = {}) {
  const rows = new Map();
  const list = h('ol.ira-trace-list');
  const head = h('div.ira-trace-head');
  const verb = h('span.ira-trace-verb', null, 'Working');
  const clock = h('span.ira-trace-clock', null, '');
  const stop = h('button.ira-trace-stop', { type: 'button', title: 'Stop (Esc)', onclick: () => onStop?.() }, 'Stop');
  const toggle = h('button.ira-trace-toggle', { type: 'button', 'aria-expanded': 'true' }, '');
  head.append(h('span.ira-trace-pulse', { 'aria-hidden': 'true' }), verb, clock, toggle, stop);
  const el = h('div.ira-trace.is-live', { role: 'group', 'aria-label': 'What Ira is doing' }, head, list);
  const t0 = performance.now();
  let raf = 0,
    ended = false,
    collapsed = false;
  toggle.onclick = () => {
    collapsed = !collapsed;
    el.classList.toggle('is-collapsed', collapsed);
    toggle.setAttribute('aria-expanded', String(!collapsed));
  };

  function tickClock() {
    if (ended) return;
    clock.textContent = fmt(performance.now() - t0);
    for (const r of rows.values()) if (r.state === 'running' || r.state === 'waiting') r.time.textContent = fmt(performance.now() - r.since);
    raf = requestAnimationFrame(tickClock);
  }
  raf = requestAnimationFrame(tickClock);

  function apply(step) {
    if (!step?.step_id) return;
    let r = rows.get(step.step_id);
    if (!r) {
      const glyph = h('span.ira-trace-glyph', { 'aria-hidden': 'true' });
      const label = h('span.ira-trace-label');
      const time = h('span.ira-trace-time');
      const note = h('div.ira-trace-note');
      const attrs = { 'data-kind': step.kind || 'step' };
      if (step.parent) attrs['data-parent'] = step.parent; // a phase inside a tool call (search angles, pages read)
      const li = h('li.ira-trace-row', attrs, glyph, label, time, note);
      r = { li, glyph, label, time, note, since: performance.now() - (step.elapsed_ms || 0), state: '' };
      rows.set(step.step_id, r);
      list.append(li);
      requestAnimationFrame(() => li.classList.add('is-in'));
    }
    r.state = step.state;
    r.li.dataset.state = step.state;
    r.glyph.textContent = GLYPH[step.state] ?? '';
    r.label.textContent = step.label || step.kind;
    if (step.elapsed_ms != null && step.state !== 'running') r.time.textContent = fmt(step.elapsed_ms);
    r.note.textContent = step.summary && step.state !== 'running' ? step.summary : '';
    r.note.hidden = !r.note.textContent;
    if (step.detail && !r.chips) {
      // What a long search is actually doing: the angles it is trying and the sites it is reading.
      const d = step.detail;
      const items = [
        ...(d.queries || []).slice(0, 5).map((q) => h('span.ira-trace-chip.is-query', { title: q }, '“' + q + '”')),
        ...(d.domains || []).slice(0, 6).map((x) => h('span.ira-trace-chip.is-site', null, x)),
      ];
      if (items.length) {
        r.chips = h('div.ira-trace-chips', null, ...items);
        r.li.append(r.chips);
      }
    }
    const ref = step.ref;
    if (ref && openRef && !r.link && (ref.web_scout_id || ref.task_id || ref.studio || ref.scout_job_id || ref.tab === 'research')) {
      r.link = h('button.ira-trace-link', { type: 'button', onclick: () => openRef(ref) }, 'Open');
      r.li.append(r.link);
    }
    if (step.state === 'running') verb.textContent = step.label || 'Working';
    // keep the newest activity in view without stealing focus
    r.li.scrollIntoView?.({ block: 'nearest' });
  }

  function finish(state = 'done', metrics = {}) {
    ended = true;
    cancelAnimationFrame(raf);
    el.classList.remove('is-live');
    el.dataset.end = state;
    stop.remove();
    const n = rows.size;
    const total = metrics.end ?? performance.now() - t0;
    verb.textContent =
      state === 'cancelled' ? 'Stopped' : state === 'failed' ? 'Something failed' : n ? `${n} step${n === 1 ? '' : 's'}` : 'Answered';
    clock.textContent = fmt(total) + (metrics.first_text != null ? ` · first words ${fmt(metrics.first_text)}` : '');
    // running rows that never closed (stopped mid-way) read as cancelled
    for (const [id, r] of rows) if (r.state === 'running' || r.state === 'queued') apply({ step_id: id, state: 'cancelled', label: r.label.textContent });
    if (n <= 1) {
      collapsed = true;
      el.classList.add('is-collapsed');
      toggle.setAttribute('aria-expanded', 'false');
    }
  }

  return {
    el,
    apply,
    finish,
    get size() {
      return rows.size;
    },
    destroy() {
      ended = true;
      cancelAnimationFrame(raf);
      el.remove();
    },
  };
}
