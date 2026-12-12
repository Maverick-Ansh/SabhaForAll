// Ira Companion Cast — Production-Grade Hardware-Clock Canvas Lip-Sync & Emotion Engine
// - Zero-ghosting 2-layer Canvas 2D compositor (independent Upper-Face Emotion + Opaque Feathered Mouth Viseme)
// - Exact millisecond WordBoundary viseme schedule (closed, fv, mid, ee, oo, aa) locked to AudioContext.currentTime
// - Pre-computed 60fps decoded PCM RMS silence gate (0ms latency, works identically across desktop & mobile)
// - Instant 0ms voice-change / avatar-switch interruption via AudioBufferSourceNode stop

export const AVATAR_LIST = [
  { id: 'ira', name: 'Ira', role: 'Chief of Staff', voice: 'en-US-AvaMultilingualNeural',
    intro: '[warm] Hey! I am Ira. [excited] Ready to organize your day, run your agents, and crush your goals!' },
  { id: 'aria', name: 'Aria', role: 'Warm Confidante', voice: 'en-US-EmmaMultilingualNeural',
    intro: '[warm] Hey there, I am Aria! [think] Tell me what is on your mind, [excited] and let us turn it into a plan!' },
  { id: 'diya', name: 'Diya', role: 'Desi Executive', voice: 'en-IN-NeerjaExpressiveNeural',
    intro: '[warm] Namaste! I am Diya. [excited] Drop your whole list of tasks and watch how fast we get it done!' },
  { id: 'chloe', name: 'Chloe', role: 'Sharp Strategist', voice: 'en-GB-SoniaNeural',
    intro: '[focused] Hello, Chloe here. [think] Give me a repo, a paper, or a big goal, [warm] and I will map it out cleanly.' },
  { id: 'sora', name: 'Sora', role: 'Tech Wingwoman', voice: 'en-US-AriaNeural',
    intro: '[excited] Yo! Sora reporting in! [focused] Let us tear through some code, scout the web, and ship fast!' },
];

// Default mouth-patch coordinates (in 512x512 canvas space; also synced with visemes.json)
const DEFAULT_PATCHES = {
  ira:   { x: 199, y: 126, w: 112, h: 84 },
  aria:  { x: 202, y: 187, w: 112, h: 84 },
  diya:  { x: 201, y: 196, w: 112, h: 84 },
  chloe: { x: 195, y: 136, w: 112, h: 84 },
  sora:  { x: 201, y: 151, w: 112, h: 84 },
};

const VALID_AV = new Set(AVATAR_LIST.map((a) => a.id));
const TAG_RE = /\[(warm|excited|think|focused|idle|happy|curious)\]/gi;
const EMO_KEYS = ['idle', 'warm', 'focused', 'think', 'excited', 'blink'];
const VIS_KEYS = ['closed', 'fv', 'mid', 'ee', 'oo', 'aa'];

// Shared image cache so avatar switching is instant on second click
const imgCache = new Map();
function loadImg(src) {
  let entry = imgCache.get(src);
  if (entry) return entry;
  const img = new Image();
  img.decoding = 'async';
  entry = { img, ready: false };
  img.onload = () => { entry.ready = true; };
  img.src = src;
  imgCache.set(src, entry);
  return entry;
}

export function avatarAsset(avatarId, frame) {
  const id = VALID_AV.has(avatarId) ? avatarId : 'ira';
  return `assets/ira/${id}/${frame}.webp`;
}

export function stripEmotionTags(text) {
  return String(text || '').replace(TAG_RE, '').replace(/\s{2,}/g, ' ').trim();
}

export function detectEmotion(sentence) {
  const s = String(sentence || '').toLowerCase();
  if (/[!]|awesome|great|yay|let'?s go|amazing|love|excited|perfect|done|ship|ready|nice|sweet|crush|chillin|fantastic|boom|yo!/.test(s)) return 'excited';
  if (/[?]|hmm|wonder|maybe|let me|check|compare|option|scout|find|search|what if|curious|peek/.test(s)) return 'think';
  if (/analyz|code|repo|bug|error|deadline|urgent|important|warning|schedule|remind|budget|strategy|focus|plan|task|priority|map|debug|log/.test(s)) return 'focused';
  if (/hey|hello|hi |namaste|welcome|glad|remember|got it|sure|happy|here for you|good morning|good evening|care|dinner|home|friend|understood|noted/.test(s)) return 'warm';
  return 'idle';
}

export function savedAvatarId() {
  try {
    const v = localStorage.getItem('sabha.ira.avatar') || 'ira';
    return VALID_AV.has(v) ? v : 'ira';
  } catch { return 'ira'; }
}

// Compute 60fps RMS amplitude envelope directly from decoded AudioBuffer PCM samples (0ms latency!)
function buildRmsEnvelope(audioBuffer, fps = 60) {
  const ch = audioBuffer.getChannelData(0);
  const step = Math.max(1, Math.floor(audioBuffer.sampleRate / fps));
  const n = Math.ceil(ch.length / step);
  const env = new Float32Array(n);
  let peak = 0.08;
  for (let i = 0; i < n; i++) {
    const start = i * step;
    const end = Math.min(ch.length, start + step);
    let sum = 0;
    for (let j = start; j < end; j++) {
      const s = ch[j];
      sum += s * s;
    }
    const rms = Math.sqrt(sum / Math.max(1, end - start));
    env[i] = rms;
    if (rms > peak) peak = rms;
  }
  // Normalize dynamically against voice loudness so quiet & loud voices trigger equally crisp lip-sync
  const scale = 1.0 / Math.max(0.09, peak * 0.85);
  for (let i = 0; i < n; i++) env[i] = Math.min(1.0, env[i] * scale);
  return { env, fps };
}

function base64ToArrayBuffer(b64) {
  const bin = atob(b64);
  const bytes = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
  return bytes.buffer;
}

// Compact circular Pixar face avatar (for top nav tab, mobile tabbar, and chat bubbles)
export function iraAvatar(size = 24, state = 'idle', avatarId = null) {
  const id = VALID_AV.has(avatarId) ? avatarId : savedAvatarId();
  const wrap = document.createElement('span');
  wrap.className = `ira-av ira-av-badge ira-av-${state}`;
  wrap.style.width = `${size}px`;
  wrap.style.height = `${size}px`;
  wrap.dataset.state = state;
  wrap.dataset.avatar = id;
  wrap.setAttribute('aria-hidden', 'true');

  const img = document.createElement('img');
  img.src = avatarAsset(id, 'badge');
  img.alt = id;
  img.decoding = 'async';
  img.draggable = false;
  wrap.appendChild(img);

  wrap.setAvatar = (nextId) => {
    const cleanId = VALID_AV.has(nextId) ? nextId : 'ira';
    wrap.dataset.avatar = cleanId;
    img.src = avatarAsset(cleanId, 'badge');
  };
  wrap.setState = (next) => {
    const s = next || 'idle';
    wrap.dataset.state = s;
    wrap.className = `ira-av ira-av-badge ira-av-${s}`;
  };
  return wrap;
}

const QUIPS = [
  { text: 'Hey! Ready whenever you are — drop a voice brain-dump!', emo: 'warm' },
  { text: 'Need a repo analyzed, a paper read, or dinner spots?', emo: 'think' },
  { text: 'Let’s crush your list today — hit Speak anytime!', emo: 'excited' },
  { text: 'Say "remember that…" and I’ll lock it into memory.', emo: 'focused' },
  { text: 'Tap ✨ Dream anytime so I refine what I know about you.', emo: 'warm' },
];

// Production-Grade Floating Pixar-3D Stage with Canvas Viseme Compositor & Hardware Audio Clock
export function createIraStage({ avatarId, onPoke, onCaption, onEmotion, getContextQuip } = {}) {
  let curAvatar = VALID_AV.has(avatarId) ? avatarId : savedAvatarId();
  let state = 'idle'; // idle | listening | thinking | speaking | dreaming
  let activeEmotion = 'idle';
  let alive = true;
  let raf = 0;
  let t0 = performance.now();

  // Preload face & viseme image packs for active avatar
  let faceImgs = {};
  let visImgs = {};
  let patchRect = DEFAULT_PATCHES[curAvatar] || DEFAULT_PATCHES.ira;

  function loadPack(id) {
    faceImgs = {};
    visImgs = {};
    for (const k of EMO_KEYS) faceImgs[k] = loadImg(avatarAsset(id, k));
    for (const k of VIS_KEYS) visImgs[k] = loadImg(avatarAsset(id, `m_${k}`));
    patchRect = DEFAULT_PATCHES[id] || DEFAULT_PATCHES.ira;
  }
  loadPack(curAvatar);

  // Sync patch manifest from server if available
  fetch('assets/ira/visemes.json').then((r) => r.ok ? r.json() : null).then((m) => {
    if (m && m[curAvatar]) {
      Object.assign(DEFAULT_PATCHES, m);
      patchRect = DEFAULT_PATCHES[curAvatar];
    }
  }).catch(() => {});

  // Smooth emotion weights & zero-ghosting viseme switcher
  const emoWeights = { warm: 0, focused: 0, think: 0, excited: 0, blink: 0 };
  let curViseme = 'closed';
  let prevViseme = 'closed';
  let visemeBlend = 1.0;
  let lastVisChangeMs = 0;

  // Life timers
  let nextBlinkAt = performance.now() + 2400 + Math.random() * 2500;
  let blinkUntil = 0;
  let doubleBlinkQueued = false;
  let nextGlanceAt = performance.now() + 10000 + Math.random() * 8000;
  let glanceUntil = 0;
  let glanceEmo = 'think';
  let nextSpontaneousAt = performance.now() + 22000 + Math.random() * 14000;
  let quipIdx = 0;

  // Hardware Web Audio playback state
  let audioCtx = null;
  let activeSource = null;
  let activeFallbackAudio = null;
  let playbackStartedAt = 0; // AudioContext seconds (or performance.now()/1000 for fallback)
  let playbackIsWebAudio = false;
  let rmsData = null; // { env: Float32Array, fps: 60 }
  let visemeTrack = []; // [{ t, d, v, open }]
  let emotionTrack = []; // [{ t, d, emo }]
  let browserSpeakStartMs = 0;
  let browserVisIdx = 0;
  let lipBurstUntil = 0;

  // 3D pointer parallax
  let targetRx = 0, targetRy = 0, curRx = 0, curRy = 0;

  const root = document.createElement('div');
  root.className = 'ira-stage ira-st-idle';

  const aura = document.createElement('div');
  aura.className = 'ira-aura';

  const frame = document.createElement('div');
  frame.className = 'ira-stage-frame';
  frame.title = 'Tap to say hi!';

  const puppet = document.createElement('div');
  puppet.className = 'ira-puppet';

  const canvas = document.createElement('canvas');
  canvas.width = 512;
  canvas.height = 512;
  canvas.className = 'ira-canvas';
  const ctx = canvas.getContext('2d', { alpha: true });
  puppet.appendChild(canvas);

  const stars = document.createElement('div');
  stars.className = 'ira-stars';
  stars.innerHTML = '<i>✦</i><i>✧</i><i>✦</i>';

  const eq = document.createElement('div');
  eq.className = 'ira-eq';
  const eqBars = [];
  for (let i = 0; i < 5; i++) {
    const b = document.createElement('i');
    eq.appendChild(b);
    eqBars.push(b);
  }

  frame.append(aura, puppet, stars, eq);
  root.appendChild(frame);

  function setAvatar(nextId) {
    const id = VALID_AV.has(nextId) ? nextId : 'ira';
    if (id === curAvatar) return;
    curAvatar = id;
    try { localStorage.setItem('sabha.ira.avatar', id); } catch { /* ignore */ }
    loadPack(id);
    frame.classList.remove('poked');
    void frame.offsetWidth;
    frame.classList.add('poked');
    dispatchEvent(new CustomEvent('sabha-ira-avatar', { detail: { id } }));
  }

  function setEmotion(emo) {
    if (emo === activeEmotion) return;
    activeEmotion = emo;
    if (onEmotion) onEmotion(emo);
  }

  function setTargetViseme(nextV, nowMs) {
    const v = VIS_KEYS.includes(nextV) ? nextV : 'closed';
    if (v === curViseme) return;
    prevViseme = curViseme;
    curViseme = v;
    lastVisChangeMs = nowMs;
    visemeBlend = 0.0;
  }

  function sayCaption(text, emo = 'warm', ms = 5000, withLips = true) {
    const clean = stripEmotionTags(text);
    if (!clean) return;
    if (onCaption) onCaption(clean, ms);
    setEmotion(emo || detectEmotion(clean));
    if (withLips && state === 'idle') {
      lipBurstUntil = performance.now() + Math.min(2200, Math.max(900, clean.length * 32));
    }
  }

  frame.addEventListener('click', () => {
    frame.classList.remove('poked');
    void frame.offsetWidth;
    frame.classList.add('poked');
    const res = onPoke && onPoke();
    if (res && typeof res === 'string') {
      sayCaption(res, detectEmotion(res), 4800, true);
    }
  });

  function attachParallax(hostEl) {
    if (!hostEl || !matchMedia('(pointer: fine)').matches) return () => {};
    const onMove = (e) => {
      const r = hostEl.getBoundingClientRect();
      if (!r.width || !r.height) return;
      const nx = ((e.clientX - r.left) / r.width - 0.5) * 2;
      const ny = ((e.clientY - r.top) / r.height - 0.5) * 2;
      targetRy = Math.max(-1, Math.min(1, nx)) * 8.5;
      targetRx = -Math.max(-1, Math.min(1, ny)) * 5.0;
    };
    const onLeave = () => { targetRx = 0; targetRy = 0; };
    hostEl.addEventListener('pointermove', onMove, { passive: true });
    hostEl.addEventListener('pointerleave', onLeave, { passive: true });
    return () => {
      hostEl.removeEventListener('pointermove', onMove);
      hostEl.removeEventListener('pointerleave', onLeave);
    };
  }

  function stopAudio() {
    if (activeSource) {
      try { activeSource.onended = null; activeSource.stop(); activeSource.disconnect(); } catch { /* ignore */ }
      activeSource = null;
    }
    if (activeFallbackAudio) {
      try { activeFallbackAudio.onended = null; activeFallbackAudio.pause(); activeFallbackAudio.src = ''; } catch { /* ignore */ }
      activeFallbackAudio = null;
    }
    playbackIsWebAudio = false;
    rmsData = null;
    visemeTrack = [];
    emotionTrack = [];
    setTargetViseme('closed', performance.now());
    try { window.speechSynthesis && window.speechSynthesis.cancel(); } catch { /* ignore */ }
  }

  // Production Hardware-Clock Playback: decodeAudioData -> AudioBufferSourceNode + exact WordBoundary visemes
  async function playSyncPayload(payload, onDone) {
    stopAudio();
    if (!payload || !payload.audio_b64) return false;
    const rawBuf = base64ToArrayBuffer(payload.audio_b64);
    visemeTrack = Array.isArray(payload.visemes) ? payload.visemes : [];
    emotionTrack = Array.isArray(payload.emotions) ? payload.emotions : [];

    const AC = window.AudioContext || window.webkitAudioContext;
    if (AC) {
      try {
        if (!audioCtx) audioCtx = new AC();
        if (audioCtx.state === 'suspended') await audioCtx.resume();
        const decoded = await audioCtx.decodeAudioData(rawBuf.slice(0));
        rmsData = buildRmsEnvelope(decoded, 60);

        const src = audioCtx.createBufferSource();
        src.buffer = decoded;
        src.connect(audioCtx.destination);
        activeSource = src;
        playbackIsWebAudio = true;

        const finish = () => {
          if (activeSource === src) activeSource = null;
          playbackIsWebAudio = false;
          rmsData = null;
          visemeTrack = [];
          emotionTrack = [];
          setTargetViseme('closed', performance.now());
          setEmotion('idle');
          if (onDone) onDone();
        };
        src.onended = finish;
        playbackStartedAt = audioCtx.currentTime;
        src.start(0);
        return true;
      } catch {
        // Fall through to HTML5 Audio + WordBoundary clock
      }
    }

    // HTML5 Audio fallback (still locked to exact audio.currentTime * 1000 + WordBoundary visemes!)
    try {
      const blob = new Blob([rawBuf], { type: payload.mime || 'audio/mpeg' });
      const url = URL.createObjectURL(blob);
      const audio = new Audio(url);
      activeFallbackAudio = audio;
      const finish = () => {
        URL.revokeObjectURL(url);
        if (activeFallbackAudio === audio) activeFallbackAudio = null;
        visemeTrack = [];
        emotionTrack = [];
        setTargetViseme('closed', performance.now());
        setEmotion('idle');
        if (onDone) onDone();
      };
      audio.onended = finish;
      audio.onerror = finish;
      await audio.play();
      return true;
    } catch {
      stopAudio();
      return false;
    }
  }

  // Fallback browser TTS viseme pulse (only used if server edge-tts is offline)
  const BROWSER_CYCLE = ['aa', 'mid', 'ee', 'oo', 'fv', 'mid'];
  function startBrowserSpeech(rawText) {
    browserSpeakStartMs = performance.now();
    browserVisIdx = 0;
    setEmotion(detectEmotion(rawText));
  }
  function pulseBrowserWord(word) {
    const w = String(word || '').toLowerCase();
    let v = BROWSER_CYCLE[browserVisIdx++ % BROWSER_CYCLE.length];
    if (/^[mbp]/.test(w)) v = 'closed';
    else if (/[ou]|oo|ow|w/.test(w)) v = 'oo';
    else if (/[a]|aw|ar/.test(w)) v = 'aa';
    else if (/[ei]|ee|ea/.test(w)) v = 'ee';
    else if (/^[fv]|th/.test(w)) v = 'fv';
    setTargetViseme(v, performance.now());
  }
  function clearBrowserSpeech() {
    setTargetViseme('closed', performance.now());
    setEmotion('idle');
  }

  function lookupTrack(track, elapsedMs) {
    if (!track || !track.length) return null;
    // Fast scan (tracks are small: 20-180 items)
    for (let i = 0; i < track.length; i++) {
      const it = track[i];
      if (elapsedMs >= it.t && elapsedMs < it.t + it.d) return it;
      if (it.t > elapsedMs) break;
    }
    return null;
  }

  function drawCanvas(nowMs) {
    ctx.clearRect(0, 0, 512, 512);
    const idleEntry = faceImgs.idle;
    if (!idleEntry || !idleEntry.ready) return;

    // 1. Base portrait
    ctx.globalAlpha = 1.0;
    ctx.drawImage(idleEntry.img, 0, 0, 512, 512);

    // 2. Smooth upper-face emotion layer (warm / focused / think / excited)
    for (const k of ['warm', 'focused', 'think', 'excited']) {
      const w = emoWeights[k];
      const e = faceImgs[k];
      if (w > 0.01 && e && e.ready) {
        ctx.globalAlpha = w;
        ctx.drawImage(e.img, 0, 0, 512, 512);
      }
    }

    // 3. Crisp blink / dreaming layer (eyes closed)
    if (emoWeights.blink > 0.01 && faceImgs.blink && faceImgs.blink.ready) {
      ctx.globalAlpha = emoWeights.blink;
      ctx.drawImage(faceImgs.blink.img, 0, 0, 512, 512);
    }

    // 4. ZERO-GHOSTING Opaque Feathered Mouth Viseme Patch (independent of eyes/brows!)
    // Only composite mouth patch when speaking OR transitioning back to closed
    if (curViseme !== 'closed' || (prevViseme !== 'closed' && visemeBlend < 1.0)) {
      const { x, y, w, h } = patchRect;
      const pPrev = visImgs[prevViseme];
      const pCur = visImgs[curViseme];
      // Fast 28ms crisp transition between mouth shapes -> zero blurry double-teeth ghosting!
      const alphaCur = Math.min(1.0, (nowMs - lastVisChangeMs) / 28.0);
      visemeBlend = alphaCur;
      if (alphaCur < 1.0 && pPrev && pPrev.ready && prevViseme !== 'closed') {
        ctx.globalAlpha = 1.0;
        ctx.drawImage(pPrev.img, x, y, w, h);
      }
      if (pCur && pCur.ready) {
        ctx.globalAlpha = alphaCur;
        ctx.drawImage(pCur.img, x, y, w, h);
      }
    }
    ctx.globalAlpha = 1.0;
  }

  function tick(nowMs) {
    if (!alive) return;
    const t = (nowMs - t0) / 1000;

    curRx += (targetRx - curRx) * 0.1;
    curRy += (targetRy - curRy) * 0.1;

    let liveEnergy = 0;
    let targetEmo = 'idle';
    let targetVis = 'closed';
    let wantBlink = false;

    const hasSyncAudio = (playbackIsWebAudio && activeSource && audioCtx) || (activeFallbackAudio && !activeFallbackAudio.paused);

    if (state === 'dreaming') {
      wantBlink = true;
      targetVis = 'closed';
    } else if (state === 'thinking') {
      targetEmo = 'think';
      targetVis = 'closed';
      if (nowMs >= nextBlinkAt) {
        blinkUntil = nowMs + 130;
        nextBlinkAt = nowMs + 3200 + Math.random() * 2600;
      }
      wantBlink = nowMs < blinkUntil;
    } else if (state === 'speaking' && hasSyncAudio) {
      // EXACT HARDWARE AUDIO CLOCK (0.0ms drift!)
      const elapsedMs = playbackIsWebAudio
        ? Math.max(0, (audioCtx.currentTime - playbackStartedAt) * 1000)
        : Math.max(0, activeFallbackAudio.currentTime * 1000);

      // Exact real-time decoded PCM loudness
      if (rmsData) {
        const idx = Math.min(rmsData.env.length - 1, Math.max(0, Math.floor((elapsedMs / 1000) * rmsData.fps)));
        liveEnergy = rmsData.env[idx] || 0;
      } else {
        liveEnergy = 0.55;
      }

      // Exact WordBoundary viseme + real PCM silence gate!
      const vHit = lookupTrack(visemeTrack, elapsedMs);
      let plannedVis = vHit ? vHit.v : 'closed';
      if (rmsData && liveEnergy < 0.055) {
        // Real audio is silent right now (pause/breath) -> guarantee mouth is cleanly CLOSED!
        plannedVis = 'closed';
      } else if (rmsData && plannedVis === 'closed' && liveEnergy > 0.35 && (!vHit || vHit.d > 140)) {
        // Strong voiced energy outside a brief bilabial M/B/P -> soft mid open
        plannedVis = 'mid';
      }
      targetVis = plannedVis;

      // Exact word-aligned emotion beat!
      const eHit = lookupTrack(emotionTrack, elapsedMs);
      if (eHit) {
        targetEmo = eHit.emo;
        setEmotion(eHit.emo);
      } else {
        targetEmo = activeEmotion;
      }

      if (nowMs >= nextBlinkAt) {
        blinkUntil = nowMs + 120;
        nextBlinkAt = nowMs + 3300 + Math.random() * 2800;
      }
      wantBlink = nowMs < blinkUntil;
    } else if (state === 'speaking') {
      // Browser TTS fallback mode
      targetEmo = activeEmotion || 'warm';
      liveEnergy = 0.45 + 0.35 * Math.abs(Math.sin(t * 9.0));
      targetVis = curViseme;
      if (nowMs - lastVisChangeMs > 170) {
        targetVis = BROWSER_CYCLE[browserVisIdx++ % BROWSER_CYCLE.length];
      }
      if (nowMs >= nextBlinkAt) {
        blinkUntil = nowMs + 120;
        nextBlinkAt = nowMs + 3300 + Math.random() * 2800;
      }
      wantBlink = nowMs < blinkUntil;
    } else if (nowMs < lipBurstUntil) {
      // Short caption lip flutter when muted
      targetEmo = activeEmotion || 'warm';
      const step = Math.floor((nowMs - t0) / 115) % 5;
      targetVis = ['mid', 'aa', 'ee', 'oo', 'closed'][step];
      liveEnergy = targetVis === 'closed' ? 0.05 : 0.5;
    } else {
      // Idle / Listening: natural breathing, blinks, occasional curious/warm micro-glances
      targetVis = 'closed';
      if (nowMs >= nextBlinkAt) {
        blinkUntil = nowMs + 130;
        if (!doubleBlinkQueued && Math.random() < 0.22) {
          doubleBlinkQueued = true;
          nextBlinkAt = nowMs + 270;
        } else {
          doubleBlinkQueued = false;
          nextBlinkAt = nowMs + 2700 + Math.random() * 3400;
        }
      }
      wantBlink = nowMs < blinkUntil;

      if (state === 'listening') {
        targetEmo = 'warm';
      } else if (state === 'idle') {
        if (nowMs >= nextGlanceAt) {
          glanceUntil = nowMs + 1800 + Math.random() * 1000;
          glanceEmo = Math.random() < 0.55 ? 'think' : 'warm';
          nextGlanceAt = nowMs + 11000 + Math.random() * 10000;
        }
        if (nowMs < glanceUntil) targetEmo = glanceEmo;

        if (nowMs >= nextSpontaneousAt) {
          nextSpontaneousAt = nowMs + 28000 + Math.random() * 18000;
          if (!document.hidden) {
            const ctxQ = getContextQuip && getContextQuip();
            const q = ctxQ || QUIPS[quipIdx++ % QUIPS.length];
            sayCaption(q.text, q.emo, 4800, true);
          }
        }
      }
    }

    // Update target viseme & smooth upper-face emotion weights
    setTargetViseme(targetVis, nowMs);
    for (const k of ['warm', 'focused', 'think', 'excited']) {
      const goal = targetEmo === k ? 1.0 : 0.0;
      emoWeights[k] += (goal - emoWeights[k]) * 0.16;
    }
    const blinkGoal = wantBlink ? 1.0 : 0.0;
    emoWeights.blink += (blinkGoal - emoWeights.blink) * (wantBlink ? 0.55 : 0.35);

    // Update live equalizer bars with REAL audio RMS energy!
    if (state === 'speaking') {
      const mults = [0.65, 1.0, 0.85, 1.05, 0.7];
      for (let i = 0; i < eqBars.length; i++) {
        const hPx = Math.round(3 + liveEnergy * 11 * mults[i] * (0.8 + 0.2 * Math.sin(t * 15 + i * 1.4)));
        eqBars[i].style.height = `${Math.max(3, Math.min(14, hPx))}px`;
      }
    }

    // Organic breathing + lively head motion scaled to real speech energy
    const isTalking = state === 'speaking' || nowMs < lipBurstUntil;
    const breathAmp = isTalking ? 0.013 : state === 'dreaming' ? 0.013 : 0.01;
    const breathSpeed = isTalking ? 2.2 : state === 'dreaming' ? 1.05 : 1.45;
    const breath = Math.sin(t * breathSpeed);
    const emoTilt = targetEmo === 'think' ? 2.5 : targetEmo === 'warm' ? -1.8 : targetEmo === 'excited' ? -1.0 : 0;
    const sway = Math.sin(t * 0.72) * 1.05 + Math.sin(t * 1.31) * 0.4 + (isTalking ? Math.sin(t * 3.4) * (0.6 + liveEnergy * 1.1) : 0);
    const bobY = -breath * 1.9 + (isTalking ? -liveEnergy * 2.6 : 0);
    const leanScale = state === 'listening' ? 1.04 : targetEmo === 'excited' ? 1.028 : isTalking ? 1.015 : 1.0;

    puppet.style.transform =
      `translate3d(0, ${bobY.toFixed(2)}px, 0) ` +
      `scale(${(leanScale * (1 + breath * breathAmp * 0.35)).toFixed(4)}, ${(leanScale * (1 + breath * breathAmp)).toFixed(4)}) ` +
      `rotate(${(sway + emoTilt).toFixed(2)}deg)`;

    frame.style.transform = `perspective(720px) rotateX(${curRx.toFixed(2)}deg) rotateY(${curRy.toFixed(2)}deg)`;

    drawCanvas(nowMs);
    raf = requestAnimationFrame(tick);
  }

  raf = requestAnimationFrame(tick);

  return {
    el: root,
    setAvatar,
    getAvatar() { return curAvatar; },
    setState(next) {
      state = next || 'idle';
      root.className = `ira-stage ira-st-${state}`;
      root.dataset.state = state;
      if (state === 'speaking') lipBurstUntil = 0;
      if (state === 'idle') {
        setTargetViseme('closed', performance.now());
        setEmotion('idle');
      }
    },
    getState() { return state; },
    sayCaption,
    playSyncPayload,
    startBrowserSpeech,
    pulseBrowserWord,
    clearBrowserSpeech,
    stopAudio,
    attachParallax,
    destroy() {
      alive = false;
      stopAudio();
      cancelAnimationFrame(raf);
    },
  };
}
