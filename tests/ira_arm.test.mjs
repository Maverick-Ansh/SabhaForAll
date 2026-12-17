// The jointed arm's motion (web/js/ira_arm.js): continuous, minimum-jerk, lands on stress, never jumps.
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync, readdirSync, existsSync } from 'node:fs';
import { createArm, armPose, handOutline, minJerk, plan, planAt, brakeT, monotonicT, fadeOk, stressTimes, bezier, ARM, createCross, crossPose, CROSS } from '../web/js/ira_arm.js';

// Ira's rig as scripts/avatar_arm_rig.py wrote it
const SPEC = JSON.parse(readFileSync(new URL('../web/assets/ira/ira/body/v1/rig.json', import.meta.url), 'utf8'));
const RIG = SPEC.arm;
const FADE_TOP = 425,
  FINGER_GAP = 12;
const seq = (vals) => {
  let i = 0;
  return () => vals[i++ % vals.length];
};

// every companion whose rig has a jointed arm
const ASSETS = new URL('../web/assets/ira/', import.meta.url);
const RIGS = readdirSync(ASSETS)
  .filter((id) => existsSync(new URL(`${id}/body/v1/rig.json`, ASSETS)))
  .map((id) => [id, JSON.parse(readFileSync(new URL(`${id}/body/v1/rig.json`, ASSETS), 'utf8')).arm])
  .filter(([, arm]) => arm);

function run(arm, from, to, input = () => ({}), step = 1000 / 60, rig = RIG) {
  const out = [];
  for (let t = from; t <= to + 1e-9; t += step) {
    const st = arm.update({ now: t, dt: step / 1000, ...input(t) });
    out.push({ t, ...st, pose: armPose(rig, st, {}) });
  }
  return out;
}
// a repeatable random stream
function prng(seed) {
  let a = seed >>> 0;
  return () => {
    a = (a + 0x6d2b79f5) >>> 0;
    let t = a;
    t = Math.imul(t ^ (t >>> 15), t | 1);
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}
// the forearm's angular speed (deg/s) and the wrist's speed (px/s), frame by frame, and the forearm's
// angular-speed peaks (local maxima above a quarter of the largest, merged unless a 10 % dip parts them)
function speeds(f) {
  const w = [0],
    v = [0];
  for (let i = 1; i < f.length; i++) {
    const dt = (f[i].t - f[i - 1].t) / 1000;
    let d = f[i].pose.rot - f[i - 1].pose.rot;
    d = Math.atan2(Math.sin(d), Math.cos(d));
    w.push((Math.abs(d) / dt) * (180 / Math.PI));
    v.push(Math.hypot(f[i].pose.wrist[0] - f[i - 1].pose.wrist[0], f[i].pose.wrist[1] - f[i - 1].pose.wrist[1]) / dt);
  }
  const top = Math.max(...w),
    peaks = [];
  for (let i = 1; i < w.length - 1; i++) {
    if (!(w[i] >= w[i - 1] && w[i] > w[i + 1] && w[i] > 0.25 * top)) continue;
    const last = peaks.at(-1);
    if (last !== undefined && Math.min(...w.slice(last, i + 1)) > 0.9 * Math.min(w[last], w[i])) {
      if (w[i] > w[last]) peaks[peaks.length - 1] = i;
    } else peaks.push(i);
  }
  return { w: top, v: Math.max(...v), peaks: peaks.map((i) => Math.round(w[i])) };
}
// the fingertips' nearest approach to the frame's left edge, counting only what is above the fade
function clearance(f, rig = RIG) {
  let worst = Infinity;
  for (const x of f) for (const [px, py] of handOutline(rig, x.pose)) if (py < FADE_TOP + 30) worst = Math.min(worst, px);
  return worst;
}

test('minimum jerk: ends at rest, one velocity peak in the middle', () => {
  assert.equal(minJerk(0), 0);
  assert.equal(minJerk(1), 1);
  const v = [];
  for (let i = 1; i < 100; i++) v.push(minJerk(i / 100) - minJerk((i - 1) / 100));
  const peak = v.indexOf(Math.max(...v));
  assert.ok(peak >= 45 && peak <= 54, `peak at ${peak}`);
  assert.ok(v[0] < v[peak] * 0.02 && v.at(-1) < v[peak] * 0.02);
});

test('a raise is continuous: no jumps, no reversal, arrives in about 800 ms', () => {
  const arm = createArm({ rand: seq([0.5]) });
  arm.force(3000, 0);
  const f = run(arm, 0, 1200, () => ({}));
  let maxStep = 0;
  for (let i = 1; i < f.length; i++) {
    const d = f[i].s - f[i - 1].s;
    assert.ok(d >= -1e-9, `reversal at ${f[i].t}`);
    maxStep = Math.max(maxStep, d);
  }
  assert.ok(maxStep < 0.04, `largest step per frame ${maxStep}`);
  const arrived = f.find((x) => x.s >= 0.999);
  assert.ok(arrived && arrived.t >= 740 && arrived.t <= 860, `arrived at ${arrived?.t}`);
});

test("the forearm's angular speed has one broad peak under Astra's 520 deg/s ceiling", () => {
  // every lift time in the range, with the lean into the gesture moving the elbow as it goes
  for (const r of [0, 0.5, 1]) {
    const arm = createArm({ rand: seq([r]) });
    arm.force(3000, 0);
    const sp = speeds(run(arm, 0, 1000, () => ({}), 1000 / 240));
    assert.ok(sp.w < 520, `peak ${sp.w.toFixed(0)} deg/s`);
    assert.equal(sp.peaks.length, 1, `peaks ${sp.peaks}`);
    assert.ok(sp.v < 800, `wrist ${sp.v.toFixed(0)} px/s`); // and so the fingertips near it
  }
});

test("every companion's arm rig keeps the speed limits and the fingertips clear of the edge", () => {
  assert.ok(RIGS.length >= 2, `rigs: ${RIGS.map(([id]) => id)}`);
  for (const [id, rig] of RIGS) {
    assert.ok(rig.hull?.length >= 3, `${id}: rig.json has the hand outline`);
    let worst = Infinity;
    // each draw at either end of its range on its own (lift time, place to land, pitch, ...), not all tied to
    // one value: the first eight draws in every combination (Astra: 489 deg/s for Aria that tied draws missed)
    const draws = (m, n = 8) => {
      const d = [...Array(n)].map((_, b) => ((m >> b) & 1 ? 0.999 : 0));
      let k = 0;
      return () => (k < d.length ? d[k++] : 0.5);
    };
    for (let m = 0; m < 256; m++) {
      const arm = createArm({ rand: draws(m) });
      arm.force(2500, 0);
      const f = run(arm, 0, m % 16 ? 1000 : 4000, () => ({}), 1000 / 240, rig);
      const sp = speeds(f.filter((x) => x.t <= 1000)); // the lift (the lowering is a second motion)
      assert.ok(sp.w < 520 && sp.v < 800, `${id}, draws ${m}: ${sp.w.toFixed(0)} deg/s, ${sp.v.toFixed(0)} px/s`);
      assert.equal(sp.peaks.length, 1, `${id}, draws ${m}: peaks ${sp.peaks}`);
      if (m % 16 === 0) worst = Math.min(worst, clearance(f, rig));
    }
    // Asked again while a short gesture lowers (or still rises): turned round, within the same limits. A
    // re-raise uses some 20 draws by then (the held frames draw accent timing too; up to 356 by the end), so
    // every draw is set: all at one end, or all at one end but one at the other (Astra: only draw 4 at its
    // top, asked at 1,466.67 ms, frame 352, turns Aria's forearm at 517.88 deg/s). A full sweep of every
    // frame takes 40 s a rig; this one asks every 17th frame, plus Astra's case and the frame before it.
    const N = 40,
      step = 1000 / 240,
      patterns = [];
    for (const base of [0, 0.999]) {
      patterns.push({ base, k: -1 });
      for (let k = 0; k < N; k++) patterns.push({ base, k });
    }
    const patRand = ({ base, k }) => {
      let n = 0;
      return () => (n++ === k ? 0.999 - base : base);
    };
    const reraise = (pat, fi) => {
      const arm = createArm({ rand: patRand(pat) });
      arm.force(250, 0);
      const f = run(arm, 0, fi * step + 1400, (t) => (Math.abs(t - fi * step) < step / 2 && arm.force(1500, t), {}), step, rig);
      return speeds(f);
    };
    let fastest = 0;
    for (const pat of patterns)
      for (const fi of [...Array(37)].map((_, j) => 72 + 17 * j).concat(pat.base === 0 && pat.k === 3 ? [351, 352] : [])) {
        const sp = reraise(pat, fi);
        fastest = Math.max(fastest, sp.w);
        assert.ok(sp.w < 520 && sp.v < 800, `${id}, draws ${pat.base}/${pat.k}, asked again at ${(fi * step).toFixed(1)}: ${sp.w.toFixed(1)} deg/s, ${sp.v.toFixed(0)} px/s`);
      }
    if (id === 'aria') {
      // her case itself, measured: the fastest turn of the whole search (the sweep alone reaches 515.7)
      const astra = reraise({ base: 0, k: 3 }, 352);
      assert.ok(Math.abs(astra.w - 517.88) < 0.05, `Astra's case, asked again at ${(352 * step).toFixed(2)} ms: ${astra.w.toFixed(3)} deg/s`);
      assert.ok(fastest >= astra.w, `the sweep includes it (${fastest.toFixed(3)} deg/s)`);
    }
    for (let seed = 1; seed <= 20; seed++) {
      const arm = createArm({ rand: prng(seed) });
      const stress = (t) => [0, 1, 2].map((k) => 700 * k + 700 - (t % 700) + 30);
      worst = Math.min(worst, clearance(run(arm, 0, 6000, (t) => ({ talking: t < 4200, engaged: true, stresses: stress(t) }), 1000 / 60, rig), rig));
    }
    assert.ok(worst >= FINGER_GAP, `${id}: fingertips ${worst.toFixed(1)} px from the edge`);
  }
});

test('interrupted anywhere in the lift (writing starts), it brakes and lowers inside the speed limits', () => {
  for (let cut = 50; cut <= 850; cut += 25) {
    const arm = createArm({ rand: seq([0.5]) });
    arm.force(3000, 0);
    const step = 1000 / 240;
    const f = run(arm, 0, 2600, (t) => ({ blocked: t >= cut }), step);
    const sp = speeds(f);
    assert.ok(sp.w < 520 && sp.v < 800, `cut at ${cut}: ${sp.w.toFixed(0)} deg/s, ${sp.v.toFixed(0)} px/s`);
    // it never runs past the held pose, and its speed never jumps
    const after = f.filter((x) => x.t >= cut);
    assert.ok(after.every((x) => x.s < 1 - 1e-6) || cut > 790, `cut at ${cut}: ran into the end of the path`);
    for (let i = 2; i < f.length; i++) {
      const a = (f[i].s - 2 * f[i - 1].s + f[i - 2].s) / (step / 1000) ** 2;
      assert.ok(Math.abs(a) < 40, `cut at ${cut}: speed jumps at ${f[i].t.toFixed(0)} (${a.toFixed(1)}/s^2)`);
    }
    assert.equal(f.at(-1).phase, 'down', `cut at ${cut}: down again`);
  }
});

test('a gesture asked for again while lowering turns round smoothly and keeps where it lands', () => {
  const arm = createArm({ rand: prng(7) });
  arm.force(300, 0);
  const step = 1000 / 120;
  const f = run(arm, 0, 1500, () => ({}), step);
  const lowering = f.findIndex((x) => x.phase === 'lowering');
  assert.ok(lowering > 0);
  const t0 = f[lowering].t + 200; // asked for again 200 ms into the lowering
  const arm2 = createArm({ rand: prng(7) });
  arm2.force(300, 0);
  const h = [];
  for (let t = 0; t <= 3500; t += step) {
    if (Math.abs(t - t0) < step / 2) arm2.force(1500, t);
    const st = arm2.update({ now: t, dt: step / 1000 });
    h.push({ t, ...st, pose: armPose(RIG, st, {}) });
  }
  let jump = 0,
    tilt = 0;
  for (let i = 1; i < h.length; i++) {
    jump = Math.max(jump, Math.hypot(h[i].pose.wrist[0] - h[i - 1].pose.wrist[0], h[i].pose.wrist[1] - h[i - 1].pose.wrist[1]));
    tilt = Math.max(tilt, Math.abs(h[i].pose.handRot - h[i - 1].pose.handRot));
  }
  assert.ok(jump < 800 * (step / 1000), `wrist jumped ${jump.toFixed(1)} px in a frame`);
  assert.ok(tilt < ((520 * Math.PI) / 180) * (step / 1000), `hand turned ${((tilt * 180) / Math.PI).toFixed(1)} deg in a frame`);
  assert.ok(h.some((x) => x.t > t0 && x.phase === 'held'), 'it rose again');
  assert.ok(speeds(h).w < 520);
});

test('a second change of course while braking never runs past the end of the path (Astra: -0.047)', () => {
  const step = 1000 / 60;
  let checked = 0;
  for (let ask = 1000; ask <= 2000; ask += 25)
    for (const lag of [1, 2, 5]) {
      const arm = createArm({ rand: seq([0.5]) });
      arm.force(250, 0);
      const write = ask + lag * step;
      const f = [];
      for (let t = 0; t <= 3500; t += step) {
        if (Math.abs(t - ask) < step / 2) arm.force(1500, t); // a gesture asked for while lowering
        const st = arm.update({ now: t, dt: step / 1000, blocked: t >= write - 1e-6 }); // ... and writing just after
        f.push({ t, ...st, pose: armPose(RIG, st, {}) });
      }
      if (!f.some((x) => x.t >= ask && x.t < write && x.phase === 'raising')) continue;
      checked++;
      // an arm already on its way up brakes first, then comes down without turning again
      let after = f.filter((x) => x.t >= write);
      const top = after.reduce((m, x, i) => (x.s > after[m].s ? i : m), 0);
      assert.ok(after[top].s - after[0].s < 0.06, `asked at ${ask}, writing ${lag} frames later: rose ${(after[top].s - after[0].s).toFixed(3)} after writing began`);
      after = after.slice(top);
      for (let i = 1; i < after.length; i++)
        assert.ok(after[i].s <= after[i - 1].s + 1e-9, `asked at ${ask}, writing ${lag} frames later: it went back up at ${after[i].t.toFixed(0)}`);
      // never below the bottom: a curve that dips under 0 is clamped there, so the arm would sit at exactly 0
      // while still 'lowering' (Astra measured 417 ms of it); the end of a real lowering is one frame of it at most
      const clamped = after.filter((x) => x.phase === 'lowering' && x.s === 0).length;
      assert.ok(clamped <= 1, `asked at ${ask}, writing ${lag} frames later: ${clamped} frames lowering at exactly 0`);
      assert.equal(after.at(-1).phase, 'down');
      const sp = speeds(f);
      assert.ok(sp.w < 520 && sp.v < 800, `asked at ${ask}: ${sp.w.toFixed(0)} deg/s, ${sp.v.toFixed(0)} px/s`);
    }
  assert.ok(checked >= 20, `${checked} cases caught the arm braking`);
});

test('a gesture asked for a hair above the bottom, then writing: the brake never carries the arm past the end (Astra: 8 frames)', () => {
  // a millisecond's floor on the brake (and on a same-way slow-down) let an arm that was nearly down run under
  // 0, where it sat clamped while still 'lowering': rand 0.068, a 250 ms gesture, asked again on frame 113
  const step = 1000 / 60;
  let worst = { n: 0 };
  for (const r of [0.068, 0.3, 0.9])
    for (const dur of [250, 1500])
      for (let k = 1; k < 260; k++) {
        const arm = createArm({ rand: () => r });
        arm.force(dur, 0);
        let n = 0;
        for (let i = 0; i <= 400; i++) {
          const t = i * step;
          if (i === k) arm.force(1500, t);
          const st = arm.update({ now: t, dt: step / 1000, blocked: i >= k + 1 });
          if (i > k && st.phase === 'lowering' && st.s === 0) n++;
        }
        if (n > worst.n) worst = { n, r, dur, k };
      }
  assert.ok(worst.n <= 1, `${worst.n} frames lowering at exactly 0 (rand ${worst.r}, ${worst.dur} ms, frame ${worst.k})`);
  assert.ok(Math.abs(brakeT(0.002, 0.0004, 100) - 0.36) < 1e-9, 'room for 0.36 ms of braking: 0.36 ms, not 1');
  assert.ok(brakeT(0.002, -1e-9, 100) > 0 && brakeT(0.002, -1e-9, 100) < 1e-5, 'none: a stop on the spot');
  assert.ok(monotonicT(0.0001, -0.002, 0, 800) < 1, 'a same-way slow-down onto the end has no floor either');
});

test('writing wins over a requested gesture: the arm goes down once and stays down', () => {
  const arm = createArm({ rand: seq([0.5]) });
  arm.force(3000, 0);
  const f = run(arm, 0, 4000, (t) => ({ blocked: t >= 500 }));
  const phases = f.map((x) => x.phase).filter((p, i, a) => i === 0 || p !== a[i - 1]);
  assert.deepEqual(phases, ['raising', 'lowering', 'down']);
  // asked for while she writes: nothing moves
  const arm2 = createArm({ rand: seq([0.5]) });
  const g = [];
  for (let t = 0; t <= 2000; t += 1000 / 60) {
    if (t === 0) arm2.force(2000, t);
    g.push(arm2.update({ now: t, dt: 1 / 60, blocked: true }).s);
  }
  assert.ok(Math.max(...g) < 0.01, `rose to ${Math.max(...g)}`);
});

test("a requested gesture's hold counts from when the hand arrives", () => {
  const arm = createArm({ rand: seq([0.5]) });
  arm.force(1000, 0);
  const f = run(arm, 0, 3000);
  const held = f.find((x) => x.phase === 'held').t;
  const lowered = f.find((x) => x.phase === 'lowering').t;
  assert.ok(Math.abs(lowered - held - 1000) <= 20, `held ${lowered - held} ms`);
});

test('turned round mid-lift, the arm keeps its position and speed (no snap)', () => {
  const p1 = plan(0, 0, 1, 800, 0);
  const mid = planAt(p1, 400);
  const p2 = plan(mid.x, mid.v, 0, 900, 400);
  const a = planAt(p2, 400);
  assert.ok(Math.abs(a.x - mid.x) < 1e-9);
  assert.ok(Math.abs(a.v - mid.v) < 1e-9);
  const b = planAt(p2, 1300);
  assert.equal(b.x, 0);
  assert.equal(b.v, 0);
});

test('held pose: the joints are exactly as painted once it settles (no drift yet)', () => {
  const arm = createArm({ rand: seq([0.5]) }); // 0.5 -> no per-gesture variation
  arm.force(5000, 0);
  const f = run(arm, 0, 1000, () => ({}));
  const last = f.at(-1);
  assert.equal(last.phase, 'held');
  const p = last.pose;
  // lean into the gesture keeps half while held: the elbow sits 3 px out
  assert.ok(Math.abs(p.elbow[0] - (146 - 6 * last.couple)) < 1e-6);
  assert.ok(Math.abs(p.ratio - Math.hypot(27, 118) / Math.hypot(p.wrist[0] - p.elbow[0], p.wrist[1] - p.elbow[1])) < 1e-9);
  assert.ok(Math.abs(p.handScale - 1) < 1e-9);
  assert.ok(Math.abs(p.handRot) < (3 * Math.PI) / 180, `hand turned ${p.handRot}`);
});

test('it lands on a stressed syllable: starts one lift ahead, palm arrives ~55 ms early', () => {
  const arm = createArm({ rand: seq([0.9]) }); // 0.9: not skipped
  const stressAt = 3000;
  let started = null;
  const f = run(arm, 0, 4200, (t) => ({ talking: true, engaged: true, stresses: stressAt - t > 20 ? [stressAt - t] : [] }));
  for (const x of f) if (started === null && x.s > 0.001) started = x.t;
  const arrived = f.find((x) => x.s >= 0.999);
  assert.ok(started !== null && stressAt - started >= 780 && stressAt - started <= 950, `started ${started}`);
  assert.ok(arrived && stressAt - arrived.t >= 20 && stressAt - arrived.t <= 110, `arrived ${arrived?.t}`);
});

test('dense speech (a stress every 500 ms) still gets gestures, each landing on a stress', () => {
  for (const seed of [1, 2, 3, 4, 5]) {
    const arm = createArm({ rand: prng(seed) });
    const stress = (t) => {
      const out = [];
      for (let k = Math.ceil((t + 21) / 500) * 500; k < t + 1500; k += 500) out.push(k - t);
      return out;
    };
    const f = run(arm, 0, 8000, (t) => ({ talking: true, engaged: true, stresses: stress(t) }));
    const lifts = f.filter((x, i) => i > 0 && x.phase === 'raising' && f[i - 1].phase === 'down');
    assert.ok(lifts.length >= 1, `seed ${seed}: no lift`);
    const arrived = f.find((x) => x.phase === 'held');
    const early = (500 - (arrived.t % 500)) % 500;
    assert.ok(early >= 20 && early <= 110, `seed ${seed}: arrived ${early.toFixed(0)} ms before a stress`);
  }
});

test('the fingertips stay clear of the frame edge through whole gestures, whatever the variation', () => {
  assert.ok(RIG.hull?.length >= 3, 'rig.json has the hand outline');
  let worst = Infinity,
    spoken = 0,
    accented = 0;
  for (let seed = 1; seed <= 40; seed++) {
    const arm = createArm({ rand: prng(seed) });
    // a stress every 700 ms, the next two seconds of them in view: gestures land on them and accents ride
    // them while held, and the arm lowers on the bridge rule when speech stops
    const stress = (t) => [0, 1, 2].map((k) => 700 * k + 700 - (t % 700) + 30);
    const f = run(arm, 0, 6000, (t) => ({ talking: t < 4200, engaged: true, stresses: stress(t), beat: false }), 1000 / 60);
    if (f.some((x) => x.t < 4200 && x.phase === 'held')) spoken++;
    if (f.some((x) => x.accents > 0)) accented++;
    arm.force(2000, 6000);
    const g = run(arm, 6000, 9500);
    worst = Math.min(worst, clearance(f), clearance(g));
  }
  // the speech part is really tested: most seeds gesture while she talks (30 % of phrases are left alone),
  // and the held hand rides stressed words
  assert.ok(spoken >= 30, `${spoken} of 40 seeds gestured while talking`);
  assert.ok(accented >= 20, `${accented} of 40 seeds accented a stress while held`);
  // and the extremes of the variation (rand 0 and 1 for every draw)
  for (const r of [0, 0.999]) {
    const arm = createArm({ rand: seq([r]) });
    arm.force(2500, 0);
    worst = Math.min(worst, clearance(run(arm, 0, 4000)));
  }
  assert.ok(worst >= FINGER_GAP, `fingertips ${worst.toFixed(1)} px from the edge`);
});

test('no motion at all with reduced motion, and none before the warm-up', () => {
  const arm = createArm({ rand: seq([0.9]) });
  const f = run(arm, 0, 3000, (t) => ({ talking: true, engaged: true, still: true, stresses: [850] }));
  assert.ok(f.every((x) => x.s === 0 && x.ox === 0 && x.oy === 0));
  const arm2 = createArm({ rand: seq([0.9]) });
  const g = run(arm2, 0, ARM.warmup - 50, () => ({ talking: true, engaged: true, stresses: [850] }));
  assert.ok(g.every((x) => x.s === 0));
});

test('reduced motion switched on mid-gesture stops everything at once, and nothing resumes', () => {
  for (const at of [300, 900, 1500]) {
    const arm = createArm({ rand: prng(3) });
    arm.force(1200, 0);
    run(arm, 0, at - 1);
    const f = run(arm, at, at + 3000, () => ({ still: true, talking: true, engaged: true, stresses: [850] }));
    assert.ok(f.every((x) => x.s === 0 && x.couple === 0 && x.ox === 0 && x.oy === 0 && x.dpsi === 0 && !x.active), `at ${at}`);
    // and when it is switched off again she is simply at rest
    const g = run(arm, at + 3017, at + 3500);
    assert.ok(g.every((x) => x.s === 0 && x.phase === 'down'), `after ${at}`);
  }
});

test('holds from arrival, lowers on the same path, then rests before the next one', () => {
  const arm = createArm({ rand: seq([0.9]) });
  const next = (t) => 2000 + Math.ceil(Math.max(0, t - 2000 + 1) / 1700) * 1700; // a stress every 1.7 s
  const f = run(arm, 0, 24000, (t) => ({ talking: true, engaged: true, stresses: [next(t) - t] }));
  assert.ok(f.some((x) => x.phase === 'held'), 'it raised');
  const up = f.findIndex((x) => x.phase === 'held');
  const down = f.findIndex((x, i) => i > up && x.phase === 'lowering');
  const held = f[down].t - f[up].t;
  assert.ok(held >= 1390 && held <= 2810, `held ${held}`);
  const rest = f.findIndex((x, i) => i > down && x.phase === 'down');
  const again = f.findIndex((x, i) => i > rest && x.phase === 'raising');
  assert.ok(again === -1 || f[again].t - f[rest].t >= 7000, 'rested before the next gesture');
});

test('writing lowers a raised arm; a pause in speech under 650 ms does not', () => {
  const arm = createArm({ rand: seq([0.5]) });
  arm.force(1500, 0);
  run(arm, 0, 900, () => ({ talking: true }));
  const f = run(arm, 917, 1500, (t) => ({ talking: t > 1300, engaged: true }));
  assert.ok(f.every((x) => x.phase === 'held'), 'a 380 ms pause kept the arm up');
  const g = run(arm, 1517, 1600, () => ({ talking: true, blocked: true }));
  assert.equal(g.at(-1).phase, 'lowering');
});

test('stress times come from where the envelope jumps above its slow average', () => {
  const fps = 50,
    env = new Array(150).fill(0.05);
  for (const at of [40, 90]) for (let k = 0; k < 6; k++) env[at + k] = 0.6 - k * 0.05;
  const t = stressTimes(env, fps).map((x) => x.t);
  assert.deepEqual(t, [40 / fps, 90 / fps]);
});

test('the path starts below the frame and ends at the painted wrist', () => {
  assert.ok(bezier(RIG.path, 0)[1] > 512);
  assert.deepEqual(bezier(RIG.path, 1), RIG.wrist);
});

// Ira's crossed arms as rig.json "cross" has them
const XRIG = {
  front: { elbow: [348, 450], axis: [-0.9773, -0.2116], turn: -100, stretch: 1.3 },
  rear: { elbow: [102, 446], axis: [0.9485, -0.3167], turn: 108, stretch: 1.3 },
  upper: SPEC.cross.upper,
};
function runCross(c, from, to, input, step = 1000 / 60) {
  const out = [];
  for (let t = from; t <= to; t += step) out.push({ t, ...c.update({ now: t, ...input(t) }) });
  return out;
}

test('crossed arms open when she starts talking: front first, rear after, both down in under a second', () => {
  const c = createCross({ rand: seq([0.5]) });
  const f = runCross(c, 0, 2000, (t) => ({ talking: t >= 100 }));
  const first = (k) => f.find((x) => x[k] > 0.001)?.t;
  const engaged = 100 + CROSS.engage;
  assert.ok(first('uf') - engaged >= CROSS.front && first('uf') - engaged <= CROSS.front + 60, `front at ${first('uf')}`); // + the slow first frames of the curve
  assert.ok(first('ur') - first('uf') >= 70 && first('ur') - first('uf') <= 110, 'rear follows ~90 ms later');
  const open = f.find((x) => x.open)?.t;
  assert.ok(open && open - engaged < 900, `open at ${open}`);
  for (let i = 1; i < f.length; i++) assert.ok(f[i].uf >= f[i - 1].uf - 1e-9 && f[i].ur >= f[i - 1].ur - 1e-9);
});

test('from the very first frame, crossed arms wait for the engage delay like any other time', () => {
  const c = createCross({ rand: seq([0.5]) });
  const f = runCross(c, 0, 1500, () => ({ talking: true }));
  const first = f.find((x) => x.uf > 0.001)?.t;
  assert.ok(first >= CROSS.engage + CROSS.front, `front started at ${first?.toFixed(0)} ms`);
});

test('they cross again only after 8-12 s of silence, rear first; speech reopens without a jump', () => {
  const c = createCross({ rand: seq([0.5]) });
  runCross(c, 0, 2000, () => ({ talking: true }));
  const quiet = runCross(c, 2017, 16000, () => ({ talking: false }));
  const startR = quiet.find((x) => x.ur < 0.999)?.t;
  const startF = quiet.find((x) => x.uf < 0.999)?.t;
  assert.ok(startR - 2017 >= 8000 && startR - 2017 <= 12100, `recross after ${startR - 2017} ms`);
  assert.ok(startF - startR >= 90 && startF - startR <= 150, 'front follows the rear');
  const c2 = createCross({ rand: seq([0.5]) });
  runCross(c2, 0, 2000, () => ({ talking: true }));
  const all = runCross(c2, 2017, 13400, (t) => ({ talking: t >= 12400 }));
  const back = all.filter((x) => x.t >= 12400);
  for (let i = 1; i < all.length; i++) assert.ok(Math.abs(all[i].ur - all[i - 1].ur) < 0.06, `jump at ${all[i].t}`);
  assert.ok(back.at(-1).open, 'open again');
});

test('reduced motion keeps her arms crossed, and puts them straight back mid-uncross', () => {
  const c = createCross({ rand: seq([0.5]) });
  const f = runCross(c, 0, 3000, () => ({ talking: true, writing: true, still: true }));
  assert.ok(f.every((x) => x.uf === 0 && x.ur === 0));
  const c2 = createCross({ rand: seq([0.5]) });
  runCross(c2, 0, 600, () => ({ talking: true }));
  const g = runCross(c2, 617, 15000, (t) => ({ talking: t < 5000, still: t < 3000 }));
  assert.ok(g.filter((x) => x.t < 3000).every((x) => x.uf === 0 && x.ur === 0), 'crossed at once');
  // after it is switched off, speech opens them again the usual way
  assert.ok(g.some((x) => x.t > 3000 && x.open), 'open again once motion is allowed');
});

test('speech during a recross turns it round at once (no second wait)', () => {
  const c = createCross({ rand: seq([0.5]) });
  runCross(c, 0, 2000, () => ({ talking: true }));
  // quiet until the recross is part way back (250 ms in), then she speaks
  let t0 = Infinity;
  const f = [];
  for (let t = 2017; t <= 15000; t += 1000 / 60) {
    const st = c.update({ now: t, talking: t >= t0 });
    if (t0 === Infinity && st.ur < 0.999) t0 = t + 250;
    f.push({ t, ...st });
  }
  const low = f.filter((x) => x.t >= t0).reduce((m, x) => (x.ur < m.ur ? x : m));
  assert.ok(low.t - t0 <= ARM.brake + 40, `turned round ${(low.t - t0).toFixed(0)} ms after speech`);
  for (let i = 1; i < f.length; i++) assert.ok(Math.abs(f[i].ur - f[i - 1].ur) < 0.06 && Math.abs(f[i].uf - f[i - 1].uf) < 0.06, `jump at ${f[i].t}`);
});

test('the quiet she recrosses after counts from the end of writing or a gesture, not of speech', () => {
  const c = createCross({ rand: seq([0.5]) });
  runCross(c, 0, 2000, () => ({ talking: true }));
  const f = runCross(c, 2017, 22000, (t) => ({ writing: t < 7000, want: t >= 7000 && t < 9000 }));
  const start = f.find((x) => x.ur < 0.999)?.t;
  assert.ok(start - 9000 >= 8000, `recrossed ${start - 9000} ms after the gesture ended`);
});

test('crossPose: the rear elbow rides the upper arm from crossed to hanging', () => {
  const a = crossPose(XRIG, { uf: 0, ur: 0 });
  assert.deepEqual(a.rearElbow.map(Math.round), [102, 446]);
  assert.ok(Math.abs(a.bend - (-14.9 * Math.PI) / 180) < 1e-9 && a.frontTurn === 0 && a.rearStretch === 1);
  const b = crossPose(XRIG, { uf: 1, ur: 1 });
  assert.ok(Math.abs(b.bend) < 1e-12);
  // the elbow ends near where the rest frame's arm hangs (about 150, 450)
  assert.ok(Math.abs(b.rearElbow[0] - 150) < 8 && Math.abs(b.rearElbow[1] - 450) < 8, String(b.rearElbow));
});

test("a rig's baked fade: every companion's passes; one that brightens slowly lower down does not", () => {
  for (const [id, arm] of RIGS) assert.ok(fadeOk(arm.fade || [512, 0, 0, 0]), `${id}'s fade`);
  assert.equal(fadeOk([256, -0.61, 1.17, -0.6]), false, 'falls to 0.90, rises to 0.96 by steps under 0.005 (Astra)');
  assert.equal(fadeOk([300, 0.2, 0, 0]), false, 'brighter than 1');
  assert.equal(fadeOk([300, -1.3, 0, 0]), false, 'below 0');
  assert.equal(fadeOk([300, -1, 0, 0]), true, 'a straight fade to 0');
  assert.equal(fadeOk([512, 5, 5, 5]), true, 'no fade at all: ignored');
});
