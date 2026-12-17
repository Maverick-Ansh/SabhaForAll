// The poses the live arm actually takes, for the rig script's seam check (avatar_arm_rig.py): the motion
// planner in web/js/ira_arm.js run over lifts, holds, speech with accents and a fast re-raise, with its
// random draws at either end of their ranges, and each frame's armPose() transforms written out.
//   echo '{"elbow":[x,y],"wrist":[x,y],"tilt":deg,"path":[[x,y]x4]}' | node scripts/arm_poses.mjs
// prints [[Ex, Ey, Wx, Wy, rot, ratio, handRot, handScale, s], ...] (one row per distinct pose, arm up).
import { createArm, armPose } from '../web/js/ira_arm.js';

const rig = JSON.parse(await new Promise((res) => {
  let s = '';
  process.stdin.on('data', (d) => (s += d)).on('end', () => res(s));
}));
const step = 1000 / 60;
const seen = new Set(),
  out = [];
function record(st) {
  if (st.s < 0.02) return;
  const p = armPose(rig, st, {});
  const row = [...p.elbow, ...p.wrist, p.rot, p.ratio, p.handRot, p.handScale, p.s];
  const key = row.map((v, i) => Math.round(v * (i < 4 ? 4 : 500))).join(',');
  if (seen.has(key)) return;
  seen.add(key);
  out.push(row.map((v) => +v.toFixed(5)));
}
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
// every draw at one end, or all but one (the first eight draws: lift time, place to land, pitch, ...); each
// pattern makes a fresh draw sequence for its own arm
const patterns = [0, 0.5, 0.999].map((v) => () => () => v);
for (const base of [0, 0.999])
  for (let k = 0; k < 8; k++)
    patterns.push(() => {
      let n = 0;
      return () => (n++ === k ? 0.999 - base : base);
    });
for (const make of patterns) {
  const arm = createArm({ rand: make() });
  arm.force(1500, 0);
  for (let t = 0; t <= 3400; t += step) record(arm.update({ now: t, dt: step / 1000 }));
}
// speech while held: accents move the hand ahead of and behind the path, turn it and couple the elbow
for (let seed = 1; seed <= 6; seed++) {
  const arm = createArm({ rand: prng(seed) });
  const stress = (t) => [0, 1, 2].map((k) => 500 * k + 500 - (t % 500) + 30);
  for (let t = 0; t <= 6000; t += step) record(arm.update({ now: t, dt: step / 1000, talking: t < 5000, engaged: true, stresses: stress(t) }));
}
// the fastest re-raise found (Astra): draw 4 at its top, the rest at 0, asked again at 1,466.67 ms
{
  let n = 0;
  const arm = createArm({ rand: () => (n++ === 3 ? 0.999 : 0) });
  arm.force(250, 0);
  for (let t = 0; t <= 3200; t += step) {
    if (Math.abs(t - 1466.67) < step / 2) arm.force(1500, t);
    record(arm.update({ now: t, dt: step / 1000 }));
  }
}
process.stdout.write(JSON.stringify(out));
