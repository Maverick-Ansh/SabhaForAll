// Incremental speech for the companion: clauses are pushed while the answer is still being written. Up to
// three clauses are fetched and decoded concurrently, and one ordered cursor schedules them gap-free on the
// audio clock (no onended round-trip between clips). At most ~6 s of audio is scheduled ahead.
//   const s = speech.begin({ fetchClause, rate, onDone }); s.push('Hello there.'); ...; s.finish();
// If a clip cannot be had, the audio already scheduled finishes and only the unplayed rest switches to the
// browser voice, once, for the remainder of the session. Kept apart from the stage (no WebGL, no DOM) so the
// hand-over can be tested against a fake audio clock and a fake browser voice.
//
// env:
//   audio()          the AudioContext, created on first use; null when the browser has none
//   decodeB64(b64)   base64 to ArrayBuffer
//   envelope(buf)    { env, fps }: loudness per frame, for trimming encoder padding
//   strip(text)      the text without emotion tags; firstTag(text) its first tag
//   onCaption(clean, tag), onWord(word)   a browser utterance started; it reached a word
//   onQuiet()        the browser voice stopped (between utterances, or on stop)
//   win              where speechSynthesis, SpeechSynthesisUtterance and navigator live
export function createSpeech({ audio, decodeB64, envelope, strip, firstTag = () => null, onCaption, onWord, onQuiet, win = globalThis }) {
  let session = null;

  function stop() {
    const old = session;
    session = null;
    onQuiet?.();
    if (!old) return;
    old.abort.abort();
    if (old.utterance) win.speechSynthesis?.cancel();
    if (old.gain) {
      const t = old.ac.currentTime;
      old.gain.gain.setValueAtTime(1, t);
      old.gain.gain.exponentialRampToValueAtTime(0.0001, t + 0.02);
      for (const clip of old.clips) clip.src.stop(t + 0.021);
      setTimeout(() => old.gain.disconnect(), 40);
    }
  }

  function begin({ fetchClause, rate = '+0%', onDone, onStart } = {}) {
    stop();
    // texts: every clause pushed. next: the first not yet fetched. sched: the first not yet on the audio
    // clock; everything from sched on is what the browser voice takes over, fetched ahead or not.
    const q = (session = { abort: new AbortController(), clips: [], end: 0, texts: [], pending: [], next: 0, sched: 0, ac: null });
    let finished = false,
      wake = null,
      browserMode = false,
      browserQueue = [],
      browserBusy = false,
      // the browser voice waits while audio scheduled before the hand-over is still playing: speaking over
      // it, or ending the session (which disconnects its gain), would cut it off
      held = false,
      startedFired = false;
    const live = () => session === q;
    const started = (at) => {
      if (startedFired) return;
      startedFired = true;
      onStart?.(at);
    };
    const finish = () => {
      if (!live()) return;
      q.gain?.disconnect();
      session = null;
      onDone?.();
    };
    const poke = () => {
      const w = wake;
      wake = null;
      w?.();
    };
    try {
      q.ac = audio() || null;
    } catch {
      q.ac = null;
    }
    async function decode(chunk, index) {
      try {
        // index 0 is the clause the listener is waiting on: the voice server serves it first
        const payload = await fetchClause(chunk, q.abort.signal, { index });
        if (!live()) return null;
        const buffer = await q.ac.decodeAudioData(decodeB64(payload.audio_b64));
        return { payload, buffer, text: chunk, ...envelope(buffer) };
      } catch {
        return { failed: true, text: chunk };
      }
    }
    // Keep up to three decodes in flight, in clause order.
    function pump() {
      while (!browserMode && q.ac && q.pending.length < 3 && q.next < q.texts.length) q.pending.push(decode(q.texts[q.next], q.next++));
    }

    // ---- browser voice for the unplayed remainder
    function browserSpeak() {
      if (held || browserBusy || !live()) return;
      if (!browserQueue.length) {
        if (finished) finish();
        return;
      }
      const text = browserQueue.shift();
      const clean = strip(text);
      const synth = win.speechSynthesis,
        Utterance = win.SpeechSynthesisUtterance;
      if (!synth || !Utterance || !clean) return browserSpeak();
      browserBusy = true;
      let over = false;
      // the end of this utterance, whichever way it comes (end, error, both, or a throw from speak)
      const next = () => {
        if (over) return;
        over = true;
        // a superseded session's utterance (cancelled, its error arriving late) must not quiet the one now
        // speaking: the mouth would close under it
        if (!live()) return;
        onQuiet?.();
        browserBusy = false;
        browserSpeak();
      };
      try {
        const u = (q.utterance = new Utterance(clean));
        u.rate = 1 + parseInt(rate, 10) / 100;
        u.onstart = () => {
          if (!live()) return;
          started(null);
          onCaption?.(clean, firstTag(text));
        };
        u.onboundary = (e) => live() && onWord?.(clean.slice(e.charIndex).split(/\s/)[0]);
        u.onerror = u.onend = next;
        synth.speak(u);
      } catch {
        next();
      }
    }
    function failOver() {
      if (browserMode) return;
      browserMode = true;
      // the clause that failed and every one after it that is not on the audio clock, including those
      // already fetched ahead (their audio is dropped with q.pending, their text is not)
      browserQueue.push(...q.texts.slice(q.sched));
      q.pending = [];
      const last = q.clips.at(-1);
      if (!last) return browserSpeak();
      held = true;
      // after the clip's own clean-up (it leaves q.clips): a clip left there looked like audio still to come,
      // and the arm, looking ahead in it, never got a browser word's beat
      const own = last.src.onended;
      last.src.onended = (e) => {
        own?.call(last.src, e);
        held = false;
        browserSpeak();
      };
    }

    const ready = (async () => {
      const ac = q.ac;
      if (!ac || (ac.state !== 'running' && win.navigator?.userActivation?.hasBeenActive === false)) return false;
      if (ac.state === 'suspended') await ac.resume();
      if (!live()) return false;
      q.gain = ac.createGain();
      q.analyser = ac.createAnalyser();
      q.analyser.fftSize = 1024;
      q.analyser.smoothingTimeConstant = 0.6;
      q.bins = new Uint8Array(512);
      q.analyser.connect(q.gain).connect(ac.destination);
      return true;
    })().catch(() => false);

    (async () => {
      // No audio context (none, or autoplay blocked): the browser voice for everything.
      if (!(await ready)) return live() && failOver();
      const ac = q.ac;
      for (;;) {
        if (!live() || browserMode) return;
        pump();
        if (!q.pending.length) {
          if (finished) break;
          await new Promise((r) => (wake = r));
          continue;
        }
        const clip = await q.pending.shift();
        if (!live()) return;
        if (!clip || clip.failed) return failOver();
        pump();
        // Never schedule more than ~6 s ahead (memory, and a quick stop/barge-in stays cheap).
        while (live() && q.end - ac.currentTime > 6) await new Promise((r) => setTimeout(r, 200));
        if (!live()) return;
        const src = (clip.src = ac.createBufferSource());
        src.buffer = clip.buffer;
        src.connect(q.analyser);
        // Keep short natural pauses, drop encoder padding between requests.
        const first = clip.env.findIndex((v) => v >= 0.055);
        let last = clip.env.length - 1;
        while (last > first && clip.env[last] < 0.055) last--;
        clip.offset = Math.max(0, (first - 2) / clip.fps);
        const duration =
          first < 0 ? src.buffer.duration : Math.min(src.buffer.duration, (last + 8) / clip.fps) - clip.offset;
        clip.start = Math.max(ac.currentTime + 0.02, q.end);
        clip.end = q.end = clip.start + duration;
        q.clips.push(clip);
        q.sched++;
        src.onended = () => {
          q.clips = q.clips.filter((c) => c !== clip);
          clip.buffer = clip.env = null; // release decoded audio as soon as it has played
          if (!q.clips.length && q.complete) finish();
        };
        src.start(clip.start, clip.offset, duration);
        started(clip.start);
      }
      q.complete = true;
      if (!q.clips.length) finish();
    })();

    return {
      push(text) {
        if (!live() || finished || !strip(text)) return;
        if (browserMode) {
          browserQueue.push(text);
          return browserSpeak();
        }
        q.texts.push(text);
        pump();
        poke();
      },
      finish() {
        if (finished) return;
        finished = true;
        // in browser mode the session ends once nothing is held, being spoken or queued
        if (browserMode) return browserSpeak();
        poke();
      },
      abort() {
        if (live()) stop();
      },
      get active() {
        return live();
      },
    };
  }

  return {
    begin,
    stop,
    get session() {
      return session;
    },
  };
}
