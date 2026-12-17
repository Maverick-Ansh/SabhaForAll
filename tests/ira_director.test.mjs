// Emotion director tests (no browser): node tests/ira_director.test.mjs
import assert from 'node:assert/strict';
import { createDirector, DWELL, GESTURE_GAP_MS, RELEASE_MS, SETTLE_AUTO } from '../web/js/ira_director.js';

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

// Drive the director at 60 fps through a script of [fromMs, toMs, frameInputs].
function run(dir, script) {
  const seen = [];
  const gestures = [];
  for (const [from, to, input] of script) {
    for (let now = from; now < to; now += 16) {
      const out = dir.update({ now, ...input });
      if (seen.at(-1)?.mood !== out.mood) seen.push({ at: now, mood: out.mood });
      if (out.gesture) gestures.push({ at: now, mood: out.gesture });
    }
  }
  return { seen, gestures };
}

test('auto-detected moods do not flip every sentence', () => {
  const dir = createDirector('ira');
  // Five sentences of ~900 ms, each guessed as a different mood, with 200 ms pauses between them.
  const moods = ['warm', 'think', 'focused', 'excited', 'think'];
  const script = [];
  let t = 0;
  for (const m of moods) {
    script.push([t, t + 900, { voice: m, speaking: true }]);
    script.push([t + 900, t + 1100, { voice: null, speaking: true }]);
    t += 1100;
  }
  const { seen } = run(dir, script);
  // The first change is calm -> the opening mood; after that at most one more in 5.5 s.
  const changes = seen.filter((s) => s.mood !== 'idle').length - 1;
  assert.ok(changes <= 1, `face changed ${changes} times in 5.5 s: ${JSON.stringify(seen)}`);
});

test('pauses between sentences hold the face instead of dropping to calm', () => {
  const dir = createDirector('aria');
  const { seen } = run(dir, [
    [0, 3000, { voice: 'warm', speaking: true }],
    [3000, 3400, { voice: null, speaking: true }], // gap between clips
    [3400, 5000, { voice: 'warm', speaking: true }],
  ]);
  // Calm only until the opening mood settles, then warm throughout, gap included.
  assert.deepEqual(seen.map((s) => s.mood), ['idle', 'warm']);
});

test('face eases back to calm only after speech has ended', () => {
  const dir = createDirector('aria');
  const { seen } = run(dir, [
    [0, 3000, { voice: 'warm', speaking: true }],
    [3000, 9000, { voice: null, speaking: false, ambient: 'idle' }],
  ]);
  assert.equal(seen.at(-1).mood, 'idle');
  const calmAt = seen.at(-1).at;
  assert.ok(calmAt >= 3000 + RELEASE_MS - 20, `went calm at ${calmAt}, before the release window`);
});

test('explicit tags switch sooner than guesses, but never twitch', () => {
  const dir = createDirector('sora');
  const { seen } = run(dir, [
    [0, 600, { voice: 'warm', tagged: true, speaking: true }],
    [600, 2000, { voice: 'excited', tagged: true, speaking: true }],
  ]);
  const ex = seen.find((s) => s.mood === 'excited');
  assert.ok(ex, 'tagged excited never shown');
  assert.ok(ex.at >= DWELL.tagged - 20, `tagged switch after only ${ex.at} ms`);
});

test('urgent tagged moods (surprise, concern) react immediately', () => {
  const dir = createDirector('ira');
  const { seen } = run(dir, [
    [0, 500, { voice: 'warm', tagged: true, speaking: true }],
    [500, 1500, { voice: 'concerned', tagged: true, speaking: true }],
  ]);
  const c = seen.find((s) => s.mood === 'concerned');
  assert.ok(c && c.at < 540, `concern shown late: ${JSON.stringify(seen)}`);
});

test('auto moods must settle before they show', () => {
  const dir = createDirector('ira');
  dir.reset(0);
  const { seen } = run(dir, [[0, SETTLE_AUTO - 40, { voice: 'think', speaking: true }]]);
  assert.deepEqual(seen.map((s) => s.mood), ['idle']);
});

test('persona keeps Chloe in character: no giggles, no winks', () => {
  const dir = createDirector('chloe');
  const { seen } = run(dir, [
    [0, 4000, { voice: 'laugh', tagged: true, speaking: true }],
    [4000, 8000, { voice: 'playful', tagged: true, speaking: true }],
  ]);
  const moods = seen.map((s) => s.mood);
  assert.ok(!moods.includes('laugh') && !moods.includes('playful'), moods.join(','));
  assert.ok(moods.includes('happy') && moods.includes('proud'), moods.join(','));
});

test('Sora keeps her full range', () => {
  const dir = createDirector('sora');
  const { seen } = run(dir, [[0, 3000, { voice: 'laugh', tagged: true, speaking: true }]]);
  assert.ok(seen.some((s) => s.mood === 'laugh'));
});

test('gestures only for explicit cues, and rationed', () => {
  const dir = createDirector('sora', { hasGesture: (m) => ['laugh', 'playful', 'excited', 'surprised', 'happy'].includes(m) });
  const auto = run(dir, [[0, 6000, { voice: 'excited', speaking: true }]]);
  assert.equal(auto.gestures.length, 0, 'auto-detected mood fired a gesture');
  const dir2 = createDirector('sora', { hasGesture: () => true });
  const tagged = run(dir2, [
    [0, 1000, { voice: 'excited', tagged: true, speaking: true }],
    [1000, 2000, { voice: 'playful', tagged: true, speaking: true }],
    [2000, 3000, { voice: 'laugh', tagged: true, speaking: true }],
    [3000, 4000, { voice: 'happy', tagged: true, speaking: true }],
  ]);
  for (let i = 1; i < tagged.gestures.length; i++)
    assert.ok(tagged.gestures[i].at - tagged.gestures[i - 1].at >= GESTURE_GAP_MS, JSON.stringify(tagged.gestures));
  assert.ok(tagged.gestures.length >= 1);
});

test('previews show at once with their gesture', () => {
  const dir = createDirector('chloe', { hasGesture: () => true });
  const out = dir.update({ now: 10, preview: 'laugh' });
  assert.equal(out.mood, 'laugh');
  assert.equal(out.gesture, 'laugh');
});

test('switching companion remaps the held mood', () => {
  const dir = createDirector('sora');
  run(dir, [[0, 2000, { voice: 'laugh', tagged: true, speaking: true }]]);
  dir.setPersona('chloe');
  assert.equal(dir.current(), 'happy');
});

console.log(failed ? `\n${failed} FAILED` : '\nALL PASSED');
process.exit(failed ? 1 : 0);
