// Clause sealer tests (no browser): node tests/ira_clauses.test.mjs
import assert from 'node:assert/strict';
import { createClauseSealer, speakable } from '../web/js/ira_clauses.js';

let failed = 0;
function test(name, fn) {
  try {
    fn();
    console.log('PASS ' + name);
  } catch (e) {
    failed++;
    console.log('FAIL ' + name + '\n  ' + e.message);
  }
}

// Manual timers so the 650 ms first-clause rule is deterministic.
function fakeTimers() {
  let now = 0,
    seq = 0;
  const q = new Map();
  return {
    setTimeout(fn, ms) {
      q.set(++seq, { fn, at: now + ms });
      return seq;
    },
    clearTimeout(id) {
      q.delete(id);
    },
    advance(ms) {
      now += ms;
      for (const [id, t] of [...q]) if (t.at <= now) (q.delete(id), t.fn());
    },
  };
}

// Feed text in random small pieces, like a token stream.
function feed(text, { seed = 1, finish = true, timers = fakeTimers() } = {}) {
  const out = [];
  const s = createClauseSealer({ onClause: (c) => out.push(c), timers });
  let r = seed;
  const rnd = () => ((r = (r * 16807) % 2147483647) / 2147483647);
  for (let i = 0; i < text.length; ) {
    const n = 1 + Math.floor(rnd() * 6);
    s.push(text.slice(i, i + n));
    i += n;
  }
  if (finish) s.finish();
  return { out, s, timers };
}

test('a short first sentence is spoken on its own, at once', () => {
  const { out } = feed('Sure thing! Your meeting with Priya is at five, and I will remind you ten minutes before.', { finish: false });
  assert.equal(out[0], 'Sure thing!');
});

test('first clause seals at a natural break after 4+ words', () => {
  const { out } = feed('You have two meetings this afternoon, the first with the design team at three', { finish: false });
  assert.equal(out[0], 'You have two meetings this afternoon,');
});

test('first clause seals after ~10 words even without punctuation', () => {
  const { out } = feed('so the main thing to know about this repo is that the build uses vite and', { finish: false });
  assert.ok(out.length >= 1 && out[0].split(' ').length <= 11, JSON.stringify(out));
});

test('the 650 ms rule releases a slow first phrase at a word boundary', () => {
  const timers = fakeTimers();
  const out = [];
  const s = createClauseSealer({ onClause: (c) => out.push(c), timers });
  s.push('Okay let me pull up the ');
  timers.advance(300);
  assert.equal(out.length, 0);
  s.push('latest numbers for');
  timers.advance(400);
  assert.equal(out.length, 1, JSON.stringify(out));
  assert.ok(!out[0].endsWith('fo') && out[0].startsWith('Okay let me'), out[0]);
});

test('numbers, prices, times and abbreviations are never split', () => {
  const text =
    'The price is ₹22,999 today. Version 3.5 shipped at 5:30 p.m. yesterday, e.g. on the U.S. store. Dr. Rao agrees.';
  for (let seed = 1; seed < 200; seed++) {
    const { out } = feed(text, { seed });
    const all = out.join(' | ');
    assert.ok(!/₹22,? \|/.test(all) && !all.includes('22, |') && !all.includes('| 999'), all);
    assert.ok(!all.includes('3. |') && !all.includes('| 5 shipped'), all);
    assert.ok(!all.includes('5: |') && !all.includes('e.g. |') && !all.includes('U.S. |') && !all.includes('Dr. |'), all);
    assert.equal(out.join(' ').replace(/\s+/g, ' '), text, all);
  }
});

test('no text is lost or duplicated across 300 random stream splits', () => {
  const text =
    '[warm] Hey Ansh! I checked three stores for the RTX 5090. [focused] The cheapest verified offer is ₹2,49,000 on Amazon, in stock as of 4:10 pm. Croma lists ₹2,59,990 but shows no stock, so I would not count it. Want me to watch Amazon and ping you below ₹2,40,000?';
  for (let seed = 1; seed <= 300; seed++) {
    const { out } = feed(text, { seed });
    assert.equal(out.join(' '), speakable(text), `seed ${seed}: ${JSON.stringify(out)}`);
    for (const c of out) assert.ok(c.split(' ').length <= 30, c);
  }
});

test('code, links, citations and markdown are not read aloud', () => {
  const { out } = feed(
    'Run this:\n```bash\npip install vllm\n```\nThen open [the docs](https://docs.vllm.ai) [2]. **Done** — see https://x.y/z for more.',
  );
  const all = out.join(' ');
  assert.ok(!all.includes('pip') && !all.includes('http') && !all.includes('[2]') && !all.includes('**'), all);
  assert.ok(all.includes('the docs') && all.includes('Done'), all);
});

test('acting tags stay attached to the text they colour', () => {
  const { out } = feed('All set. [happy] That went really well! [think] Next, the budget.');
  assert.deepEqual(out, ['All set.', '[happy] That went really well!', '[think] Next, the budget.']);
});

test('later clauses are sentence or bounded chunks, never huge', () => {
  const long = 'First sentence here. ' + Array.from({ length: 70 }, (_, i) => 'word' + i).join(' ') + '.';
  const { out } = feed(long);
  assert.ok(out.every((c) => c.length <= 170), JSON.stringify(out.map((c) => c.length)));
});

test('cancel drops pending text', () => {
  const out = [];
  const s = createClauseSealer({ onClause: (c) => out.push(c), timers: fakeTimers() });
  s.push('Half a thought that');
  s.cancel();
  s.finish();
  assert.equal(out.length, 0);
});

console.log(failed ? `\n${failed} FAILED` : '\nALL PASSED');
process.exit(failed ? 1 : 0);
