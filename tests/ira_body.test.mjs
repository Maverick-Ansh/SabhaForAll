// Writing receipt tests (no browser): node tests/ira_body.test.mjs
import assert from 'node:assert/strict';
import { createNotePad, padText, planStrokes } from '../web/js/ira_body.js';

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
  }
  get children() {
    return this.childNodes.filter((n) => n instanceof Node_);
  }
  get firstElementChild() {
    return this.children[0] || null;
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
    setTimeout(fn, ms) {
      q.set(++seq, { fn, at: now + Math.max(0, ms) });
      return seq;
    },
    clearTimeout(id) {
      q.delete(id);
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
