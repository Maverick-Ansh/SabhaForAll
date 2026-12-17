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

// At rest at x since long ago (so nothing counts it as a move still under way).
export const still = (x = 0) => plan(x, 0, x, 1, -1e9);

// Same-direction moves: a quintic from (x0, v0) that is already heading for x1 keeps to its own side of x1
// only while v0 T <= 2.5 (x1 - x0); past that it would run beyond x1 and come back. This is the longest T
// that stays monotonic (a pure slow-down onto x1, never faster than v0). No floor: a millisecond's floor let
// an arm a hair from the end of the path run past it (Astra); a sub-millisecond T is a stop on arrival.
export function monotonicT(x0, v0, x1, T) {
  const d = Math.abs(x1 - x0),
    sp = Math.abs(v0);
  return sp > 1e-9 && (x1 - x0) * v0 > 0 && sp * T > 2.5 * d ? Math.max(1e-6, (2.5 * d) / sp) : T;
}

// The time to brake from speed v (per ms) with `room` left before the end of the path: at most `brake` ms,
// and short enough to stop 10 % inside the end (a brake covers v Tb / 2). Sub-millisecond when the arm is a
// hair from the end, never a floor that would carry it past.
export function brakeT(v, room, brake) {
  return Math.max(1e-6, Math.min(brake, (1.8 * Math.max(0, room)) / Math.abs(v)));
}

// A rig's baked fade, f(t) = 1 + c1 t + c2 t^2 + c3 t^3 over the stage's fade (t from y0 to the bottom):
// within [0, 1] and never brighter lower down. Each sample is held to the lowest one above it, not only to
// its neighbour: a slow rise of 0.005 a sample passed the neighbour test and brightened 6 % (Astra).
export function fadeOk([y0, c1, c2, c3]) {
  if (y0 >= 512) return true;
  let lo = 1;
  for (let i = 0; i <= 64; i++) {
    const t = i / 64,
      f = 1 + t * (c1 + t * (c2 + t * c3));
    if (!(f >= -0.05 && f <= 1.01) || f > lo + 0.005) return false;
    lo = Math.min(lo, f);
  }
  return true;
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
  lowerMin: 550, // a lowering from part way up takes its share of `lower`, never less than this
  brake: 100, // ms to stop an arm moving the wrong way before it turns round
  hold: [1400, 2800], // held, from arrival
  rest: [7000, 13000], // after lowering, before the next one (divided by the persona's range)
  warmup: 1200, // talking this long before the first gesture
  skip: 0.3, // eligible phrases left without a gesture
  lead: 55, // ms the palm arrives before the stressed syllable
  aim: 20, // ms either side of the planned landing a stress may fall and still be aimed at
  bridge: 650, // a pause in speech shorter than this does not lower the arm
  lag: 50, // wrist follow, rad/s (about 40 ms behind the forearm)
  lagMax: (12 * Math.PI) / 180,
  overshoot: 2.5, // px the wrist rises past its mark as it arrives
  settle: 150, // ms to come back from it
  accent: { up: [115, 145], down: [180, 230], lift: [4, 7], out: [1, 2], gap: 650, max: 2 },
  vary: { x: 2, y: 7, pitch: (4 * Math.PI) / 180 }, // per gesture, so no two offers land in the same place
  couple: 70, // ms the shoulder leads the arm
};

// createArm(opts): the arm's state machine.
//   update(input) every frame -> state for armPose(). input:
//     now (ms), dt (s), talking, engaged (a mood that gestures), still (reduced motion: no motion at all),
//     blocked (writing: the arm stays down, and wins over a requested gesture), range (persona, 0.5..1.5),
//     stresses: ms until each stressed syllable the voice has scheduled, soonest first (null when there is
//       no look-ahead, as with browser speech; stressIn, a single number, is still accepted),
//     beat: a stressed syllable heard this frame (the fallback when there is no look-ahead)
//   force(ms, now): raise now and hold for ms from arrival (previews, tests)
//   reset(): back to hanging, timers cleared (companion changed)
//
// Every change of course is continuous in position and speed: an arm turned round mid-flight first brakes
// to a stop (over about 100 ms, never past the end of its path), then sets off the other way from rest.
export function createArm({ rand = Math.random, cfg = ARM } = {}) {
  const pick = ([a, b]) => a + rand() * (b - a);
  let p = still(0), // path progress, 0 hanging .. 1 held
    then = null, // after a brake: { x1, T(x) } to set off toward once stopped
    phase = 'down', // down | raising | held | lowering
    since = 0, // when the phase began
    holdUntil = 0,
    nextAt = 0,
    talkSince = null,
    quietSince = null,
    forceHold = 0, // a requested gesture's hold, waiting for the arm to arrive
    forcedUntil = 0, // ... and once it has, when it may lower
    accents = [],
    accentCount = 0,
    lastAccent = -1e9,
    vary = { x: 0, y: 0, pitch: 0 },
    seed = rand() * 100,
    aimT = pick(cfg.raise), // the lift time the next gesture aims to land with
    residual = { from: 0, t0: -1e9 }, // the arrival lift still settling when the arm turned round
    lastArrive = 0;
  const hand = { x: 0, v: 0 }, // hand angle as a fraction of its held lean, trailing the path
    drift = { x: 0, v: 0 },
    couple = { x: 0, v: 0 },
    out = { s: 0, ox: 0, oy: 0, dpsi: 0, hand: 0, couple: 0, elbowDy: 0, phase: 'down', active: false, accents: 0 };

  // Head for x1, arriving at rest after T(x) ms (x: where the arm is when it sets off).
  function go(now, x1, T) {
    const cur = planAt(p, now);
    const dir = Math.sign(x1 - cur.x);
    if (cur.v * dir < -1e-7) {
      // moving the other way: stop first. This quintic's speed falls as (1-u)^2 (1+2u), so it covers
      // v*Tb/2; Tb is shortened if that would run past the end of the path. A brake already under way
      // carries on as planned and only its next destination changes.
      if (then && cur.u < 1) {
        then = { x1, T };
        return;
      }
      const Tb = brakeT(cur.v, cur.v > 0 ? 1 - cur.x : cur.x, cfg.brake);
      p = plan(cur.x, cur.v, cur.x + (cur.v * Tb) / 2, Tb, now);
      then = { x1, T };
    } else {
      // already going this way (or at rest): on to x1 from here, never past it (a brake turned back the way
      // it was going, say, is still moving fast toward x1)
      p = plan(cur.x, cur.v, x1, monotonicT(cur.x, cur.v, x1, T(cur.x)), now);
      then = null;
    }
  }
  function turnRound(now) {
    // whatever of the arrival lift is still showing settles out instead of dropping
    residual = { from: lastArrive, t0: now };
  }
  function goUp(now, T) {
    const cur = planAt(p, now);
    if (cur.x < 0.01 && drift.x < 0.01) {
      // a new gesture from hanging: a new place to land; one turned round mid-flight keeps its own
      vary = { x: (rand() * 2 - 1) * cfg.vary.x, y: (rand() * 2 - 1) * cfg.vary.y, pitch: (rand() * 2 - 1) * cfg.vary.pitch };
      seed = rand() * 100;
    }
    turnRound(now);
    // a lift that starts part way up takes a share of the time, never less than half
    go(now, 1, (x) => T * Math.max(0.5, 1 - x));
    phase = 'raising';
    since = now;
  }
  function goDown(now) {
    const L = pick(cfg.lower);
    turnRound(now);
    // the last pixel or so (a turn-round at the bottom) settles at once rather than over the minimum lowering
    go(now, 0, (x) => (x < 0.005 ? 120 : Math.max(cfg.lowerMin, L * x)));
    phase = 'lowering';
    since = now;
  }
  function settle(now) {
    p = still(0);
    then = null;
    phase = 'down';
    since = now;
    hand.x = hand.v = drift.x = drift.v = couple.x = couple.v = 0;
    accents = [];
    accentCount = 0;
    forceHold = forcedUntil = holdUntil = 0;
    residual = { from: 0, t0: -1e9 };
    lastArrive = 0;
  }

  return {
    get phase() {
      return phase;
    },
    force(ms, now) {
      forceHold = ms;
      if (phase === 'held') {
        holdUntil = forcedUntil = now + ms;
        forceHold = 0;
      } else if (phase === 'down' || phase === 'lowering') goUp(now, pick(cfg.raise));
    },
    reset() {
      settle(0);
      nextAt = 0;
      talkSince = quietSince = null;
    },
    update({ now, dt = 1 / 60, talking = false, engaged = false, still = false, blocked = false, range = 1, stresses, stressIn = null, beat = false }) {
      dt = Math.min(Math.max(dt, 0), 0.1);
      const ahead = stresses !== undefined ? stresses : stressIn === null ? null : [stressIn];
      if (talking) {
        if (talkSince === null) talkSince = now;
        quietSince = null;
      } else {
        talkSince = null;
        if (quietSince === null) quietSince = now;
      }
      if (still) {
        // reduced motion: hanging and still, at once, with nothing waiting to start
        if (phase !== 'down' || out.active) settle(now);
        out.s = out.ox = out.oy = out.dpsi = out.hand = out.couple = out.elbowDy = 0;
        out.phase = 'down';
        out.active = false;
        out.accents = 0;
        return out;
      }
      if (blocked) forceHold = forcedUntil = 0; // writing wins over a requested gesture
      const forced = forceHold > 0 || now < forcedUntil;

      // a brake that has stopped sets off the way it was asked to go
      if (then && planAt(p, now).u >= 1) {
        const x = p.x1;
        p = plan(x, 0, then.x1, then.T(x), now);
        then = null;
      }

      if (phase === 'down') {
        const ready = talking && engaged && !blocked && now >= nextAt && talkSince !== null && now - talkSince >= cfg.warmup;
        if (forced) goUp(now, pick(cfg.raise));
        else if (ready) {
          // land on a stressed syllable: start when one is a lift (plus the lead) away
          const target = aimT + cfg.lead;
          const hit = ahead ? ahead.find((x) => x >= target - cfg.aim && x <= target + cfg.aim) : undefined;
          const reactive = ahead === null && beat; // no look-ahead (browser speech): go on the beat
          if (hit !== undefined || reactive) {
            if (rand() < cfg.skip) nextAt = now + 1500; // leave this phrase alone
            else goUp(now, hit !== undefined ? Math.max(cfg.raise[0], Math.min(cfg.raise[1], hit - cfg.lead)) : aimT);
            aimT = pick(cfg.raise);
          }
        }
      } else if (phase === 'raising') {
        if (blocked) goDown(now);
        else if (!then && p.x1 === 1 && planAt(p, now).u >= 1) {
          phase = 'held';
          since = now;
          accentCount = 0;
          if (forceHold > 0) {
            holdUntil = forcedUntil = now + forceHold;
            forceHold = 0;
          } else holdUntil = now + pick(cfg.hold);
        }
      } else if (phase === 'held') {
        const pause = quietSince !== null && now - quietSince > cfg.bridge;
        if (blocked || (!forced && (pause || now >= holdUntil))) goDown(now);
        else if (accentCount < cfg.accent.max && now - lastAccent >= cfg.accent.gap && now - since > 200) {
          // a small lift on a stressed word, its top 30-50 ms before the syllable
          const up = pick(cfg.accent.up);
          const next = ahead ? ahead[0] : undefined;
          const due = ahead ? next !== undefined && next >= up + 15 && next <= up + 45 : beat;
          if (due) {
            accents.push({ t0: now, up, down: pick(cfg.accent.down), lift: pick(cfg.accent.lift), out: pick(cfg.accent.out) });
            accentCount++;
            lastAccent = now;
          }
        }
      } else if (phase === 'lowering') {
        if (forced) goUp(now, pick(cfg.raise));
        else if (!then && planAt(p, now).u >= 1) {
          phase = 'down';
          since = now;
          nextAt = now + pick(cfg.rest) / Math.max(0.5, range);
        }
      }

      const cur = planAt(p, now);
      const s = clamp01(cur.x);
      // the hand turns toward its held lean with the path, a little behind it
      follow(hand, s, cfg.lag, dt);
      const lagMax = cfg.lagMax / ((104 * Math.PI) / 180); // as a share of the hand's turn (about 104 degrees)
      if (Math.abs(hand.x - s) > lagMax) hand.x = s + Math.sign(hand.x - s) * lagMax;

      // arrival: the wrist rises a few px past its mark and the hand extends 2 degrees, then both settle
      let arrive = 0;
      if (phase === 'raising' && !then && p.x1 === 1) arrive = smooth(0.8, 1, cur.u);
      else if (phase === 'held') arrive = 1 - minJerk((now - since) / cfg.settle);
      arrive += residual.from * (1 - minJerk((now - residual.t0) / cfg.settle));
      lastArrive = arrive;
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
      follow(couple, coupleT, 14, dt);
      out.couple = couple.x;
      out.elbowDy = dr * Math.sin(TAU * 0.234 * (t - 0.07));
      out.phase = phase;
      out.accents = accentCount; // accents begun in this hold
      out.active = s > 0.0005 || couple.x > 0.002 || accents.length > 0;
      return out;
    },
  };
}

const NO_FADE = [512, 0, 0, 0];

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
  out.fade = rig.fade || NO_FADE;
  out.s = st.s;
  out.on = 1;
  return out;
}

// Where the hand's outline (rig.json "hull", in the painted frame) is drawn for a pose from armPose():
// what the motion tests check the fingertips against.
export function handOutline(rig, pose) {
  const [ux, uy] = pose.hand0,
    vx = -uy,
    vy = ux;
  const c = Math.cos(pose.handRot),
    s = Math.sin(pose.handRot);
  return (rig.hull || []).map(([x, y]) => {
    const rx = x - rig.wrist[0],
      ry = y - rig.wrist[1];
    const along = rx * ux + ry * uy,
      a = along > 0 ? along * pose.handScale : along, // foreshortened in front of the wrist only, as drawn
      b = rx * vx + ry * vy;
    const px = a * ux + b * vx,
      py = a * uy + b * vy;
    return [pose.wrist[0] + c * px - s * py, pose.wrist[1] + s * px + c * py];
  });
}

// Crossed arms (Ira, Zara, Tara): the two forearms swing down about their elbows and leave through the
// bottom fade, the upper arm on the rear side turns in about the shoulder as its forearm drops, and the
// body underneath is the rest frame throughout, so nothing cross-fades. Astra's timing: the front arm
// first (110 ms after she engages), the rear one 90 ms later, about 530 ms each; crossing again goes
// the other way round, rear first, a little slower, after 8-12 s of quiet (no speech, writing or
// gesture), and speech turns a recross straight round wherever it has got to.
export const CROSS = {
  engage: 250, // ms of talking before she uncrosses, from fully crossed
  uncross: [490, 570],
  front: 110, // ms after engaging, the front forearm starts
  rear: 200,
  recross: [590, 690],
  lag: [100, 140], // the front forearm follows the rear one by this much when crossing again
  quiet: [8000, 12000],
  brake: 90, // ms to stop a forearm moving the wrong way before it turns round
};

// createCross(opts): update({ now, talking, writing, want, still }) -> { uf, ur, open }
//   want: something needs her arms free (a gesture waiting, the arm still up)
//   still: reduced motion, she stays (or is put straight back) crossed
//   uf, ur: front and rear forearm progress, 0 crossed .. 1 hanging; open when both are down
export function createCross({ rand = Math.random, cfg = CROSS } = {}) {
  const pick = ([a, b]) => a + rand() * (b - a);
  const arm = () => ({ p: still(0), then: null });
  let f = arm(),
    r = arm(),
    want = 0,
    talkSince = null,
    quietSince = 0,
    quietFor = pick(cfg.quiet);
  const out = { uf: 0, ur: 0, open: false };
  // one forearm toward x1 from `start`, over T(x) ms; turned round, it brakes first (as createArm does)
  function go(a, now, x1, T, start = now) {
    const cur = planAt(a.p, now);
    const dir = Math.sign(x1 - cur.x);
    if (cur.v * dir < -1e-7) {
      if (a.then && cur.u < 1) {
        a.then = { x1, T, start: Math.max(start, a.p.t0 + a.p.T) };
        return;
      }
      const Tb = brakeT(cur.v, cur.v > 0 ? 1 - cur.x : cur.x, cfg.brake);
      a.p = plan(cur.x, cur.v, cur.x + (cur.v * Tb) / 2, Tb, now);
      a.then = { x1, T, start: Math.max(start, now + Tb) };
    } else {
      const v0 = start > now ? 0 : cur.v;
      a.p = plan(cur.x, v0, x1, monotonicT(cur.x, v0, x1, T(cur.x)), start);
      a.then = null;
    }
  }
  function step(a, now) {
    if (a.then && planAt(a.p, now).u >= 1) {
      const x = a.p.x1;
      a.p = plan(x, 0, a.then.x1, a.then.T(x), Math.max(now, a.then.start));
      a.then = null;
    }
    return planAt(a.p, now);
  }
  const moving = (a, now) => a.then !== null || planAt(a.p, now).u < 1;
  return {
    reset() {
      f = arm();
      r = arm();
      want = 0;
      talkSince = null;
      quietSince = 0;
    },
    update({ now, talking = false, writing = false, want: need = false, still = false }) {
      if (still) {
        // reduced motion: crossed, at once, and nothing left to finish
        if (want || out.uf || out.ur || f.then || r.then) {
          f = arm();
          r = arm();
          want = 0;
        }
        talkSince = null;
        quietSince = now;
        out.uf = out.ur = 0;
        out.open = false;
        return out;
      }
      if (talking) {
        if (talkSince === null) talkSince = now;
      } else talkSince = null;
      // the quiet she recrosses after is quiet from everything: speech, writing, a gesture
      if (talking || writing || need) quietSince = null;
      else if (quietSince === null) {
        quietSince = now;
        quietFor = pick(cfg.quiet);
      }
      const cf = step(f, now),
        cr = step(r, now);
      const crossedStill = want === 0 && cf.x < 0.001 && cr.x < 0.001 && !moving(f, now) && !moving(r, now);
      // from crossed and still, she waits a moment into speech; a recross under way turns round at once
      const engage = writing || need || (talking && (!crossedStill || now - talkSince >= cfg.engage));
      if (want === 0 && engage) {
        want = 1;
        const T = pick(cfg.uncross);
        const share = (x) => T * Math.max(0.5, 1 - x);
        go(f, now, 1, share, now + (crossedStill ? cfg.front : 0));
        go(r, now, 1, share, now + (crossedStill ? cfg.rear : 0));
      } else if (want === 1 && !engage && quietSince !== null && now - quietSince >= quietFor) {
        want = 0;
        const T = pick(cfg.recross);
        const share = (x) => T * Math.max(0.5, x);
        go(r, now, 0, share);
        go(f, now, 0, share, now + pick(cfg.lag));
      }
      const nf = planAt(f.p, now),
        nr = planAt(r.p, now);
      out.uf = clamp01(nf.x);
      out.ur = clamp01(nr.x);
      out.open = out.uf >= 0.999 && out.ur >= 0.999;
      return out;
    },
  };
}

// Shader inputs for the crossed forearms (rig.json "cross"). The rear elbow rides the upper arm as it
// turns about the shoulder; the plate is sampled through the same turn (bendAt), which fades out across
// `width` px inside x1.
export function crossPose(c, st, out = {}) {
  const deg = Math.PI / 180;
  const [sx, sy] = c.upper.shoulder;
  const [ex, ey] = c.rear.elbow;
  const width = c.upper.width || 30;
  // how much of the shoulder turn reaches the elbow (bendAt() in the shader)
  let w = clamp01((ey - sy - 40) / 140);
  w = w * w * (3 - 2 * w) * clamp01((c.upper.x1 - ex) / width);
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
  out.width = width;
  out.uf = st.uf;
  out.ur = st.ur;
  out.on = 1;
  return out;
}
