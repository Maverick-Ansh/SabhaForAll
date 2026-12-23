// BattleField Film: turns an append-only event log into a scrubbable multi-agent + SWM replay.
// Supports 1,000+ interactions via content-visibility blocks, sparse index jump-tables,
// token-level Energy / Discomfort / Conflict shading, and inline ADITI SWM gate cards.

export const h = (tag, cls, ...kids) => {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  for (const k of kids) if (k != null && k !== false) e.append(k);
  return e;
};
export const num = (n) => Number(n || 0).toLocaleString('en-US');
export const secs = (s) => (s < 59.95 ? `${Math.round(s * 10) / 10}s` : `${Math.floor(Math.round(s) / 60)}m ${Math.round(s) % 60}s`);
export const clock = (s) => `${Math.floor(s / 60)}:${(s % 60).toFixed(1).padStart(4, '0')}`.replace(':60.0', ':59.9');
export const short = (m) => (m || '').replace(/^fleet:/, '').replace(/\s*\(Sabha Fleet\)\s*$/i, '').split('/').pop();

const ROLE = { bare: 'Bare (SWM-Gated)', deepseek: 'DeepSeek Harness', sakana: 'Sakana Code', world: 'World Model' };
const GAP = 700;
const SAID = [0.12, 0.6, 1.5, 3];
const READ = [0.4, 2, 5, 9];
const level = (v, cut) => { let i = 0; while (i < 4 && v >= cut[i]) i++; return i; };
const discLevel = (d) => (d >= 0.65 ? 4 : d >= 0.45 ? 3 : d >= 0.28 ? 2 : d >= 0.14 ? 1 : 0);

function inFile(code) {
  let until = null;
  for (const line of code.split('\n')) {
    if (until !== null) { if (line.trim() === until) until = null; }
    else until = line.match(/<<-?\s*(['"]?)([A-Za-z_]\w*)\1/)?.[2] ?? null;
  }
  return until !== null;
}

const td = new TextDecoder();
const unhex = (s) => Uint8Array.from(s.match(/../g) || [], (b) => parseInt(b, 16));

export class Film {
  constructor(cols) {
    this.cols = cols;
    this.voc = {};
    this.ticks = [];
    this.actors = {};
    this.order = [];
    this.meta = null;
    this.rt = 0;
    this.lastT = 0;
    this.cur = -1;
    this.models = {};
    this.turns = [];
    this.swmEvents = [];
    this.hotspots = [];
    this.inkMode = 'discomfort'; // discomfort | surprise | conflict | energy
  }

  word(id) { const v = this.voc[id]; return v === undefined ? '' : typeof v === 'string' ? v : v[0]; }
  gloss(id) { const v = this.voc[id]; return Array.isArray(v) ? v[1] : ''; }
  text(ids) {
    let out = '', held = [];
    const flush = () => { if (held.length) { out += td.decode(Uint8Array.from(held)); held = []; } };
    for (const i of ids) {
      const w = this.word(i);
      if (w[0] === '\0') held.push(...unhex(w.slice(1))); else { flush(); out += w; }
    }
    flush();
    return out;
  }

  setInkMode(mode) {
    this.inkMode = mode;
    for (const t of this.ticks) {
      if (!t.rec || !t.rec.el || !t.rec.said) continue;
      const ev = t.rec.ev;
      const lv = this._tokLevel(ev, t.rec.bits);
      const isMk = t.rec.el.classList.contains('mk');
      const isCur = t.rec.el.classList.contains('cur');
      const isX = t.rec.el.classList.contains('x');
      t.rec.el.className = `s${lv}${this._tokTone(ev)}${isMk ? ' mk' : ''}${isCur ? ' cur' : ''}${isX ? ' x' : ''}`;
    }
  }

  _tokLevel(ev, bits) {
    if (this.inkMode === 'surprise') return level(bits, SAID);
    if (this.inkMode === 'conflict') return discLevel(Math.max((ev.rev || 0) / 2.6, (ev.jsd || 0) / 1.5));
    if (this.inkMode === 'energy') return discLevel((ev.fe_z || 0) / 2.0);
    return discLevel(ev.discomfort ?? Math.min(1, bits / 5.5));
  }

  _tokTone(ev) {
    const rev = ev.rev || 0;
    const disc = ev.discomfort || 0;
    if (this.inkMode === 'surprise') return '';
    if (this.inkMode === 'conflict') return rev >= 1.4 ? ' bf-t-crit' : rev >= 0.7 ? ' bf-t-warn' : '';
    if (this.inkMode === 'energy') return (ev.fe_z || 0) >= 1.4 ? ' bf-t-crit' : (ev.fe_z || 0) >= 0.7 ? ' bf-t-warn' : '';
    if (disc >= 0.62 || rev >= 1.5) return ' bf-t-crit';
    if (disc >= 0.36) return ' bf-t-warn';
    return '';
  }

  add(ev) {
    if (ev.k === 'voc') { Object.assign(this.voc, ev.v); return; }
    const gap = this.ticks.length ? Math.max(0, ev.t - this.lastT) : 0;
    this.lastT = ev.t;
    this.rt += Math.min(gap, GAP);
    const A = this.actors[ev.a];
    const tick = { i: this.ticks.length, t: ev.t, rt: this.rt, k: ev.k, A, ev, els: [] };
    this.ticks.push(tick);
    if (A) { tick.n = A.ticks.length; A.ticks.push(tick); }
    const f = this['on_' + ev.k];
    if (f) f.call(this, ev, tick, A);
    tick.side = !!(ev.c && A?.calls[ev.c]?.T.side);
    for (const e of tick.els) e.classList.add('x');
  }

  on_begin(ev) {
    this.meta = ev;
    for (const m of ev.models || []) this.models[m.id] = m;
    for (const c of ev.actors) {
      const A = {
        ...c, ticks: [], calls: {}, talks: [], T: null, said: [], reads: [],
        files: [], wire: [], sents: [], saidAt: new Map(), swm: [], webs: [],
      };
      if (c.harness === 'world') A.steps = [];
      const st = h('span', 'bf-st'), ml = h('div', 'bf-ml'), mood = h('span', 'bf-mood-pill'), scroll = h('div', 'bf-scroll');
      const dispModel = short(c.model_name || c.model);
      const head = h('header', '',
        h('b', 'bf-nm', c.name),
        h('span', 'bf-mod', A.steps ? dispModel : `${dispModel} · ${ROLE[c.harness] || c.harness}`),
        mood, st, ml);
      A.col = h('section', 'bf-col', head, scroll);
      A.head = head; A.st = st; A.ml = ml; A.moodEl = mood; A.shown = new Set(); A.scroll = scroll;
      A.follow = true;
      scroll.addEventListener('wheel', (e) => { if (e.deltaY < 0) A.follow = false; }, { passive: true });
      scroll.addEventListener('touchmove', () => { A.follow = false; }, { passive: true });
      scroll.addEventListener('scroll', () => {
        if (!A.follow && A.tail && A.tail.getBoundingClientRect().bottom < scroll.getBoundingClientRect().bottom) A.follow = true;
      }, { passive: true });
      if (A.steps) scroll.before(A.frame = h('div', 'bf-world'));
      this.actors[c.id] = A;
      this.order.push(A);
      this.cols.append(A.col);
    }
    if (ev.mode !== 'world') this.sent(ev.mode === 'team' ? [this.order[0]] : this.order, this.ticks.at(-1), ev.task);
  }

  sent(who, tick, text) {
    for (const A of who) {
      if (A.T) A.T.block = null;
      const T = A.T; A.T = null;
      const bl = this.open(A, tick, 'you');
      A.T = T;
      bl.t.append((text || '').trim());
      A.pending = bl.b;
      A.sents.push({ i: tick.i, b: bl.b });
    }
  }

  open(A, tick, verb, cls = verb) {
    const t = h('div', 'bf-t'), b = h('div', `bf-b ${cls}`, h('div', 'bf-v', verb), t);
    (A.T?.box || A.scroll).append(b);
    tick.els.push(b);
    const bl = { b, t, verb, cls, n: 0, tick };
    if (A.T) A.T.block = bl;
    return bl;
  }

  line(A, tick, verb, ...kids) {
    const bl = this.open(A, tick, verb, 'line');
    bl.t.append(...kids);
    if (A.T) A.T.block = null;
    return bl;
  }

  token(bl, id, tick, rec, lv, extra = '') {
    const w = this.word(id);
    let s;
    if (w[0] === '\0') {
      const p = bl.partial;
      if (p) {
        p.bytes.push(...unhex(w.slice(1)));
        p.s.textContent = td.decode(Uint8Array.from(p.bytes));
        rec.el = p.s;
        return p.s;
      }
      s = h('span', 's' + lv + extra);
      bl.partial = { s, bytes: [...unhex(w.slice(1))] };
    } else {
      bl.partial = null;
      s = h('span', 's' + lv + extra, bl.n ? w : w.replace(/^\s+/, ''));
    }
    s.dataset.k = '';
    s.rec = rec; rec.el = s; rec.tick = tick;
    bl.t.append(s);
    bl.n++;
    tick.els.push(s);
    return s;
  }

  fold(bl, max) {
    if (bl.t.childNodes.length < max || bl.more) return;
    bl.b.classList.add('long');
    bl.more = h('button', 'bf-more', 'Show all');
    bl.more.onclick = () => { const on = bl.b.classList.toggle('long'); bl.more.textContent = on ? 'Show all' : 'Show less'; };
    bl.b.append(bl.more);
  }

  on_ctx(ev, tick, A) {
    const T = A.talks[ev.side || 0] ||= { side: ev.side || 0, ctx: [], said: [], turns: 0, block: null, mode: 'says' };
    const before = T.ctx.concat(T.said);
    const ids = before.slice(0, ev.same).concat(ev.ids || []);
    const lost = before.length - ev.same;
    T.ctx = ids; T.said = []; T.turns++;
    const C = A.calls[ev.c] = {
      c: ev.c, T, ids, from: ev.same, tick, bits: {}, lens: {}, reads: [], said: [],
      start: A.said.length - 1, n: ids.length, turn: Object.keys(A.calls).length + 1,
    };
    A.T = T;
    if (T.side && T.turns === 1) {
      const all = h('button', '', 'show all'), box = h('div', 'bf-aside short');
      all.onclick = () => { all.textContent = box.classList.toggle('short') ? 'show all' : 'show less'; };
      this.line(A, tick, 'harness', 'side request to same model, ', all);
      A.scroll.append(box); tick.els.push(box);
      T.box = box;
    }
    A.wire.push({
      tick, who: 'to model',
      text: `turn ${C.turn}: ${ev.msgs} msgs, ${num(ev.n)} tok (${num(ev.kept)} cached)` +
        (ev.tools?.length ? `, tools: ${ev.tools.join(', ')}` : ', no tools'),
    });
    if (T.turns > 1 && lost > 12) {
      this.line(A, tick, 'harness', `rewrote ${num(lost)} tokens of history before handing it back`);
    }
    const segs = [];
    let seg = null, i = 0, role = ev.same ? 'assistant' : null;
    const evIds = ev.ids || [];
    while (i < evIds.length) {
      const w = this.word(evIds[i]);
      if (w === '<|im_start|>') {
        let r = ''; i++;
        while (i < evIds.length && !this.word(evIds[i]).includes('\n')) r += this.word(evIds[i++]);
        role = r.trim(); i++;
        seg = role === 'system' || role === 'user' ? { role, a: i, ids: [] } : null;
        if (seg) segs.push(seg);
        continue;
      }
      if (w === '<|im_end|>') { seg = null; role = null; i++; continue; }
      if (role === 'user' && w === '<tool_response>') { seg = { role: 'world', a: i + 1, ids: [] }; segs.push(seg); i++; continue; }
      if (w === '</tool_response>') { seg = role === 'user' ? { role, a: i + 1, ids: [] } : null; if (seg) segs.push(seg); i++; continue; }
      if (seg) seg.ids.push(evIds[i]);
      i++;
    }
    const tail = ids.slice(-12).map((x) => this.word(x)).join('');
    T.mode = tail.lastIndexOf('<think>') > tail.lastIndexOf('</think>') ? 'thinks' : 'says';
    T.block = null;
    for (const s of segs) {
      const txt = this.text(s.ids).trim();
      if (!txt) continue;
      if (s.role === 'system') {
        const go = h('button', '', 'inspect prompt');
        go.onclick = () => this.oncontext?.(tick);
        const tools = ev.tools?.length ? ` + ${ev.tools.length} tools` : '';
        this.line(A, tick, 'harness', `gives ${num(s.ids.length)} tokens of instructions${tools}, `, go);
        continue;
      }
      let verb = 'sees';
      if (s.role === 'user') verb = this.isYou(A, txt) ? 'you' : A.asker && !C.asked ? (C.asked = true, A.asker + ' asks') : 'harness';
      const cls = verb === 'sees' ? 'sees' : verb === 'you' ? 'you' : verb === 'harness' ? 'sees' : 'you';
      if (lost > 12 && A.shown.has(txt)) continue;
      A.shown.add(txt);
      const bl = this.open(A, tick, verb, cls);
      if (verb === 'you' && A.pending) { (tick.hides ||= []).push(A.pending); A.pending = null; }
      C.blocks = C.blocks || [];
      const spans = s.ids.map((id, k) => {
        const rec = { read: true, pos: s.a + ev.same + k, C, id };
        return this.token(bl, id, tick, rec, 0).rec;
      });
      while (spans.length && !spans.at(-1).el.textContent.trim() && spans.length > 1) spans.pop().el.textContent = '';
      C.blocks.push({ bl, spans, a: s.a + ev.same, b: s.a + ev.same + s.ids.length });
      this.fold(bl, verb === 'you' ? 900 : 260);
    }
    T.block = null;
  }

  isYou(A, txt) {
    const all = [this.meta?.task, ...(this.saidByYou || [])];
    return all.some((t) => t && txt.startsWith(t.trim().slice(0, 120)));
  }

  on_read(ev, tick, A) {
    const C = A.calls[ev.c];
    if (!C) return;
    let sum = 0;
    (ev.bits || []).forEach((b, k) => { C.bits[ev.at + k] = b; sum += b; });
    tick.bits = ev.bits?.length ? sum / ev.bits.length : 0;
    if (ev.lens) ev.lens.forEach((row, k) => { C.lens[ev.lat + k] = [row, ev.conf[k]]; });
    for (const { spans, a, b } of C.blocks || []) {
      if (b <= ev.at || a >= ev.at + (ev.bits?.length || 0)) continue;
      for (const r of spans) {
        const v = C.bits[r.pos];
        if (v !== undefined && r.el) { r.bits = v; r.el.className = r.el.className.replace(/s\d/, 's' + level(v, READ)); }
      }
    }
    A.reads.push(tick); C.reads.push(tick);
  }

  on_tok(ev, tick, A) {
    const w = this.word(ev.id), C = A.calls[ev.c];
    if (!C) return;
    const T = A.T = C.T;
    const bits = -Math.log2(Math.max(ev.p || 1e-6, 1e-6));
    tick.bits = bits;
    tick.discomfort = ev.discomfort ?? 0;
    tick.rev = ev.rev ?? 0;
    const rec = { said: true, id: ev.id, ev, pos: C.n + C.said.length, q: C.said.length, C, bits, n: A.said.length, mode: T.mode };
    tick.rec = rec; rec.tick = tick;
    T.said.push(ev.id); C.said.push(rec); A.said.push(rec);
    const key = norm(w);
    if (key) { if (!A.saidAt.has(key)) A.saidAt.set(key, []); A.saidAt.get(key).push(rec.n); }
    if (w === '<|im_end|>' || w === '<|endoftext|>') { rec.mode = 'ctrl'; T.block = null; return; }
    if (w === '<think>') { rec.mode = 'thinks'; T.mode = 'thinks'; return; }
    if (w === '</think>') { rec.mode = 'thinks'; T.mode = 'says'; T.block = null; return; }
    if (w === '<tool_call>') { rec.mode = 'runs'; this.open(A, tick, 'runs'); T.mode = 'runs'; return; }
    if (w === '</tool_call>') { rec.mode = 'runs'; T.mode = 'says'; T.block = null; return; }
    if (A.harness === 'bare' && T.mode === 'says' && /^\s*```/.test(w)) { rec.mode = 'fence'; T.block = null; T.mode = 'fence'; T.lang = ''; T.code = ''; return; }
    if (T.mode === 'fence') {
      if (T.lang !== null) {
        if (!w.includes('\n')) { T.lang += w; return; }
        T.lang = T.lang.trim();
        T.shown = T.lang && !/^(bash|sh|shell)$/.test(T.lang) ? ['says', 'says code'] : ['runs'];
        T.lang = null;
        return;
      }
      if (w.includes('```') && !inFile(T.code)) { T.mode = 'says'; T.block = null; return; }
      T.code += w;
    }
    if (!T.block || (T.block.verb !== T.mode && T.mode !== 'fence')) {
      if (!w.trim()) return;
      this.open(A, tick, ...(T.mode === 'fence' ? T.shown : [T.mode]));
    }
    let extra = this._tokTone(ev);
    if (T.mode === 'runs') {
      if (/^\s*<\/?(function|parameter)/.test(w) || w.trim() === '</' || w.trim() === '<') T.tag = true;
      if (T.tag) extra += ' mk';
      if (w.includes('>')) T.tag = false;
    }
    this.token(T.block, ev.id, tick, rec, this._tokLevel(ev, bits), extra);
  }

  on_stop(ev, tick, A) {
    if (A.calls[ev.c]) A.T = A.calls[ev.c].T;
    A.wire.push({ tick, who: 'from model', text: `${num(ev.n)} tok in ${secs(ev.s || 0)}` + (ev.why === 'length' ? ' (hit token limit)' : '') });
    if (ev.why === 'length') this.line(A, tick, 'harness', 'cut off at turn token limit');
    if (A.T) A.T.block = null;
  }

  on_dream0(ev, tick, A) { if (A.calls[ev.c]) A.T = A.calls[ev.c].T; this.open(A, tick, 'expects').t.append(h('span', 'bf-none', 'nothing back')); }
  on_dream(ev, tick, A) {
    const w = this.word(ev.id);
    if (w === '</tool_response>' || (w[0] === '<' && w[1] === '|')) return;
    if (A.calls[ev.c]) A.T = A.calls[ev.c].T;
    const T = A.T;
    if (T?.block?.verb !== 'expects' || (!T.block.n && !w.trim())) return;
    const s = this.token(T.block, ev.id, tick, { dream: true, id: ev.id, p: ev.p }, 0);
    s.className = ''; delete s.dataset.k;
  }

  on_swm(ev, tick, A) {
    this.swmEvents.push({ tick, A, ev });
    A.swm.push({ tick, ev });
    const zone = ev.routing_zone || 'FAST_GEODESIC';
    const zcls = zone === 'HARD_BLOCK_H1_PROBE' ? 'block' : zone === 'SYSTEM2_DELIBERATE' ? 'delib' : 'fast';
    tick.swmZone = zcls;
    if (zcls === 'block') tick.fail = true;
    const card = h('div', `bf-swm-card ${zcls}`,
      h('div', 'bf-swm-h',
        h('span', `bf-zbadge ${zcls}`, zone.replace(/_/g, ' '), ` · H=${ev.allowed_horizon ?? '?'}`),
        h('span', 'bf-swm-mode', ev.mode === 'aditi-v1-live' ? 'ADITI v1 LIVE' : 'SHADOW FEP'),
        h('span', 'bf-swm-e', `E=${Number(ev.E_prod ?? 0).toFixed(2)}`)),
      h('div', 'bf-swm-meta',
        `E_mean ${Number(ev.E_mean ?? 0).toFixed(2)} · σ_ep ${Number(ev.E_epistemic_std ?? 0).toFixed(3)} · E_man ${Number(ev.E_manifold ?? 0).toFixed(2)} · E_compat ${Number(ev.E_compat ?? 0).toFixed(2)} · E_goal ${Number(ev.E_goal ?? 0).toFixed(2)}`),
      ev.action ? h('code', 'bf-swm-act', ev.action.slice(0, 180)) : null);
    const bl = this.open(A, tick, 'SWM', 'swm');
    bl.t.append(card);
    if (A.T) A.T.block = null;
    A.wire.push({ tick, who: 'SWM · ADITI', text: `${zone} (H=${ev.allowed_horizon}) E_prod=${ev.E_prod} E_man=${ev.E_manifold} σ_ep=${ev.E_epistemic_std} -> ${ev.verdict}\n${ev.action || ''}` });
  }

  on_web(ev, tick, A) {
    A.webs.push({ tick, ev });
    const srcs = ev.sources || [];
    const engs = (ev.engines || []).slice(0, 8).join(', ') || 'sabha-inhouse-v3';
    const qs = (ev.queries || (ev.query ? [ev.query] : [])).join(' · ');
    const inj = ev.injected_text || '';
    let injEl = null;
    if (inj) {
      injEl = h('details', 'bf-xray-det',
        h('summary', '', `Exact extra text fed back into model (${num(inj.length)} chars)`),
        h('pre', 'bf-xray-pre', inj));
    }
    const card = h('div', 'bf-web-card',
      h('div', 'bf-swm-h',
        h('span', 'bf-zbadge web', `WEBSEARCH v3 · ${ev.intent || 'web'}`),
        ev.initiator ? h('span', 'bf-swm-mode', ev.initiator) : null,
        h('span', 'bf-swm-mode', `${engs}`),
        h('span', 'bf-swm-e', `${srcs.length} sources · ${Math.round(ev.elapsed_ms || 0)}ms`)),
      qs ? h('div', 'bf-swm-meta', `Queries: ${qs}`) : null,
      srcs.length ? h('div', 'bf-web-srcs', ...srcs.slice(0, 8).map((s) => {
        const aEl = h('a', 'bf-web-link', s.title || s.url);
        aEl.href = s.url || '#'; aEl.target = '_blank'; aEl.rel = 'noopener';
        return h('div', 'bf-web-src',
          aEl,
          h('span', 'bf-mono bf-dim', s.domain ? ` (${s.domain}${s.via ? ' · ' + s.via : ''})` : ''),
          s.snippet ? h('small', '', s.snippet) : null);
      })) : h('div', 'bf-swm-meta', 'No live hits returned.'),
      injEl);
    const bl = this.open(A, tick, 'web', 'swm');
    bl.t.append(card);
    if (A.T) A.T.block = null;
    A.wire.push({ tick, who: 'WebSearch v3', text: `${ev.intent || 'web'} [${engs}] -> ${srcs.length} sources (${Math.round(ev.elapsed_ms || 0)}ms)\n${qs}\n\n${inj || ''}`.trim() });
  }

  on_swm_sculpt(ev, tick, A) {
    tick.swmZone = 'sculpt';
    const card = h('div', 'bf-swm-card sculpt',
      h('div', 'bf-swm-h',
        h('span', 'bf-zbadge sculpt', 'TITANS ONLINE SCULPT · Q2 BLINDSPOT'),
        h('span', 'bf-swm-e', `E_bad ${Number(ev.E_bad_before ?? 0).toFixed(2)} → ${Number(ev.E_bad_after ?? 0).toFixed(2)}`)),
      h('div', 'bf-swm-meta',
        `E_valid ${Number(ev.E_valid_before ?? 0).toFixed(2)} → ${Number(ev.E_valid_after ?? 0).toFixed(2)} · anchor drift ${Number(ev.anchor_mean_drift ?? 0).toFixed(4)}`));
    const bl = this.open(A, tick, 'sculpt', 'swm');
    bl.t.append(card);
    if (A.T) A.T.block = null;
    A.wire.push({ tick, who: 'SWM Sculpt', text: `Q2 blindspot sculpted: E_bad ${ev.E_bad_before} -> ${ev.E_bad_after} (anchor drift ${ev.anchor_mean_drift})` });
  }

  on_world(ev, tick, A) { if (ev.score !== undefined) tick.bits = ev.score; A.steps?.push(tick); }
  page(A) {
    let t = A.now;
    while (t && t.k !== 'world') t = A.ticks[t.n - 1];
    return t;
  }

  on_run(ev, tick, A) {
    if (ev.start) { A.wire.push({ tick, who: 'runs', text: ev.cmd }); return; }
    const ok = ev.code === 0;
    const outTxt = (ev.out || '').trim();
    const det = outTxt ? h('details', 'bf-xray-det',
      h('summary', '', `Inspect returned tool output (${num(outTxt.length)} chars)`),
      h('pre', 'bf-xray-pre', outTxt)) : null;
    const m = h('div', 'bf-b line ' + (ok ? '' : 'bad'), h('div', 'bf-v', ok ? 'ok' : 'fail'),
      h('div', 'bf-t', ...(ok ? [`took ${secs((ev.ms || 0) / 1000)}`] : [h('b', '', `failed, exit ${ev.code}`), `, ${secs((ev.ms || 0) / 1000)}`]), det));
    A.scroll.append(m); tick.els.push(m);
    tick.fail = !ok;
    A.wire.push({ tick, who: 'result', text: `exit ${ev.code}, ${secs((ev.ms || 0) / 1000)}\n${ev.out || ''}` });
    if (A.T) A.T.block = null;
  }

  on_h(ev, tick, A) { A.wire.push({ tick, who: 'harness', text: ev.ev ? JSON.stringify(ev.ev) : ev.raw }); }
  on_file(ev, tick, A) {
    A.files.push({ tick, ...ev });
    const go = h('button', '', ev.path);
    go.onclick = () => this.onfile?.(A, ev.path, tick);
    const what = ev.op === 'gone' ? ' removed' : ev.op === 'new' ? ` new, ${ev.add ?? '?'} line${ev.add === 1 ? '' : 's'}` : ` +${ev.add ?? '?'} -${ev.del ?? ev.del_ ?? '?'}`;
    this.line(A, tick, 'file', go, what);
  }
  on_say(ev, tick) {
    (this.saidByYou = this.saidByYou || []).push(ev.text);
    this.turns.push({ i: tick.i, status: 'running', said: true, to: ev.to });
    this.sent(this.order.filter((A) => !ev.to || ev.to.includes(A.id)), tick, ev.text);
  }
  on_end(ev, tick) { this.turns.push({ i: tick.i, status: ev.status }); }
  on_ask(ev, tick, A) {
    const B = this.actors[ev.to];
    if (B) B.asker = A.name;
    A.wire.push({ tick, who: 'asks ' + (B?.name || ev.to), text: ev.text });
    this.line(A, tick, 'asks', h('b', '', B?.name || ev.to), `: ${(ev.text || '').slice(0, 140)}`);
  }
  on_answer(ev, tick, A) {
    const L = this.actors[ev.to];
    if (L) this.line(L, tick, 'hears', 'from ', h('b', '', A.name), `: ${(ev.text || '').slice(0, 140)}`);
  }
  on_note(ev, tick, A) { if (A) { const b = this.line(A, tick, 'note', ev.text); if (ev.bad) b.b.classList.add('bad'); tick.fail = !!ev.bad; } }
  on_check(ev, tick, A) {
    const b = this.line(A, tick, 'check', h('b', '', ev.ok ? 'PASSED' : 'FAILED'), ev.out ? `: ${ev.out.split('\n').at(-1).slice(0, 220)}` : '');
    b.b.classList.toggle('bad', !ev.ok);
    tick.fail = !ev.ok;
  }
  on_done(ev, tick, A) {
    A.final = ev.final || A.final || '';
    A.wire.push({ tick, who: 'done', text: `${ev.state} after ${secs(ev.s || 0)}, ${num(ev.tokens)} tok in ${ev.calls} turns` });
    if (A.T) A.T.block = null;
  }
  on_deep(ev, tick, A) { (A.deep = A.deep || []).push(ev); }
  on_crown(ev) { this.crown = ev.a; }

  seek(i) {
    i = Math.max(-1, Math.min(i, this.ticks.length - 1));
    if (i === this.cur) return;
    if (i > this.cur) {
      for (let k = this.cur + 1; k <= i; k++) {
        const t = this.ticks[k];
        for (const e of t.els) e.classList.remove('x');
        if (t.hides) for (const e of t.hides) e.hidden = true;
      }
    } else {
      for (let k = this.cur; k > i; k--) {
        const t = this.ticks[k];
        for (const e of t.els) e.classList.add('x');
        if (t.hides) for (const e of t.hides) e.hidden = false;
      }
    }
    this.cur = i;
    for (const A of this.order) {
      const t = A.now = this.last(A, i);
      const old = A.mark;
      const at = t && (t.rec?.el || null);
      if (old !== at) { old?.classList.remove('cur'); at?.classList.add('cur'); A.mark = at; }
      let q = t;
      while (q && (!q.els.length || q.side)) q = A.ticks[q.n - 1];
      const s = A.sents.findLast((s) => s.i <= i);
      A.tail = s && (!q || s.i > q.i) ? s.b : q?.els.at(-1) || null;
    }
  }

  last(A, i) {
    let lo = 0, hi = A.ticks.length - 1, r = -1;
    while (lo <= hi) { const m = (lo + hi) >> 1; if (A.ticks[m].i <= i) { r = m; lo = m + 1; } else hi = m - 1; }
    return r < 0 ? null : A.ticks[r];
  }
  atTime(rt) {
    let lo = 0, hi = this.ticks.length - 1, r = -1;
    while (lo <= hi) { const m = (lo + hi) >> 1; if (this.ticks[m].rt <= rt) { r = m; lo = m + 1; } else hi = m - 1; }
    return r;
  }
  scroll(exact) {
    for (const A of this.order) {
      if (!A.follow || !A.tail) continue;
      const box = A.scroll.getBoundingClientRect(), r = A.tail.getBoundingClientRect();
      const want = box.top + box.height * 0.72;
      if (exact || r.bottom > want || r.bottom < box.top + 40) A.scroll.scrollTop += r.bottom - want;
    }
  }

  status(A) {
    const t = A.now;
    if (!t) return 'ready';
    if (A.steps) { const p = this.page(A); return p ? `step ${p.ev.n}` : 'watching'; }
    const turn = this.turns.findLast((x) => x.i <= this.cur);
    const since = this.turns.findLast((x) => x.i <= this.cur && x.said)?.i ?? -1;
    let vt = t;
    while (vt && vt.i > since && vt.k !== 'check') vt = A.ticks[vt.n - 1];
    if (vt && vt.i > since && vt.k === 'check') return [h('b', vt.ev.ok ? 'bf-ok' : 'bf-bad', vt.ev.ok ? 'passed' : 'failed')];
    let q = t;
    while (q && (q.side || ['file', 'deep', 'voc', 'h', 'note', 'answer'].includes(q.k))) q = A.ticks[q.n - 1];
    if (!q) return 'starting';
    switch (q.k) {
      case 'ctx': case 'read': return 'reading';
      case 'tok': return { thinks: 'thinking', says: 'talking', runs: 'acting', fence: 'acting' }[q.rec.mode] || 'speaking';
      case 'swm': return 'SWM gated';
      case 'swm_sculpt': return 'SWM sculpted';
      case 'stop': case 'dream0': case 'dream': return 'imagining';
      case 'run': return q.ev.start ? 'running cmd' : 'inspecting output';
      case 'ask': return 'asking ' + (this.actors[q.ev.to]?.name || '');
      case 'done': return { done: 'finished', stopped: 'stopped', failed: 'failed' }[q.ev.state] || q.ev.state;
      default: return turn?.status || '';
    }
  }
}

const STOP = new Set((
  'the a an and or of to in is it that this for on with as at by be are was were from not but if so then ' +
  'i you he she we they them his her its my your our me us will would can could should do does did done have has had there here ' +
  'what which who how when where why all any some no yes one ones just also very more most such than into out up down over about ' +
  'like get got let lets now new use used using ok okay well may might must these those been being because only other own same ' +
  'after before again both each few through while'
).split(' '));

export function norm(w) {
  const s = (w || '').trim().toLowerCase();
  if (/^[\p{Script=Han}\p{Script=Hiragana}\p{Script=Katakana}\p{Script=Hangul}]+$/u.test(s)) return s;
  if (!/^[\p{L}][\p{L}'-]*$/u.test(s) || s.length < 3 || STOP.has(s)) return '';
  return s;
}

export function onMind(film, rows, k, layers, saidNow) {
  const score = new Map();
  const upto = Math.max(1, layers.length - 2);
  for (const { ids, conf, age } of rows) {
    const fade = Math.pow(0.93, age);
    const per = ids.length / Math.max(1, layers.length);
    for (let l = 0; l < upto; l++) {
      const strong = 0.25 + Math.sqrt((conf?.[l] || 0) / 100);
      for (let r = 0; r < per; r++) {
        const id = ids[l * per + r], w = film.word(id), g = film.gloss(id);
        const key = norm(g || w);
        if (!key) continue;
        const e = score.get(key) || { key, w: g || w.trim(), han: g ? w.trim() : '', s: 0, best: 0 };
        const v = fade * strong / (r + 1.5);
        e.s += v;
        if (v > e.best) { e.best = v; e.w = g || w.trim(); e.han = g ? w.trim() : ''; }
        score.set(key, e);
      }
    }
  }
  const out = [];
  for (const e of [...score.values()].sort((a, b) => b.s - a.s)) {
    if (saidNow.has(e.key)) continue;
    if (out.some((o) => same(o.key, e.key))) continue;
    out.push(e);
    if (out.length >= 14) break;
  }
  return out;
}
const same = (a, b) => a === b || (a.length > 3 && b.length > 3 && (a.startsWith(b) || b.startsWith(a)) && Math.abs(a.length - b.length) < 4);
