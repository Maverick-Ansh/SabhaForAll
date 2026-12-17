// The writing receipt: when a memory write commits, the companion writes it down on a small pad at
// the edge of the stage while she keeps talking: the pen moves letter by letter, her eyes drop to the
// pad and come back up, and a tick closes the line. Only a committed write is drawn as ink; a
// duplicate or a failed save never shows a pen (the server sends ira.note only for real writes).
//
// Works without any body art: the pad is DOM, the glance is the face rig. A companion with body art
// (web/assets/ira/<id>/body/v1/rig.json) also writes with her own hand on the pad, and her body
// switches to a writing pose while she does; createGestures below decides when the body moves.

const PAD_CHARS = 96; // longer notes are written as a summary line; the full text is in the toast

// Shorten to what fits on the pad, on a word boundary.
export function padText(text, max = PAD_CHARS) {
  const s = String(text || '').replace(/\s+/g, ' ').trim();
  if (s.length <= max) return s;
  const cut = s.slice(0, max - 1);
  const sp = cut.lastIndexOf(' ');
  return (sp > max * 0.6 ? cut.slice(0, sp) : cut).replace(/[\s,;:.-]+$/, '') + '…';
}

// When each character lands, in ms from the start: a steady hand of ~`cps` characters a second, a
// little slower after a space or punctuation, squeezed so short notes don't flash and long ones
// don't drag. Deterministic for a given seed so tests can check it.
export function planStrokes(text, { cps = 16, minMs = 900, maxMs = 2800, seed = 7 } = {}) {
  const chars = [...text];
  if (!chars.length) return { at: [], total: 0 };
  let r = seed >>> 0 || 1;
  const rand = () => ((r = (r * 1103515245 + 12345) >>> 0) / 2 ** 32);
  const raw = [];
  let t = 0;
  for (const ch of chars) {
    raw.push(t);
    let gap = 1000 / cps;
    if (ch === ' ') gap *= 1.6;
    else if (/[,.;:!?]/.test(ch)) gap *= 2.2;
    gap *= 0.8 + 0.4 * rand();
    t += gap;
  }
  const total = Math.min(maxMs, Math.max(minMs, t));
  const k = total / t;
  return { at: raw.map((x) => Math.round(x * k)), total: Math.round(total) };
}

const PEN_SVG =
  '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M3 21l3.6-1 11-11a2.1 2.1 0 0 0-3-3l-11 11L3 21z" fill="currentColor" opacity=".9"/><path d="M14.6 6l3.4 3.4" stroke="rgba(0,0,0,.35)" stroke-width="1.2"/><circle cx="3.6" cy="20.4" r=".9" fill="#1e1b4b"/></svg>';

// Her hand holding the pen, from rig.json: { url, size: [w, h], tip: [x, y] } in sprite pixels. It is
// drawn so the pen tip sits on the end of the line being written.
const HAND_W = 66; // CSS px on the pad
function handEl(spec) {
  const k = HAND_W / spec.size[0];
  const anchor = document.createElement('span');
  anchor.className = 'ira-pad-pen ira-pad-hand';
  const img = document.createElement('img');
  img.src = spec.url;
  img.alt = '';
  img.decoding = 'async';
  img.style.width = HAND_W + 'px';
  img.style.left = (-spec.tip[0] * k).toFixed(1) + 'px';
  img.style.top = (-spec.tip[1] * k).toFixed(1) + 'px';
  img.style.transformOrigin = `${(spec.tip[0] * k).toFixed(1)}px ${(spec.tip[1] * k).toFixed(1)}px`;
  anchor.append(img);
  return anchor;
}

// createNotePad(host, { reduced, onWriting, hand, timers })
//   host       the stage root; the pad is appended to it
//   reduced    () => boolean, prefers-reduced-motion
//   onWriting  (state) => void with state = { writing: bool, stroke: 0..1 }: the face rig glances
//              down while writing and nods a little on strokes
//   hand       () => hand spec or null: her own hand with the pen, in place of the drawn pen
//   ready      () => boolean, her hands are free to write (arms uncrossed, the presenting arm down): the
//              pen and the first stroke wait for it, while onWriting has already told the avatar to free
//              them. It is asked again before every stroke and when the hand changes: hands taken back
//              mid-line (another companion, whose arms are still crossed) take the pen away and the line
//              waits. A wait is at most READY_WAIT ms; past that the line is completed without the pen,
//              never with it drawn over arms that are not free
export const READY_WAIT = 1400;
export function createNotePad(host, { reduced = () => false, onWriting, hand = () => null, ready = () => true, timers = globalThis } = {}) {
  let pad = null,
    list = null,
    leaveTimer = 0,
    chain = Promise.resolve(),
    closed = false,
    pending = 0,
    current = null; // { line, pen } of the line being written now
  const live = new Set();
  const penFor = (spec) => {
    if (spec?.url && spec.size?.[0] && spec.tip) return handEl(spec);
    const pen = document.createElement('span');
    pen.className = 'ira-pad-pen';
    pen.innerHTML = PEN_SVG;
    return pen;
  };
  const later = (fn, ms) => {
    const id = timers.setTimeout(() => {
      live.delete(id);
      fn();
    }, ms);
    live.add(id);
    return id;
  };

  function ensurePad() {
    if (pad) {
      pad.classList.remove('is-leaving');
      return;
    }
    pad = document.createElement('div');
    pad.className = 'ira-pad';
    pad.setAttribute('role', 'status');
    pad.setAttribute('aria-live', 'polite');
    const head = document.createElement('div');
    head.className = 'ira-pad-head';
    const now = new Date();
    head.textContent = 'Noted · ' + now.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
    list = document.createElement('ol');
    list.className = 'ira-pad-lines';
    pad.append(head, list);
    host.append(pad);
    // next frame, so the slide-in transition runs
    requestAnimationFrame(() => pad && pad.classList.add('is-in'));
  }

  function scheduleLeave() {
    timers.clearTimeout(leaveTimer);
    leaveTimer = later(() => {
      if (pending || !pad) return;
      const el = pad;
      el.classList.add('is-leaving');
      later(() => {
        if (pad === el && el.classList.contains('is-leaving')) {
          el.remove();
          pad = list = null;
        }
      }, 520);
    }, 2600);
  }

  function writeOne(text) {
    return new Promise((resolve) => {
      if (closed) return resolve();
      ensurePad();
      timers.clearTimeout(leaveTimer);
      const line = document.createElement('li');
      line.className = 'ira-pad-line';
      const ink = document.createElement('span');
      ink.className = 'ira-pad-ink';
      line.append(ink);
      current = { line, pen: null };
      list.append(line);
      while (list.children.length > 3) list.firstElementChild.remove(); // the pad holds the last three

      const shown = padText(text);
      const finish = () => {
        current?.pen?.remove();
        current = null;
        line.classList.add('is-done'); // draws the tick
        onWriting?.({ writing: false, stroke: 0 });
        later(resolve, 260);
      };
      // reduced motion, from the start or switched on part way: the rest of the line at once, no pen
      const atOnce = () => {
        ink.textContent = shown;
        finish();
      };
      if (reduced()) return atOnce();
      const { at, total } = planStrokes(shown, { seed: shown.length * 31 + list.children.length });
      const chars = [...shown];
      onWriting?.({ writing: true, stroke: 0 });
      let i = 0,
        waited = 0;
      const step = () => {
        if (closed) return resolve();
        if (reduced()) return atOnce();
        // her hands were taken back, or the pen with them (refreshHand): the line waits for them again
        if (!ready() || !current?.pen) {
          current?.pen?.remove();
          if (current?.line === line) current.pen = null;
          waited = 0;
          return wait();
        }
        // write every character that is due (timers can fire late on a busy main thread)
        const t0 = at[i];
        let out = '';
        while (i < chars.length && at[i] <= t0 + 12) out += chars[i++];
        ink.append(document.createTextNode(out));
        if (/\S/.test(out)) onWriting?.({ writing: true, stroke: i / chars.length });
        if (i >= chars.length) later(finish, 140);
        else later(step, at[i] - t0);
      };
      // the pen comes in once her hands are free, then finds the line
      const begin = () => {
        const pen = penFor(hand());
        line.append(pen);
        if (current?.line === line) current.pen = pen;
        later(step, 220);
      };
      const wait = () => {
        if (closed) return resolve();
        if (reduced()) return atOnce();
        if (ready()) return begin();
        if (waited >= READY_WAIT) return atOnce();
        waited += 40;
        later(wait, 40);
      };
      wait();
      void total;
    });
  }

  return {
    // Queue a note; resolves when its line is written. Notes never interleave mid-line.
    write(text) {
      const s = String(text || '').trim();
      if (!s || closed) return Promise.resolve();
      pending++;
      const run = chain.then(() => writeOne(s)).finally(() => {
        pending--;
        if (!pending) scheduleLeave();
      });
      chain = run.catch(() => {});
      return run;
    },
    get busy() {
      return pending > 0;
    },
    // The companion changed mid-note: the line being written gets the new hand (or the drawn pen), once her
    // hands are free; until then the pen leaves the line and the writing waits for them.
    refreshHand() {
      if (!current?.pen) return;
      if (!ready()) {
        current.pen.remove();
        current.pen = null;
        return;
      }
      const pen = penFor(hand());
      current.pen.replaceWith(pen);
      current.pen = pen;
    },
    destroy() {
      closed = true;
      for (const id of live) timers.clearTimeout(id);
      live.clear();
      pad?.remove();
      pad = list = current = null;
      onWriting?.({ writing: false, stroke: 0 });
    },
  };
}

// When the body moves. Poses are painted frames blended in below the chin (ira_avatar.js), so a
// gesture is a short hold of one pose, and changing pose always passes through her resting body.
//
//   write    the whole time a note is being written
//   explain  a raised open hand, started on a stressed beat while she talks in an engaged mood, held
//            1.5 to 2.7 s, then not again for 7 to 13 s (less often for a reserved persona)
//
// update() is called every frame and returns { kind, on, started }: the pose to blend, whether its
// weight should rise (true) or fall (false), and true on the frame a gesture begins (for a small nod).
// A pose the shown companion has no art for is dropped at once (its layer is empty), and reset()
// forgets everything when the companion changes.
export const GESTURE_MOODS = new Set(['warm', 'happy', 'excited', 'curious', 'proud', 'focused', 'playful']);

export function createGestures({ rand = Math.random, hold = [1500, 2700], gap = [7000, 13000], warmup = 1200 } = {}) {
  let kind = null,
    until = 0,
    nextAt = 0,
    talkSince = null,
    forced = null;
  const pick = ([a, b]) => a + rand() * (b - a);
  return {
    // Show a pose for `ms` whatever the moment (previews and tests).
    force(k, ms, now) {
      forced = k ? { kind: k, until: now + ms } : null;
    },
    get kind() {
      return kind;
    },
    reset() {
      kind = forced = talkSince = null;
      until = nextAt = 0;
    },
    update({ now, writing = false, talking = false, beat = false, mood = 'idle', reduced = false, has = {}, range = 1, weight = 0 }) {
      if (!talking) talkSince = null;
      else if (talkSince === null) talkSince = now;
      if (kind && !has[kind]) kind = null; // no art for it any more: nothing to fall back from
      let want = null,
        fresh = false;
      if (forced && now < forced.until && has[forced.kind]) want = forced.kind;
      else if (reduced) want = null;
      else if (writing && has.write) want = 'write';
      else if (kind === 'explain' && now < until && talking && has.explain) want = 'explain';
      else if (beat && talking && has.explain && GESTURE_MOODS.has(mood) && now >= nextAt && now - talkSince >= warmup) {
        want = 'explain';
        fresh = true;
      }
      if (forced && now >= forced.until) forced = null;
      if (want === kind) return { kind, on: Boolean(want), started: false };
      // a different pose (or none): let the current one fall to rest first; a beat that comes while
      // it falls is let go, and the next stressed word can start the gesture
      if (kind && weight > 0.04) return { kind, on: false, started: false };
      kind = want;
      if (fresh) {
        // the hold and the rest after it count from when the hand actually starts to rise
        until = now + pick(hold);
        nextAt = until + pick(gap) / Math.max(0.5, range);
      }
      return { kind, on: Boolean(want), started: Boolean(want) };
    },
  };
}
