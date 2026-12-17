// The jointed arm's motion (web/js/ira_arm.js): continuous, minimum-jerk, lands on stress, never jumps.
import test from 'node:test';
import assert from 'node:assert/strict';
import { createArm, armPose, minJerk, plan, planAt, stressTimes, bezier, ARM } from '../web/js/ira_arm.js';

// Ira's rig as scripts/avatar_arm_rig.py writes it
const RIG = {
  elbow: [146, 452],
  wrist: [119, 334],
  tilt: 76,
  path: [
    [146, 591.2],
    [36, 446],
    [83, 460],
    [119, 334],
  ],
  shoulder: [145, 253],
};
const seq = (vals) => {
  let i = 0;
  return () => vals[i++ % vals.length];
};

function run(arm, from, to, input = {}, step = 1000 / 60) {
  const out = [];
  for (let t = from; t <= to; t += step) {
    const st = arm.update({ now: t, dt: step / 1000, ...input(t) });
    out.push({ t, ...st, pose: armPose(RIG, st, {}) });
  }
  return out;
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
  const arm = createArm({ rand: seq([0.5]) });
  arm.force(3000, 0);
  const step = 1000 / 240;
  const f = run(arm, 0, 900, () => ({}), step);
  const w = [];
  for (let i = 1; i < f.length; i++) {
    let d = f[i].pose.rot - f[i - 1].pose.rot;
    d = Math.atan2(Math.sin(d), Math.cos(d));
    w.push(Math.abs(d) / (step / 1000) * (180 / Math.PI));
  }
  const peak = Math.max(...w);
  assert.ok(peak < 520, `peak ${peak.toFixed(0)} deg/s`);
  // the wrist (and so the fingertips near it) stays under 800 px/s
  let v = 0;
  for (let i = 1; i < f.length; i++) v = Math.max(v, Math.hypot(f[i].pose.wrist[0] - f[i - 1].pose.wrist[0], f[i].pose.wrist[1] - f[i - 1].pose.wrist[1]) / (step / 1000));
  assert.ok(v < 800, `wrist ${v.toFixed(0)} px/s`);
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
  const f = run(arm, 0, 4200, (t) => ({ talking: true, engaged: true, stressIn: stressAt - t > 0 ? stressAt - t : 1e9 }));
  for (const x of f) if (started === null && x.s > 0.001) started = x.t;
  const arrived = f.find((x) => x.s >= 0.999);
  assert.ok(started !== null && stressAt - started >= 800 && stressAt - started <= 950, `started ${started}`);
  assert.ok(arrived && stressAt - arrived.t >= 20 && stressAt - arrived.t <= 110, `arrived ${arrived?.t}`);
});

test('no motion at all with reduced motion, and none before the warm-up', () => {
  const arm = createArm({ rand: seq([0.9]) });
  const f = run(arm, 0, 3000, (t) => ({ talking: true, engaged: true, still: true, stressIn: 850 }));
  assert.ok(f.every((x) => x.s === 0 && x.ox === 0 && x.oy === 0));
  const arm2 = createArm({ rand: seq([0.9]) });
  const g = run(arm2, 0, ARM.warmup - 50, () => ({ talking: true, engaged: true, stressIn: 850 }));
  assert.ok(g.every((x) => x.s === 0));
});

test('holds from arrival, lowers on the same path, then rests before the next one', () => {
  const arm = createArm({ rand: seq([0.9]) });
  const next = (t) => 2000 + Math.ceil(Math.max(0, t - 2000 + 1) / 1700) * 1700; // a stress every 1.7 s
  const f = run(arm, 0, 24000, (t) => ({ talking: true, engaged: true, stressIn: next(t) - t }));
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
  arm.force(400, 0);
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
