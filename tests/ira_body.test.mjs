// Writing receipt tests (no browser): node tests/ira_body.test.mjs
import assert from 'node:assert/strict';
import { GESTURE_MOODS, READY_WAIT, STALL_WAIT, BUSY_HANDS, handsState, createGestures, createNotePad, padText, planStrokes } from '../web/js/ira_body.js';

let failed = 0;
const queue = [];
function test(name, fn) {
  queue.push([name, fn]);
}

// ---- a tiny DOM: enough for the pad (elements, text nodes, classList, children)
class Node_ {
  constructor(tag) {
    this.tagName = tag;
    this.childNodes = [];
    this.parent = null;
    this.attrs = {};
    this.className = '';
    this._html = '';
    this.style = {};
  }
  get children() {
    return this.childNodes.filter((n) => n instanceof Node_);
  }
  get firstElementChild() {
    return this.children[0] || null;
  }
  get lastElementChild() {
    return this.children.at(-1) || null;
  }
  replaceWith(n) {
    const p = this.parent;
    if (!p) return;
    n.parent?.childNodes.splice(n.parent.childNodes.indexOf(n), 1);
    p.childNodes.splice(p.childNodes.indexOf(this), 1, n);
    n.parent = p;
    this.parent = null;
  }
  append(...nodes) {
    for (const n of nodes) {
      n.parent?.childNodes.splice(n.parent.childNodes.indexOf(n), 1);
      n.parent = this;
      this.childNodes.push(n);
    }
  }
  remove() {
    if (!this.parent) return;
    this.parent.childNodes.splice(this.parent.childNodes.indexOf(this), 1);
    this.parent = null;
  }
  setAttribute(k, v) {
    this.attrs[k] = String(v);
  }
  set innerHTML(v) {
    this._html = v;
  }
  get textContent() {
    return this.childNodes.map((n) => (n instanceof Node_ ? n.textContent : n.data)).join('');
  }
  set textContent(v) {
    this.childNodes = [{ data: String(v) }];
  }
  get classList() {
    const el = this;
    const set = () => new Set(el.className.split(/\s+/).filter(Boolean));
    return {
      add: (c) => (el.className = [...set().add(c)].join(' ')),
      remove: (c) => {
        const s = set();
        s.delete(c);
        el.className = [...s].join(' ');
      },
      contains: (c) => set().has(c),
    };
  }
  querySelectorAll(sel) {
    const cls = sel.replace(/^\./, '');
    const out = [];
    const walk = (n) => {
      for (const c of n.children) {
        if (c.classList.contains(cls)) out.push(c);
        walk(c);
      }
    };
    walk(this);
    return out;
  }
}
globalThis.document = {
  createElement: (t) => new Node_(t),
  createTextNode: (data) => ({ data }),
};
globalThis.requestAnimationFrame = (fn) => fn();

function fakeTimers() {
  let now = 0,
    seq = 0;
  const q = new Map();
  return {
    now: () => now,
    setTimeout(fn, ms) {
      q.set(++seq, { fn, at: now + Math.max(0, ms) });
      return seq;
    },
    clearTimeout(id) {
      q.delete(id);
    },
    get queued() {
      return q.size;
    },
    async advance(ms, step = 10) {
      for (let t = 0; t < ms; t += step) {
        now += step;
        for (const [id, x] of [...q].sort((a, b) => a[1].at - b[1].at)) if (x.at <= now && q.has(id)) (q.delete(id), x.fn());
        await Promise.resolve();
        await Promise.resolve();
      }
    },
  };
}

test('padText keeps short notes and cuts long ones on a word', () => {
  assert.equal(padText('  likes   oat milk '), 'likes oat milk');
  const long = 'prefers early morning meetings before nine and hates late night calls unless they are truly urgent for the launch';
  const out = padText(long);
  assert.ok(out.length <= 96, out.length);
  assert.ok(out.endsWith('…'));
  assert.ok(!/\s…$/.test(out));
  assert.ok(long.startsWith(out.slice(0, -1)));
});

test('planStrokes is monotonic, bounded and deterministic', () => {
  for (const s of ['ok', 'likes oat milk in coffee', 'x'.repeat(90) + ', and then some more words here.']) {
    const a = planStrokes(s);
    const b = planStrokes(s);
    assert.deepEqual(a, b);
    assert.equal(a.at.length, [...s].length);
    for (let i = 1; i < a.at.length; i++) assert.ok(a.at[i] >= a.at[i - 1]);
    assert.ok(a.total >= 900 && a.total <= 2800, a.total);
    assert.ok(a.at.at(-1) <= a.total);
  }
  assert.deepEqual(planStrokes(''), { at: [], total: 0 });
});

test('a note is written letter by letter, ticked, then the pad leaves', async () => {
  const host = new Node_('div');
  const timers = fakeTimers();
  const beats = [];
  const pad = createNotePad(host, { timers, onWriting: (s) => beats.push(s) });
  const done = pad.write('likes oat milk');
  await timers.advance(10);
  assert.equal(host.children.length, 1);
  const el = host.children[0];
  assert.ok(el.classList.contains('ira-pad') && el.classList.contains('is-in'));
  const ink = () => el.querySelectorAll('.ira-pad-ink')[0].textContent;
  await timers.advance(600);
  const mid = ink();
  assert.ok(mid.length > 0 && mid.length < 'likes oat milk'.length, JSON.stringify(mid));
  assert.equal(el.querySelectorAll('.ira-pad-pen').length, 1);
  assert.equal(beats[0].writing, true);
  await timers.advance(2600);
  await done;
  assert.equal(ink(), 'likes oat milk');
  assert.equal(el.querySelectorAll('.ira-pad-pen').length, 0, 'pen put away');
  assert.ok(el.querySelectorAll('.ira-pad-line')[0].classList.contains('is-done'));
  assert.equal(beats.at(-1).writing, false);
  // strokes report progress that only goes up
  const strokes = beats.filter((b) => b.writing && b.stroke > 0).map((b) => b.stroke);
  for (let i = 1; i < strokes.length; i++) assert.ok(strokes[i] >= strokes[i - 1]);
  assert.equal(strokes.at(-1), 1);
  assert.equal(pad.busy, false);
  await timers.advance(3400);
  assert.equal(host.children.length, 0, 'pad slid away');
});

test('notes queue in order and never interleave; the pad keeps the last three', async () => {
  const host = new Node_('div');
  const timers = fakeTimers();
  const pad = createNotePad(host, { timers });
  const notes = ['one', 'two two', 'three three three', 'four'];
  let settled = false;
  const all = Promise.all(notes.map((n) => pad.write(n))).then(() => (settled = true));
  assert.equal(pad.busy, true);
  for (let i = 0; i < 400 && !settled; i++) await timers.advance(50);
  await all;
  const lines = host.children[0].querySelectorAll('.ira-pad-line').map((l) => l.querySelectorAll('.ira-pad-ink')[0].textContent);
  assert.deepEqual(lines, ['two two', 'three three three', 'four']);
});

test('reduced motion writes the whole line at once, with no pen', async () => {
  const host = new Node_('div');
  const timers = fakeTimers();
  const pad = createNotePad(host, { timers, reduced: () => true });
  const done = pad.write('birthday is 12 March');
  await timers.advance(10);
  const el = host.children[0];
  assert.equal(el.querySelectorAll('.ira-pad-ink')[0].textContent, 'birthday is 12 March');
  assert.equal(el.querySelectorAll('.ira-pad-pen').length, 0);
  await timers.advance(400);
  await done;
});

test('destroy stops writing and removes the pad', async () => {
  const host = new Node_('div');
  const timers = fakeTimers();
  const beats = [];
  const pad = createNotePad(host, { timers, onWriting: (s) => beats.push(s) });
  pad.write('a fairly long note that is still being written');
  await timers.advance(300);
  pad.destroy();
  assert.equal(host.children.length, 0);
  assert.equal(beats.at(-1).writing, false);
  await timers.advance(4000); // nothing fires after destroy
  assert.equal(host.children.length, 0);
  await pad.write('ignored');
  assert.equal(host.children.length, 0);
});

test('with body art she writes with her own hand: the pen tip sits on the end of the line', async () => {
  const host = new Node_('div');
  const timers = fakeTimers();
  const spec = { url: 'assets/ira/ira/body/v1/hand_pen.webp', size: [200, 160], tip: [20, 150] };
  const pad = createNotePad(host, { timers, hand: () => spec });
  const done = pad.write('window seat');
  await timers.advance(400);
  const el = host.children[0];
  const pens = el.querySelectorAll('.ira-pad-hand');
  assert.equal(pens.length, 1, 'the hand replaces the drawn pen');
  const img = pens[0].children[0];
  assert.equal(img.tagName, 'img');
  assert.equal(img.src, spec.url);
  const k = 66 / 200;
  assert.ok(Math.abs(parseFloat(img.style.left) + spec.tip[0] * k) < 0.06, img.style.left);
  assert.ok(Math.abs(parseFloat(img.style.top) + spec.tip[1] * k) < 0.06, img.style.top);
  assert.ok(!pens[0]._html, 'no svg pen inside');
  await timers.advance(3200);
  await done;
  assert.equal(el.querySelectorAll('.ira-pad-hand').length, 0, 'hand lifted when the line is done');
  // a malformed spec falls back to the drawn pen
  const host2 = new Node_('div');
  const pad2 = createNotePad(host2, { timers, hand: () => ({ url: 'x.webp' }) });
  pad2.write('ok');
  await timers.advance(400);
  assert.equal(host2.children[0].querySelectorAll('.ira-pad-hand').length, 0);
  assert.equal(host2.children[0].querySelectorAll('.ira-pad-pen').length, 1);
});

// ---- gestures: a deterministic random source
const seq = (vals) => {
  let i = 0;
  return () => vals[i++ % vals.length];
};
const ALL = { explain: true, write: true };

test('gestures: writing holds the write pose, and only with body art', () => {
  const g = createGestures({ rand: seq([0.5]) });
  let r = g.update({ now: 0, writing: true, has: ALL, weight: 0 });
  assert.deepEqual(r, { kind: 'write', on: true, started: true });
  r = g.update({ now: 500, writing: true, has: ALL, weight: 0.8 });
  assert.deepEqual(r, { kind: 'write', on: true, started: false });
  r = g.update({ now: 900, writing: false, has: ALL, weight: 0.9 });
  assert.equal(r.kind, 'write');
  assert.equal(r.on, false, 'falls back to rest when the note is done');
  r = g.update({ now: 1300, writing: false, has: ALL, weight: 0.01 });
  assert.equal(r.kind, null);
  const none = createGestures();
  assert.equal(none.update({ now: 0, writing: true, has: {}, weight: 0 }).kind, null, 'no body art, no pose');
});

test('gestures: an open hand on a stressed beat in an engaged mood, held, then rationed', () => {
  const g = createGestures({ rand: seq([0]) }); // hold 1500 ms, gap 7000 ms
  const base = { talking: true, mood: 'warm', has: ALL, weight: 0 };
  assert.equal(g.update({ ...base, now: 0, beat: true }).kind, null, 'not in the first moments of a reply');
  assert.equal(g.update({ ...base, now: 1300, beat: false }).kind, null, 'only on a beat');
  assert.equal(g.update({ ...base, now: 1300, beat: true, mood: 'sad' }).kind, null, 'not in a sombre mood');
  assert.ok(!GESTURE_MOODS.has('sad') && GESTURE_MOODS.has('excited'));
  let r = g.update({ ...base, now: 1400, beat: true });
  assert.deepEqual(r, { kind: 'explain', on: true, started: true });
  r = g.update({ ...base, now: 2500, beat: false, weight: 1 });
  assert.equal(r.on, true, 'held');
  r = g.update({ ...base, now: 2950, beat: false, weight: 1 });
  assert.equal(r.on, false, 'released after the hold');
  r = g.update({ ...base, now: 3100, beat: true, weight: 0.02 });
  assert.equal(r.kind, null, 'back to rest');
  r = g.update({ ...base, now: 8000, beat: true, weight: 0 });
  assert.equal(r.kind, null, 'rationed: not again within the gap');
  r = g.update({ ...base, now: 2900 + 7000 + 10, beat: true, weight: 0 });
  assert.equal(r.kind, 'explain', 'again after the gap');
});

test('gestures: a reserved persona gestures less often; reduced motion never moves the body', () => {
  const a = createGestures({ rand: seq([0]) });
  const b = createGestures({ rand: seq([0]) });
  const go = (g, range) => {
    let count = 0,
      w = 0;
    for (let now = 0; now < 60000; now += 100) {
      const r = g.update({ now, talking: true, beat: now % 400 === 0, mood: 'happy', has: ALL, range, weight: w });
      if (r.started) count++;
      w = r.on ? 1 : 0;
    }
    return count;
  };
  assert.ok(go(a, 1) > go(b, 0.5), 'range scales the gap');
  const c = createGestures();
  for (let now = 0; now < 20000; now += 100)
    assert.equal(c.update({ now, talking: true, beat: true, writing: now > 10000, mood: 'happy', has: ALL, reduced: true, weight: 0 }).kind, null);
});

test('gestures: switching pose passes through rest; a forced pose wins for its time', () => {
  const g = createGestures({ rand: seq([0]), warmup: 0 });
  const base = { talking: true, mood: 'warm', has: ALL };
  g.update({ ...base, now: 1300, beat: true, weight: 0 });
  assert.equal(g.kind, 'explain');
  let r = g.update({ ...base, now: 1400, writing: true, weight: 0.7 });
  assert.deepEqual(r, { kind: 'explain', on: false, started: false }, 'explain falls first');
  r = g.update({ ...base, now: 1600, writing: true, weight: 0.03 });
  assert.deepEqual(r, { kind: 'write', on: true, started: true }, 'then write rises');
  g.force('explain', 1000, 2000);
  r = g.update({ now: 2100, writing: true, has: ALL, weight: 0.01 });
  assert.equal(r.kind, 'explain', 'forced');
  r = g.update({ now: 3100, writing: true, has: ALL, weight: 0.01 });
  assert.equal(r.kind, 'write', 'forced time over');
  const h = createGestures();
  h.force('write', 1000, 0);
  assert.equal(h.update({ now: 10, has: { explain: true }, weight: 0 }).kind, null, 'cannot force a pose she has no art for');
});

test('the companion changes mid-note: the line being written gets the new hand', async () => {
  const host = new Node_('div');
  const timers = fakeTimers();
  let spec = { url: 'assets/ira/ira/body/v1/hand_pen.webp', size: [200, 160], tip: [20, 150] };
  const pad = createNotePad(host, { timers, hand: () => spec });
  const done = pad.write('a longer note to write');
  await timers.advance(400);
  const line = host.children[0].querySelectorAll('.ira-pad-line')[0];
  assert.equal(line.querySelectorAll('.ira-pad-hand')[0].children[0].src, spec.url);
  spec = { url: 'assets/ira/zara/body/v1/hand_pen.webp', size: [180, 180], tip: [10, 170] };
  pad.refreshHand();
  const hands = line.querySelectorAll('.ira-pad-hand');
  assert.equal(hands.length, 1, 'one pen on the line');
  assert.equal(hands[0].children[0].src, spec.url, 'the new companion\'s hand');
  spec = null; // a companion with no body art: the drawn pen
  pad.refreshHand();
  assert.equal(line.querySelectorAll('.ira-pad-hand').length, 0);
  assert.equal(line.querySelectorAll('.ira-pad-pen').length, 1);
  await timers.advance(3200);
  await done;
  assert.equal(line.querySelectorAll('.ira-pad-pen').length, 0, 'the replaced pen is lifted at the end');
  pad.refreshHand(); // nothing being written: a no-op
  assert.equal(line.querySelectorAll('.ira-pad-pen').length, 0);
});

test('gestures: a pose with no art is dropped at once; reset forgets the old companion', () => {
  const g = createGestures({ rand: seq([0]), warmup: 0 });
  const base = { talking: true, mood: 'warm', weight: 0.9 };
  g.update({ ...base, now: 100, beat: true, has: ALL, weight: 0 });
  assert.equal(g.kind, 'explain');
  // the new companion has only a write pose: the explain layer is empty, so no fall through it
  let r = g.update({ ...base, now: 200, has: { write: true } });
  assert.deepEqual(r, { kind: null, on: false, started: false });
  r = g.update({ ...base, now: 300, beat: true, has: { write: true }, weight: 0 });
  assert.equal(r.kind, null, 'and no explain without its art');
  const h = createGestures({ rand: seq([0]), warmup: 0 });
  h.update({ ...base, now: 100, beat: true, has: ALL, weight: 0 });
  h.reset();
  assert.equal(h.kind, null);
  r = h.update({ ...base, now: 150, beat: true, has: ALL, weight: 0 });
  assert.equal(r.kind, 'explain', 'no cooldown carried over from the old companion');
});

test('gestures: a beat while another pose falls does not use up the gesture', () => {
  const g = createGestures({ rand: seq([0]), warmup: 0 }); // hold 1500, gap 7000
  const base = { talking: true, mood: 'warm', has: ALL };
  g.update({ ...base, now: 0, writing: true, weight: 0 });
  assert.equal(g.kind, 'write');
  let r = g.update({ ...base, now: 1000, beat: true, weight: 0.6 });
  assert.deepEqual(r, { kind: 'write', on: false, started: false }, 'write falls; the beat is let go');
  r = g.update({ ...base, now: 1200, beat: false, weight: 0.01 });
  assert.equal(r.kind, null, 'at rest');
  r = g.update({ ...base, now: 1300, beat: true, weight: 0 });
  assert.deepEqual(r, { kind: 'explain', on: true, started: true }, 'the next beat starts it');
  r = g.update({ ...base, now: 2700, beat: false, weight: 1 });
  assert.equal(r.on, true, 'held for the full hold from when it started');
});

test('the pen waits for her hands to be free: arms uncrossed and the presenting arm down', async () => {
  const host = new Node_('div');
  const timers = fakeTimers();
  const beats = [];
  let free = false;
  const pad = createNotePad(host, { timers, onWriting: (s) => beats.push(s), ready: () => free });
  const done = pad.write('likes oat milk');
  await timers.advance(600);
  const el = host.children[0];
  assert.equal(beats[0]?.writing, true, 'the avatar is told at once, so it can free her hands');
  assert.equal(el.querySelectorAll('.ira-pad-pen').length, 0, 'no pen yet');
  assert.equal(el.querySelectorAll('.ira-pad-ink')[0].textContent, '', 'no ink yet');
  free = true;
  await timers.advance(60);
  assert.equal(el.querySelectorAll('.ira-pad-pen').length, 1, 'the pen comes in');
  await timers.advance(3200);
  await done;
  assert.equal(el.querySelectorAll('.ira-pad-ink')[0].textContent, 'likes oat milk');
  // hands never free (a stuck rig): after READY_WAIT the line is completed, without the pen
  const host2 = new Node_('div');
  const beats2 = [];
  const pad2 = createNotePad(host2, { timers, ready: () => false, onWriting: (s) => beats2.push(s) });
  const done2 = pad2.write('ok then');
  await timers.advance(READY_WAIT + 100);
  assert.equal(host2.children[0].querySelectorAll('.ira-pad-ink')[0].textContent, 'ok then', 'it does not wait for ever');
  assert.equal(host2.children[0].querySelectorAll('.ira-pad-pen').length, 0, 'and never draws the pen over arms that are not free');
  assert.equal(beats2.at(-1)?.writing, false);
  await timers.advance(400);
  await done2;
});

const settle = async () => {
  for (let i = 0; i < 4; i++) await Promise.resolve();
};
// Steps the pad 10 ms at a time and checks, on every step, that a pen (or her hand) is on the pad only
// while her hands are free.
async function watchPen(timers, el, free, ms, seen = { pen: 0, freeLate: 0 }) {
  for (let t = 0; t < ms; t += 10) {
    await timers.advance(10);
    const pens = el.querySelectorAll('.ira-pad-pen').length; // her hand is a .ira-pad-pen too
    assert.ok(pens <= 1, 'one pen at most');
    if (pens) {
      seen.pen++;
      assert.ok(free(), 'a pen only while her hands are free');
    }
  }
  return seen;
}

test('a slow body load: the pen never comes in before her arms are free', async () => {
  // her rig arrives late, so her crossed arms open late: at 900 ms (inside the wait), or at 1655 ms, after it
  for (const openAt of [900, 1655]) {
    const host = new Node_('div');
    const timers = fakeTimers();
    let now = 0;
    const free = () => now >= openAt;
    const spec = { url: 'assets/ira/ira/body/v1/hand_pen.webp', size: [200, 160], tip: [20, 150] };
    const pad = createNotePad(host, { timers, ready: free, hand: () => spec });
    const done = pad.write('likes oat milk');
    await settle(); // the note starts on the write queue's next turn
    const el = host.children[0];
    const ink = () => el.querySelectorAll('.ira-pad-ink')[0].textContent;
    for (let t = 0; t < 4000; t += 10) {
      now += 10;
      await watchPen(timers, el, free, 10);
      if (!free()) assert.ok(ink() === '' || ink() === 'likes oat milk', `${openAt}: no stroke before her hands are free`);
    }
    await done;
    assert.equal(ink(), 'likes oat milk');
    assert.equal(el.querySelectorAll('.ira-pad-pen').length, 0, 'the pen is lifted at the end');
  }
});

test('switching companion mid-note: the pen leaves with her hands and the new companion picks it up once hers are free', async () => {
  const host = new Node_('div');
  const timers = fakeTimers();
  let free = true,
    spec = { url: 'assets/ira/aria/body/v1/hand_pen.webp', size: [200, 160], tip: [20, 150] };
  const pad = createNotePad(host, { timers, ready: () => free, hand: () => spec });
  const done = pad.write('prefers early morning meetings');
  await settle();
  const el = host.children[0];
  const ink = () => el.querySelectorAll('.ira-pad-ink')[0].textContent;
  await watchPen(timers, el, () => free, 900);
  const before = ink();
  assert.ok(before.length > 0 && before.length < 'prefers early morning meetings'.length, 'part written');
  // the swap: her hands are not free (the new companion's arms are crossed) and the art changes
  free = false;
  spec = { url: 'assets/ira/ira/body/v1/hand_pen.webp', size: [180, 180], tip: [10, 170] };
  pad.refreshHand();
  assert.equal(el.querySelectorAll('.ira-pad-hand').length, 0, 'the old hand leaves at once');
  await watchPen(timers, el, () => free, 700);
  assert.equal(ink(), before, 'no strokes while her hands are taken');
  free = true;
  await watchPen(timers, el, () => free, 300);
  const hands = el.querySelectorAll('.ira-pad-hand');
  assert.equal(hands.length, 1, 'the pen is back');
  assert.equal(hands[0].children[0].src, spec.url, 'in the new companion\'s hand');
  await watchPen(timers, el, () => free, 3500);
  await done;
  assert.equal(ink(), 'prefers early morning meetings');
  // and if they never come free, the rest of the line is completed without the pen
  const host2 = new Node_('div');
  let free2 = true;
  const pad2 = createNotePad(host2, { timers, ready: () => free2, hand: () => spec });
  const done2 = pad2.write('prefers early morning meetings');
  await settle();
  const el2 = host2.children[0];
  await watchPen(timers, el2, () => free2, 900);
  free2 = false;
  pad2.refreshHand();
  await watchPen(timers, el2, () => free2, READY_WAIT + 600);
  assert.equal(el2.querySelectorAll('.ira-pad-ink')[0].textContent, 'prefers early morning meetings');
  await timers.advance(400);
  await done2;
});

test('reduced motion switched on while a note waits or is being written: the rest at once, no pen', async () => {
  for (const when of ['waiting', 'writing']) {
    const host = new Node_('div');
    const timers = fakeTimers();
    const beats = [];
    let still = false,
      free = when === 'writing';
    const pad = createNotePad(host, { timers, onWriting: (s) => beats.push(s), ready: () => free, reduced: () => still });
    const done = pad.write('likes oat milk');
    await timers.advance(when === 'writing' ? 600 : 300);
    const el = host.children[0];
    if (when === 'writing') assert.ok(el.querySelectorAll('.ira-pad-ink')[0].textContent.length > 0, 'part written');
    still = true;
    await timers.advance(500); // by her next stroke (a pause between words at most)
    assert.equal(el.querySelectorAll('.ira-pad-ink')[0].textContent, 'likes oat milk', `${when}: the whole line at once (${JSON.stringify(el.querySelectorAll('.ira-pad-ink')[0].textContent)})`);
    assert.equal(el.querySelectorAll('.ira-pad-pen').length, 0, `${when}: no pen`);
    assert.equal(beats.at(-1)?.writing, false, `${when}: the avatar is told writing is over`);
    await timers.advance(400);
    await done;
  }
});

test("the stage's readiness: painted busy hands with nothing to free them on screen are penless (Astra: Zara, Tara, a failed rig, the 2D fallback)", () => {
  const at = (id, o) => handsState({ known: true, busy: BUSY_HANDS.has(id), uncross: false, open: false, armDown: true, ...o });
  for (const id of ['zara', 'tara', 'elena', 'chloe', 'sora', 'maya']) assert.deepEqual(at(id, {}), { free: false, penless: true }, `${id}: no rig frees her hands`);
  assert.deepEqual(at('ira', {}), { free: false, penless: true }, 'Ira whose rig failed to load (a 503), or on the 2D fallback: penless');
  assert.deepEqual(at('ira', { uncross: true }), { free: false, penless: false }, 'Ira posed crossed by her rig: wait');
  assert.deepEqual(at('ira', { uncross: true, open: true }), { free: true, penless: false }, 'arms open: free');
  assert.deepEqual(at('ira', { uncross: true, open: true, armDown: false }), { free: false, penless: false }, 'presenting: wait');
  // Elena's fingertips rest on her other sleeve (a partly crossed pose): busy, not free (Astra: 31 pen frames)
  for (const id of ['aria', 'diya', 'meera']) assert.deepEqual(at(id, {}), { free: true, penless: false }, `${id}: hands free in her painting`);
  assert.deepEqual(handsState({ known: false, busy: true }), { free: false, penless: false }, 'body not known yet: wait, never penless');
});

test('a penless companion: the note is completed at once, the pen never shown', async () => {
  const host = new Node_('div');
  const timers = fakeTimers();
  const beats = [];
  const pad = createNotePad(host, { timers, ready: () => false, penless: () => true, onWriting: (s) => beats.push(s) });
  const done = pad.write('likes oat milk');
  await settle();
  const el = host.children[0];
  assert.equal(el.querySelectorAll('.ira-pad-ink')[0].textContent, 'likes oat milk', 'at once, no wait');
  assert.equal(el.querySelectorAll('.ira-pad-pen').length, 0);
  assert.equal(beats.at(-1)?.writing, false);
  await timers.advance(400);
  await done;
});

test('readiness lost mid-line is acted on at once (recheck), not at the next stroke (Astra: +302 ms)', async () => {
  for (const what of ['reduced', 'taken', 'penless']) {
    const host = new Node_('div');
    const timers = fakeTimers();
    let still = false,
      free = true,
      never = false;
    const pad = createNotePad(host, { timers, ready: () => free, reduced: () => still, penless: () => never });
    const text = 'prefers early morning meetings';
    const done = pad.write(text);
    await timers.advance(700);
    const el = host.children[0];
    const ink = () => el.querySelectorAll('.ira-pad-ink')[0].textContent;
    assert.equal(el.querySelectorAll('.ira-pad-pen').length, 1, `${what}: writing`);
    const part = ink();
    if (what === 'reduced') still = true; // reduced motion recrosses her arms on this frame
    if (what === 'taken') free = false;
    if (what === 'penless') never = true;
    pad.recheck(); // the stage calls it on the frame the change is seen; no timer runs in between
    assert.equal(el.querySelectorAll('.ira-pad-pen').length, 0, `${what}: the pen is gone on the same frame`);
    if (what === 'taken') {
      assert.equal(ink(), part, 'taken: the line waits');
      free = true;
      await timers.advance(300);
      assert.equal(el.querySelectorAll('.ira-pad-pen').length, 1, 'taken: and goes on once they are free');
    } else assert.equal(ink(), text, `${what}: the rest of the line at once`);
    await timers.advance(4000);
    await done;
    assert.equal(ink(), text);
    assert.equal(el.querySelectorAll('.ira-pad-pen').length, 0);
  }
});

test('the wait for free hands is timed by the clock, not by counting timer callbacks (Astra: 2,962 ms for 1,400)', async () => {
  // a busy main thread: every timer fires three times late
  const base = fakeTimers();
  const timers = { ...base, setTimeout: (fn, ms) => base.setTimeout(fn, ms * 3) };
  const host = new Node_('div');
  const pad = createNotePad(host, { timers, ready: () => false });
  const done = pad.write('ok then');
  await settle();
  const el = host.children[0];
  let doneAt = null;
  for (let t = 0; t < 4000 && doneAt === null; t += 10) {
    await base.advance(10);
    if (el.querySelectorAll('.ira-pad-ink')[0].textContent === 'ok then') doneAt = base.now();
  }
  assert.ok(doneAt >= READY_WAIT && doneAt <= READY_WAIT + 130, `completed at ${doneAt} ms`);
  await base.advance(1000);
  await done;
});

test('the wait after her hands are taken back mid-line counts from when they were taken (Astra: 1,800 ms)', async () => {
  const host = new Node_('div');
  const timers = fakeTimers();
  let free = true;
  const pad = createNotePad(host, { timers, ready: () => free });
  const done = pad.write('ok');
  await timers.advance(221);
  const el = host.children[0];
  assert.equal(el.querySelectorAll('.ira-pad-pen').length, 1);
  free = false;
  pad.recheck();
  const lostAt = timers.now();
  let doneAt = null;
  for (let t = 0; t < 3000 && doneAt === null; t += 10) {
    await timers.advance(10);
    if (el.querySelectorAll('.ira-pad-ink')[0].textContent === 'ok') doneAt = timers.now();
  }
  assert.ok(doneAt - lostAt >= READY_WAIT && doneAt - lostAt <= READY_WAIT + 50, `completed ${doneAt - lostAt} ms after her hands were taken`);
  await timers.advance(400);
  await done;
});

test('destroyed mid-wait, mid-line or in the closing pause: every queued note settles, once told writing is over', async () => {
  for (const when of ['waiting', 'writing', 'closing']) {
    const host = new Node_('div');
    const timers = fakeTimers();
    const beats = [];
    const pad = createNotePad(host, { timers, ready: () => when !== 'waiting', onWriting: (s) => beats.push(s.writing) });
    let settled = 0;
    const a = pad.write('likes oat milk').then(() => settled++);
    const b = pad.write('and early starts').then(() => settled++);
    await settle();
    if (when === 'closing') {
      // through the first line, into its 260 ms pause before the next begins
      for (let t = 0; t < 6000 && !host.children[0].querySelectorAll('.ira-pad-line')[0].classList.contains('is-done'); t += 10) await timers.advance(10);
      await timers.advance(100);
    } else await timers.advance(when === 'waiting' ? 100 : 700);
    assert.equal(pad.busy, true, `${when}: busy before destroy`);
    pad.destroy();
    await timers.advance(10000);
    await Promise.all([a, b]);
    assert.equal(settled, 2, `${when}: both notes settled`);
    assert.equal(pad.busy, false, `${when}: not busy`);
    const offs = beats.filter((w, i) => !w && (i === 0 || beats[i - 1])).length;
    const ons = beats.filter((w, i) => w && (i === 0 || !beats[i - 1])).length;
    assert.equal(offs, ons, `${when}: writing told over once per time it began (${beats})`);
    assert.equal(beats.at(-1), false, `${when}: ends with writing over`);
    pad.destroy(); // twice: nothing more
    assert.equal(beats.at(-1), false);
  }
});

test('destroyed from inside onWriting: writing is told over exactly once, and nothing is left scheduled (Astra: twice, at 640 and 780 ms)', async () => {
  for (const at of ['first stroke', 'last stroke']) {
    const host = new Node_('div');
    const timers = fakeTimers();
    const beats = [];
    let pad = null,
      killed = false;
    pad = createNotePad(host, {
      timers,
      onWriting: (s) => {
        beats.push(s.writing);
        const hit = at === 'last stroke' ? s.stroke === 1 : s.stroke > 0;
        if (s.writing && hit && !killed) {
          killed = true;
          pad.destroy();
        }
      },
    });
    let settled = 0;
    const a = pad.write('ok').then(() => settled++);
    const b = pad.write('and then some').then(() => settled++);
    await timers.advance(5000);
    await Promise.all([a, b]);
    assert.equal(killed, true, `${at}: destroyed from the callback`);
    assert.equal(settled, 2, `${at}: both notes settled`);
    assert.equal(beats.filter((w) => !w).length, 1, `${at}: told writing is over once (${beats})`);
    assert.equal(beats.at(-1), false, `${at}: last told writing is over`);
    assert.equal(timers.queued, 0, `${at}: no timer left behind`);
  }
});

test('her hands back only briefly, with no stroke due in between: the next loss waits its full time again (Astra: lost at 230, back at 260, lost at 590, done at 1,640)', async () => {
  // the pen's first stroke is 220 ms after it comes in: lost, back and lost again inside that gap
  const host = new Node_('div');
  const timers = fakeTimers();
  let free = true;
  const pad = createNotePad(host, { timers, ready: () => free });
  const text = 'prefers early morning meetings';
  const done = pad.write(text);
  await settle();
  const el = host.children[0];
  const ink = () => el.querySelectorAll('.ira-pad-ink')[0].textContent;
  let doneAt = null;
  for (let t = 10; t <= 4000 && doneAt === null; t += 10) {
    await timers.advance(10);
    const now = timers.now();
    const want = now < 10 || (now >= 40 && now < 200);
    if (want !== free) {
      free = want;
      pad.recheck(); // the stage calls it on the frame the change is seen
    }
    if (ink() === text) doneAt = now;
  }
  assert.ok(doneAt >= 200 + READY_WAIT && doneAt <= 200 + READY_WAIT + 50, `completed at ${doneAt} ms; taken for good at 200`);
  assert.equal(el.querySelectorAll('.ira-pad-pen').length, 0);
  await timers.advance(400);
  await done;
});

test('readiness flapping every 100 ms: the line still completes once writing stalls (Astra: stuck at "o" after 6,230 ms)', async () => {
  const host = new Node_('div');
  const timers = fakeTimers();
  let free = true;
  const pad = createNotePad(host, { timers, ready: () => free });
  const text = 'prefers early morning meetings';
  const done = pad.write(text);
  await settle();
  const el = host.children[0];
  const ink = () => el.querySelectorAll('.ira-pad-ink')[0].textContent;
  let doneAt = null;
  for (let t = 10; t <= 8000 && doneAt === null; t += 10) {
    await timers.advance(10);
    const want = Math.floor(timers.now() / 100) % 2 === 0;
    if (want !== free) {
      free = want;
      pad.recheck();
    }
    if (ink() === text) doneAt = timers.now();
  }
  assert.ok(doneAt !== null && doneAt <= STALL_WAIT + 400, `completed at ${doneAt} ms (no progress for ${STALL_WAIT} ms ends the wait)`);
  assert.equal(el.querySelectorAll('.ira-pad-pen').length, 0);
  await timers.advance(400);
  await done;
});

test('empty notes are ignored', async () => {
  const host = new Node_('div');
  const pad = createNotePad(host, { timers: fakeTimers() });
  await pad.write('   ');
  assert.equal(host.children.length, 0);
});

for (const [name, fn] of queue) {
  try {
    await fn();
    console.log('PASS ' + name);
  } catch (e) {
    failed++;
    console.log('FAIL ' + name + '\n  ' + (e.stack || e.message).split('\n').slice(0, 3).join('\n  '));
  }
}
if (failed) {
  console.log(failed + ' FAILED');
  process.exit(1);
}
console.log('ALL PASSED');
