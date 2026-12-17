// The speech engine's hand-over to the browser voice, against a fake audio clock and a fake voice.
//   node tests/ira_speech.test.mjs
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createSpeech } from '../web/js/ira_speech.js';

const tick = () => new Promise((r) => setImmediate(r));
const settle = async (n = 8) => {
  for (let i = 0; i < n; i++) await tick();
};

// An audio context whose clock moves only when the test says so; a clip's source ends (onended) as the
// clock passes its end.
function fakeAudio({ state = 'running' } = {}) {
  const sources = [];
  const node = () => ({ connect: (to) => to || node(), disconnected: false, disconnect() { this.disconnected = true; } });
  const ac = {
    state,
    currentTime: 0,
    destination: node(),
    resume: async () => (ac.state = 'running'),
    createGain() {
      const g = node();
      g.gain = { setValueAtTime() {}, exponentialRampToValueAtTime() {} };
      return (ac.gain = g);
    },
    createAnalyser: () => node(),
    createBufferSource() {
      const s = { ...node(), started: null, ended: false, start(at, off, dur) { s.started = at; s.until = at + dur; }, stop(t) { s.until = Math.min(s.until ?? t, t); } };
      sources.push(s);
      return s;
    },
    decodeAudioData: async (buf) => ({ duration: buf.seconds }),
    async advance(dt) {
      ac.currentTime += dt;
      for (const s of sources) if (s.started != null && !s.ended && s.until <= ac.currentTime) (s.ended = true), s.onended?.();
      await settle();
    },
    sources,
  };
  return ac;
}

// A browser voice that records what it was asked to say; the test ends each utterance.
function fakeVoice({ throwOn = () => false } = {}) {
  const said = [];
  const voice = {
    said,
    current: null,
    cancelled: 0,
    speak(u) {
      if (throwOn(u.text)) throw new Error('synthesis-failed');
      said.push(u.text);
      voice.current = u;
      u.onstart?.();
    },
    cancel() {
      voice.cancelled++;
    },
    async end(kind = 'onend') {
      const u = voice.current;
      voice.current = null;
      u?.[kind]?.();
      await settle();
    },
  };
  class Utterance {
    constructor(text) {
      this.text = text;
    }
  }
  return { voice, win: { speechSynthesis: voice, SpeechSynthesisUtterance: Utterance, navigator: {} } };
}

function engine({ ac, win, onQuiet }) {
  return createSpeech({
    onQuiet,
    audio: () => ac,
    decodeB64: (b64) => ({ seconds: Number(b64) }),
    envelope: (buf) => ({ env: new Array(Math.round(buf.duration * 100)).fill(0.5), fps: 100 }),
    strip: (t) => String(t || '').replace(/\[[a-z]+\]/gi, '').trim(),
    win,
  });
}

// Clause fetches the test resolves by hand: ok(i, seconds) or fail(i).
function fetcher() {
  const calls = [];
  const fetchClause = (text, signal, { index }) =>
    new Promise((resolve, reject) => calls.push({ text, index, ok: (s = 1) => resolve({ audio_b64: String(s) }), fail: () => reject(new Error('gone')) }));
  return { calls, fetchClause };
}

test('a clause that fails hands every clause not yet playing to the browser voice, those fetched ahead included', async () => {
  const ac = fakeAudio();
  const { voice, win } = fakeVoice();
  const f = fetcher();
  let done = 0;
  const s = engine({ ac, win }).begin({ fetchClause: f.fetchClause, onDone: () => done++ });
  for (const t of ['One.', 'Two.', 'Three.', 'Four.', 'Five.']) s.push(t);
  s.finish();
  await settle();
  assert.deepEqual(f.calls.map((c) => c.text), ['One.', 'Two.', 'Three.']); // three in flight
  f.calls[0].ok(1);
  await settle();
  assert.equal(ac.sources.length, 1, 'the first clause is on the audio clock');
  f.calls[2].ok(1); // fetched ahead, decoded, never played
  f.calls[3].ok(1);
  f.calls[1].fail();
  await settle();
  assert.deepEqual(voice.said, [], 'nothing spoken over the first clause');
  await ac.advance(1.1);
  assert.deepEqual(voice.said, ['Two.'], 'the failed clause first, once the audio has played');
  for (const next of ['Three.', 'Four.', 'Five.']) {
    await voice.end();
    assert.equal(voice.said.at(-1), next);
  }
  assert.equal(done, 0);
  await voice.end();
  assert.equal(done, 1, 'the session ends once the queue is spoken');
});

test('a clause pushed after the hand-over waits for the audio still playing; the session does not end under it', async () => {
  const ac = fakeAudio();
  const { voice, win } = fakeVoice();
  const f = fetcher();
  let done = 0;
  const s = engine({ ac, win }).begin({ fetchClause: f.fetchClause, onDone: () => done++ });
  s.push('Playing now.');
  s.push('This one fails.');
  await settle();
  f.calls[0].ok(1.6);
  await settle();
  f.calls[1].fail();
  await settle();
  s.push('Pushed during the hand-over.');
  s.finish();
  await settle();
  await ac.advance(0.5);
  assert.deepEqual(voice.said, [], 'no browser voice over the audio');
  assert.equal(ac.gain.disconnected, false, 'the audio keeps its gain');
  assert.equal(done, 0);
  await ac.advance(1.2);
  assert.deepEqual(voice.said, ['This one fails.']);
  await voice.end();
  assert.deepEqual(voice.said, ['This one fails.', 'Pushed during the hand-over.']);
  assert.equal(done, 0);
  await voice.end();
  assert.equal(done, 1);
  assert.equal(ac.gain.disconnected, true);
});

test('finishing during the hand-over with nothing left to say ends only after the audio', async () => {
  const ac = fakeAudio();
  const { voice, win } = fakeVoice();
  const f = fetcher();
  let done = 0;
  const s = engine({ ac, win }).begin({ fetchClause: f.fetchClause, onDone: () => done++ });
  s.push('Playing now.');
  s.push('[happy]');
  s.push('Fails.');
  await settle();
  f.calls[0].ok(2);
  await settle();
  f.calls[1].fail();
  await settle();
  s.finish();
  await ac.advance(1);
  assert.equal(done, 0);
  assert.equal(ac.gain.disconnected, false);
  await ac.advance(1.1);
  await voice.end();
  assert.equal(done, 1);
});

test('without an audio context, every clause pushed before that was known goes to the browser voice', async () => {
  for (const ac of [null, fakeAudio({ state: 'suspended' })]) {
    const { voice, win } = fakeVoice();
    if (ac) win.navigator.userActivation = { hasBeenActive: false }; // autoplay blocked
    const f = fetcher();
    let done = 0;
    const s = engine({ ac, win }).begin({ fetchClause: f.fetchClause, onDone: () => done++ });
    s.push('First.');
    s.push('Second.');
    s.push('Third.');
    s.push('Fourth.');
    await settle();
    s.push('Fifth.');
    s.finish();
    await settle();
    for (let i = 0; i < 5; i++) await voice.end();
    assert.deepEqual(voice.said, ['First.', 'Second.', 'Third.', 'Fourth.', 'Fifth.'], ac ? 'autoplay blocked' : 'no AudioContext');
    assert.equal(done, 1);
  }
});

test('a synthesis call that throws, or an utterance that both errors and ends, moves on exactly once', async () => {
  const ac = null;
  const { voice, win } = fakeVoice({ throwOn: (t) => t === 'Breaks.' });
  let done = 0;
  const s = engine({ ac, win }).begin({ fetchClause: async () => ({}), onDone: () => done++ });
  for (const t of ['Before.', 'Breaks.', 'Errors twice.', 'After.']) s.push(t);
  s.finish();
  await settle();
  assert.deepEqual(voice.said, ['Before.']);
  await voice.end();
  assert.deepEqual(voice.said, ['Before.', 'Errors twice.'], 'the throw is treated as an error');
  const u = voice.current;
  u.onerror();
  u.onend();
  await settle();
  assert.deepEqual(voice.said, ['Before.', 'Errors twice.', 'After.'], 'one utterance, not two, after error then end');
  await voice.end();
  assert.equal(done, 1);
});

test('the audio path, untouched: clips play gap-free in order and the session ends with the last', async () => {
  const ac = fakeAudio();
  const { voice, win } = fakeVoice();
  const f = fetcher();
  let done = 0,
    startedAt = null;
  const s = engine({ ac, win }).begin({ fetchClause: f.fetchClause, onDone: () => done++, onStart: (t) => (startedAt = t) });
  for (const t of ['A.', 'B.', 'C.', 'D.']) s.push(t);
  s.finish();
  await settle();
  f.calls[1].ok(0.5);
  f.calls[0].ok(0.5);
  f.calls[2].ok(0.5);
  await settle();
  f.calls[3].ok(0.5);
  await settle();
  const starts = ac.sources.map((x) => x.started);
  assert.equal(starts.length, 4);
  for (let i = 1; i < 4; i++) assert.ok(Math.abs(starts[i] - starts[i - 1] - 0.5) < 1e-9, 'back to back');
  assert.equal(startedAt, starts[0]);
  await ac.advance(2.1);
  assert.equal(done, 1);
  assert.deepEqual(voice.said, []);
});

test('stopping mid hand-over silences both voices and never ends the session twice', async () => {
  const ac = fakeAudio();
  const { voice, win } = fakeVoice();
  const f = fetcher();
  let done = 0;
  const sp = engine({ ac, win });
  const s = sp.begin({ fetchClause: f.fetchClause, onDone: () => done++ });
  s.push('Plays.');
  s.push('Fails.');
  s.push('Queued.');
  await settle();
  f.calls[0].ok(1);
  await settle();
  f.calls[1].fail();
  await settle();
  await ac.advance(1.1);
  assert.deepEqual(voice.said, ['Fails.']);
  s.abort();
  assert.equal(voice.cancelled, 1);
  await voice.end('onerror'); // cancel interrupts the utterance
  assert.deepEqual(voice.said, ['Fails.'], 'nothing more after the stop');
  assert.equal(sp.session, null);
  assert.equal(done, 0);
});

test("a cancelled utterance's late error does not quiet the next session's voice (Astra)", async () => {
  const { voice, win } = fakeVoice();
  let quiet = 0;
  const sp = engine({ ac: null, win, onQuiet: () => quiet++ });
  const a = sp.begin({ fetchClause: async () => ({}) });
  a.push('First answer.');
  await settle();
  const ua = voice.current;
  assert.deepEqual(voice.said, ['First answer.']);
  const b = sp.begin({ fetchClause: async () => ({}) }); // barge-in: A is cancelled
  b.push('Animation keeps going.');
  await settle();
  assert.deepEqual(voice.said, ['First answer.', 'Animation keeps going.']);
  const before = quiet;
  ua.onerror(); // A's cancellation error, delivered late
  await settle();
  assert.equal(quiet, before, 'the old utterance says nothing about the new one');
  assert.equal(voice.said.length, 2, 'and does not start anything');
  await voice.end();
  assert.equal(quiet, before + 1, 'the new utterance ending does');
});
