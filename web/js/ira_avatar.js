export const AVATAR_LIST = [
  {
    id: 'ira',
    name: 'Ira',
    role: 'Chief of Staff',
    voice: 'en-US-AvaMultilingualNeural',
    intro: '[warm] Hey! I am Ira. [excited] Ready to organize your day, run your agents, and crush your goals!',
  },
  {
    id: 'aria',
    name: 'Aria',
    role: 'Warm Confidante',
    voice: 'en-US-EmmaMultilingualNeural',
    intro:
      '[warm] Hey there, I am Aria! [think] Tell me what is on your mind, [excited] and let us turn it into a plan!',
  },
  {
    id: 'diya',
    name: 'Diya',
    role: 'Desi Executive',
    voice: 'en-IN-NeerjaExpressiveNeural',
    intro: '[warm] Namaste! I am Diya. [excited] Drop your whole list of tasks and watch how fast we get it done!',
  },
  {
    id: 'chloe',
    name: 'Chloe',
    role: 'Sharp Strategist',
    voice: 'en-GB-SoniaNeural',
    intro:
      '[focused] Hello, Chloe here. [think] Give me a repo, a paper, or a big goal, [warm] and I will map it out cleanly.',
  },
  {
    id: 'sora',
    name: 'Sora',
    role: 'Tech Wingwoman',
    voice: 'en-US-AriaNeural',
    intro:
      '[excited] Yo! Sora reporting in! [focused] Let us tear through some code, scout the web, and ship fast!',
  },
];

// Default mouth-patch coordinates (in 512x512 canvas space; also synced with visemes.json)
const DEFAULT_PATCHES = {
  ira: { x: 199, y: 126, w: 112, h: 84 },
  aria: { x: 202, y: 187, w: 112, h: 84 },
  diya: { x: 201, y: 196, w: 112, h: 84 },
  chloe: { x: 195, y: 136, w: 112, h: 84 },
  sora: { x: 201, y: 151, w: 112, h: 84 },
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
  img.onload = () => {
    entry.ready = true;
  };
  img.src = src;
  imgCache.set(src, entry);
  return entry;
}

export function avatarAsset(avatarId, frame) {
  const id = VALID_AV.has(avatarId) ? avatarId : 'ira';
  return `assets/ira/${id}/${frame}.webp`;
}

export function stripEmotionTags(text) {
  return String(text || '')
    .replace(TAG_RE, '')
    .replace(/\s{2,}/g, ' ')
    .trim();
}

export function detectEmotion(sentence) {
  const s = String(sentence || '').toLowerCase();
  if (
    /[!]|awesome|great|yay|let'?s go|amazing|love|excited|perfect|done|ship|ready|nice|sweet|crush|chillin|fantastic|boom|yo!/.test(
      s,
    )
  )
    return 'excited';
  if (/[?]|hmm|wonder|maybe|let me|check|compare|option|scout|find|search|what if|curious|peek/.test(s))
    return 'think';
  if (
    /analyz|code|repo|bug|error|deadline|urgent|important|warning|schedule|remind|budget|strategy|focus|plan|task|priority|map|debug|log/.test(
      s,
    )
  )
    return 'focused';
  if (
    /hey|hello|hi |namaste|welcome|glad|remember|got it|sure|happy|here for you|good morning|good evening|care|dinner|home|friend|understood|noted/.test(
      s,
    )
  )
    return 'warm';
  return 'idle';
}

export function savedAvatarId() {
  try {
    const v = localStorage.getItem('sabha.ira.avatar') || 'ira';
    return VALID_AV.has(v) ? v : 'ira';
  } catch {
    return 'ira';
  }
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

// Coordinates measured from the blink/idle differences in each pack.
const eyes = {
  ira: [224, 286, 118],
  aria: [225, 276, 178],
  diya: [222, 293, 179],
  chloe: [219, 278, 122],
  sora: [225, 281, 141],
};
// Signature futuristic rim-light tint per companion (normalized RGB for GPU shader)
const RIMS = {
  ira: [0.66, 0.48, 0.98],
  aria: [0.24, 0.84, 0.94],
  diya: [0.98, 0.72, 0.26],
  chloe: [0.42, 0.64, 0.99],
  sora: [0.92, 0.45, 0.98],
};
const clamp = (x) => Math.max(0, Math.min(1, x));
const ease = (x) => clamp(x) ** 2 * (3 - 2 * clamp(x));
function surface(w = 512, h = 512) {
  const c = document.createElement('canvas');
  c.width = w;
  c.height = h;
  return c;
}

// Inverse-map the composite in one GPU pass. All zones share the same continuous UV field.
function rig(source, host) {
  const canvas = surface();
  const gl = canvas.getContext('webgl2', { premultipliedAlpha: true, antialias: false });
  function fallback() {
    const flat = surface(),
      ctx = flat.getContext('2d');
    host.replaceChildren(flat);
    return ({ mouth: [, y], pose: [x, pitch, tilt, breath], motion: [jaw, nod, lean] }) => {
      ctx.clearRect(0, 0, 512, 512);
      // Continuous strip boundaries keep the neck joined even without WebGL.
      let top = 0;
      for (let row = 0; row < 512; row += 4) {
        const head = 1 - ease((row - y - 26) / 103);
        const chin = Math.exp(-(((row - y - 24) / 28) ** 2));
        const dx = head * (x * 6 + tilt * (row - y - 60)) - (1 - head) * x * 2;
        const bottom = Math.round(row + 4 + head * (pitch * 4 + nod) + jaw * chin * 3 - breath * (1 - head) * 3);
        const spread = head * lean * 6;
        ctx.drawImage(source, 0, row, 512, 4, dx - spread, top, 512 + 2 * spread, bottom - top);
        top = bottom;
      }
    };
  }
  if (!gl) return fallback();
  const program = gl.createProgram();
  function compile(kind, code) {
    const shader = gl.createShader(kind);
    gl.shaderSource(shader, '#version 300 es\n' + code);
    gl.compileShader(shader);
    gl.attachShader(program, shader);
    gl.deleteShader(shader);
  }
  compile(gl.VERTEX_SHADER, 'void main(){gl_Position=vec4(gl_VertexID==1?3.:-1.,gl_VertexID==2?3.:-1.,0.,1.);}');
  compile(
    gl.FRAGMENT_SHADER,
    `
    precision highp float;
    uniform sampler2D image;
    uniform vec4 pose, motion;
    uniform vec2 mouth;
    uniform vec3 eye, rim;
    out vec4 color;
    float bell(vec2 q){ return exp(-dot(q,q)); }
    void main() {
      vec2 p=vec2(gl_FragCoord.x,512.-gl_FragCoord.y);
      vec2 d=p-mouth;
      float head=1.-smoothstep(26.,129.,d.y);
      vec2 pivot=d-vec2(0.,65.);
      vec2 shift=pose.xy*vec2(6.,4.) + vec2(0.,motion.y);
      shift+=pose.z*vec2(-pivot.y,pivot.x) + pivot*motion.z*.027;
      shift.x+=pose.x*bell(d/vec2(78.,120.))*3.;
      p-=mix(vec2(-pose.x*2.,-pose.w*3.),shift,head);
      d=p-mouth;
      float chin=bell((d-vec2(0.,26.))/vec2(52.,27.));
      float cheek=bell((vec2(abs(d.x),d.y)-vec2(39.,-10.))/vec2(19.,22.));
      p.y-=motion.x*(chin*3.8-cheek*1.7);
      vec2 gaze=vec2(min(abs(p.x-eye.x),abs(p.x-eye.y)),p.y-eye.z);
      p-=pose.xy*bell(gaze/vec2(12.,9.))*1.55;
      vec2 uv=p/512.;
      color=texture(image,uv);
      float edgeL=max(0.,color.a-texture(image,uv+vec2(pose.x>0.?-.005:.005,0.)).a);
      float edgeR=max(0.,color.a-texture(image,uv+vec2(pose.x>0.?.004:-.004,-.002)).a);
      color.rgb+=edgeL*rim*(.26+motion.w*.95+abs(pose.x)*.32);
      color.rgb+=edgeR*mix(rim,vec3(.52,.94,1.),.45)*(.14+motion.w*.45);
    }`,
  );
  gl.linkProgram(program);
  if (!gl.getProgramParameter(program, gl.LINK_STATUS)) return fallback();
  gl.useProgram(program);
  gl.bindTexture(gl.TEXTURE_2D, gl.createTexture());
  gl.pixelStorei(gl.UNPACK_PREMULTIPLY_ALPHA_WEBGL, true);
  for (const k of [gl.TEXTURE_WRAP_S, gl.TEXTURE_WRAP_T]) gl.texParameteri(gl.TEXTURE_2D, k, gl.CLAMP_TO_EDGE);
  gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR);
  const loc = (k) => gl.getUniformLocation(program, k);
  const [pose, motion, mouth, eye, rim] = ['pose', 'motion', 'mouth', 'eye', 'rim'].map(loc);
  host.replaceChildren(canvas);
  let backup;
  canvas.onwebglcontextlost = () => {
    backup = fallback();
  };
  return (params) => {
    if (backup) return backup(params);
    gl.uniform4fv(pose, params.pose);
    gl.uniform4fv(motion, params.motion);
    gl.uniform2fv(mouth, params.mouth);
    gl.uniform3fv(eye, params.eye);
    gl.uniform3fv(rim, params.rim || RIMS.ira);
    gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, gl.RGBA, gl.UNSIGNED_BYTE, source);
    gl.drawArrays(gl.TRIANGLES, 0, 3);
  };
}

function clauses(text) {
  const parts = [];
  let words = [];
  for (const word of text.trim().split(/\s+/)) {
    words.push(word);
    if (words.length >= (parts.length ? 32 : 18) || (words.length >= 8 && /[.!?,;:…]$/.test(word))) {
      if (stripEmotionTags(word)) {
        parts.push(words.join(' '));
        words = [];
      }
    }
  }
  if (stripEmotionTags(words.join(' '))) parts.push(words.join(' '));
  return parts;
}

export function createIraStage({ avatarId, onPoke, onCaption, onEmotion } = {}) {
  let id = VALID_AV.has(avatarId) ? avatarId : savedAvatarId();
  let state = 'idle',
    emotion = 'idle',
    mic = 0,
    raf,
    enabled = true;
  const root = document.createElement('div');
  root.className = 'ira-stage';
  root.dataset.avatar = id;
  root.dataset.state = state;
  // Futuristic holographic celestial astrolabe ring behind every companion
  const svgNS = 'http://www.w3.org/2000/svg';
  const holo = document.createElementNS(svgNS, 'svg');
  holo.setAttribute('class', 'ira-holo');
  holo.setAttribute('viewBox', '0 0 320 320');
  holo.setAttribute('aria-hidden', 'true');
  const svgEl = (tag, attrs) => {
    const el = document.createElementNS(svgNS, tag);
    for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, String(v));
    return el;
  };
  const outerRing = svgEl('g', { class: 'ira-holo-outer' });
  outerRing.append(
    svgEl('circle', { cx: 160, cy: 160, r: 148, fill: 'none', stroke: 'currentColor', 'stroke-width': 0.9, 'stroke-dasharray': '46 12 4 10 18 14', opacity: 0.42 }),
    svgEl('circle', { cx: 160, cy: 160, r: 136, fill: 'none', stroke: 'currentColor', 'stroke-width': 0.6, 'stroke-dasharray': '2 9', opacity: 0.34 }),
    svgEl('path', { d: 'M160 8L163 15 160 22 157 15Z', fill: 'currentColor', opacity: 0.8 }),
    svgEl('path', { d: 'M160 298L163 305 160 312 157 305Z', fill: 'currentColor', opacity: 0.55 }),
    svgEl('circle', { cx: 308, cy: 160, r: 2.4, fill: 'currentColor', opacity: 0.72 }),
    svgEl('circle', { cx: 12, cy: 160, r: 2.1, fill: 'currentColor', opacity: 0.52 }),
  );
  const innerRing = svgEl('g', { class: 'ira-holo-inner' });
  innerRing.append(
    svgEl('circle', { cx: 160, cy: 160, r: 120, fill: 'none', stroke: 'currentColor', 'stroke-width': 1.1, 'stroke-dasharray': '64 26 8 18', opacity: 0.35 }),
    svgEl('path', { d: 'M56 106A118 118 0 0 1 264 106', fill: 'none', stroke: 'currentColor', 'stroke-width': 1.3, opacity: 0.45 }),
    svgEl('circle', { cx: 244, cy: 76, r: 2.2, fill: 'currentColor', opacity: 0.85 }),
    svgEl('circle', { cx: 76, cy: 244, r: 1.8, fill: 'currentColor', opacity: 0.6 }),
  );
  holo.append(outerRing, innerRing);
  const frame = document.createElement('button');
  frame.className = 'ira-stage-frame';
  frame.type = 'button';
  frame.title = 'Preview companion voice';
  frame.onclick = () => {
    const line = onPoke?.();
    if (typeof line === 'string') sayCaption(line);
  };
  root.append(holo, frame);
  const composite = surface(),
    ctx = composite.getContext('2d'),
    render = rig(composite, frame);
  const patch = surface(112, 84),
    lips = patch.getContext('2d');
  const mask = surface(112, 84),
    alpha = mask.getContext('2d');
  alpha.scale(56, 42);
  const fade = alpha.createRadialGradient(1, 1, 0, 1, 1, 1);
  fade.addColorStop(0, 'white');
  fade.addColorStop(0.63, 'white');
  fade.addColorStop(0.84, 'rgba(255,255,255,.48)');
  fade.addColorStop(1, 'transparent');
  alpha.fillStyle = fade;
  alpha.fillRect(0, 0, 2, 2);
  const images = {};
  function load() {
    for (const k of [...EMO_KEYS, ...VIS_KEYS.map((v) => 'm_' + v)]) images[k] = loadImg(avatarAsset(id, k));
  }
  load();
  function setAvatar(next) {
    if (id === next || !VALID_AV.has(next)) return;
    stopAudio();
    id = next;
    root.dataset.avatar = id;
    load();
    try {
      localStorage.setItem('sabha.ira.avatar', id);
    } catch {}
    dispatchEvent(new CustomEvent('sabha-ira-avatar', { detail: { id } }));
  }

  let ac,
    session,
    browserWord = 'closed',
    browserUntil = 0,
    captionUntil = 0,
    captionMood;
  function unlock() {
    const AC = window.AudioContext || window.webkitAudioContext;
    if (!AC) return;
    try {
      ac ||= new AC({ latencyHint: 'interactive' });
      if (ac.state === 'suspended') ac.resume().catch(() => {});
      return ac;
    } catch {
      return null;
    }
  }
  for (const event of ['pointerdown', 'keydown']) window.addEventListener(event, unlock, { once: true });
  function stopAudio() {
    const old = session;
    session = null;
    browserUntil = 0;
    if (!old) return;
    old.abort.abort();
    if (old.utterance) window.speechSynthesis?.cancel();
    if (old.gain) {
      const t = ac.currentTime;
      old.gain.gain.setValueAtTime(1, t);
      old.gain.gain.exponentialRampToValueAtTime(0.0001, t + 0.02);
      for (const clip of old.clips) clip.src.stop(t + 0.021);
      setTimeout(() => old.gain.disconnect(), 40);
    }
  }
  // Three concurrent decoders, one ordered scheduling cursor. No onended round-trip between clips.
  async function stream(text, fetchClause, rate, done) {
    stopAudio();
    const q = (session = { abort: new AbortController(), clips: [], end: 0 });
    const chunks = clauses(text);
    let index = 0;
    const finish = () => {
      if (session !== q) return;
      q.gain?.disconnect();
      session = null;
      done?.();
    };
    try {
      if (!unlock() || (ac.state !== 'running' && navigator.userActivation?.hasBeenActive === false))
        throw Error();
      if (ac.state === 'suspended') await ac.resume();
      if (session !== q) return;
      q.gain = ac.createGain();
      q.analyser = ac.createAnalyser();
      q.analyser.fftSize = 1024;
      q.analyser.smoothingTimeConstant = 0.54;
      q.wave = new Float32Array(1024);
      q.bins = new Uint8Array(512);
      q.analyser.connect(q.gain).connect(ac.destination);
      async function decode(chunk) {
        try {
          const payload = await fetchClause(chunk, q.abort.signal);
          if (session !== q) return null;
          const buffer = await ac.decodeAudioData(base64ToArrayBuffer(payload.audio_b64));
          return { payload, buffer, ...buildRmsEnvelope(buffer) };
        } catch {
          return null;
        }
      }
      const pending = chunks.slice(0, 3).map(decode);
      for (; index < chunks.length; index++) {
        const clip = await pending.shift();
        if (session !== q) return;
        if (!clip) throw Error();
        if (index + 3 < chunks.length) pending.push(decode(chunks[index + 3]));
        const src = (clip.src = ac.createBufferSource());
        src.buffer = clip.buffer;
        src.connect(q.analyser);
        // Retain short natural pauses, discard encoder padding between requests.
        const first = clip.env.findIndex((v) => v >= 0.055);
        let last = clip.env.length - 1;
        while (last > first && clip.env[last] < 0.055) last--;
        clip.offset = Math.max(0, (first - 1) / 60);
        const duration =
          first < 0 ? src.buffer.duration : Math.min(src.buffer.duration, (last + 5) / 60) - clip.offset;
        clip.start = Math.max(ac.currentTime, q.end);
        clip.end = q.end = clip.start + duration;
        q.clips.push(clip);
        src.onended = () => {
          q.clips = q.clips.filter((c) => c !== clip);
          if (!q.clips.length && q.complete) finish();
        };
        src.start(clip.start, clip.offset, duration);
      }
      q.complete = true;
      if (!q.clips.length) finish();
    } catch {
      if (session !== q) return;
      q.abort.abort();
      const rest = stripEmotionTags(chunks.slice(index).join(' '));
      const fallback = () => {
        if (session !== q) return;
        if (!window.speechSynthesis || !rest) return finish();
        const u = (q.utterance = new SpeechSynthesisUtterance(rest));
        u.rate = 1 + parseInt(rate, 10) / 100;
        u.onstart = () => sayCaption(rest);
        u.onboundary = (e) => pulseBrowserWord(rest.slice(e.charIndex).split(/\s/)[0]);
        u.onerror = u.onend = finish;
        speechSynthesis.speak(u);
      };
      if (q.clips.length) q.clips.at(-1).src.onended = fallback;
      else fallback();
    }
  }
  function pulseBrowserWord(word) {
    browserUntil = performance.now() + 150;
    browserWord = /^[bmp]/i.test(word)
      ? 'closed'
      : /^[fv]/i.test(word)
        ? 'fv'
        : /[ou]/i.test(word)
          ? 'oo'
          : /[ei]/i.test(word)
            ? 'ee'
            : 'aa';
  }
  function sayCaption(text, emo = detectEmotion(text), ms = 5000) {
    captionMood = emo;
    captionUntil = performance.now() + ms;
    onCaption?.(stripEmotionTags(text), ms);
  }
  const bands = [0, 0, 0];
  function sample(q, clip) {
    const { analyser, wave, bins } = q;
    analyser.getFloatTimeDomainData(wave);
    analyser.getByteFrequencyData(bins);
    let power = 0;
    for (const v of wave) power += v * v;
    let start = 1;
    for (let i = 0; i < 3; i++) {
      const end = Math.min(512, Math.ceil(([320, 2200, 8500][i] * 1024) / ac.sampleRate));
      let sum = 0;
      for (let j = start; j < end; j++) sum += bins[j];
      bands[i] = sum / Math.max(1, end - start) / 255;
      start = end;
    }
    const time = ac.currentTime - clip.start + clip.offset;
    const rms = clip.env[Math.floor(time * clip.fps)] || 0;
    const hit = (track) => track?.find((v) => v.t <= time * 1000 && time * 1000 < v.t + v.d);
    const energy = rms < 0.055 ? 0 : clamp(0.65 * rms + 2 * Math.sqrt(power / wave.length));
    const vis = hit(clip.payload.visemes)?.v ?? (bands[2] > 0.32 ? 'fv' : bands[0] > bands[1] ? 'oo' : 'mid');
    if (!clip.captioned) {
      clip.captioned = true;
      onCaption?.(clip.payload.text, 0);
    }
    return { energy, vis: energy ? vis : 'closed', emo: hit(clip.payload.emotions)?.emo };
  }

  let tx = 0,
    ty = 0,
    x = 0,
    y = 0,
    vx = 0,
    vy = 0;
  function attachParallax(host) {
    function move(e) {
      if (e.pointerType === 'touch') return;
      const r = frame.getBoundingClientRect();
      tx = clamp((e.clientX - r.left) / r.width) * 2 - 1;
      ty = clamp((e.clientY - r.top) / r.height) * 2 - 1;
    }
    function reset() {
      tx = ty = 0;
    }
    host.addEventListener('pointermove', move);
    host.addEventListener('pointerleave', reset);
    return () => {
      host.removeEventListener('pointermove', move);
      host.removeEventListener('pointerleave', reset);
    };
  }
  let prev = 0,
    blinkAt = performance.now() + 2200,
    double = false,
    nextLook = 0;
  let vis = 'closed',
    lastVis = vis,
    changed = 0,
    jaw = 0,
    nod = 0,
    level = 0,
    lean = 0,
    tilt = 0;
  const weights = { warm: 0, focused: 0, think: 0, excited: 0 };
  const reduced = matchMedia('(prefers-reduced-motion: reduce)');
  function tick(now) {
    if (!enabled) return;
    raf = requestAnimationFrame(tick);
    if (!images.idle.ready || !root.getClientRects().length) return;
    const dt = Math.min(0.033, (now - prev) / 1000),
      t = now / 1000;
    prev = now;
    vx += ((tx - x) * 118 - vx * 19) * dt;
    vy += ((ty - y) * 118 - vy * 19) * dt;
    x += vx * dt;
    y += vy * dt;
    const clip = session?.clips.find((c) => ac.currentTime >= c.start && ac.currentTime < c.end);
    if (!clip) bands.fill(0);
    const voice = clip ? sample(session, clip) : { energy: 0, vis: now < browserUntil ? browserWord : 'closed' };
    const energy = state === 'listening' ? mic : voice.energy;
    nod += (Math.max(0, voice.energy - level) * 11 - nod) * dt * 12;
    level += (energy - level) * dt * 14;
    lean += ((state === 'listening' ? 0.7 + mic : 0) - lean) * dt * 7;
    if (now > nextLook + 1650) nextLook = now + 7000 + Math.random() * 12000;
    const mood =
      voice.emo ||
      (state === 'thinking'
        ? 'think'
        : state === 'listening'
          ? 'warm'
          : now < captionUntil
            ? captionMood
            : now > nextLook
              ? 'think'
              : 'idle');
    if (emotion !== mood) {
      emotion = mood;
      onEmotion?.(mood);
    }
    const age = now - blinkAt;
    const blink = state === 'dreaming' ? 1 : age < 55 ? ease(age / 55) : 1 - ease((age - 55) / 95);
    if (age > 150) {
      double = !double && Math.random() < 0.17;
      blinkAt = now + (double ? 120 : 2400 + Math.random() * 3500);
    }
    ctx.clearRect(0, 0, 512, 512);
    ctx.drawImage(images.idle.img, 0, 0);
    for (const key in weights) {
      weights[key] = clamp(weights[key] + (key === mood ? 1 : -1) * dt * 4.8);
      if (weights[key] && images[key].ready) {
        ctx.globalAlpha = ease(weights[key]);
        ctx.drawImage(images[key].img, 0, 0);
      }
    }
    if (blink && images.blink.ready) {
      ctx.globalAlpha = blink;
      ctx.drawImage(images.blink.img, 0, 0);
    }
    const eye = eyes[id];
    ctx.globalAlpha = (1 - blink) * (0.48 + 0.13 * Math.sin(t * 3));
    ctx.fillStyle = '#fff';
    for (const cx of [eye[0], eye[1]]) {
      ctx.beginPath();
      ctx.arc(cx - 2 + x, eye[2] - 3 + y, 1.6, 0, Math.PI * 2);
      ctx.fill();
    }
    ctx.globalAlpha = 1;
    const p = DEFAULT_PATCHES[id];
    if (vis !== voice.vis) {
      lastVis = vis;
      vis = voice.vis;
      changed = now;
    }
    const blend = ease((now - changed) / 28);
    if (images.m_closed.ready && images['m_' + vis]?.ready) {
      lips.clearRect(0, 0, p.w, p.h);
      const old = images['m_' + lastVis];
      if (blend < 1 && old?.ready && vis !== 'closed') lips.drawImage(old.img, 0, 0);
      lips.globalAlpha = vis === 'closed' ? 1 : blend;
      lips.drawImage(images['m_' + vis].img, 0, 0);
      lips.globalAlpha = 1;
      lips.globalCompositeOperation = 'destination-in';
      lips.drawImage(mask, 0, 0);
      lips.globalCompositeOperation = 'source-over';
      ctx.drawImage(patch, p.x, p.y);
    }
    const open = { closed: 0, fv: 0.15, mid: 0.54, ee: 0.32, oo: 0.66, aa: 1 }[vis] || 0;
    jaw += (open * (0.5 + voice.energy) - jaw) * dt * 28;
    tilt += (weights.think * 0.043 - weights.warm * 0.023 - tilt) * dt * 5;
    const still = reduced.matches,
      breath = still ? 0 : Math.sin(t * 1.47);
    render({
      mouth: [p.x + p.w / 2, p.y + p.h / 2],
      eye,
      rim: RIMS[id] || RIMS.ira,
      pose: still
        ? [0, 0, 0, 0]
        : [x + 0.13 * Math.sin(t * 0.8), y - 0.25 * breath, tilt + 0.009 * Math.sin(t * 0.77), breath],
      motion: [jaw, still ? 0 : nod, still ? 0 : lean, level + bands[2] * 0.4],
    });
    const shimmer = !still && ['thinking', 'dreaming'].includes(state) ? 0.5 + 0.5 * Math.sin(t * 3) : 0;
    root.style.setProperty('--pulse', String(level + 0.05 * breath + 0.2 * shimmer));
    for (let i = 0; i < 3; i++) root.style.setProperty('--band' + i, String(bands[i]));
  }
  function setActive(on) {
    enabled = on;
    cancelAnimationFrame(raf);
    if (on) raf = requestAnimationFrame(tick);
    else stopAudio();
  }
  setActive(true);
  return {
    el: root,
    setAvatar,
    getAvatar: () => id,
    setActive,
    unlock,
    stopAudio,
    stream,
    attachParallax,
    setState(next) {
      root.dataset.state = state = next || 'idle';
    },
    getState: () => state,
    setMicLevel(v) {
      mic = clamp(v);
    },
    sayCaption,
    async playSyncPayload(payload, done) {
      if (!payload?.audio_b64) return false;
      await stream(payload.text || 'Audio', () => payload, '+0%', done);
      return true;
    },
    startBrowserSpeech: sayCaption,
    pulseBrowserWord,
    clearBrowserSpeech() {
      browserUntil = 0;
    },
    destroy() {
      setActive(false);
      for (const event of ['pointerdown', 'keydown']) window.removeEventListener(event, unlock);
      ac?.close();
    },
  };
}
