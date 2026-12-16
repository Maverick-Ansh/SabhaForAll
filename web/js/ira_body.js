// The writing receipt: when a memory write commits, the companion writes it down on a small pad at
// the edge of the stage while she keeps talking: the pen moves letter by letter, her eyes drop to the
// pad and come back up, and a tick closes the line. Only a committed write is drawn as ink; a
// duplicate or a failed save never shows a pen (the server sends ira.note only for real writes).
//
// Works without any body art: the pad is DOM, the glance is the face rig. When rigged hands land
// (web/assets/ira/<id>/body/v1/rig.json), the same `onWriting` beats drive the hand.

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

// createNotePad(host, { reduced, onWriting, timers })
//   host       the stage root; the pad is appended to it
//   reduced    () => boolean, prefers-reduced-motion
//   onWriting  (state) => void with state = { writing: bool, stroke: 0..1 }: the face rig glances
//              down while writing and nods a little on strokes
export function createNotePad(host, { reduced = () => false, onWriting, timers = globalThis } = {}) {
  let pad = null,
    list = null,
    leaveTimer = 0,
    chain = Promise.resolve(),
    closed = false,
    pending = 0;
  const live = new Set();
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
      const pen = document.createElement('span');
      pen.className = 'ira-pad-pen';
      pen.innerHTML = PEN_SVG;
      line.append(ink, pen);
      list.append(line);
      while (list.children.length > 3) list.firstElementChild.remove(); // the pad holds the last three

      const shown = padText(text);
      const finish = () => {
        pen.remove();
        line.classList.add('is-done'); // draws the tick
        onWriting?.({ writing: false, stroke: 0 });
        later(resolve, 260);
      };
      if (reduced()) {
        ink.textContent = shown;
        finish();
        return;
      }
      const { at, total } = planStrokes(shown, { seed: shown.length * 31 + list.children.length });
      const chars = [...shown];
      onWriting?.({ writing: true, stroke: 0 });
      let i = 0;
      const step = () => {
        if (closed) return resolve();
        // write every character that is due (timers can fire late on a busy main thread)
        const t0 = at[i];
        let out = '';
        while (i < chars.length && at[i] <= t0 + 12) out += chars[i++];
        ink.append(document.createTextNode(out));
        if (/\S/.test(out)) onWriting?.({ writing: true, stroke: i / chars.length });
        if (i >= chars.length) later(finish, 140);
        else later(step, at[i] - t0);
      };
      later(step, 220); // the pen finds the line first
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
    destroy() {
      closed = true;
      for (const id of live) timers.clearTimeout(id);
      live.clear();
      pad?.remove();
      pad = list = null;
      onWriting?.({ writing: false, stroke: 0 });
    },
  };
}
