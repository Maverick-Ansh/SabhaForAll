// Ira face rig. Each companion is a set of painted 512x512 frames (idle, four expressions, blink).
// One WebGL2 pass blends those frames region by region and drives a continuous face rig on top:
// the real lips part along the measured lip seam (no pasted mouth sprites, so no white flashes),
// the jaw drops, brows lift and knit, lids squint, eyes look around, cheeks blush.
// Every channel runs through a critically damped spring, so speech and moods stay smooth at any
// frame rate. Speech timing comes from the audio clock as it is actually heard.
// Which mood is shown, and when, is decided by the emotion director (ira_director.js) so a
// companion stays in character through a whole reply.

import { createDirector } from './ira_director.js';
import { createGestures, createNotePad, GESTURE_MOODS } from './ira_body.js';
import { createArm, armPose, stressTimes, createCross, crossPose } from './ira_arm.js';

export const AVATAR_LIST = [
  {
    id: 'ira',
    name: 'Ira',
    role: 'Chief of Staff',
    voice: 'en-US-AvaMultilingualNeural',
    intro: '[warm] Hey! I am Ira. [excited] Ready to organize your day, run your agents, [playful] and keep them all in line!',
  },
  {
    id: 'aria',
    name: 'Aria',
    role: 'Warm Confidante',
    voice: 'en-US-EmmaMultilingualNeural',
    intro:
      '[warm] Hey there, I am Aria! [curious] Tell me what is on your mind, [happy] and let us turn it into a plan!',
  },
  {
    id: 'diya',
    name: 'Diya',
    role: 'Desi Executive',
    voice: 'en-IN-NeerjaExpressiveNeural',
    intro: '[warm] Namaste! I am Diya. [excited] Drop your whole list of tasks [proud] and watch how fast we get it done!',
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
      '[excited] Yo! Sora reporting in! [focused] Let us tear through some code, scout the web, [playful] and ship fast!',
  },
  {
    id: 'maya',
    name: 'Maya',
    role: 'Life Concierge',
    voice: 'en-US-JennyNeural',
    intro: '[happy] Hi, I am Maya! [warm] Tell me what your day needs, [excited] and I will line up every errand and plan.',
  },
  {
    id: 'zara',
    name: 'Zara',
    role: 'Research Partner',
    voice: 'en-GB-LibbyNeural',
    intro:
      '[playful] Zara here. [curious] Hand me a paper or a big question, [focused] and I will dig until we have the answer.',
  },
  {
    id: 'meera',
    name: 'Meera',
    role: 'Operations Chief',
    voice: 'en-US-MichelleNeural',
    intro:
      '[warm] Good to meet you, I am Meera. [focused] Point me at your agents and machines, [proud] and I will keep everything running.',
  },
  {
    id: 'elena',
    name: 'Elena',
    role: 'Focus Coach',
    voice: 'en-AU-NatashaNeural',
    intro: '[warm] Hey, Elena here. [focused] Let us set your priorities, [happy] and I will keep you on track all week.',
  },
  {
    id: 'tara',
    name: 'Tara',
    role: 'Deal Closer',
    voice: 'en-IE-EmilyNeural',
    intro:
      '[excited] Hiya, I am Tara! [think] Give me anything to shop, compare, or book, [playful] and I will find you the best deal.',
  },
];

// Face geometry in 512-px frame space, measured on each idle frame:
// seam = lip line [left corner, centre, right corner], eyes = iris centres, brows = brow centres,
// chin = depth of the chin below the lip line.
const FACE = {
  ira: { seam: [[231, 160.7], [254.5, 164.4], [278, 160.1]], eyes: [[228.2, 119.8], [282.8, 118.8]], brows: [[223, 92.5], [282, 91]], chin: 29 },
  aria: { seam: [[235, 227.3], [258, 225.2], [281, 215.6]], eyes: [[229.2, 184.5], [276.2, 175.4]], brows: [[223, 166.4], [275, 155.5]], chin: 31 },
  diya: { seam: [[230.5, 231], [259.2, 237.8], [288, 230.8]], eyes: [[228.2, 181], [291.2, 181]], brows: [[221, 150], [295, 150]], chin: 34 },
  chloe: { seam: [[228, 172.9], [251.5, 173.8], [275, 163.3]], eyes: [[222.2, 127.6], [279.2, 122.6]], brows: [[214.2, 103.6], [274, 95.5]], chin: 27 },
  sora: { seam: [[235, 189], [258.5, 190.1], [282, 179.4]], eyes: [[230.2, 145.2], [283.2, 139.2]], brows: [[222, 121.8], [281, 113.5]], chin: 28 },
  // Measured from 203-point face landmarks on each idle frame (scripts/ira_companion_build.py).
  maya: { seam: [[219.3, 189], [248.6, 204.9], [278.2, 198.4]], eyes: [[227.9, 145.6], [284.2, 154.3]], brows: [[225.9, 112.7], [297.1, 125.2]], chin: 36 },
  zara: { seam: [[226.7, 209], [250.4, 216.9], [275.7, 211.4]], eyes: [[226.1, 158.4], [286.1, 161.8]], brows: [[221.3, 119.9], [295, 124]], chin: 26 },
  meera: { seam: [[227.3, 259.7], [263.3, 268], [284, 262.6]], eyes: [[220.8, 196.5], [290.8, 199.5]], brows: [[222.5, 162], [299.3, 167.6]], chin: 37 },
  elena: { seam: [[227.7, 207], [254.6, 212.8], [281.1, 206.8]], eyes: [[225.7, 160.7], [285.7, 159.5]], brows: [[221.6, 128.1], [289.5, 128.8]], chin: 30 },
  tara: { seam: [[235.6, 201.4], [259.1, 207.3], [287.9, 194]], eyes: [[227.4, 154.4], [286.3, 145.6]], brows: [[216.3, 118.4], [280.2, 111.4]], chin: 31 },
};
// Signature rim-light tint per companion (linear RGB for the shader).
const RIMS = {
  ira: [0.66, 0.48, 0.98],
  aria: [0.24, 0.84, 0.94],
  diya: [0.98, 0.72, 0.26],
  chloe: [0.42, 0.64, 0.99],
  sora: [0.92, 0.45, 0.98],
  maya: [0.99, 0.66, 0.62],
  zara: [0.3, 0.86, 0.62],
  meera: [0.98, 0.52, 0.3],
  elena: [0.6, 0.82, 0.86],
  tara: [0.4, 0.66, 1.0],
};

// Moods the companions can act. `frames` blends the painted expression frames; the rest drives the rig:
// smile/smirk move the mouth corners, brow/browL/browR lift brows, inner lifts (+) or knits (-) the inner
// brows, widen/squint shape the lids, gaze is where the eyes rest, roll tilts the head, rest is a mouth
// shape held while silent. `once` names a one-shot gesture played when the mood starts.
const MOODS = {
  idle: { label: 'Calm' },
  warm: { label: 'Warm', frames: { warm: 1 }, smile: 0.2, blush: 0.2, roll: -0.25 },
  happy: { label: 'Happy', frames: { warm: 1 }, smile: 0.55, squint: 0.35, blush: 0.45, brow: 0.2, roll: -0.35, once: 'nod' },
  excited: { label: 'Excited', frames: { excited: 1 }, smile: 0.35, brow: 0.55, widen: 0.2, blush: 0.3, once: 'pop' },
  laugh: { label: 'Laughing', frames: { excited: 1 }, smile: 0.6, squint: 0.55, blush: 0.55, brow: 0.3, once: 'laugh' },
  think: { label: 'Thinking', frames: { think: 1 }, browL: 0.55, browR: 0.1, gaze: [-0.55, -0.7], roll: 0.7 },
  curious: { label: 'Curious', browL: 1.3, browR: 0.15, inner: 0.3, widen: 0.45, smile: 0.12, gaze: [0.45, -0.3], roll: 1.1, lean: 0.4 },
  focused: { label: 'Focused', frames: { focused: 1 }, brow: -0.35, inner: -0.55, squint: 0.2 },
  surprised: { label: 'Surprised', brow: 1, widen: 0.85, rest: { open: 0.34, round: 0.85 }, once: 'jolt' },
  concerned: { label: 'Caring', smile: -0.6, inner: 1.25, brow: 0.05, squint: 0.2, gaze: [0, 0.4], roll: 0.5, chin: -0.25, slow: true },
  sad: { label: 'Sad', smile: -1.05, inner: 1.35, brow: -0.15, squint: 0.4, gaze: [0.1, 0.85], roll: 0.55, chin: -0.7, slow: true },
  playful: { label: 'Playful', frames: { warm: 1 }, smile: 0.3, smirk: 0.7, browL: 0.55, browR: -0.1, roll: -0.65, once: 'wink' },
  proud: { label: 'Proud', frames: { warm: 1 }, smile: 0.35, squint: 0.25, brow: 0.15, chin: 1 },
  shy: { label: 'Shy', smile: 0.4, blush: 1, inner: 0.35, squint: 0.35, gaze: [0.75, 0.7], roll: 0.8, chin: -0.4 },
};
const ALIAS = { calm: 'idle', thinking: 'think', laughing: 'laugh', caring: 'concerned', sorry: 'concerned', wink: 'playful', smile: 'happy', wow: 'surprised' };
export const EMOTIONS = Object.entries(MOODS).map(([id, m]) => ({ id, label: m.label }));
export function normEmotion(tag) {
  const t = String(tag || '').trim().toLowerCase();
  const id = ALIAS[t] || t;
  return MOODS[id] ? id : 'idle';
}
export const emotionLabel = (id) => MOODS[normEmotion(id)].label;

const VALID_AV = new Set(AVATAR_LIST.map((a) => a.id));
const TAG_RE = /\[(warm|excited|think|thinking|focused|idle|calm|happy|curious|laugh|laughing|surprised|sad|concerned|caring|playful|proud|shy)\]/gi;
const FRAMES = ['idle', 'warm', 'focused', 'think', 'excited', 'blink'];
const VIS_KEYS = ['closed', 'fv', 'mid', 'ee', 'oo', 'aa'];
// Mouth shape per viseme: [open, wide, round, teeth, press].
const SHAPES = {
  closed: [0, 0, 0, 0, 1],
  fv: [0.1, 0.12, 0, 1, 0],
  mid: [0.3, 0.1, 0.05, 0.7, 0],
  ee: [0.24, 0.8, 0, 0.9, 0],
  oo: [0.42, 0, 1, 0.1, 0],
  aa: [0.82, 0.18, 0, 0.5, 0],
  rest: [0, 0, 0, 0, 0.12], // a pause: lips meet softly instead of pressing
};
// The backend marks both m/b/p and silences as 'closed'; only short ones are real lip presses.
const shapeOf = (seg) => (seg.v === 'closed' && seg.d > 170 ? SHAPES.rest : SHAPES[seg.v] || SHAPES.mid);

// Shared image cache so avatar switching is instant on second click.
const imgCache = new Map();
function loadImg(src) {
  let entry = imgCache.get(src);
  if (entry) return entry;
  const img = new Image();
  img.decoding = 'async';
  entry = { img, ready: false };
  entry.done = new Promise((resolve) => {
    img.onload = () => {
      entry.ready = true;
      resolve(true);
    };
    img.onerror = () => resolve(false);
  });
  img.src = src;
  imgCache.set(src, entry);
  return entry;
}

export function avatarAsset(avatarId, frame, hd = false) {
  const id = VALID_AV.has(avatarId) ? avatarId : 'ira';
  return `assets/ira/${id}/${hd ? 'hd/' : ''}${frame}.webp`;
}

export function stripEmotionTags(text) {
  return String(text || '')
    .replace(TAG_RE, '')
    .replace(/\s{2,}/g, ' ')
    .trim();
}

// Mirror of sabha/ira_lipsync.detect_sentence_emotion, for text spoken without acting tags.
export function detectEmotion(sentence) {
  const s = String(sentence || '').toLowerCase();
  if (/\b(haha+|hehe+|lol|lmao)\b|😂|🤣/.test(s)) return 'laugh';
  if (/\b(wow|whoa|woah|no way|oh my|seriously\?|really\?!)/.test(s)) return 'surprised';
  if (/\b(sorry|unfortunately|oh no|that sounds (hard|tough|rough)|i understand|take care|get some rest|hang in there)/.test(s))
    return 'concerned';
  if (/\b(just kidding|guess what|wink|tease|sneaky)\b|;\)/.test(s)) return 'playful';
  if (/\b(proud|nailed it|well done|congrats|congratulations|you did it)/.test(s)) return 'proud';
  if (
    /[!]|awesome|great|yay|let'?s go|amazing|love|excited|perfect|done|ship|ready|nice|sweet|crush|chillin|fantastic|boom|yo!/.test(
      s,
    )
  )
    return 'excited';
  if (/[?]|hmm|wonder|maybe|let me|check|compare|option|scout|find|search|what if|curious|peek/.test(s)) return 'think';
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

// Loudness envelope at 100 fps straight from the decoded PCM, lightly smoothed and normalised to the
// clip's own peak so quiet and loud voices open the mouth equally.
function buildRmsEnvelope(audioBuffer, fps = 100) {
  const ch = audioBuffer.getChannelData(0);
  const step = Math.max(1, Math.floor(audioBuffer.sampleRate / fps));
  const n = Math.ceil(ch.length / step);
  const raw = new Float32Array(n);
  let peak = 0.08;
  for (let i = 0; i < n; i++) {
    const start = i * step;
    const end = Math.min(ch.length, start + step);
    let sum = 0;
    for (let j = start; j < end; j++) sum += ch[j] * ch[j];
    raw[i] = Math.sqrt(sum / Math.max(1, end - start));
    if (raw[i] > peak) peak = raw[i];
  }
  const env = new Float32Array(n);
  const scale = 1 / Math.max(0.09, peak * 0.85);
  for (let i = 0; i < n; i++) {
    const v = 0.25 * raw[Math.max(0, i - 1)] + 0.5 * raw[i] + 0.25 * raw[Math.min(n - 1, i + 1)];
    env[i] = Math.min(1, v * scale);
  }
  return { env, fps };
}

function base64ToArrayBuffer(b64) {
  const bin = atob(b64);
  const bytes = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
  return bytes.buffer;
}

// Compact circular avatar (top nav tab, mobile tab bar, chat bubbles).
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

const clamp = (x, lo = 0, hi = 1) => Math.max(lo, Math.min(hi, x));
const ease = (x) => clamp(x) ** 2 * (3 - 2 * clamp(x));
const smooth = (a, b, x) => ease((x - a) / (b - a));
const lerp = (a, b, t) => a + (b - a) * t;
// Critically damped spring, integrated implicitly: stable for any frame time, never overshoots.
const spring = () => ({ x: 0, v: 0 });
function follow(s, target, omega, dt) {
  const f = 1 + 2 * dt * omega,
    hoo = dt * omega * omega,
    hhoo = dt * hoo,
    inv = 1 / (f + hhoo);
  const x = (f * s.x + dt * s.v + hhoo * target) * inv;
  s.v = (s.v + hoo * (target - s.x)) * inv;
  s.x = x;
  return x;
}

// Per-companion rig constants derived from FACE.
function faceRig(id) {
  const f = FACE[id] || FACE.ira;
  const [[lx, ly], [cx, cy], [rx, ry]] = f.seam;
  // Parabola through the three seam points, centred on the seam centre: y = cy + b*dx + a*dx^2.
  const dl = lx - cx,
    dr = rx - cx;
  const a = ((ry - cy) / dr - (ly - cy) / dl) / (dr - dl);
  const b = (ly - cy) / dl - a * dl;
  const hw = (rx - lx) / 2;
  const eyeDist = Math.hypot(f.eyes[1][0] - f.eyes[0][0], f.eyes[1][1] - f.eyes[0][1]);
  const scale = 0.5 * (eyeDist / 56 + hw / 23.5);
  return {
    seam: [cx, cy, b, a],
    geo: [hw, f.chin, 0, 0],
    eyeL: [...f.eyes[0], ...f.brows[0]],
    eyeR: [...f.eyes[1], ...f.brows[1]],
    scale,
    rim: RIMS[id] || RIMS.ira,
  };
}

const VERT = 'void main(){gl_Position=vec4(gl_VertexID==1?3.:-1.,gl_VertexID==2?3.:-1.,0.,1.);}';
const FRAG = `
precision highp float;
precision highp sampler2DArray;
uniform sampler2DArray frames;   // 0 idle, 1 warm, 2 focused, 3 think, 4 excited, 5 blink
uniform sampler2D mouthMask;     // r: where any expression frame paints its own mouth; g: the eyes a blink covers (measured on upload)
uniform float px;               // frame-space units per device pixel
uniform vec4 pose;               // look x, look y, roll, breath
uniform vec4 motion;             // nod px, lean, glow, face scale
uniform vec4 emo;                // expression frame weights (sum <= 1)
uniform float own;               // how much the expression frames keep their own mouth (0 while talking)
uniform vec2 lids;               // eyelid closure, left and right
uniform vec4 seam;               // lip line: centre x, centre y, slope, curvature
uniform vec4 geo;                // mouth half width, chin depth
uniform vec4 shape;              // open, wide, round, teeth
uniform vec4 mood;               // smile, smirk, press, unused
uniform vec4 eyeL, eyeR;         // iris xy, brow xy
uniform vec4 brow;               // lift left, lift right, inner (+ lifts, - knits)
uniform vec4 eyeFx;              // widen, squint, gaze x, gaze y
uniform vec4 fx;                 // blush
uniform vec3 rim;
uniform sampler2DArray poses;    // body art below the chin (body/v1): 0 explain, 1 write, 2-4 the arm rig
uniform vec2 poseW;              // how much of each pose shows
uniform vec4 armA;               // jointed arm (layers 2 plate, 3 forearm, 4 hand): elbow now xy, elbow as painted xy
uniform vec4 armB;               // forearm direction as painted xy, its turn (rad), painted length / length now
uniform vec4 armC;               // wrist now xy, wrist as painted xy
uniform vec4 armD;               // hand direction as painted xy, its turn (rad), 1 / its foreshortening
uniform vec4 armE;               // rig on, lean into the gesture (0..1), shoulder xy
uniform vec4 armF;               // the body's bottom fade, put back once on the composite (fadeAt): y0, c1, c2, c3
uniform vec4 crossA;             // crossed forearms (layers 5 front, 6 rear, 7 the plate's own hanging forearms): front elbow xy, front direction xy
uniform vec4 crossB;             // front turn (rad), front stretch, rear turn, rear stretch
uniform vec4 crossC;             // rear elbow now xy, rear elbow as painted xy
uniform vec4 crossD;             // rear direction xy, the rear upper arm's turn now (rad), crossed rig on
uniform vec4 crossE;             // shoulder xy, inner edge x of the upper-arm turn, the width it fades out over
uniform vec2 crossF;             // front and rear progress, 0 crossed .. 1 hanging
out vec4 color;

float bell(vec2 q) { return exp(-dot(q, q)); }
float seamAt(float dx) { return seam.y + seam.z * dx + seam.w * dx * dx; }
vec4 layer(vec2 uv, float i) { return texture(frames, vec3(uv, i)); }
// The jointed arm. Each layer is a 512 frame; a point on the stage samples the forearm turned back about
// the elbow and un-stretched along itself (never behind the elbow, so its round end turns into itself),
// and the hand turned back about the wrist and un-foreshortened along its length.
mat2 rot2(float a) { float c = cos(a), s = sin(a); return mat2(c, s, -s, c); }
vec2 foreAt(vec2 P) {
  vec2 d = rot2(-armB.z) * (P - armA.xy);
  vec2 f = armB.xy, n = vec2(-f.y, f.x);
  float t = dot(d, f);
  return armA.zw + (t > 0. ? t * armB.w : t) * f + dot(d, n) * n;
}
vec2 handAt(vec2 P) {
  vec2 d = rot2(-armD.z) * (P - armC.xy);
  vec2 u = armD.xy, v = vec2(-u.y, u.x);
  return armC.zw + dot(d, u) * armD.w * u + dot(d, v) * v;
}
// The rig's layers are opaque; the frame's own bottom fade (rig.json "fade") is applied once to what they
// make together, so no layer shows through another where it fades.
float fadeAt(float y) {
  if (armF.x >= 512.) return 1.; // no fade (and no division by zero)
  float t = clamp((y - armF.x) / (512. - armF.x), 0., 1.);
  return clamp(1. + t * (armF.y + t * (armF.z + t * armF.w)), 0., 1.);
}
// The body leans into the gesture: 2 px toward it, the shoulder up 3, the elbow out 4 (armPose moves the
// elbow joint by the same amount).
vec2 leanAt(vec2 P) {
  if (armE.y < 0.001) return P;
  vec2 dd = vec2(-2., 0.) + vec2(0., -3.) * bell((P - armE.zw) / vec2(30., 26.)) + vec2(-4., 0.) * bell((P - armA.zw) / vec2(26., 40.));
  return P - dd * armE.y;
}
// Crossed arms: the plate's upper arm on the rear side turned about the shoulder (out to the crossed
// elbow while crossed, back in as that arm drops), and each crossed forearm turned about its elbow and
// lengthened as it hangs.
vec2 bendAt(vec2 P) {
  if (crossD.w < 0.5 || abs(crossD.z) < 1e-5) return P;
  vec2 S = crossE.xy;
  float w = smoothstep(0., 1., clamp((P.y - S.y - 40.) / 140., 0., 1.)) * clamp((crossE.z - P.x) / crossE.w, 0., 1.);
  return S + rot2(crossD.z * w) * (P - S);
}
vec2 crossAt(vec2 P, vec2 E, vec2 E0, vec2 f, float turn, float stretch) {
  vec2 d = rot2(-turn) * (P - E);
  vec2 n = vec2(-f.y, f.x);
  float t = dot(d, f);
  return E0 + (t > 0. ? t / stretch : t) * f + dot(d, n) * n;
}
// Plate, the presenting hand, its forearm over it (the cuff covers the wrist), then the crossed forearms,
// rear then front. Premultiplied. lod < 0: the colour (mip chosen by the GPU); lod >= 0: the coarse
// silhouette the rim light follows.
vec4 armLayer(vec2 uv, float i, float lod) { return lod < 0. ? texture(poses, vec3(uv, i)) : textureLod(poses, vec3(uv, i), lod); }
vec4 armBody(vec2 P, float lod) {
  vec2 pp = bendAt(leanAt(P));
  vec4 b = armLayer(pp / 512., 2., lod);
  float open = 1.;
  if (crossD.w > 0.5) {
    // the plate's own hanging forearms show only once each arm is down
    float hr = armLayer(pp / 512., 7., lod).r, hf = armLayer(P / 512., 7., lod).g;
    b *= clamp(1. - hr * (1. - crossF.y) - hf * (1. - crossF.x), 0., 1.);
    open = smoothstep(0.92, 1., min(crossF.x, crossF.y));
  }
  if (open > 0.001) {
    vec4 h = armLayer(handAt(P) / 512., 4., lod) * open;
    if (lod < 0. && h.a > 0.001) {
      // the cuff's soft shadow on the hand where it comes out of the sleeve: the forearm moved 4 px down
      // the hand, blurred (Astra: 3-5 px at 12-18 %)
      vec2 dir = normalize(armC.xy - armA.xy + vec2(1e-4, 0.));
      h.rgb *= 1. - 0.15 * armLayer(foreAt(P - 4. * dir) / 512., 3., 1.7).a;
    }
    b = h + b * (1. - h.a);
    vec4 f = armLayer(foreAt(P) / 512., 3., lod) * open;
    b = f + b * (1. - f.a);
  }
  if (crossD.w > 0.5) {
    vec4 r = armLayer(crossAt(P, crossC.xy, crossC.zw, crossD.xy, crossB.z, crossB.w) / 512., 6., lod) * (1. - smoothstep(0.97, 1., crossF.y));
    b = r + b * (1. - r.a);
    vec4 f = armLayer(crossAt(P, crossA.xy, crossA.xy, crossA.zw, crossB.x, crossB.y) / 512., 5., lod) * (1. - smoothstep(0.97, 1., crossF.x));
    b = f + b * (1. - f.a);
  }
  return b * fadeAt(P.y);
}
float armAlpha(vec2 P) { return armBody(P, 1.6).a; }

// The soft silhouette the rim light follows: her resting body, or the pose she is in.
float silhouette(vec2 uv, float bodyK) {
  float a = textureLod(frames, vec3(uv, 0.), 1.6).a;
  if (armE.x > 0.5) return bodyK < 0.001 ? a : mix(a, armAlpha(uv * 512.), bodyK); // above the chin the arm never shows
  if (poseW.x > 0.001) a = mix(a, textureLod(poses, vec3(uv, 0.), 1.6).a, poseW.x * bodyK);
  if (poseW.y > 0.001) a = mix(a, textureLod(poses, vec3(uv, 1.), 1.6).a, poseW.y * bodyK);
  return a;
}

vec2 eyeRig(vec2 q, vec4 e, float side, float lift, float lid) {
  float s = motion.w;
  q.y += lift * 3.2 * s * bell((q - e.zw) / (vec2(13., 8.) * s));
  vec2 inner = e.zw + vec2(-side * 9., 1.) * s;
  q.y += brow.z * 3.4 * s * bell((q - inner) / (vec2(8., 7.) * s));
  vec2 d = (q - e.xy) / s;
  float w = bell(d / vec2(12., 9.));
  float pivot = e.y + 3.5 * s;
  // Squint and widen shape the open eye; closing it is lidWipe's job (a squashed open eye under a
  // fading closed one showed both at once).
  float squash = 0.18 * eyeFx.y - 0.10 * eyeFx.x;
  q.y = pivot + (q.y - pivot) * (1. + squash * w);
  q.x = e.x + (q.x - e.x) * (1. - 0.05 * eyeFx.x * w);
  q -= eyeFx.zw * 2.2 * s * bell(d / vec2(6.5, 5.5));
  return q;
}

// An eyelid sliding down: above its edge the painted closed-eye frame, below it the open eye, so
// every pixel shows one frame and a half-closed eye never shows two. Tightened to visible eye height
// so blinks and winks snap crisply with zero sluggish mid-lid lag.
vec2 lidWipe(vec2 q, vec4 e, float lid) {
  if (lid < 0.004) return vec2(0.);
  float s = motion.w;
  vec2 d = (q - e.xy) / s;
  float win = texture(mouthMask, q / 512.).g * smoothstep(1., 0.85, length(d / vec2(34., 26.)));
  float l = lid * lid * (3. - 2. * lid);
  float u = d.x / 20.;
  float yl = mix(-10., 16., l) + mix(4., -6., smoothstep(0.1, 0.5, l)) * u * u;
  float on = smoothstep(0., 0.08, lid);
  float cover = win * on * smoothstep(yl + 1.1, yl - 1.1, d.y);
  float below = d.y - yl;
  float edge = 0.34 * exp(-below * below / 1.) + 0.14 * exp(-below * below / 5.) * step(0., below);
  float lash = smoothstep(0.85, 1., win) * (1. - smoothstep(0.72, 0.95, abs(u))) * on * edge * (1. - smoothstep(0.35, 0.55, lid));
  return vec2(cover, lash);
}

void main() {
  vec2 o = vec2(gl_FragCoord.x * px, 512. - gl_FragCoord.y * px);
  float s = motion.w;
  vec2 mouth = seam.xy;

  // Head and body pose: subtle breathing and gentle nod/tilt only (no radial face expansion or neck shear).
  vec2 p = o;
  vec2 d = p - mouth;
  float head = 1. - smoothstep(26. * s, 129. * s, d.y);
  vec2 pivot = d - vec2(0., 65. * s);
  vec2 shift = pose.xy * vec2(0., 3.) + vec2(0., clamp(motion.x, -2.5, 2.5));
  shift += pose.z * vec2(-pivot.y, pivot.x);
  p -= mix(vec2(0., -pose.w * 2.2), shift, head);

  // Mouth corners lift for a smile (one side more for a smirk) and drop for a frown.
  vec2 q = p;
  float hw = geo.x;
  float dx = q.x - mouth.x;
  float v0 = q.y - seamAt(dx);
  float side = dx / hw;
  float corner = min(side * side, 1.3) * exp(-pow(max(abs(side) - 1., 0.) * 1.6, 2.));
  // The art is painted smiling, so a frown has to travel further than a smile to read.
  float lift = mood.x * (mood.x < 0. ? 5.2 : 3.) + mood.y * 3. * clamp(side, -1., 1.);
  q.y += lift * s * corner * exp(-pow(v0 / (9. * s), 2.));
  // Lips stretch wide for ee and pucker in for oo.
  float k = 0.11 * shape.y - 0.32 * shape.z;
  q.x = mouth.x + dx / (1. + k * bell(vec2(dx / (1.5 * hw), v0 / (11. * s))));
  dx = q.x - mouth.x;
  float sy = seamAt(dx);
  float v = q.y - sy;

  // The lips part along the seam: upper lip rises a little, lower lip and jaw drop more.
  float hp = hw * (1. - 0.4 * shape.z);
  float tt = dx / hp;
  float prof = pow(max(0., 1. - tt * tt), mix(0.8, 0.45, shape.z));
  float reach = shape.x * hw * 0.56;
  float gap = reach * prof;
  float gUp = gap * 0.3, gDn = gap * 0.7;
  float edge;
  if (v < 0.) {
    float h = -v, hs = max(h - gUp, 0.);
    for (int i = 0; i < 4; i++) hs = max(h - gUp * (1. - smoothstep(0., 9.5 * s, hs)), 0.);
    q.y = sy - hs;
    edge = gUp - h;
  } else {
    float lipT = 14. * s, chin = geo.y;
    // The jaw drop stays on the chin: flat across it, gone by 1.6 mouth half-widths, and it ends at the
    // chin's edge. A wide falloff slid the cheeks and the jawline up to the ears down with every vowel, so
    // the whole face looked to swell while she talked.
    float jaw = reach * 0.6 * exp(-pow(dx / (1.2 * hw), 4.));
    float ds = max(v - gDn, 0.);
    for (int i = 0; i < 6; i++) {
      float D = mix(gDn, jaw, smoothstep(0., lipT, ds)) * mix(1., 0.5, smoothstep(lipT, chin, ds))
              * (1. - smoothstep(chin - 2. * s, chin + 6. * s, ds));
      ds = mix(ds, max(v - D, 0.), 0.7);
    }
    q.y = sy + ds;
    edge = gDn - v;
  }
  // Lips press thin on m, b, p and push out fuller on oo.
  float lv = q.y - sy;
  q.y = sy + lv * (1. + (mood.z * 0.28 - shape.z * 0.16) * exp(-pow(lv / (5. * s), 2.)) * exp(-side * side));

  q = eyeRig(q, eyeL, -1., brow.x, lids.x);
  q = eyeRig(q, eyeR, 1., brow.y, lids.y);

  // Expression frames own the whole face, except the mouth while she talks: that stays the rigged
  // neutral mouth, so a painted grin never fights the lip sync. The mask is measured from the art
  // (every pixel any expression frame repaints around the mouth), so a wide open grin is covered
  // to its last tooth and never shows as a second lip or a broad mouth.
  vec2 uv = q / 512.;
  float m = max(smoothstep(1., 0.55, length(vec2(dx / (hw * 1.75), (v - 2. * s) / (16. * s)))), texture(mouthMask, uv).r);
  vec4 w = emo * mix(1., own, m);
  vec4 c = layer(uv, 0.) * (1. - w.x - w.y - w.z - w.w);
  if (w.x > 0.002) c += layer(uv, 1.) * w.x;
  if (w.y > 0.002) c += layer(uv, 2.) * w.y;
  if (w.z > 0.002) c += layer(uv, 3.) * w.z;
  if (w.w > 0.002) c += layer(uv, 4.) * w.w;
  vec2 wl = lidWipe(q, eyeL, lids.x), wr = lidWipe(q, eyeR, lids.y);
  float b = max(wl.x, wr.x);
  if (b > 0.002) c = mix(c, layer(uv, 5.), b);
  float lash = max(wl.y, wr.y);
  if (lash > 0.002) c.rgb *= 1. - lash;

  if (fx.x > 0.002) {
    float bw = bell((q - eyeL.xy - vec2(-3., 21.) * s) / (vec2(13., 8.) * s))
             + bell((q - eyeR.xy - vec2(3., 21.) * s) / (vec2(13., 8.) * s));
    c.rgb = mix(c.rgb, c.rgb * vec3(1., 0.72, 0.75) + vec3(0.07, 0., 0.02) * c.a, fx.x * 0.75 * bw);
  }

  // Inside the mouth: warm dark cavity, low recessed tongue, softly shaded upper teeth (only when painted mouth is handed off).
  float rigOpen = (1. - own);
  if (gap > 0.08 && rigOpen > 0.05) {
    c.rgb *= 1. - 0.12 * exp(-pow(max(-edge, 0.) / (1.2 * s), 2.)) * min(gap / 3., 1.) * rigOpen;
    if (edge > -1.2 * px) {
      float kk = clamp((v + gUp) / gap, 0., 1.);
      float at = abs(tt);
      float open = smoothstep(0.9, 3.4, gap / s);
      vec3 cav = mix(vec3(0.38, 0.13, 0.14), vec3(0.18, 0.05, 0.07), (1. - at * at) * open) * (0.68 + 0.32 * kk);
      // Keep tongue low inside the bottom half of the cavity so it never pops into the upper teeth
      vec2 tq = vec2(dx / (hp * 0.52), (v - gDn * 1.15) / (gap * 0.32 + 0.01));
      cav = mix(cav, vec3(0.66, 0.30, 0.33) * (0.8 + 0.2 * kk), smoothstep(0.45, 0.78, shape.x) * smoothstep(1., 0.65, length(tq)) * 0.75 * smoothstep(0.45, 0.75, kk));
      float th = min(gap * 0.36, 2.3 * s) * shape.w * (1. - smoothstep(0.32, 0.62, at));
      vec3 enamel = vec3(0.88, 0.85, 0.81) * (0.76 + 0.24 * (1. - at * at)) * mix(0.82, 1., smoothstep(0., th * 0.7 + 0.01, v + gUp));
      cav = mix(cav, enamel, smoothstep(-0.7 * px, 0.7 * px, th - (v + gUp)) * step(0.12, th) * smoothstep(1.3, 3.0, gap / s));
      c.rgb = mix(c.rgb, cav * c.a, smoothstep(-0.7 * px, 0.7 * px, edge) * rigOpen);
    }
  }

  // Body pose: below the chin the posed body replaces the resting one. The pose frames are the idle
  // frame repainted from just under the chin down (identical above it), and they are sampled through
  // the same warp, so the neck moves with the head and there is no seam.
  float bodyK = 0.;
  if (armE.x > 0.5) {
    // a companion with a jointed arm: her body below the chin is the plate with the arm on it, always,
    // so the arm hangs, rises and lowers with nothing cross-fading
    bodyK = smoothstep(geo.y + 4. * s, geo.y + 16. * s, d.y);
    c = mix(c, armBody(uv * 512., -1.), bodyK);
  } else if (poseW.x + poseW.y > 0.001) {
    bodyK = smoothstep(geo.y + 4. * s, geo.y + 16. * s, d.y);
    if (poseW.x > 0.001) c = mix(c, texture(poses, vec3(uv, 0.)), poseW.x * bodyK);
    if (poseW.y > 0.001) c = mix(c, texture(poses, vec3(uv, 1.)), poseW.y * bodyK);
  }

  // Rim light from a softened silhouette (a coarse mip level), so wisps of hair glow as one smooth
  // edge instead of sparkling pixel by pixel; it also lifts dark hair off a dark stage.
  float off = pose.x > 0. ? -0.006 : 0.006;
  float a0 = silhouette(uv, bodyK);
  float rimA = max(0., a0 - silhouette(uv + vec2(off, 0.), bodyK)) * c.a;
  float rimB = max(0., a0 - silhouette(uv + vec2(-off * 0.8, -0.006), bodyK)) * c.a;
  // A cool light with a hint of the companion's colour, kept soft: a saturated, strong rim drew a
  // magenta line round black hair and a dark jacket that read as a cutout fringe.
  vec3 rc = mix(rim, vec3(0.85, 0.9, 1.), 0.45);
  c.rgb += rimA * rc * (0.2 + motion.z * 0.32 + abs(pose.x) * 0.2);
  c.rgb += rimB * mix(rc, vec3(0.9, 0.93, 1.), 0.4) * (0.16 + motion.z * 0.18);
  color = c * (1. - smoothstep(425., 512., o.y));
}`;

// Separable box blur and box max (dilation) over a W x H float map, radius r.
function boxPass(src, W, H, r, max) {
  const tmp = new Float32Array(W * H),
    out = new Float32Array(W * H);
  for (const [a, b, n, m, stride, step] of [
    [src, tmp, W, H, 1, W],
    [tmp, out, H, W, W, 1],
  ])
    for (let line = 0; line < m; line++)
      for (let i = 0; i < n; i++) {
        let v = 0;
        for (let k = Math.max(0, i - r); k <= Math.min(n - 1, i + r); k++) {
          const x = a[line * step + k * stride];
          v = max ? Math.max(v, x) : v + x;
        }
        b[line * step + i * stride] = max ? v : v / (Math.min(n - 1, i + r) - Math.max(0, i - r) + 1);
      }
  return out;
}

// Where any expression frame repaints the mouth: each frame against idle, in a window around the
// lips (never the eyes or cheeks), cleaned of compression noise, grown 4 px and softened. Measured
// once per companion, so every face is covered exactly, whatever grin its artist painted.
function mouthMaskData(px, r) {
  const N = 512,
    out = new Uint8Array(N * N);
  const [cx, cy] = r.seam,
    [hw, chin] = r.geo,
    s = r.scale;
  const up = 18 * s,
    down = chin + 18 * s,
    side = 2.7 * hw;
  const x0 = Math.max(0, Math.floor(cx - side)),
    x1 = Math.min(N, Math.ceil(cx + side)),
    y0 = Math.max(0, Math.floor(cy - up)),
    y1 = Math.min(N, Math.ceil(cy + down));
  const W = x1 - x0,
    H = y1 - y0;
  if (W < 8 || H < 8) return out;
  const diff = new Float32Array(W * H);
  for (let y = 0; y < H; y++)
    for (let x = 0; x < W; x++) {
      const j = ((y + y0) * N + x + x0) * 4;
      let m = 0;
      for (let f = 1; f < px.length; f++)
        for (let c = 0; c < 4; c++) m = Math.max(m, Math.abs(px[f][j + c] - px[0][j + c]));
      diff[y * W + x] = m;
    }
  const hit = boxPass(diff, W, H, 1, false).map((v) => (v > 14 ? 1 : 0));
  const soft = boxPass(boxPass(boxPass(hit, W, H, 4, true), W, H, 3, false), W, H, 3, false);
  for (let y = 0; y < H; y++)
    for (let x = 0; x < W; x++) {
      const dy = y + y0 - cy;
      const e = Math.hypot((x + x0 - cx) / side, dy / (dy < 0 ? up : down));
      out[(y + y0) * N + x + x0] = Math.round(255 * Math.min(1, soft[y * W + x] * 1.6) * smooth(1, 0.8, e));
    }
  return out;
}

// Where a blink repaints the eyes: every pixel near either eye where some expression frame shows eye
// (sclera, iris, lashes) that the closed frame covers, grown 3 px and softened. The lid then covers
// whatever eye the face is making, wide or narrowed, and never touches the skin around it.
function blinkMaskData(px, r) {
  const N = 512,
    out = new Uint8Array(N * N),
    shut = px[5];
  if (!shut) return out;
  const s = r.scale;
  const lum = (f, x, y) => {
    const j = (y * N + x) * 4;
    return 0.3 * px[f][j] + 0.59 * px[f][j + 1] + 0.11 * px[f][j + 2];
  };
  const row = (f, y, x0, x1) => {
    let v = 0;
    for (let x = x0; x <= x1; x++) v += lum(f, x, y);
    return v / (x1 - x0 + 1);
  };
  for (const e of [r.eyeL, r.eyeR]) {
    // The lowest row any frame paints brow in (a frown lowers it, surprise raises it), scanning down
    // from above the resting brow: the window ends just under it, so no frame's brow is ever bitten or
    // ghosted by the resting brow the closed frame carries.
    const skin = row(5, Math.round(e[1]), Math.round(e[0] - 6 * s), Math.round(e[0] + 6 * s));
    const bx0 = Math.max(0, Math.round(e[2] - 8 * s)),
      bx1 = Math.min(N - 1, Math.round(e[2] + 8 * s));
    let floor = e[3];
    // The band must start near the resting brow and stops within a few pixels of it, so a pale brow
    // that never reads as dark can never let the scan run on into the lashes.
    const stop = Math.min(e[1] - 4 * s, e[3] + 6.5 * s);
    for (let f = 0; f < 6; f++) {
      let seen = false;
      for (let y = Math.max(0, Math.round(e[3] - 9 * s)); y < stop; y++) {
        const dark = row(f, y, bx0, bx1) < 0.62 * skin;
        if (dark) {
          seen = true;
          floor = Math.max(floor, y);
        } else if (seen || y > e[3] + 3 * s) break;
      }
    }
    const rx = 32 * s,
      ry = 24 * s;
    const x0 = Math.max(0, Math.floor(e[0] - rx)),
      x1 = Math.min(N, Math.ceil(e[0] + rx)),
      y0 = Math.max(0, Math.floor(e[1] - ry)),
      y1 = Math.min(N, Math.ceil(e[1] + ry));
    const W = x1 - x0,
      H = y1 - y0;
    if (W < 8 || H < 8) continue;
    const diff = new Float32Array(W * H);
    for (let y = 0; y < H; y++)
      for (let x = 0; x < W; x++) {
        const j = ((y + y0) * N + x + x0) * 4;
        const dy = y + y0 - e[1];
        // Idle differs from the closed frame only at the eye; a mood also moves brows and cheeks,
        // so its frames count only close round the eye, where they can only differ by eye.
        const near = Math.hypot((x + x0 - e[0]) / (25 * s), dy / ((dy < 0 ? 14 : 13) * s)) < 1;
        let m = 0;
        for (let f = 0; f < (near ? 5 : 1); f++)
          for (let c = 0; c < 3; c++) m = Math.max(m, Math.abs(px[f][j + c] - shut[j + c]));
        diff[y * W + x] = m;
      }
    const hit = boxPass(diff, W, H, 1, false).map((v) => (v > 34 ? 1 : 0));
    const soft = boxPass(boxPass(boxPass(hit, W, H, 3, true), W, H, 2, false), W, H, 2, false);
    for (let y = 0; y < H; y++)
      for (let x = 0; x < W; x++) {
        const k = (y + y0) * N + x + x0;
        const v = Math.round(255 * Math.min(1, soft[y * W + x] * 1.5) * smooth(1, 0.85, Math.hypot((x + x0 - e[0]) / rx, (y + y0 - e[1]) / ry))
          * smooth(floor + 1.5 * s, floor + 4.5 * s, y + y0));
        out[k] = Math.max(out[k], v);
      }
  }
  return out;
}

// For the face-rig tests only (they check the masks against the real art).
export const __rigTest = { faceRig, mouthMaskData, blinkMaskData, FRAMES, FACE };

// GPU renderer: all frames of one companion live in a texture array, so a frame costs one draw call
// and a handful of uniforms; nothing is re-uploaded while she talks.
const POSE_LAYERS = 8;
function gpuRenderer(canvas) {
  const gl = canvas.getContext('webgl2', { premultipliedAlpha: true, antialias: false, alpha: true });
  if (!gl) return null;
  const program = gl.createProgram();
  for (const [kind, code] of [
    [gl.VERTEX_SHADER, VERT],
    [gl.FRAGMENT_SHADER, FRAG],
  ]) {
    const sh = gl.createShader(kind);
    gl.shaderSource(sh, '#version 300 es\n' + code);
    gl.compileShader(sh);
    if (!gl.getShaderParameter(sh, gl.COMPILE_STATUS)) {
      console.warn('ira face shader:', gl.getShaderInfoLog(sh));
      return null;
    }
    gl.attachShader(program, sh);
    gl.deleteShader(sh);
  }
  gl.linkProgram(program);
  if (!gl.getProgramParameter(program, gl.LINK_STATUS)) return null;
  gl.useProgram(program);
  // The frames' texture is as big as the frames: 512, or 1024 for the HD set a big stage loads. The
  // rig works in 512 frame units either way (uv = q / 512), so only the detail changes.
  let tex = null,
    texSize = 0;
  function allocFrames(size) {
    if (tex) gl.deleteTexture(tex);
    tex = gl.createTexture();
    gl.activeTexture(gl.TEXTURE0);
    gl.bindTexture(gl.TEXTURE_2D_ARRAY, tex);
    gl.texStorage3D(gl.TEXTURE_2D_ARRAY, Math.log2(size) + 1, gl.RGBA8, size, size, FRAMES.length);
    gl.texParameteri(gl.TEXTURE_2D_ARRAY, gl.TEXTURE_MIN_FILTER, gl.LINEAR_MIPMAP_LINEAR);
    gl.texParameteri(gl.TEXTURE_2D_ARRAY, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
    gl.texParameteri(gl.TEXTURE_2D_ARRAY, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
    gl.texParameteri(gl.TEXTURE_2D_ARRAY, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
    texSize = size;
  }
  allocFrames(512);
  // Premultiply on the CPU once per companion: browsers disagree on UNPACK_PREMULTIPLY_ALPHA for
  // texture arrays, and straight alpha would bleed the white transparent pixels into the outline.
  gl.pixelStorei(gl.UNPACK_PREMULTIPLY_ALPHA_WEBGL, false);
  gl.pixelStorei(gl.UNPACK_ALIGNMENT, 1);
  gl.uniform1i(gl.getUniformLocation(program, 'frames'), 0);
  gl.uniform1i(gl.getUniformLocation(program, 'mouthMask'), 1);
  gl.activeTexture(gl.TEXTURE1);
  gl.bindTexture(gl.TEXTURE_2D, gl.createTexture());
  gl.texStorage2D(gl.TEXTURE_2D, 1, gl.RG8, 512, 512);
  gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR);
  gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
  gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
  gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
  // Body art: eight 512 layers on unit 2 (explain, write, arm plate, forearm, hand, crossed front and rear
  // forearms, the plate's hanging forearms), empty (transparent)
  // until a companion with body art loads.
  gl.uniform1i(gl.getUniformLocation(program, 'poses'), 2);
  const poseTex = gl.createTexture();
  gl.activeTexture(gl.TEXTURE2);
  gl.bindTexture(gl.TEXTURE_2D_ARRAY, poseTex);
  gl.texStorage3D(gl.TEXTURE_2D_ARRAY, 10, gl.RGBA8, 512, 512, POSE_LAYERS);
  gl.texParameteri(gl.TEXTURE_2D_ARRAY, gl.TEXTURE_MIN_FILTER, gl.LINEAR_MIPMAP_LINEAR);
  gl.texParameteri(gl.TEXTURE_2D_ARRAY, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
  gl.texParameteri(gl.TEXTURE_2D_ARRAY, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
  gl.texParameteri(gl.TEXTURE_2D_ARRAY, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
  gl.activeTexture(gl.TEXTURE0);
  const scratch = document.createElement('canvas');
  scratch.width = scratch.height = 512;
  const sctx = scratch.getContext('2d', { willReadFrequently: true });
  let big = null,
    bctx = null;
  // A frame's pixels at `size`, premultiplied on the CPU (see below).
  function pixels(ctx, img, size) {
    ctx.clearRect(0, 0, size, size);
    ctx.drawImage(img, 0, 0, size, size);
    const px = new Uint8Array(ctx.getImageData(0, 0, size, size).data.buffer);
    for (let j = 0; j < px.length; j += 4) {
      const a = px[j + 3] / 255;
      px[j] = px[j] * a + 0.5;
      px[j + 1] = px[j + 1] * a + 0.5;
      px[j + 2] = px[j + 2] * a + 0.5;
    }
    return px;
  }
  const U = {};
  for (const k of ['px', 'pose', 'motion', 'emo', 'own', 'lids', 'seam', 'geo', 'shape', 'mood', 'eyeL', 'eyeR', 'brow', 'eyeFx', 'fx', 'rim', 'poseW', 'armA', 'armB', 'armC', 'armD', 'armE', 'armF', 'crossA', 'crossB', 'crossC', 'crossD', 'crossE', 'crossF'])
    U[k] = gl.getUniformLocation(program, k);
  let lost = false;
  canvas.addEventListener('webglcontextlost', (e) => {
    e.preventDefault();
    lost = true;
  });
  return {
    kind: 'gpu',
    get lost() {
      return lost;
    },
    upload(images, rig) {
      const size = images[FRAMES[0]].img.naturalWidth >= 1024 ? 1024 : 512;
      if (size !== texSize) allocFrames(size);
      if (size > 512 && (!big || big.width !== size)) {
        big = document.createElement('canvas');
        big.width = big.height = size;
        bctx = big.getContext('2d', { willReadFrequently: true });
      }
      gl.activeTexture(gl.TEXTURE0);
      gl.bindTexture(gl.TEXTURE_2D_ARRAY, tex);
      // The masks below are measured on 512 frames whatever the texture size.
      const frames = FRAMES.map((k, i) => {
        const px = pixels(size > 512 ? bctx : sctx, images[k].img, size);
        gl.texSubImage3D(gl.TEXTURE_2D_ARRAY, 0, 0, 0, i, size, size, 1, gl.RGBA, gl.UNSIGNED_BYTE, px);
        return size > 512 ? pixels(sctx, images[k].img, 512) : px;
      });
      gl.generateMipmap(gl.TEXTURE_2D_ARRAY);
      // Frames 1 to 4 are the painted expressions, frame 5 the closed eyes: one mask each, as r and g.
      const mouth = mouthMaskData(frames.slice(0, 5), rig),
        eyes = blinkMaskData(frames, rig),
        rg = new Uint8Array(512 * 512 * 2);
      for (let k = 0; k < mouth.length; k++) {
        rg[2 * k] = mouth[k];
        rg[2 * k + 1] = eyes[k];
      }
      gl.activeTexture(gl.TEXTURE1);
      gl.texSubImage2D(gl.TEXTURE_2D, 0, 0, 0, 512, 512, gl.RG, gl.UNSIGNED_BYTE, rg);
      gl.activeTexture(gl.TEXTURE0);
    },
    // Body art [explain, write, plate, forearm, hand, crossed front, crossed rear, hanging] (an image or null
    // each), premultiplied like the face frames.
    setPoses(list) {
      gl.activeTexture(gl.TEXTURE2);
      gl.bindTexture(gl.TEXTURE_2D_ARRAY, poseTex);
      const empty = new Uint8Array(512 * 512 * 4);
      for (let i = 0; i < POSE_LAYERS; i++) {
        const img = list?.[i];
        const px = img ? pixels(sctx, img, 512) : empty;
        gl.texSubImage3D(gl.TEXTURE_2D_ARRAY, 0, 0, 0, i, 512, 512, 1, gl.RGBA, gl.UNSIGNED_BYTE, px);
      }
      gl.generateMipmap(gl.TEXTURE_2D_ARRAY);
      gl.activeTexture(gl.TEXTURE0);
    },
    draw(f, r) {
      if (lost) return;
      gl.viewport(0, 0, canvas.width, canvas.height);
      gl.uniform1f(U.px, 512 / canvas.width);
      gl.uniform4fv(U.pose, f.pose);
      gl.uniform4f(U.motion, f.nod, f.lean, f.glow, r.scale);
      gl.uniform4fv(U.emo, f.emo);
      gl.uniform1f(U.own, f.own);
      gl.uniform2fv(U.lids, f.lids);
      gl.uniform4fv(U.seam, r.seam);
      gl.uniform4fv(U.geo, r.geo);
      gl.uniform4fv(U.shape, f.shape);
      gl.uniform4fv(U.mood, f.mood);
      gl.uniform4fv(U.eyeL, r.eyeL);
      gl.uniform4fv(U.eyeR, r.eyeR);
      gl.uniform4fv(U.brow, f.brow);
      gl.uniform4fv(U.eyeFx, f.eyeFx);
      gl.uniform4f(U.fx, f.blush, 0, 0, 0);
      gl.uniform3fv(U.rim, r.rim);
      gl.uniform2fv(U.poseW, f.poseW);
      const a = f.arm;
      if (a?.on) {
        gl.uniform4f(U.armA, a.elbow[0], a.elbow[1], a.elbow0[0], a.elbow0[1]);
        gl.uniform4f(U.armB, a.fore0[0], a.fore0[1], a.rot, a.ratio);
        gl.uniform4f(U.armC, a.wrist[0], a.wrist[1], a.wrist0[0], a.wrist0[1]);
        gl.uniform4f(U.armD, a.hand0[0], a.hand0[1], a.handRot, 1 / a.handScale);
        gl.uniform4f(U.armE, 1, a.couple, a.shoulder[0], a.shoulder[1]);
        gl.uniform4fv(U.armF, a.fade);
      } else gl.uniform4f(U.armE, 0, 0, 0, 0);
      const c = f.cross;
      if (c?.on) {
        gl.uniform4f(U.crossA, c.front.elbow[0], c.front.elbow[1], c.front.axis[0], c.front.axis[1]);
        gl.uniform4f(U.crossB, c.frontTurn, c.frontStretch, c.rearTurn, c.rearStretch);
        gl.uniform4f(U.crossC, c.rearElbow[0], c.rearElbow[1], c.rear.elbow[0], c.rear.elbow[1]);
        gl.uniform4f(U.crossD, c.rear.axis[0], c.rear.axis[1], c.bend, 1);
        gl.uniform4f(U.crossE, c.shoulder[0], c.shoulder[1], c.x1, c.width);
        gl.uniform2f(U.crossF, c.uf, c.ur);
      } else gl.uniform4f(U.crossD, 0, 0, 0, 0);
      gl.drawArrays(gl.TRIANGLES, 0, 3);
    },
  };
}

// Canvas 2D fallback for browsers without WebGL2: painted frames blended by weight, per-eye blinks,
// and the old mouth sprites cross-faded by the same smooth shape channels.
function flatRenderer(canvas) {
  const ctx = canvas.getContext('2d');
  const patch = document.createElement('canvas');
  patch.width = 112;
  patch.height = 84;
  const lips = patch.getContext('2d');
  const mask = document.createElement('canvas');
  mask.width = 112;
  mask.height = 84;
  const m = mask.getContext('2d');
  m.scale(56, 42);
  const fade = m.createRadialGradient(1, 1, 0, 1, 1, 1);
  fade.addColorStop(0, 'white');
  fade.addColorStop(0.63, 'white');
  fade.addColorStop(0.84, 'rgba(255,255,255,.48)');
  fade.addColorStop(1, 'transparent');
  m.fillStyle = fade;
  m.fillRect(0, 0, 2, 2);
  let images = {};
  return {
    kind: 'flat',
    lost: false,
    upload(next) {
      images = next;
    },
    setPoses() {}, // the 2D fallback keeps her resting body
    draw(f, r, id) {
      const k = canvas.width / 512;
      ctx.setTransform(k, 0, 0, k, 0, 0);
      ctx.clearRect(0, 0, 512, 512);
      ctx.save();
      ctx.translate(f.pose[0] * 4, f.pose[1] * 3 + f.nod * 0.6);
      ctx.drawImage(images.idle.img, 0, 0);
      ['warm', 'focused', 'think', 'excited'].forEach((key, i) => {
        if (f.emo[i] > 0.002) {
          ctx.globalAlpha = f.emo[i];
          ctx.drawImage(images[key].img, 0, 0);
        }
      });
      for (const [lid, e] of [
        [f.lids[0], r.eyeL],
        [f.lids[1], r.eyeR],
      ]) {
        if (lid < 0.05) continue;
        ctx.save();
        ctx.globalAlpha = smooth(0.3, 0.9, lid);
        ctx.beginPath();
        ctx.ellipse(e[0], e[1], 19 * r.scale, 14 * r.scale, 0, 0, Math.PI * 2);
        ctx.clip();
        ctx.drawImage(images.blink.img, 0, 0);
        ctx.restore();
      }
      ctx.globalAlpha = 1;
      const [open, wide, round, teeth] = f.shape;
      const vis = open < 0.05 ? 'closed' : round > 0.5 ? 'oo' : wide > 0.5 ? 'ee' : open < 0.16 && teeth > 0.7 ? 'fv' : open > 0.55 ? 'aa' : 'mid';
      const sprite = images['m_' + vis];
      if (vis !== 'closed' && sprite?.ready && images.m_closed?.ready) {
        const p = DEFAULT_PATCHES[id];
        lips.clearRect(0, 0, 112, 84);
        lips.globalAlpha = 1;
        lips.drawImage(images.m_closed.img, 0, 0);
        lips.globalAlpha = smooth(0.04, 0.3, open);
        lips.drawImage(sprite.img, 0, 0);
        lips.globalAlpha = 1;
        lips.globalCompositeOperation = 'destination-in';
        lips.drawImage(mask, 0, 0);
        lips.globalCompositeOperation = 'source-over';
        ctx.drawImage(patch, p.x, p.y);
      }
      ctx.restore();
    },
  };
}
// Mouth-sprite placement, used only by the 2D fallback (kept in sync with assets/ira/visemes.json).
const DEFAULT_PATCHES = {
  ira: { x: 199, y: 126 },
  aria: { x: 202, y: 187 },
  diya: { x: 201, y: 196 },
  chloe: { x: 195, y: 136 },
  sora: { x: 201, y: 151 },
  maya: { x: 193, y: 167 },
  zara: { x: 194, y: 179 },
  meera: { x: 207, y: 230 },
  elena: { x: 199, y: 175 },
  tara: { x: 203, y: 169 },
};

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

// Coarticulated mouth target at time `ms` of a viseme track: each shape starts easing into the next one
// a little before the boundary, the way real lips anticipate the coming sound.
function shapeAt(track, ms, out) {
  let lo = 0,
    hi = track.length - 1,
    i = -1;
  while (lo <= hi) {
    const mid = (lo + hi) >> 1;
    if (track[mid].t <= ms) {
      i = mid;
      lo = mid + 1;
    } else hi = mid - 1;
  }
  const cur = track[i] || { t: 0, d: 1e9, v: 'closed' };
  const next = track[i + 1];
  const a = shapeOf(cur);
  const end = cur.t + cur.d;
  let b = SHAPES.rest,
    w = smooth(end - 30, end + 60, ms);
  if (next && next.t <= end + 60) {
    b = shapeOf(next);
    w = smooth(cur.t + cur.d * 0.55, end + 25, ms);
  }
  for (let k = 0; k < 5; k++) out[k] = lerp(a[k], b[k], w);
  return out;
}

// Letters to a rough viseme track, for browser speech that only reports word boundaries.
function wordTrack(word, t0) {
  const track = [];
  let t = t0;
  for (const ch of String(word).toLowerCase().replace(/[^a-z]/g, '').slice(0, 9)) {
    const v = /[bmp]/.test(ch) ? 'closed' : /[fv]/.test(ch) ? 'fv' : /[ouw]/.test(ch) ? 'oo' : /[eiy]/.test(ch) ? 'ee' : /a/.test(ch) ? 'aa' : 'mid';
    if (track.length && track.at(-1).v === v) track.at(-1).d += 45;
    else track.push({ t, d: 70, v });
    t += 62;
  }
  return track;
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
  root.dataset.emotion = emotion;
  // Holographic astrolabe rings behind every companion. Each ring is its own element, so the
  // compositor spins it without repainting.
  const svgNS = 'http://www.w3.org/2000/svg';
  const svgEl = (tag, attrs) => {
    const el = document.createElementNS(svgNS, tag);
    for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, String(v));
    return el;
  };
  const ring = (cls, children) => {
    const svg = svgEl('svg', { class: 'ira-holo-ring ' + cls, viewBox: '0 0 320 320', 'aria-hidden': 'true' });
    svg.append(...children);
    return svg;
  };
  const holo = document.createElement('div');
  holo.className = 'ira-holo';
  holo.setAttribute('aria-hidden', 'true');
  holo.append(
    ring('ira-holo-outer', [
      svgEl('circle', { cx: 160, cy: 160, r: 148, fill: 'none', stroke: 'currentColor', 'stroke-width': 0.9, 'stroke-dasharray': '46 12 4 10 18 14', opacity: 0.42 }),
      svgEl('circle', { cx: 160, cy: 160, r: 136, fill: 'none', stroke: 'currentColor', 'stroke-width': 0.6, 'stroke-dasharray': '2 9', opacity: 0.34 }),
      svgEl('path', { d: 'M160 8L163 15 160 22 157 15Z', fill: 'currentColor', opacity: 0.8 }),
      svgEl('path', { d: 'M160 298L163 305 160 312 157 305Z', fill: 'currentColor', opacity: 0.55 }),
      svgEl('circle', { cx: 308, cy: 160, r: 2.4, fill: 'currentColor', opacity: 0.72 }),
      svgEl('circle', { cx: 12, cy: 160, r: 2.1, fill: 'currentColor', opacity: 0.52 }),
    ]),
    ring('ira-holo-inner', [
      svgEl('circle', { cx: 160, cy: 160, r: 120, fill: 'none', stroke: 'currentColor', 'stroke-width': 1.1, 'stroke-dasharray': '64 26 8 18', opacity: 0.35 }),
      svgEl('path', { d: 'M56 106A118 118 0 0 1 264 106', fill: 'none', stroke: 'currentColor', 'stroke-width': 1.3, opacity: 0.45 }),
      svgEl('circle', { cx: 244, cy: 76, r: 2.2, fill: 'currentColor', opacity: 0.85 }),
      svgEl('circle', { cx: 76, cy: 244, r: 1.8, fill: 'currentColor', opacity: 0.6 }),
    ]),
  );
  const [outerRing, innerRing] = holo.children;
  const frame = document.createElement('button');
  frame.className = 'ira-stage-frame';
  frame.type = 'button';
  frame.title = 'Preview companion voice';
  frame.onclick = () => {
    const line = onPoke?.();
    if (typeof line === 'string') sayCaption(line);
  };
  root.append(holo, frame);

  let canvas = document.createElement('canvas');
  canvas.width = canvas.height = 512;
  frame.append(canvas);
  let renderer = gpuRenderer(canvas);
  function useFlat() {
    const next = document.createElement('canvas');
    next.width = next.height = canvas.width;
    canvas.replaceWith(next);
    canvas = next;
    renderer = flatRenderer(canvas);
    shown = null;
    images = {};
    load();
  }
  if (!renderer) {
    canvas.width = canvas.height = 512;
    renderer = flatRenderer(canvas);
  }
  // Render at the device resolution of the stage (sharper than scaling a 512 bitmap in CSS).
  const resize = new ResizeObserver(([entry]) => {
    const css = entry.contentRect.width;
    if (!css) return;
    const size = Math.round(clamp(css * (window.devicePixelRatio || 1), 256, 1024));
    if (canvas.width !== size) canvas.width = canvas.height = size;
    // A big stage (full screen, or a sharp phone) gets the 1024 frames once.
    if (wantHd() && shown && !shownHd) load();
  });
  resize.observe(frame);

  // Frames for the chosen companion; the GPU keeps showing the previous one until all have loaded.
  let shown = null,
    shownHd = false,
    rig = faceRig(id),
    images = {},
    loading = 0,
    body = null; // body art for the shown companion: { poses: [explain, write], has, hand }
  // Body art is optional (web/assets/ira/<id>/body/v1): without it she keeps her painted resting body.
  const bodyCache = new Map();
  // Her hand with the pen, checked before use: it must load, and its pen tip must be inside the
  // sprite; anything else and the pad keeps its drawn pen.
  async function handArt(base, h) {
    const num = (v) => typeof v === 'number' && Number.isFinite(v);
    if (!h?.src || !Array.isArray(h.size) || !Array.isArray(h.tip)) return null;
    const [w, hh] = h.size,
      [x, y] = h.tip;
    if (![w, hh, x, y].every(num) || w < 8 || hh < 8 || x < 0 || y < 0 || x >= w || y >= hh) return null;
    const im = loadImg(base + h.src);
    if (!(await im.done)) return null;
    const nw = im.img.naturalWidth || im.img.width,
      nh = im.img.naturalHeight || im.img.height;
    if (nw && nh && (Math.abs(nw - w) > 1 || Math.abs(nh - hh) > 1)) return null; // rig.json is for another sprite
    return { url: base + h.src, size: [w, hh], tip: [x, y] };
  }
  // The jointed arm (rig.json "arm", from scripts/avatar_arm_rig.py): three 512 layers and the joints. All
  // of it must load and make sense (joints apart, a path that goes somewhere and ends at the wrist, 512
  // sprites), or she keeps the painted poses.
  const num = (x) => typeof x === 'number' && Number.isFinite(x);
  const pt = (v) => Array.isArray(v) && v.length === 2 && v.every((x) => num(x) && x > -256 && x < 768);
  const gap = (a, b) => Math.hypot(a[0] - b[0], a[1] - b[1]);
  const full = (img) => (img.naturalWidth || img.width) === 512 && (img.naturalHeight || img.height) === 512;
  async function layers(base, srcs) {
    const imgs = await Promise.all(srcs.map(async (src) => {
      const im = loadImg(base + src);
      return (await im.done) && full(im.img) ? im.img : null;
    }));
    return imgs.every(Boolean) ? imgs : null;
  }
  // A fade curve the shader can use: from 1 at y0 it only ever falls, and stays within 0..1 (a little either
  // side is clamped away), sampled down to the bottom of the frame.
  function fadeOk([y0, c1, c2, c3]) {
    if (y0 >= 512) return true;
    let prev = 1;
    for (let i = 0; i <= 32; i++) {
      const t = i / 32,
        f = 1 + t * (c1 + t * (c2 + t * c3));
      if (f < -0.05 || f > 1.01 || f > prev + 0.005) return false;
      prev = f;
    }
    return true;
  }
  async function armArt(base, a) {
    if (!a || !['plate', 'fore', 'hand'].every((k) => typeof a[k] === 'string' && a[k])) return null;
    if (!pt(a.elbow) || !pt(a.wrist) || !(Array.isArray(a.path) && a.path.length === 4 && a.path.every(pt))) return null;
    if (gap(a.elbow, a.wrist) < 20 || gap(a.path[0], a.path[3]) < 20 || gap(a.path[3], a.wrist) > 2) return null;
    if (!(num(a.tilt) && a.tilt > 0 && a.tilt < 180)) return null;
    const fade = a.fade === undefined ? [512, 0, 0, 0] : a.fade;
    if (!(Array.isArray(fade) && fade.length === 4 && fade.every(num) && fade[0] >= 256 && fade[0] <= 512 && fadeOk(fade))) return null;
    const imgs = await layers(base, [a.plate, a.fore, a.hand]);
    if (!imgs) return null;
    const shoulder = pt(a.shoulder) ? a.shoulder : [a.elbow[0], a.elbow[1] - 190];
    const hull = Array.isArray(a.hull) && a.hull.every(pt) ? a.hull : null;
    return { imgs, rig: { elbow: a.elbow, wrist: a.wrist, tilt: a.tilt, path: a.path, shoulder, fade, hull } };
  }
  // Crossed forearms (rig.json "cross"): two sprites and the plate's hanging forearms, with their joints.
  async function crossArt(base, c) {
    const unit = (v) => pt(v) && Math.abs(Math.hypot(v[0], v[1]) - 1) < 0.01;
    const arm = (a) => a && typeof a.src === 'string' && pt(a.elbow) && unit(a.axis) && num(a.turn) && num(a.stretch) && a.stretch > 0.5 && a.stretch < 3;
    const up = c?.upper;
    if (!c || typeof c.hang !== 'string' || !arm(c.front) || !arm(c.rear) || !pt(up?.shoulder) || !num(up?.turn) || !num(up?.x1)) return null;
    const width = up.width === undefined ? 30 : up.width;
    if (!(num(width) && width > 0 && width < 512)) return null;
    const imgs = await layers(base, [c.front.src, c.rear.src, c.hang]);
    return imgs ? { imgs, rig: { front: c.front, rear: c.rear, upper: { ...up, width } } } : null;
  }
  function bodyArt(av) {
    if (!bodyCache.has(av)) {
      const base = `assets/ira/${av}/body/v1/`;
      const job = fetch(base + 'rig.json')
        .then((r) => (r.ok ? r.json() : null))
        .then(async (spec) => {
          if (!spec || spec.version !== 1) return null;
          const poses = await Promise.all(
            ['explain', 'write'].map(async (k) => {
              if (!spec.poses?.[k]) return null;
              const im = loadImg(base + spec.poses[k]);
              return (await im.done) ? im.img : null;
            }),
          );
          const arm = await armArt(base, spec.arm);
          const cross = arm ? await crossArt(base, spec.cross) : null; // crossing needs the arm's plate
          return {
            poses: [...poses, ...(arm ? arm.imgs : [null, null, null]), ...(cross ? cross.imgs : [null, null, null])],
            hand: await handArt(base, spec.hand),
            arm: arm?.rig || null,
            cross: cross?.rig || null,
            has: { explain: Boolean(poses[0] || arm), write: Boolean(poses[1]) },
          };
        })
        .catch(() => null);
      bodyCache.set(av, job);
    }
    return bodyCache.get(av);
  }
  const noHd = new Set();
  const wantHd = () => renderer.kind === 'gpu' && canvas.width > 640 && !noHd.has(id);
  function load(hd = wantHd()) {
    const want = id,
      ticket = ++loading;
    const keys = renderer.kind === 'flat' ? [...FRAMES, ...VIS_KEYS.map((v) => 'm_' + v)] : FRAMES;
    const next = Object.fromEntries(keys.map((k) => [k, loadImg(avatarAsset(want, k, hd && FRAMES.includes(k)))]));
    Promise.all(FRAMES.map((k) => next[k].done)).then((ok) => {
      if (ticket !== loading) return;
      if (!ok.every(Boolean)) {
        if (hd) {
          noHd.add(want); // no HD set for this companion: the 512 one, and no more asking
          load(false);
        }
        return;
      }
      const swap = () => {
        if (ticket !== loading) return;
        const same = shown === want; // the HD set of the same companion: her body and gesture carry on
        images = next;
        rig = faceRig(want);
        renderer.upload(images, rig);
        if (!same) {
          if (body) renderer.setPoses(null);
          body = null;
          S.body.x = S.body.v = 0;
          gestures.reset();
          arm.reset();
          cross.reset();
          pendingArm = 0;
          bodyFor = null; // a new companion: the pen waits until her body art is known
          handsFree = false;
          notes.refreshHand();
        }
        shown = want;
        shownHd = hd;
        canvas.classList.remove('is-swapping');
        if (same && body) return;
        bodyArt(want).then((b) => {
          if (ticket !== loading || shown !== want) return;
          bodyFor = want;
          // no body art: her hands are free now; with it, only once a frame has posed the rig (crossed arms
          // installed on a frame where handsFree was still true let the pen in 7 ms after the note began)
          handsFree = !b;
          if (!b) return;
          renderer.setPoses(b.poses);
          body = b;
          notes.refreshHand();
        });
      };
      if (shown && shown !== want) {
        canvas.classList.add('is-swapping');
        setTimeout(swap, 150);
      } else swap();
    });
  }
  load();
  function setAvatar(next) {
    if (id === next || !VALID_AV.has(next)) return;
    stopAudio();
    id = next;
    root.dataset.avatar = id;
    director.setPersona(id);
    load();
    try {
      localStorage.setItem('sabha.ira.avatar', id);
    } catch {}
    dispatchEvent(new CustomEvent('sabha-ira-avatar', { detail: { id } }));
  }

  let ac,
    session,
    browser = null,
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
  // The moment the listener actually hears, on the audio clock (accounts for output latency,
  // which is large on Bluetooth headsets).
  function heard() {
    const ts = ac.getOutputTimestamp?.();
    if (ts && ts.contextTime > 0 && ts.performanceTime > 0)
      return ts.contextTime + Math.max(0, performance.now() - ts.performanceTime) / 1000;
    return ac.currentTime - (ac.outputLatency || ac.baseLatency || 0);
  }
  function stopAudio() {
    const old = session;
    session = null;
    browser = null;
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
  // Incremental speech: clauses are pushed while the answer is still being written. Up to three clauses
  // are fetched and decoded concurrently, and one ordered cursor schedules them gap-free on the audio
  // clock (no onended round-trip between clips). At most ~6 s of audio is scheduled ahead.
  //   const s = beginSpeech({ fetchClause, rate, onDone }); s.push('Hello there.'); ...; s.finish();
  // If a clip cannot be had, the audio already scheduled finishes and only the unplayed rest switches to
  // the browser voice, once, for the remainder of the session.
  function beginSpeech({ fetchClause, rate = '+0%', onDone, onStart } = {}) {
    stopAudio();
    const q = (session = { abort: new AbortController(), clips: [], end: 0, texts: [], pending: [], next: 0 });
    let finished = false,
      wake = null,
      browserMode = false,
      browserQueue = [],
      browserBusy = false,
      startedFired = false;
    const live = () => session === q;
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
    async function decode(chunk, index) {
      try {
        // index 0 is the clause the listener is waiting on: the voice server serves it first
        const payload = await fetchClause(chunk, q.abort.signal, { index });
        if (!live()) return null;
        const buffer = await ac.decodeAudioData(base64ToArrayBuffer(payload.audio_b64));
        return { payload, buffer, text: chunk, ...buildRmsEnvelope(buffer) };
      } catch {
        return { failed: true, text: chunk };
      }
    }
    // Keep up to three decodes in flight, in clause order.
    function pump() {
      while (!browserMode && q.pending.length < 3 && q.next < q.texts.length) q.pending.push(decode(q.texts[q.next], q.next++));
    }
    // ---- browser voice for the unplayed remainder
    function browserSpeak() {
      if (browserBusy || !live()) return;
      const text = browserQueue.shift();
      if (!text) {
        if (finished) finish();
        return;
      }
      const clean = stripEmotionTags(text);
      if (!window.speechSynthesis || !clean) return browserSpeak();
      browserBusy = true;
      const u = (q.utterance = new SpeechSynthesisUtterance(clean));
      u.rate = 1 + parseInt(rate, 10) / 100;
      u.onstart = () => sayCaption(clean, firstTag(text));
      u.onboundary = (e) => pulseBrowserWord(clean.slice(e.charIndex).split(/\s/)[0]);
      u.onerror = u.onend = () => {
        browser = null;
        browserBusy = false;
        browserSpeak();
      };
      speechSynthesis.speak(u);
    }
    function failOver(fromText) {
      if (browserMode) return;
      browserMode = true;
      // the failed clause and everything not yet scheduled
      browserQueue.push(fromText, ...q.texts.slice(q.next));
      q.next = q.texts.length;
      q.pending = [];
      const go = () => browserSpeak();
      const last = q.clips.at(-1);
      if (last) {
        // after the clip's own clean-up (it leaves q.clips): a clip left there looked like audio still to come,
        // and the arm, looking ahead in it, never got a browser word's beat
        const own = last.src.onended;
        last.src.onended = (e) => {
          own?.call(last.src, e);
          go();
        };
      } else go();
    }
    const ready = (async () => {
      if (!unlock() || (ac.state !== 'running' && navigator.userActivation?.hasBeenActive === false)) return false;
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
      if (!(await ready)) {
        // No audio context (autoplay blocked): browser voice for everything.
        browserMode = true;
        browserQueue.push(...q.texts.slice(q.next));
        q.next = q.texts.length;
        return browserSpeak();
      }
      for (;;) {
        if (!live()) return;
        if (browserMode) return;
        pump();
        if (!q.pending.length) {
          if (finished) break;
          await new Promise((r) => (wake = r));
          continue;
        }
        const clip = await q.pending.shift();
        if (!live()) return;
        if (!clip || clip.failed) {
          failOver(clip?.text || '');
          return;
        }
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
        src.onended = () => {
          q.clips = q.clips.filter((c) => c !== clip);
          clip.buffer = clip.env = null; // release decoded audio as soon as it has played
          if (!q.clips.length && q.complete) finish();
        };
        src.start(clip.start, clip.offset, duration);
        if (!startedFired) {
          startedFired = true;
          onStart?.(clip.start);
        }
      }
      q.complete = true;
      if (!q.clips.length) finish();
    })();
    return {
      push(text) {
        if (!live() || finished || !stripEmotionTags(text)) return;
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
        if (browserMode) {
          if (!browserBusy && !browserQueue.length) finish();
          return;
        }
        poke();
      },
      abort() {
        if (live()) stopAudio();
      },
      get active() {
        return live();
      },
    };
  }
  // Whole text at once (previews, the brief, replays): split into clauses and speak through the same engine.
  async function stream(text, fetchClause, rate, done, whole = false) {
    const s = beginSpeech({ fetchClause, rate, onDone: done });
    for (const chunk of whole ? [text] : clauses(text)) s.push(chunk);
    s.finish();
  }
  function pulseBrowserWord(word) {
    const now = performance.now();
    const track = wordTrack(word, now);
    browser = { track, until: (track.at(-1)?.t || now) + 140, beat: /\p{L}{4,}/u.test(word || '') };
  }
  function sayCaption(text, emo, ms = 5000) {
    captionMood = normEmotion(emo || firstTag(text) || detectEmotion(text));
    captionUntil = performance.now() + ms;
    onCaption?.(stripEmotionTags(text), ms);
  }
  function firstTag(text) {
    const m = /\[([a-z]+)\]/i.exec(String(text || ''));
    return m && normEmotion(m[1]) !== 'idle' ? m[1] : null;
  }

  // ---- what the voice is doing right now
  const bands = [0, 0, 0];
  const visShape = [0, 0, 0, 0, 0];
  function envAt(clip, sec) {
    const f = sec * clip.fps,
      i = Math.floor(f);
    const a = clip.env[i] || 0,
      b = clip.env[i + 1] || 0;
    return lerp(a, b, f - i);
  }
  function listen(q, clip) {
    const time = heard() - clip.start + clip.offset;
    const ahead = time + 0.045; // lips lead the sound slightly
    const env = envAt(clip, time);
    if (!clip.captioned) {
      clip.captioned = true;
      onCaption?.(clip.payload.text, 0);
    }
    q.analyser.getByteFrequencyData(q.bins);
    let start = 1;
    for (let i = 0; i < 3; i++) {
      const end = Math.min(512, Math.ceil(([320, 2200, 8500][i] * 1024) / ac.sampleRate));
      let sum = 0;
      for (let j = start; j < end; j++) sum += q.bins[j];
      bands[i] = sum / Math.max(1, end - start) / 255;
      start = end;
    }
    const track = clip.payload.visemes;
    if (track?.length) shapeAt(track, ahead * 1000, visShape);
    else {
      const guess = bands[2] > 0.32 ? 'fv' : bands[0] > bands[1] ? 'oo' : 'mid';
      SHAPES[env > 0.06 ? guess : 'closed'].forEach((v, k) => (visShape[k] = v));
    }
    const hit = clip.payload.emotions?.find((v) => v.t <= time * 1000 && time * 1000 < v.t + v.d);
    // Old boxes send no `src`: a span that starts a clip at t=0 with no src may be a guess, so treat
    // unknown as auto (the director then applies the full dwell).
    return { env, emo: hit ? normEmotion(hit.emo) : null, tagged: hit?.src === 'tag', voiced: env > 0.05 };
  }

  // ---- parallax (disabled: cursor-driven head/neck shear felt unnatural across companions)
  let tx = 0,
    ty = 0;
  const look = { x: spring(), y: spring() };
  function attachParallax() {
    tx = ty = 0;
    return () => {};
  }

  // ---- animation state
  const S = {
    open: spring(), wide: spring(), round: spring(), teeth: spring(), press: spring(),
    smile: spring(), smirk: spring(), browL: spring(), browR: spring(), inner: spring(),
    widen: spring(), squint: spring(), blush: spring(), roll: spring(), lean: spring(),
    gazeX: spring(), gazeY: spring(), nod: spring(), flash: spring(), talk: spring(), level: spring(),
    write: spring(), body: spring(),
  };
  const weights = Object.fromEntries(Object.keys(MOODS).map((k) => [k, k === 'idle' ? 1 : 0]));
  const director = createDirector(id, { hasGesture: (m) => Boolean(MOODS[m]?.once) });
  let prev = performance.now(),
    blinkAt = prev + 1800,
    blinkDouble = false,
    wink = null,
    laughUntil = 0,
    saccadeAt = 0,
    sacX = 0,
    sacY = 0,
    envSlow = 0,
    lastBeat = 0,
    lastFlash = 0,
    lastVoiced = 0,
    acting = null,
    hold = null,
    glow = 0,
    spinA = 0,
    spinB = 0,
    cssPulse = -1;
  const cssBands = [-1, -1, -1];
  const reduced = matchMedia('(prefers-reduced-motion: reduce)');
  // Writing a note: eyes drop to the pad, come back up to you now and then, a small nod per stroke.
  const writing = { on: false, since: 0, strokes: 0, seen: 0, nodAt: 0 };
  const gestures = createGestures();
  const arm = createArm();
  const cross = createCross();
  const ARM_OFF = { on: 0 },
    CROSS_OFF = { on: 0 };
  let pendingArm = 0; // a previewed gesture waiting for her arms to uncross (its hold, ms)
  // ms until each stressed syllable the voice has scheduled in the next 1.5 s, across all queued clips and
  // soonest first (so the arm can pick one a lift away and land on it), or null when there is nothing to
  // look ahead in (browser speech, silence)
  const stressBuf = [];
  function stressesAhead() {
    const clips = session?.clips;
    if (!clips?.length || !ac || browser) return null; // browser speech: no look-ahead, the arm goes on its beats
    const at = heard();
    if (!clips.some((c) => c.end > at)) return null; // everything scheduled has been heard
    stressBuf.length = 0;
    for (const c of clips) {
      if (!c.stress) {
        if (!c.env) continue;
        c.stress = stressTimes(c.env, c.fps);
      }
      for (const x of c.stress) {
        if (x.t < c.offset) continue;
        const when = c.start + (x.t - c.offset);
        if (when > c.end) break;
        const ms = (when - at) * 1000;
        if (ms > 20 && ms < 1500) stressBuf.push(ms);
      }
    }
    return stressBuf.sort((a, b) => a - b);
  }
  // arms uncrossed and the presenting arm down, as posed on a frame of the shown companion's own rig: the pen
  // can come in. False until her body art (or that she has none) is known.
  let handsFree = false,
    bodyFor = null;
  const notes = createNotePad(root, {
    reduced: () => reduced.matches,
    hand: () => body?.hand || null,
    ready: () => handsFree,
    onWriting(s) {
      if (s.writing && !writing.on) writing.since = performance.now();
      writing.on = s.writing;
      if (s.writing && s.stroke > 0) writing.strokes++;
    },
  });
  const frameOut = { poseW: [0, 0], pose: [0, 0, 0, 0], emo: [0, 0, 0, 0], lids: [0, 0], shape: [0, 0, 0, 0], mood: [0, 0, 0, 0], brow: [0, 0, 0, 0], eyeFx: [0, 0, 0, 0], own: 1, nod: 0, lean: 0, glow: 0, blush: 0 };

  function startMood(next, now, gesture) {
    const once = gesture ? MOODS[next].once : null;
    if (once === 'pop') S.nod.v -= 60;
    else if (once === 'jolt') {
      S.nod.v -= 80;
      S.flash.v += 30;
    } else if (once === 'nod') S.nod.v += 40;
    else if (once === 'laugh') laughUntil = now + 2300;
    else if (once === 'wink') {
      // One eye only: a blink already under way finishes first, and no blink shows during the wink
      // (both eyes shut reads as a blink, or as asleep).
      const inBlink = now >= blinkAt && now - blinkAt < 210;
      wink = { side: 1, at: inBlink ? blinkAt + 215 : now };
      return;
    }
    if (Math.random() < 0.45 && blinkAt - now > 400) blinkAt = now + 60;
  }

  function tick(now) {
    if (!enabled) return;
    raf = requestAnimationFrame(tick);
    if (renderer.lost) useFlat();
    if (!shown) return;
    if (!root.getClientRects().length) {
      prev = now;
      return;
    }
    const dt = clamp((now - prev) / 1000, 0.001, 0.05),
      t = now / 1000;
    prev = now;
    const still = reduced.matches;
    follow(look.x, tx, 9, dt);
    follow(look.y, ty, 9, dt);

    // Voice: real audio clip, browser speech, or nothing.
    const at = session?.clips?.length ? heard() : 0;
    const clip = session?.clips?.find((c) => at >= c.start && at < c.end);
    let voice = { env: 0, emo: null, tagged: false, voiced: false };
    if (clip) voice = listen(session, clip);
    else {
      bands.fill(0);
      if (browser && now < browser.until) {
        shapeAt(browser.track, now, visShape);
        voice = { env: 0.7, emo: null, tagged: false, voiced: true };
      } else SHAPES.closed.forEach((v, k) => (visShape[k] = v));
    }
    if (voice.voiced) lastVoiced = now;
    const talking = now - lastVoiced < 380;
    follow(S.talk, talking ? 1 : 0, talking ? 22 : 7, dt);
    follow(S.level, voice.env, 18, dt);

    // Mood: explicit preview > acting cue in the audio > app state > caption > calm, filtered by the
    // director (persona range, minimum dwell, hold through pauses, rationed gestures).
    const preview = acting && now < acting.until ? acting.emo : null;
    const ambient = state === 'thinking' ? 'think' : state === 'listening' ? 'warm' : now < captionUntil ? captionMood : 'idle';
    const speakingNow = Boolean(session) || Boolean(browser && now < browser.until) || state === 'speaking';
    const cue = director.update({ now, preview, voice: voice.emo, tagged: voice.tagged, speaking: speakingNow, ambient });
    const mood = cue.mood;
    if (emotion !== mood) {
      emotion = mood;
      root.dataset.emotion = mood;
      startMood(mood, now, cue.gesture === mood);
      onEmotion?.(mood);
    }
    // Slower blends read as feeling; quick ones as twitching. Persona range scales how far a mood plays.
    const tau = MOODS[mood].slow ? 0.6 : 0.38;
    const reach = cue.intensity;
    const p = { smile: 0, smirk: 0, browL: 0, browR: 0, inner: 0, widen: 0, squint: 0, blush: 0, roll: 0, lean: 0, gx: 0, gy: 0, chin: 0, open: 0, round: 0 };
    const fw = { warm: 0, focused: 0, think: 0, excited: 0 };
    let restW = 0;
    for (const key in weights) {
      const target = key === mood ? reach : key === 'idle' ? 1 - reach : 0;
      weights[key] += (target - weights[key]) * (1 - Math.exp(-dt / tau));
      const w = weights[key];
      if (w < 0.001) continue;
      const m = MOODS[key];
      p.smile += w * (m.smile || 0);
      p.smirk += w * (m.smirk || 0);
      p.browL += w * ((m.brow || 0) + (m.browL || 0));
      p.browR += w * ((m.brow || 0) + (m.browR || 0));
      p.inner += w * (m.inner || 0);
      p.widen += w * (m.widen || 0);
      p.squint += w * (m.squint || 0);
      p.blush += w * (m.blush || 0);
      p.roll += w * (m.roll || 0);
      p.lean += w * (m.lean || 0);
      p.gx += w * (m.gaze?.[0] || 0);
      p.gy += w * (m.gaze?.[1] || 0);
      p.chin += w * (m.chin || 0);
      if (m.rest) {
        p.open += w * m.rest.open;
        p.round += w * m.rest.round;
        restW += w;
      }
      for (const f in m.frames || {}) fw[f] += w * m.frames[f];
    }
    // Writing: look down at the pad most of the time and back up at the listener between phrases
    // (more often while talking, as people do when they note something mid-sentence).
    let down = 0;
    if (writing.on) {
      const cycle = talking ? 1700 : 2100,
        up = talking ? 560 : 380;
      const ph = (now - writing.since) % cycle;
      down = ph < cycle - up ? 1 : 0;
      if (writing.strokes !== writing.seen && now - writing.nodAt > 240) {
        writing.seen = writing.strokes;
        writing.nodAt = now;
        if (!still) S.nod.v += 5 + 4 * Math.random();
      }
    }
    follow(S.write, down, down ? 9 : 12, dt);
    const wd = S.write.x;
    p.gx += 0.42 * wd;
    p.gy += 0.85 * wd;
    p.chin -= 0.4 * wd;
    p.inner -= 0.18 * wd;
    p.squint += 0.12 * wd;
    const fsum = fw.warm + fw.focused + fw.think + fw.excited;
    const fk = fsum > 1 ? 1 / fsum : 1;

    // Speech prosody: stressed syllables nod the head and now and then flash the brows.
    envSlow += (voice.env - envSlow) * (1 - Math.exp(-dt / 0.28));
    const onset = voice.env - envSlow;
    let beat = false;
    if (clip && onset > 0.26 && now - lastBeat > 360) {
      lastBeat = now;
      beat = true;
      if (!still) S.nod.v += 18 + 30 * onset;
      if (onset > 0.36 && now - lastFlash > 1700) {
        lastFlash = now;
        S.flash.v += 20;
      }
    } else if (!clip && browser?.beat && now < browser.until) {
      // browser speech has no loudness to read: a longer word's boundary stands in for a stress
      browser.beat = false;
      if (now - lastBeat > 360) {
        lastBeat = now;
        beat = true;
        if (!still) S.nod.v += 16;
      }
    }

    // Body: a pose blended in below the chin, the writing arm while she notes something down and an
    // open hand now and then on a stressed word. Changing pose always passes through her resting body.
    // A jointed arm presents by itself (ira_arm.js); the painted explain pose is only for companions without one.
    const has = body ? (body.arm ? { ...body.has, explain: false } : body.has) : {};
    const g = gestures.update({ now, writing: writing.on, talking: talking && speakingNow, beat, mood, reduced: still, has, range: cue.intensity, weight: S.body.x });
    // Crossed arms open when she starts talking (or writes, or a gesture needs the arm) and close again
    // after a long silence; the arm can present only once they are open.
    let crossSt = body?.cross ? cross.update({ now, talking: talking && speakingNow, writing: writing.on, want: pendingArm > 0 || arm.phase !== 'down', still }) : null;
    if (crossSt && Array.isArray(hold?.cross)) crossSt = { uf: hold.cross[0], ur: hold.cross[1], open: hold.cross[0] >= 0.999 && hold.cross[1] >= 0.999 };
    if (writing.on || still) pendingArm = 0; // writing wins over a requested gesture; reduced motion has none
    if (pendingArm && (!crossSt || crossSt.open)) {
      arm.force(pendingArm, now);
      pendingArm = 0;
    }
    let armSt = body?.arm
      ? arm.update({ now, dt, talking: talking && speakingNow, engaged: GESTURE_MOODS.has(mood), still, blocked: writing.on || (crossSt ? !crossSt.open : false), range: cue.intensity, stresses: stressesAhead(), beat })
      : null;
    handsFree = bodyFor === shown && (!crossSt || crossSt.open) && (!armSt || arm.phase === 'down');
    if (armSt && typeof hold?.arm === 'number') armSt = { s: hold.arm, hand: hold.arm, ox: 0, oy: 0, dpsi: 0, couple: 0, elbowDy: 0 };
    if (g.started && !still) S.nod.v += 10;
    // quick in and out (about 85 ms and 100 ms from 10 to 90 %): the half-way frame, where both bodies show,
    // must not linger long enough to read as a second pair of arms
    follow(S.body, g.on ? 1 : 0, g.on ? 50 : 42, dt);
    const bodyW = g.kind ? clamp(S.body.x, 0, 1) : 0;

    // Mouth: the viseme shape while talking, the mood's resting shape while silent.
    const talk = S.talk.x;
    const sp = hold?.shape;
    const gain = clip ? 0.74 + 0.56 * voice.env : 1;
    const gate = clip ? smooth(0.025, 0.08, voice.env) : 1;
    const openT = sp ? sp[0] : lerp(p.open, visShape[0] * gain * gate, talk);
    follow(S.open, openT, 45, dt);
    follow(S.wide, sp ? sp[1] : lerp(0, visShape[1], talk), 30, dt);
    follow(S.round, sp ? sp[2] : lerp(p.round, visShape[2], talk), 28, dt);
    follow(S.teeth, sp ? sp[3] : lerp(0, visShape[3], talk), 34, dt);
    follow(S.press, sp ? sp[4] : visShape[4] * talk, 50, dt);
    follow(S.smile, p.smile + 0.08 * talk, 7, dt);
    follow(S.smirk, p.smirk, 7, dt);

    // Brows, lids, gaze, blush, head.
    follow(S.flash, 0, 9, dt);
    follow(S.browL, p.browL, 14, dt);
    follow(S.browR, p.browR, 14, dt);
    follow(S.inner, p.inner, 9, dt);
    follow(S.widen, p.widen, 12, dt);
    follow(S.squint, p.squint, 10, dt);
    follow(S.blush, p.blush, 3, dt);
    if (now > saccadeAt) {
      saccadeAt = now + (talking ? 900 : 1300) + Math.random() * (talking ? 1800 : 3200);
      const r = talking ? 0.18 : 0.38;
      sacX = (Math.random() * 2 - 1) * r;
      sacY = (Math.random() * 2 - 1) * r * 0.6;
    }
    follow(S.gazeX, clamp(p.gx + sacX * (1 - 0.8 * wd), -1, 1), 46, dt);
    follow(S.gazeY, clamp(p.gy + sacY * (1 - 0.8 * wd), -1, 1), 46, dt);
    follow(S.roll, p.roll + (still ? 0 : 0.25 * Math.sin(t * 0.77) + 0.35 * talk * Math.sin(t * 1.13)), MOODS[mood].slow ? 2.4 : 4, dt);
    follow(S.lean, p.lean + (state === 'listening' ? 0.7 + mic : 0), 6, dt);
    const laugh = now < laughUntil ? smooth(0, 300, laughUntil - now) : 0;
    follow(S.nod, -2.2 * p.chin + (still ? 0 : 0.5 * talk * Math.sin(t * 1.7)), 9, dt);

    // Eyelids: crisp lifelike blinks (~150ms) and snappy winks (~350ms), zero sluggish lag.
    let lid = 0;
    const age = now - blinkAt;
    if (age >= 0) {
      lid = age < 55 ? ease(age / 55) : age < 75 ? 1 : 1 - ease((age - 75) / 75);
      if (age > 150) {
        blinkDouble = !blinkDouble && Math.random() < 0.14;
        blinkAt = now + (blinkDouble ? 130 : 2400 + Math.random() * 3400);
      }
    }
    const wa = wink ? now - wink.at : -1;
    const lids = wa >= 0 ? [0, 0] : [lid, lid];
    if (wa >= 0) {
      lids[wink.side] = wa < 65 ? ease(wa / 65) : wa < 255 ? 1 : 1 - ease((wa - 255) / 95);
      if (wa > 350) wink = null;
    }
    if (state === 'dreaming') lids[0] = lids[1] = 1;
    if (hold?.lids) [lids[0], lids[1]] = hold.lids;

    // Pack the frame (no horizontal neck shear or radial face expansion; subtle breathing & speech nod only).
    const breath = still ? 0 : Math.sin(t * 1.47);
    const f = frameOut;
    f.poseW[0] = g.kind === 'explain' && body?.has.explain && !body.arm ? bodyW : 0;
    f.poseW[1] = g.kind === 'write' && body?.has.write && !body.arm ? bodyW : 0;
    f.arm = armSt ? armPose(body.arm, armSt, f.arm === ARM_OFF ? {} : f.arm) : ARM_OFF;
    f.cross = crossSt ? crossPose(body.cross, crossSt, f.cross === CROSS_OFF ? {} : f.cross) : CROSS_OFF;
    f.pose[0] = 0;
    f.pose[1] = still ? 0 : -0.20 * breath;
    f.pose[2] = still ? 0 : S.roll.x * 0.022;
    f.pose[3] = breath;
    f.nod = still ? 0 : clamp(S.nod.x + laugh * 1.0 * Math.sin(t * 24), -2.5, 2.5);
    f.lean = 0;
    glow += (S.level.x + bands[2] * 0.4 - glow) * (1 - Math.exp(-dt / 0.08));
    f.glow = glow;
    f.emo[0] = fw.warm * fk;
    f.emo[1] = fw.focused * fk;
    f.emo[2] = fw.think * fk;
    f.emo[3] = fw.excited * fk;
    // Hand off the painted expression mouth BEFORE the procedural mouth opens, so painted teeth never collide with rigged teeth.
    f.own = (1 - smooth(0.01, 0.06, Math.max(talk, S.open.x * 2))) * (1 - clamp(restW * 2.5));
    f.lids[0] = lids[0];
    f.lids[1] = lids[1];
    f.shape[0] = clamp(S.open.x, 0, 1.1);
    f.shape[1] = clamp(S.wide.x, -0.2, 1);
    f.shape[2] = clamp(S.round.x, 0, 1);
    f.shape[3] = clamp(S.teeth.x, 0, 1);
    f.mood[0] = S.smile.x;
    f.mood[1] = S.smirk.x;
    f.mood[2] = clamp(S.press.x, 0, 1);
    f.brow[0] = S.browL.x + S.flash.x;
    f.brow[1] = S.browR.x + S.flash.x;
    f.brow[2] = S.inner.x;
    f.eyeFx[0] = S.widen.x;
    f.eyeFx[1] = clamp(S.squint.x + 0.5 * laugh, 0, 1);
    f.eyeFx[2] = S.gazeX.x;
    f.eyeFx[3] = S.gazeY.x;
    f.blush = clamp(S.blush.x, 0, 1);
    // Copy held values in: assigning a held array would alias it, and the next tick would overwrite it.
    if (hold?.frame)
      for (const [k, v] of Object.entries(hold.frame)) {
        if (Array.isArray(v) && Array.isArray(f[k])) f[k].splice(0, v.length, ...v);
        else f[k] = v;
      }
    renderer.draw(f, rig, shown);
    lastFrame = f;

    // Rings spin faster while she talks; the speed eases, so they never jump.
    if (!still) {
      spinA = (spinA + dt * (360 / 34) * (1 + 0.9 * talk)) % 360;
      spinB = (spinB - dt * (360 / 22) * (1 + talk)) % 360;
      outerRing.style.transform = `rotate(${spinA.toFixed(2)}deg)`;
      innerRing.style.transform = `rotate(${spinB.toFixed(2)}deg)`;
    }
    // Cheap CSS glow: only opacity/transform depend on these, and they are written only on change.
    const shimmer = !still && ['thinking', 'dreaming'].includes(state) ? 0.5 + 0.5 * Math.sin(t * 3) : 0;
    const pulse = Math.round((glow + 0.05 * breath + 0.2 * shimmer) * 100) / 100;
    if (pulse !== cssPulse) root.style.setProperty('--pulse', String((cssPulse = pulse)));
    for (let i = 0; i < 3; i++) {
      const b = Math.round(bands[i] * 50) / 50;
      if (b !== cssBands[i]) root.style.setProperty('--band' + i, String((cssBands[i] = b)));
    }
  }
  let lastFrame = null;
  function setActive(on) {
    enabled = on;
    cancelAnimationFrame(raf);
    if (on) {
      prev = performance.now();
      raf = requestAnimationFrame(tick);
    } else stopAudio();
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
    beginSpeech,
    attachParallax,
    setState(next) {
      root.dataset.state = state = next || 'idle';
    },
    getState: () => state,
    getEmotion: () => emotion,
    setMicLevel(v) {
      mic = clamp(v);
    },
    sayCaption,
    // Write a committed memory note on the pad (resolves when the line is written).
    writeNote: (text) => notes.write(text),
    // Act a mood for `ms` (expression previews, tests).
    act(emo, ms = 3200) {
      acting = { emo: normEmotion(emo), until: performance.now() + ms };
    },
    // Show a body pose for `ms` ('explain' or 'write'; needs the companion's body art).
    gesture(kind, ms = 2400) {
      // the jointed arm rises once her arms are uncrossed, and not while she writes or with reduced motion
      if (kind === 'explain' && body?.arm) pendingArm = ms;
      else gestures.force(kind, ms, performance.now());
    },
    // Freeze rig channels for inspection: { shape:[open,wide,round,teeth,press], lids:[l,r], arm: 0..1 (along the lift),
    // cross: [front, rear] 0 crossed .. 1 hanging }.
    hold(spec) {
      hold = spec || null;
    },
    debug: () => ({
      renderer: renderer.kind,
      shown,
      body: body ? Object.keys(body.has).filter((k) => body.has[k]) : [],
      hand: Boolean(body?.hand),
      gesture: { kind: gestures.kind, w: Math.round(S.body.x * 100) / 100 },
      arm: body?.arm ? { phase: arm.phase, s: Math.round((lastFrame?.arm?.s ?? 0) * 1000) / 1000 } : null,
      cross: body?.cross ? { uf: Math.round((lastFrame?.cross?.uf ?? 0) * 1000) / 1000, ur: Math.round((lastFrame?.cross?.ur ?? 0) * 1000) / 1000 } : null,
      frame: lastFrame && JSON.parse(JSON.stringify(lastFrame)),
    }),
    async playSyncPayload(payload, done) {
      if (!payload?.audio_b64) return false;
      // One ready-made payload is one clip: never split it into clauses (that replays the audio).
      await stream(payload.text || 'Audio', () => payload, '+0%', done, true);
      return true;
    },
    startBrowserSpeech: sayCaption,
    pulseBrowserWord,
    clearBrowserSpeech() {
      browser = null;
    },
    destroy() {
      setActive(false);
      notes.destroy();
      resize.disconnect();
      for (const event of ['pointerdown', 'keydown']) window.removeEventListener(event, unlock);
      ac?.close();
    },
  };
}
