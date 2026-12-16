// Voice in the browser (PROTOCOL.md section 25): record with silence detection, transcribe on the box (Whisper),
// speak replies sentence by sentence while they stream (Kokoro or Chatterbox on the box), a hands-free voice mode,
// and the voice settings sheet (engine, voice, speed, speaking style, clone your own voice).
import { h, icon, clear, replace } from './dom.js';
import { get, put, post, getToken, enc } from './api.js';
import { toast } from './notify.js';

let statusCache = null, statusAt = 0;
export async function voiceStatus(fresh = false) {
  if (!fresh && statusCache && Date.now() - statusAt < 15000) return statusCache;
  try { statusCache = await get('/api/voice'); statusAt = Date.now(); } catch { statusCache = null; }
  return statusCache;
}
export const voiceReady = (s) => !!(s && s.running);

async function postAudio(path, blob) {
  const res = await fetch(path, { method: 'POST', body: blob, headers: { Authorization: `Bearer ${getToken()}`, 'X-Sabha-Token': getToken(), 'Content-Type': 'application/octet-stream' } });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || `${res.status}`);
  return data;
}
export const transcribe = (blob) => postAudio('/api/voice/stt', blob);

export async function speakOnce(text, opts = {}) {
  const res = await fetch('/api/voice/tts', { method: 'POST', headers: { Authorization: `Bearer ${getToken()}`, 'X-Sabha-Token': getToken(), 'Content-Type': 'application/json' },
    body: JSON.stringify({ text, ...opts }) });
  if (!res.ok) { const d = await res.json().catch(() => ({})); throw new Error(d.error || `${res.status}`); }
  return res.blob();
}

// ---------------------------------------------------------------- recording

function pickMime() {
  for (const m of ['audio/webm;codecs=opus', 'audio/ogg;codecs=opus', 'audio/webm', 'audio/mp4']) if (window.MediaRecorder && MediaRecorder.isTypeSupported(m)) return m;
  return '';
}

// Record one utterance. vad: stop by itself after ~0.9 s of silence once speech was heard.
// Returns { done: Promise<Blob|null>, stop() }. null = nobody spoke.
export async function recordUtterance({ stream = null, onLevel = null, vad = true, silenceMs = 900, startTimeoutMs = 9000, maxMs = 45000, fixedMs = 0 } = {}) {
  const own = !stream;
  if (!stream) stream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true } });
  const ctx = new (window.AudioContext || window.webkitAudioContext)();
  const an = ctx.createAnalyser();
  an.fftSize = 1024;
  ctx.createMediaStreamSource(stream).connect(an);
  const mime = pickMime();
  const mr = new MediaRecorder(stream, mime ? { mimeType: mime } : undefined);
  const chunks = [];
  mr.ondataavailable = (e) => { if (e.data && e.data.size) chunks.push(e.data); };
  const buf = new Float32Array(an.fftSize);
  let heard = false, lastLoud = 0, floor = 0.01, timer = 0, stopped = false;
  const t0 = performance.now();
  let resolveDone;
  const done = new Promise((r) => { resolveDone = r; });
  mr.onstop = () => {
    clearInterval(timer);
    ctx.close().catch(() => {});
    if (own) stream.getTracks().forEach((t) => t.stop());
    resolveDone(heard || !vad ? new Blob(chunks, { type: mr.mimeType || 'audio/webm' }) : null);
  };
  const stop = () => { if (!stopped) { stopped = true; try { mr.stop(); } catch { resolveDone(null); } } };
  mr.start(250);
  timer = setInterval(() => {
    an.getFloatTimeDomainData(buf);
    let s = 0;
    for (let i = 0; i < buf.length; i++) s += buf[i] * buf[i];
    const rms = Math.sqrt(s / buf.length);
    const now = performance.now() - t0;
    if (now < 350) floor = Math.max(floor, rms * 1.6);  // the room's own noise in the first moment
    const loud = rms > Math.max(0.018, floor);
    if (onLevel) onLevel(Math.min(1, rms * 9), loud);
    if (loud) { heard = true; lastLoud = now; }
    if (fixedMs) { if (now >= fixedMs) { heard = true; stop(); } return; }
    if (!vad) { if (now > maxMs) stop(); return; }
    if (heard && now - lastLoud > silenceMs) stop();
    else if (!heard && now > startTimeoutMs) stop();
    else if (now > maxMs) stop();
  }, 50);
  return { done, stop };
}

// ---------------------------------------------------------------- speaking a streaming reply (Box TTS + instant browser fallback)

function cleanSpeech(text) {
  return String(text || '')
    .replace(/```[\s\S]*?```/g, ' ')
    .replace(/`([^`]*)`/g, '$1')
    .replace(/!\[[^\]]*\]\([^)]*\)/g, ' ')
    .replace(/\[([^\]]+)\]\([^)]*\)/g, '$1')
    .replace(/^\s{0,3}#{1,6}\s*/gm, '')
    .replace(/[*_~|>]+/g, '')
    .replace(/\s+/g, ' ')
    .trim();
}

function pickBrowserVoice() {
  if (!window.speechSynthesis) return null;
  const vs = window.speechSynthesis.getVoices() || [];
  if (!vs.length) return null;
  const pref = [/Natural/i, /Google US English/i, /Aria/i, /Samantha/i, /Jenny/i, /Google UK/i, /en[-_]US/i, /^en/i];
  for (const rx of pref) {
    const hit = vs.find((v) => rx.test(v.name) || rx.test(v.lang));
    if (hit) return hit;
  }
  return vs[0];
}

export function browserSpeak(text, rate = 1.04) {
  return new Promise((resolve) => {
    const t = cleanSpeech(text);
    if (!t || !window.speechSynthesis) { resolve(); return; }
    try {
      const u = new SpeechSynthesisUtterance(t);
      const v = pickBrowserVoice();
      if (v) u.voice = v;
      u.rate = rate;
      u.onend = () => resolve();
      u.onerror = () => resolve();
      window.speechSynthesis.speak(u);
    } catch { resolve(); }
  });
}

// feed(text) as the reply streams; uses Box Kokoro/Chatterbox when running, else instant Browser SpeechSynthesis.
export function createSpeaker({ onState = null } = {}) {
  let buf = '', inCode = false, queue = [], playing = false, gen = 0, spokeAny = false;
  const audio = new Audio();
  audio.preload = 'auto';
  const state = (s) => onState && onState(s);

  function enqueue(text) {
    const t = cleanSpeech(text);
    if (!t || !/[\p{L}\p{N}]/u.test(t)) return;
    const my = gen;
    const useBox = voiceReady(statusCache);
    const item = {
      text: t,
      blob: useBox ? speakOnce(t).catch(() => null) : Promise.resolve(null),
    };
    queue.push(item);
    if (!playing) pump(my);
  }
  async function pump(my) {
    if (playing) return;
    const item = queue.shift();
    if (!item) { state('idle'); return; }
    playing = true;
    state('speaking');
    const blob = await item.blob;
    if (my !== gen) { playing = false; return; }
    if (blob) {
      const url = URL.createObjectURL(blob);
      audio.src = url;
      try {
        await audio.play();
        await new Promise((r) => { audio.onended = r; audio.onerror = r; audio.onpause = () => { if (audio.ended || my !== gen) r(); }; });
      } catch { /* autoplay blocked or cut off */ }
      URL.revokeObjectURL(url);
    } else if (window.speechSynthesis) {
      await browserSpeak(item.text);
    }
    playing = false;
    if (my === gen) pump(my);
  }
  function take(final) {
    for (;;) {
      if (inCode) { const j = buf.indexOf('```'); if (j < 0) { if (final) buf = ''; return; } buf = buf.slice(j + 3); inCode = false; continue; }
      const c = buf.indexOf('```');
      const scan = c >= 0 ? buf.slice(0, c) : buf;
      const want = spokeAny ? 220 : 0;
      let cut = -1;
      const re = /[.!?…:;](?=\s|$)|\n\s*\n|\n(?=\s*[-*#\d])/g;
      let m;
      while ((m = re.exec(scan))) { cut = m.index + m[0].length; if (cut >= want) break; }
      if (cut > 0 && (cut >= want || final || c >= 0)) { enqueue(scan.slice(0, cut)); spokeAny = true; buf = buf.slice(cut); continue; }
      if (c >= 0) { enqueue(scan); spokeAny = true; buf = buf.slice(c + 3); inCode = true; continue; }
      if (final) { enqueue(buf); buf = ''; }
      return;
    }
  }
  return {
    feed(text) { buf += text; take(false); },
    flush() { take(true); },
    say(text) { buf += text + '\n\n'; take(true); },
    stop() {
      gen++; queue = []; buf = ''; inCode = false; spokeAny = false; playing = false;
      audio.pause(); audio.removeAttribute('src');
      try { if (window.speechSynthesis) window.speechSynthesis.cancel(); } catch { /* ignore */ }
      state('idle');
    },
    reset() { this.stop(); },
    get busy() { return playing || queue.length > 0; },
    whenIdle() { return new Promise((r) => { const t = setInterval(() => { if (!playing && !queue.length) { clearInterval(t); r(); } }, 120); }); },
  };
}

// ---------------------------------------------------------------- settings sheet

export async function openVoiceSettings() {
  const close = () => { overlay.remove(); modal.remove(); removeEventListener('keydown', onKey, true); };
  const onKey = (e) => { if (e.key === 'Escape') { e.stopPropagation(); close(); } };
  const overlay = h('div.overlay', { onclick: close });
  const body = h('div.vs-body', null, h('div.dk-empty', null, 'Loading…'));
  const modal = h('div.modal.vs-modal', { role: 'dialog', 'aria-label': 'Voice' },
    h('div.modal-head', null, h('div.modal-title', null, 'Voice'), h('button.btn.ghost.icon', { 'aria-label': 'Close', onclick: close }, icon('x', 16))), body);
  addEventListener('keydown', onKey, true);
  document.body.append(overlay, modal);
  paint(await voiceStatus(true));

  function paint(st) {
    if (!st) { replace(body, h('div.dk-empty', null, 'The hub did not answer.')); return; }
    if (!st.running) {
      const hasWeb = !!(window.speechSynthesis || window.SpeechRecognition || window.webkitSpeechRecognition);
      const tryBrowser = h('button.btn.sm', { onclick: () => browserSpeak("Hi! Instant browser voice is live right now in Sabha. Talk or hit Voice Mode anytime.") }, icon('play', 12), 'Test instant voice');
      const go = h('button.btn.brand', { onclick: async () => {
        go.disabled = true;
        try { await post('/api/voice/setup'); toast('Setting up neural voice', { tone: 'mint', sub: 'about 4 minutes; this sheet updates by itself' }); } catch (e) { toast('Could not start', { tone: 'coral', sub: e.message }); }
        poll();
      } }, icon('zap', 13), st.installed ? 'Start box neural voice' : 'Upgrade to Box Neural Voice (Whisper + Kokoro, ~4 min)');
      replace(body,
        hasWeb ? h('p.vs-p', null, h('b', null, 'Instant Browser Voice is active now. '), 'Mic, Read Aloud, and Hands-Free Voice Mode work immediately in your browser with zero setup.', h('div', { style: 'margin-top:8px' }, tryBrowser)) : null,
        h('p.vs-p', null, st.setting_up ? 'Installing Whisper + Kokoro neural voice on your GPU box…' : 'Optional upgrade: install Whisper + Kokoro / Chatterbox (voice cloning) directly on your GPU box.'),
        st.setting_up ? h('pre.vs-log', null, st.setup_log || '') : go);
      if (st.setting_up) poll();
      return;
    }
    const s = { ...st.settings };
    const save = async (patch) => { Object.assign(s, patch); try { await put('/api/voice/settings', patch); statusCache = null; } catch (e) { toast('Not saved', { tone: 'coral', sub: e.message }); } };
    const seg = (items, cur, set) => {
      const el = h('div.seg', null, items.map(([v, l]) => h('button', { 'aria-pressed': String(v === cur), onclick: (e) => {
        for (const b of el.querySelectorAll('button')) b.setAttribute('aria-pressed', String(b === e.currentTarget)); set(v);
      } }, l)));
      return el;
    };
    const voiceSel = h('select.select');
    const fillVoices = () => {
      clear(voiceSel);
      const list = (st.voices || {})[s.engine] || [];
      for (const v of list) voiceSel.append(h('option', { value: v.id, selected: v.id === s.voice }, `${v.name}${v.lang ? ' · ' + v.lang : ''}${v.gender ? ' · ' + (v.gender === 'f' ? 'female' : 'male') : ''}`));
      if (!list.some((v) => v.id === s.voice) && list[0]) { s.voice = list[0].id; save({ voice: s.voice }); }
    };
    voiceSel.onchange = () => save({ voice: voiceSel.value });
    fillVoices();
    const speed = h('input', { type: 'range', min: 0.7, max: 1.4, step: 0.05, value: s.speed, onchange: (e) => save({ speed: Number(e.target.value) }) });
    const auto = h('input', { type: 'checkbox', checked: !!s.auto_speak, onchange: (e) => save({ auto_speak: e.target.checked }) });
    const eng = st.engines || {};
    const tryBtn = h('button.btn.sm', { onclick: async () => {
      tryBtn.disabled = true;
      try { const b = await speakOnce("Hi, I'm your Sabha agent. I can talk you through the report, or listen while you think out loud."); const a = new Audio(URL.createObjectURL(b)); await a.play(); }
      catch (e) { toast('Voice failed', { tone: 'coral', sub: e.message }); }
      tryBtn.disabled = false;
    } }, icon('play', 12), 'Try it');
    const cloneBtn = h('button.btn.sm', { onclick: async () => {
      cloneBtn.disabled = true;
      try {
        toast('Recording 12 seconds', { tone: 'sun', sub: 'read anything aloud, in your normal voice' });
        const r = await recordUtterance({ vad: false, fixedMs: 12000 });
        const blob = await r.done;
        const res = await postAudio('/api/voice/clone?name=me', blob);
        await save({ engine: 'chatterbox', voice: res.voice });
        toast('Your voice is ready', { tone: 'mint', sub: 'Chatterbox now speaks in it' });
        paint(await voiceStatus(true));
      } catch (e) { toast('Could not clone', { tone: 'coral', sub: e.message }); }
      cloneBtn.disabled = false;
    } }, icon('mic', 12), 'Clone my voice');
    replace(body,
      field('Speaker', seg([['kokoro', 'Kokoro · fast'], ['chatterbox', 'Chatterbox · most human']], s.engine, async (v) => {
        await save({ engine: v, voice: v === 'kokoro' ? 'af_heart' : '' });
        if (!(eng[v] || {}).loaded) toast(`Loading ${v}`, { tone: 'sun', sub: 'the first sentence takes a little longer' });
        fillVoices();
      })),
      field('Voice', voiceSel),
      field('Speed', h('div.vs-row', null, speed, tryBtn)),
      field('Way of talking', seg([['natural', 'Natural'], ['calm', 'Calm'], ['energetic', 'Energetic'], ['brief', 'Brief']], s.style, (v) => save({ style: v }))),
      h('label.check.vs-auto', null, auto, 'Read replies aloud when I speak'),
      h('div.vs-clone', null, h('div', null, h('b', null, 'Your own voice. '), 'Chatterbox can speak in a voice cloned from 12 seconds of you reading aloud.'), cloneBtn),
      h('p.vs-p.small', null, `Listening: Whisper ${eng.whisper && eng.whisper.loaded ? 'ready on ' + eng.whisper.device : 'loads on first use'}. Everything runs on this box.`));
  }
  function field(label, el) { return h('div.vs-field', null, h('label', null, label), el); }
  function poll() { setTimeout(async () => { if (document.body.contains(modal)) paint(await voiceStatus(true)); }, 5000); }
}

// ---------------------------------------------------------------- hands-free voice mode (Box Whisper/Kokoro OR instant Browser Web Speech)

function listenBrowser(onInterim) {
  const Speech = window.SpeechRecognition || window.webkitSpeechRecognition;
  if (!Speech) return null;
  let rec = null, stopped = false;
  const done = new Promise((resolve) => {
    let finalText = '', lastText = '';
    rec = new Speech();
    rec.lang = navigator.language || 'en-US';
    rec.interimResults = true;
    rec.continuous = false;
    rec.onresult = (e) => {
      let s = '';
      for (const r of e.results) s += r[0].transcript;
      lastText = s.trim();
      if (e.results[e.results.length - 1]?.isFinal) finalText = lastText;
      if (onInterim) onInterim(lastText);
    };
    rec.onerror = () => resolve(finalText || lastText || '');
    rec.onend = () => resolve(finalText || lastText || '');
    try { rec.start(); } catch { resolve(''); }
  });
  return {
    done,
    stop() { if (!stopped) { stopped = true; try { rec && rec.stop(); } catch { /* ignore */ } } },
  };
}

// opts.send(text) -> Promise<message id>; the talk view calls the returned hooks: onDelta(id, text), onDone(id)
export function openVoiceMode(opts) {
  let alive = true, listening = null, replyId = null, stream = null, phase = 'starting';
  const useBox = !!opts.boxReady;
  const speaker = createSpeaker({ onState: (s) => { if (s === 'speaking') setPhase('speaking'); } });
  const orb = h('button.vm-orb', { 'aria-label': 'Tap to interrupt or to stop listening', onclick: () => tapOrb() }, h('i.vm-core'), h('i.vm-ring'));
  const label = h('div.vm-label', null, 'Starting…');
  const you = h('div.vm-you');
  const them = h('div.vm-them');
  const el = h('div.vm', { role: 'dialog', 'aria-label': 'Voice mode' },
    h('div.vm-top', null, h('span.vm-name', null, opts.agentName || 'Sabha'),
      h('span.micro', { style: 'opacity:.65;margin-left:8px' }, useBox ? 'Box Neural Voice' : 'Instant Browser Voice'),
      h('span.spacer'),
      h('button.btn.ghost.icon', { title: 'Voice settings', onclick: () => openVoiceSettings() }, icon('gear', 17)),
      h('button.btn.ghost.icon', { title: 'End voice mode (Esc)', onclick: () => close() }, icon('x', 18))),
    h('div.vm-stage', null, orb, label),
    h('div.vm-lines', null, you, them));
  const onKey = (e) => { if (e.key === 'Escape') { e.stopPropagation(); close(); } };
  addEventListener('keydown', onKey, true);
  document.body.append(el);

  function setPhase(p) {
    phase = p;
    el.dataset.phase = p;
    label.textContent = { listening: 'Listening… speak now', hearing: 'Hearing you…', transcribing: 'Got it…', thinking: 'Thinking…', speaking: 'Speaking · tap to interrupt', idle: 'Tap orb to talk', starting: 'Starting…' }[p] || '';
  }
  function level(v) { orb.style.setProperty('--lvl', v.toFixed(3)); }
  async function loop() {
    while (alive) {
      setPhase('listening');
      let text = '';
      if (useBox) {
        try {
          listening = await recordUtterance({ stream, onLevel: (v, loud) => { level(v); if (loud && phase === 'listening') setPhase('hearing'); } });
        } catch (e) { toast('No microphone', { tone: 'coral', sub: e.message }); close(); return; }
        const blob = await listening.done;
        listening = null;
        level(0);
        if (!alive) return;
        if (!blob) { setPhase('idle'); await waitTap(); continue; }
        setPhase('transcribing');
        try { text = ((await transcribe(blob)).text || '').trim(); } catch (e) { toast('Could not hear that', { tone: 'coral', sub: e.message }); }
      } else {
        listening = listenBrowser((interim) => {
          if (phase === 'listening' && interim) setPhase('hearing');
          you.textContent = interim;
          level(0.45);
        });
        if (!listening) { toast('Speech recognition unavailable in this browser', { tone: 'sun', sub: 'Open Voice Settings to install Box Whisper.' }); close(); return; }
        text = ((await listening.done) || '').trim();
        listening = null;
        level(0);
        if (!alive) return;
        if (!text) { setPhase('idle'); await waitTap(); continue; }
      }
      if (!alive) return;
      if (!text || text.length < 2) { setPhase('idle'); await waitTap(); continue; }
      you.textContent = text;
      them.textContent = '';
      setPhase('thinking');
      let id = null;
      try { id = await opts.send(text); } catch (e) { toast('Not sent', { tone: 'coral', sub: e.message }); setPhase('idle'); await waitTap(); continue; }
      replyId = replyId || id;
      if (id && !finished.has(id)) await waitReply();
      replyId = null;
      if (!alive) return;
      await speaker.whenIdle();
    }
  }
  const finished = new Set();
  let replyDone = null, tapWait = null;
  function waitReply() { return new Promise((r) => { replyDone = r; }); }
  function waitTap() { return new Promise((r) => { tapWait = r; }); }
  function tapOrb() {
    if (tapWait) { const r = tapWait; tapWait = null; r(); return; }
    if (phase === 'speaking' || speaker.busy) { speaker.stop(); if (replyDone) { const r = replyDone; replyDone = null; r(); } return; }
    if (listening) listening.stop();
  }
  async function close() {
    alive = false;
    speaker.stop();
    if (listening) listening.stop();
    if (tapWait) tapWait();
    if (replyDone) replyDone();
    if (stream) stream.getTracks().forEach((t) => t.stop());
    removeEventListener('keydown', onKey, true);
    el.remove();
    if (opts.onClose) opts.onClose();
  }
  (async () => {
    if (useBox) {
      try { stream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true } }); }
      catch (e) { toast('Microphone blocked', { tone: 'coral', sub: 'allow the microphone for this page, then try again' }); close(); return; }
    }
    loop();
  })();
  return {
    onDelta(id, text) {
      if (!replyId && phase === 'thinking') replyId = id;
      if (id === replyId && alive) { them.textContent += text; speaker.feed(text); }
    },
    onDone(id) {
      finished.add(id);
      if (!replyId && phase === 'thinking') replyId = id;
      if (id === replyId) { speaker.flush(); const r = replyDone; replyDone = null; if (r) r(); }
    },
    close,
  };
}

// ---------------------------------------------------------------- Listen: a document as a two-host conversation

export async function startListen(body) { return post('/api/voice/listen', body); }
export async function listens() { return (await get('/api/voice/listen')).listens || []; }
export const listenUrl = (id) => `/api/voice/listen/${enc(id)}/audio?token=${enc(getToken() || '')}`;
