// The presenting arm as a jointed rig: the forearm is pinned at the elbow and the hand at the wrist,
// and the wrist travels a curved path from hanging below the frame to the held offer, so the arm moves
// the way an arm moves instead of cross-fading between two pictures.
//
// The art comes from scripts/avatar_arm_rig.py (rig.json "arm": elbow, wrist, tilt, path, and three
// 512 layers: the plate the arm moves in front of, the forearm, the hand). This module is the motion
// only: createArm() decides when the arm rises and where it is on each frame, armPose() turns that
// into the joint transforms ira_avatar.js hands to the shader. No DOM, so tests can drive it.
//
// Timing and feel from Astra's motion spec: a minimum-jerk lift of about 800 ms that lands on a
// stressed word, a slower lowering on the same path, the wrist trailing the forearm by about 40 ms,
// a 2-3 px overshoot as it arrives, small lifts on stressed words while held, and a slow drift so it
// never freezes.

const TAU = Math.PI * 2;
const clamp01 = (x) => (x < 0 ? 0 : x > 1 ? 1 : x);
const smooth = (a, b, x) => {
  const t = clamp01((x - a) / (b - a));
  return t * t * (3 - 2 * t);
};

// Minimum jerk: zero velocity and acceleration at both ends, the velocity a single broad peak.
export function minJerk(u) {
  u = clamp01(u);
  return u * u * u * (10 - 15 * u + 6 * u * u);
}

export function bezier(P, s) {
  const u = 1 - s,
    a = u * u * u,
    b = 3 * u * u * s,
    c = 3 * u * s * s,
    d = s * s * s;
  return [a * P[0][0] + b * P[1][0] + c * P[2][0] + d * P[3][0], a * P[0][1] + b * P[1][1] + c * P[2][1] + d * P[3][1]];
}

// A quintic from (x0, v0) to x1 over T ms that ends at rest: the minimum-jerk curve when v0 is 0, and a
// smooth change of course when the arm is turned round mid-flight (it keeps its speed, then eases).
export function plan(x0, v0, x1, T, t0) {
  const d = x1 - x0,
    a1 = v0 * T;
  return { t0, T, x0, x1, a1, a3: 10 * d - 6 * a1, a4: -15 * d + 8 * a1, a5: 6 * d - 3 * a1 };
}

export function planAt(p, now) {
  const u = clamp01((now - p.t0) / p.T);
  if (u >= 1) return { x: p.x1, v: 0, u: 1 };
  const u2 = u * u,
    u3 = u2 * u;
  return {
    x: p.x0 + p.a1 * u + p.a3 * u3 + p.a4 * u3 * u + p.a5 * u3 * u2,
    v: (p.a1 + 3 * p.a3 * u2 + 4 * p.a4 * u3 + 5 * p.a5 * u3 * u) / p.T,
    u,
  };
}

// Critically damped follow (implicit, stable at any frame time), as in ira_avatar.js.
function follow(s, target, omega, dt) {
  const f = 1 + 2 * dt * omega,
    hoo = dt * omega * omega,
    hhoo = dt * hoo,
    inv = 1 / (f + hhoo);
  const x = (f * s.x + dt * s.v + hhoo * target) * inv;
  s.v = (s.v + hoo * (target - s.x)) * inv;
  s.x = x;
}

// Stressed syllables in a clip's loudness envelope (env sampled at fps), in seconds: where the envelope
// jumps above its own slow average, as the live beat detector in ira_avatar.js measures it, so the arm
// can plan to land on one instead of reacting after it.
export function stressTimes(env, fps, { rise = 0.26, gap = 0.36, slow = 0.28 } = {}) {
  const out = [];
  if (!env?.length || !fps) return out;
  const k = 1 - Math.exp(-1 / (fps * slow));
  let avg = env[0] || 0,
    last = -1e9;
  for (let i = 1; i < env.length - 1; i++) {
    avg += (env[i] - avg) * k;
    const on = env[i] - avg;
    const t = i / fps;
    if (on > rise && env[i] >= env[i - 1] && env[i] >= env[i + 1] && t - last > gap) {
      out.push({ t, strength: on });
      last = t;
    }
  }
  return out;
}

export const ARM = {
  raise: [760, 840], // ms, from the start of the lift to the palm arriving
  lower: [860, 980],
  hold: [1400, 2800], // held, from arrival
  rest: [7000, 13000], // after lowering, before the next one (divided by the persona's range)
  warmup: 1200, // talking this long before the first gesture
  skip: 0.3, // eligible phrases left without a gesture
  lead: 55, // ms the palm arrives before the stressed syllable
  bridge: 650, // a pause in speech shorter than this does not lower the arm
  lag: 50, // wrist follow, rad/s (about 40 ms behind the forearm)
  lagMax: (12 * Math.PI) / 180,
  overshoot: 2.5, // px the wrist rises past its mark as it arrives
  settle: 150, // ms to come back from it
  accent: { up: [115, 145], down: [180, 230], lift: [4, 7], out: [1, 2], gap: 650, max: 2 },
  vary: { x: 5, y: 7, pitch: (4 * Math.PI) / 180 }, // per gesture, so no two offers land in the same place
  couple: 70, // ms the shoulder leads the arm
};

// createArm(opts): the arm's state machine.
//   update(input) every frame -> state for armPose(). input:
//     now (ms), dt (s), talking, engaged (a mood that gestures), still (reduced motion: no motion at all),
//     blocked (writing: the arm stays down), range (persona, 0.5..1.5),
//     stressIn: ms until the next stressed syllable the voice will play (null when unknown),
//     beat: a stressed syllable heard this frame (fallback when there is no look-ahead)
//   force(ms, now): raise now and hold for ms (previews, tests)
//   reset(): back to hanging, timers cleared (companion changed)
export function createArm({ rand = Math.random, cfg = ARM } = {}) {
  const pick = ([a, b]) => a + rand() * (b - a);
  let p = plan(0, 0, 0, 1, 0), // path progress, 0 hanging .. 1 held
    phase = 'down', // down | raising | held | lowering
    since = 0, // when the phase began
    holdUntil = 0,
    nextAt = 0,
    talkSince = null,
    quietSince = null,
    forcedUntil = 0,
    accents = [],
    accentCount = 0,
    lastAccent = -1e9,
    vary = { x: 0, y: 0, pitch: 0 },
    seed = rand() * 100,
    coupleOn = false;
  const hand = { x: 0, v: 0 }, // hand angle as a fraction of its held lean, trailing the path
    drift = { x: 0, v: 0 },
    couple = { x: 0, v: 0 },
    out = { s: 0, ox: 0, oy: 0, dpsi: 0, hand: 0, couple: 0, elbowDy: 0, phase: 'down', active: false };

  function goUp(now, T) {
    const cur = planAt(p, now);
    // a lift that starts part way up takes a share of the time, never less than half
    const t = T * Math.max(0.5, 1 - cur.x);
    p = plan(cur.x, cur.v, 1, t, now);
    phase = 'raising';
    since = now;
    accentCount = 0;
    accents = [];
    vary = { x: (rand() * 2 - 1) * cfg.vary.x, y: (rand() * 2 - 1) * cfg.vary.y, pitch: (rand() * 2 - 1) * cfg.vary.pitch };
    seed = rand() * 100;
    coupleOn = true;
  }
  function goDown(now) {
    const cur = planAt(p, now);
    p = plan(cur.x, cur.v, 0, pick(cfg.lower) * Math.max(0.5, cur.x), now);
    phase = 'lowering';
    since = now;
  }

  return {
    get phase() {
      return phase;
    },
    force(ms, now) {
      forcedUntil = now + ms;
      if (phase === 'down' || phase === 'lowering') goUp(now, pick(cfg.raise));
      holdUntil = now + ms;
    },
    reset() {
      p = plan(0, 0, 0, 1, 0);
      phase = 'down';
      holdUntil = nextAt = forcedUntil = 0;
      talkSince = quietSince = null;
      hand.x = hand.v = drift.x = drift.v = couple.x = couple.v = 0;
      accents = [];
      coupleOn = false;
    },
    update({ now, dt = 1 / 60, talking = false, engaged = false, still = false, blocked = false, range = 1, stressIn = null, beat = false }) {
      dt = Math.min(Math.max(dt, 0), 0.1);
      if (talking) {
        if (talkSince === null) talkSince = now;
        quietSince = null;
      } else {
        talkSince = null;
        if (quietSince === null) quietSince = now;
      }
      const forced = now < forcedUntil;
      if (still) {
        // reduced motion: hanging, no drift, nothing scheduled
        if (phase !== 'down') {
          p = plan(0, 0, 0, 1, now);
          phase = 'down';
        }
      } else if (phase === 'down') {
        const ready = talking && engaged && !blocked && now >= nextAt && talkSince !== null && now - talkSince >= cfg.warmup;
        if (forced) goUp(now, pick(cfg.raise));
        else if (ready) {
          const T = pick(cfg.raise);
          // land on the next stressed syllable: start when it is one lift (plus the lead) away
          const fits = stressIn !== null && stressIn >= T + cfg.lead - 25 && stressIn <= T + cfg.lead + 45;
          const reactive = stressIn === null && beat; // no look-ahead (browser speech): go on the beat
          if (fits || reactive) {
            if (rand() < cfg.skip) nextAt = now + 1500; // leave this phrase alone
            else goUp(now, fits ? Math.max(cfg.raise[0], Math.min(cfg.raise[1], stressIn - cfg.lead)) : T);
          }
        }
      } else if (phase === 'raising') {
        if (blocked && !forced) goDown(now);
        else if (planAt(p, now).u >= 1) {
          phase = 'held';
          since = now;
          if (!forced) holdUntil = now + pick(cfg.hold);
        }
      } else if (phase === 'held') {
        const pause = quietSince !== null && now - quietSince > cfg.bridge;
        if ((blocked || pause || now >= holdUntil) && !(forced && !blocked)) goDown(now);
        else if (accentCount < cfg.accent.max && now - lastAccent >= cfg.accent.gap) {
          // a small lift on a stressed word, its top 30-50 ms before the syllable
          const up = pick(cfg.accent.up);
          const due = stressIn !== null ? stressIn <= up + 40 && stressIn >= up + 20 : beat;
          if (due && now - since > 200) {
            accents.push({ t0: now, up, down: pick(cfg.accent.down), lift: pick(cfg.accent.lift), out: pick(cfg.accent.out) });
            accentCount++;
            lastAccent = now;
          }
        }
      } else if (phase === 'lowering') {
        if (planAt(p, now).u >= 1) {
          phase = 'down';
          since = now;
          nextAt = now + pick(cfg.rest) / Math.max(0.5, range);
        } else if (forced) goUp(now, pick(cfg.raise));
      }

      const cur = planAt(p, now);
      const s = clamp01(cur.x);
      // the hand turns toward its held lean with the path, a little behind it
      follow(hand, s, cfg.lag, dt);
      const lagMax = cfg.lagMax / ((104 * Math.PI) / 180); // as a share of the hand's turn (about 104 degrees)
      if (Math.abs(hand.x - s) > lagMax) hand.x = s + Math.sign(hand.x - s) * lagMax;

      // arrival: the wrist rises a few px past its mark and the hand extends 2 degrees, then both settle
      let arrive = 0;
      if (phase === 'raising') arrive = smooth(0.8, 1, cur.u);
      else if (phase === 'held') arrive = 1 - minJerk((now - since) / cfg.settle);
      // drift and accents only while held (drift fades in and out over about 250 ms)
      follow(drift, phase === 'held' ? 1 : 0, 12, dt);
      const t = now / 1000 + seed;
      const dr = drift.x;
      let ax = 0,
        ay = 0;
      accents = accents.filter((a) => now - a.t0 < a.up + a.down);
      for (const a of accents) {
        const e = now - a.t0;
        const k = e < a.up ? minJerk(e / a.up) : 1 - minJerk((e - a.up) / a.down);
        ax -= a.out * k; // outward is toward image left for this arm
        ay -= a.lift * k;
      }
      const varyW = smooth(0.5, 1, s);
      out.s = s;
      out.ox = vary.x * varyW + dr * 1.5 * Math.sin(TAU * 0.22 * t) + ax;
      out.oy = vary.y * varyW - cfg.overshoot * arrive + dr * 2 * Math.sin(TAU * 0.28 * t + 1.3) + ay;
      out.hand = hand.x;
      out.dpsi = vary.pitch * varyW + ((2 * Math.PI) / 180) * arrive + dr * ((1.05 * Math.PI) / 180) * Math.sin(TAU * 0.39 * t + 2.1);
      // the shoulder and elbow lean into the gesture a moment before the arm moves, keep half while
      // it is held, and let go soon after it starts down
      const coupleT = phase === 'raising' ? 1 : phase === 'held' ? 0.5 : phase === 'lowering' && now - since < 100 ? 0.5 : 0;
      follow(couple, still ? 0 : coupleT, 14, dt);
      out.couple = couple.x;
      out.elbowDy = dr * Math.sin(TAU * 0.234 * (t - 0.07));
      out.phase = phase;
      out.active = s > 0.0005 || couple.x > 0.002;
      return out;
    },
  };
}

// Joint transforms for the shader from the rig (rig.json "arm") and the arm's state. The forearm is
// rotated about the elbow onto the elbow-to-wrist line and stretched or shortened along itself (a short
// forearm is one pointing at you), never behind the elbow, so the elbow's round end turns into itself.
// The hand turns about the wrist from pointing down to its painted lean and is foreshortened along its
// length until late in the lift. Mirrors pose() in scripts/avatar_arm_rig.py.
export function armPose(rig, st, out = {}) {
  const [ex, ey] = rig.elbow,
    [wx, wy] = rig.wrist;
  const lean = 2 * st.couple,
    elbowOut = 4 * st.couple;
  const Ex = ex - lean - elbowOut,
    Ey = ey + (st.elbowDy || 0);
  const w = bezier(rig.path, st.s);
  const Wx = w[0] + st.ox - lean,
    Wy = w[1] + st.oy;
  const f0x = wx - ex,
    f0y = wy - ey,
    l0 = Math.hypot(f0x, f0y) || 1;
  const fx = Wx - Ex,
    fy = Wy - Ey,
    l = Math.hypot(fx, fy) || 1e-3;
  const tilt = (rig.tilt * Math.PI) / 180,
    H = Math.PI - tilt; // the hand's painted lean, measured from pointing down toward image left
  out.elbow = [Ex, Ey];
  out.elbow0 = [ex, ey];
  out.fore0 = [f0x / l0, f0y / l0];
  out.rot = Math.atan2(fy, fx) - Math.atan2(f0y, f0x);
  out.ratio = l0 / l;
  out.wrist = [Wx, Wy];
  out.wrist0 = [wx, wy];
  out.hand0 = [-Math.sin(tilt), -Math.cos(tilt)];
  out.handRot = H * st.hand - H + (st.dpsi || 0);
  out.handScale = 0.66 + 0.34 * smooth(0.59, 1, st.s);
  out.couple = st.couple;
  out.shoulder = rig.shoulder || [ex, ey - 190];
  out.s = st.s;
  out.on = 1;
  return out;
}

// Crossed arms (Ira, Zara, Tara): the two forearms swing down about their elbows and leave through the
// bottom fade, the upper arm on the rear side turns in about the shoulder as its forearm drops, and the
// body underneath is the rest frame throughout, so nothing cross-fades. Astra's timing: the front arm
// first (110 ms after she engages), the rear one 90 ms later, about 530 ms each; crossing again goes
// the other way round, rear first, a little slower, after 8-12 s of silence, and speech cancels it.
export const CROSS = {
  engage: 250, // ms of talking before she uncrosses
  uncross: [490, 570],
  front: 110, // ms after engaging, the front forearm starts
  rear: 200,
  recross: [590, 690],
  lag: [100, 140], // the front forearm follows the rear one by this much when crossing again
  quiet: [8000, 12000],
};

// createCross(opts): update({ now, talking, writing, want, still }) -> { uf, ur, open }
//   want: something needs her arms free (a gesture waiting, the arm still up)
//   uf, ur: front and rear forearm progress, 0 crossed .. 1 hanging; open when both are down
export function createCross({ rand = Math.random, cfg = CROSS } = {}) {
  const pick = ([a, b]) => a + rand() * (b - a);
  let f = plan(0, 0, 0, 1, 0),
    r = plan(0, 0, 0, 1, 0),
    want = 0,
    talkSince = null,
    quietSince = 0,
    quietFor = pick(cfg.quiet);
  const out = { uf: 0, ur: 0, open: false };
  const at = (p, now) => planAt(p, now);
  return {
    reset() {
      f = plan(0, 0, 0, 1, 0);
      r = plan(0, 0, 0, 1, 0);
      want = 0;
      talkSince = null;
    },
    update({ now, talking = false, writing = false, want: need = false, still = false }) {
      if (talking) {
        if (talkSince === null) talkSince = now;
        quietSince = null;
      } else {
        talkSince = null;
        if (quietSince === null) {
          quietSince = now;
          quietFor = pick(cfg.quiet);
        }
      }
      const engage = !still && (writing || need || (talking && now - talkSince >= cfg.engage));
      const cf = at(f, now),
        cr = at(r, now);
      if (want === 0 && engage) {
        want = 1;
        const fromRest = cf.x < 0.001 && cr.x < 0.001; // fully crossed: the staggered start
        const T = pick(cfg.uncross);
        f = plan(cf.x, cf.v, 1, T * Math.max(0.5, 1 - cf.x), now + (fromRest ? cfg.front : 0));
        r = plan(cr.x, cr.v, 1, T * Math.max(0.5, 1 - cr.x), now + (fromRest ? cfg.rear : 0));
      } else if (want === 1 && !engage && !writing && quietSince !== null && now - quietSince >= quietFor) {
        want = 0;
        const T = pick(cfg.recross);
        r = plan(cr.x, cr.v, 0, T * Math.max(0.5, cr.x), now);
        f = plan(cf.x, cf.v, 0, T * Math.max(0.5, cf.x), now + pick(cfg.lag));
      }
      const nf = at(f, now),
        nr = at(r, now);
      out.uf = clamp01(nf.x);
      out.ur = clamp01(nr.x);
      out.open = out.uf >= 0.999 && out.ur >= 0.999;
      return out;
    },
  };
}

// Shader inputs for the crossed forearms (rig.json "cross"). The rear elbow rides the upper arm as it
// turns about the shoulder; the plate is sampled through the same turn (crossBend).
export function crossPose(c, st, out = {}) {
  const deg = Math.PI / 180;
  const [sx, sy] = c.upper.shoulder;
  const [ex, ey] = c.rear.elbow;
  // how much of the shoulder turn reaches the elbow (bendAt() in the shader)
  let w = clamp01((ey - sy - 40) / 140);
  w = w * w * (3 - 2 * w) * clamp01((c.upper.x1 - ex) / 30);
  const th = st.ur * c.upper.turn * deg * w,
    co = Math.cos(th),
    si = Math.sin(th);
  out.front = c.front;
  out.rear = c.rear;
  out.rearElbow = [sx + co * (ex - sx) - si * (ey - sy), sy + si * (ex - sx) + co * (ey - sy)];
  out.frontTurn = c.front.turn * deg * st.uf;
  out.frontStretch = 1 + (c.front.stretch - 1) * st.uf;
  out.rearTurn = c.rear.turn * deg * st.ur;
  out.rearStretch = 1 + (c.rear.stretch - 1) * st.ur;
  out.bend = (1 - st.ur) * c.upper.turn * deg;
  out.shoulder = c.upper.shoulder;
  out.x1 = c.upper.x1;
  out.uf = st.uf;
  out.ur = st.ur;
  out.on = 1;
  return out;
}
