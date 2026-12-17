"""Cut a companion's presenting arm into a jointed rig, so the arm moves instead of cross-fading.

From an approved explain frame and the frame it was painted from (the rest frame for crossed-arm
companions, the idle frame otherwise), this writes three layers into web/assets/ira/<id>/body/v1/:

  arm_plate.webp    the body the arm moves in front of (the base frame)
  arm_fore.webp     the forearm and its cuff, cut from the explain frame (same 512 frame)
  arm_hand.webp     the hand alone, cut from the explain frame (same 512 frame)

and an "arm" block in rig.json: the elbow and wrist as painted, the hand's tilt, and the wrist's path
from hanging below the frame to the held pose. ira_avatar.js pins the forearm at the elbow and the
hand at the wrist and moves the wrist along that path (web/js/ira_arm.js plans the motion).

The joints are measured on the painting, not taken from the guide the painting started from: the
model follows the guide only roughly (Ira's elbow came out 47 px lower than drawn). ARM lists them.

    python scripts/avatar_arm_rig.py --av ira --explain out/v5/ira/explain_1.webp --base out/v5/ira/rest_2.webp \
        --preview arm_ira.jpg [--write]
"""

from __future__ import annotations

import argparse
import json
import math
import os
import shutil

import numpy as np
from PIL import Image, ImageDraw

import gen_avatar_body as g

# Measured on the approved frames (512 frame units). elbow: centre of the round end of the forearm;
# wrist: where the hand turns out of the cuff; fore: the forearm and cuff outline (the side against the
# upper arm runs inside the sleeve); hand_box: where the hand can be; tilt: the hand's lean in the frame.
ARM = {
    "ira": {
        "elbow": (146, 452),
        "wrist": (119, 334),
        "fore": [(96, 341), (110, 333), (129, 328), (139, 341), (151, 383), (161, 430), (163, 458),
                 (150, 472), (133, 470), (121, 432), (106, 388), (95, 357)],
        "hand_box": (24, 270, 142, 346),
        "tilt": 76.0,
        # the path's middle control points (px from the elbow, px from the wrist), searched for the
        # smoothest forearm turn (peak 399 deg/s over an 800 ms lift, Astra's ceiling is 520) with the
        # forearm foreshortened to 66 px half way and the fingertips 17 px clear of the edge
        "ctrl": ((-110, -6), (-36, 126)),
    },
}
HANG = 1.15        # hanging forearm length over the held one: the held forearm leans toward the camera
FINGER_GAP = 12    # px the fingertips keep from the left edge whenever they are above the fade
FADE_TOP = 425     # the stage fades the body out from here to the bottom of the frame


def _lab(rgb: np.ndarray) -> np.ndarray:
    return g._srgb_to_lab(rgb * 255.0)


def _poly(points, size=512) -> np.ndarray:
    im = Image.new("L", (size, size), 0)
    ImageDraw.Draw(im).polygon([tuple(map(float, p)) for p in points], fill=255)
    return np.asarray(im, dtype=np.float32) / 255.0


def _disc(c, r, size=512) -> np.ndarray:
    yy, xx = np.mgrid[0:size, 0:size]
    return np.clip(r + 0.5 - np.hypot(xx - c[0], yy - c[1]), 0, 1).astype(np.float32)


def _decontaminate(rgb: np.ndarray, inner: np.ndarray, sigma: float = 2.5) -> np.ndarray:
    """Edge pixels take the colour of the opaque inside next to them (the cut-out's fringe carried the
    dark generation background, a dotted outline round the hand)."""
    from scipy import ndimage

    w = inner.astype(np.float32)
    num = np.stack([ndimage.gaussian_filter(rgb[..., i] * w, sigma) for i in range(3)], -1)
    den = ndimage.gaussian_filter(w, sigma)[..., None]
    fill = num / np.maximum(den, 1e-6)
    keep = (w > 0.5)[..., None]
    return np.where(keep | (den < 1e-4), rgb, fill)


def cut(av: str, explain: Image.Image, base: Image.Image) -> dict:
    from scipy import ndimage

    spec = ARM[av]
    ex = np.asarray(explain.convert("RGBA"), dtype=np.float32) / 255.0
    rgb, a = ex[..., :3], ex[..., 3]

    # the hand: skin-coloured, inside its box, above the cuff
    skin = np.asarray(g.skin_of(base, av)[:3], dtype=np.float32) / 255.0
    d = _lab(rgb) - _lab(skin[None, None, :])
    dist = np.sqrt((0.6 * d[..., 0]) ** 2 + d[..., 1] ** 2 + d[..., 2] ** 2)
    x0, y0, x1, y1 = spec["hand_box"]
    box = np.zeros_like(a)
    box[y0:y1, x0:x1] = 1
    hard = (np.clip((36 - dist) / 12, 0, 1) * a * box) > 0.35
    hard = ndimage.binary_fill_holes(ndimage.binary_closing(hard, iterations=2))
    lab, n = ndimage.label(hard)
    if n == 0:
        raise SystemExit(f"{av}: no hand found in {spec['hand_box']}")
    wx, wy = spec["wrist"]
    sizes = ndimage.sum(hard, lab, range(1, n + 1))
    near = [i + 1 for i in range(n) if sizes[i] > 60]
    # the hand is the big skin component closest to the wrist
    best = min(near, key=lambda i: np.min(np.hypot(*(np.argwhere(lab == i)[:, ::-1] - (wx, wy)).T)))
    hand = lab == best
    inner_h = ndimage.binary_erosion(hand, iterations=2)
    hand_a = a * g._soft(ndimage.binary_erosion(hand, iterations=1).astype(np.float32), 0.7)

    # the forearm: the measured outline and a round elbow cap that turns into itself
    sleeve_w = 2 * np.min([math.dist(spec["elbow"], p) for p in spec["fore"][6:]])
    fore_m = np.maximum(_poly(spec["fore"]), _disc(spec["elbow"], 0.48 * sleeve_w))
    fore_m = g._soft(fore_m, 1.0) * (1 - hand.astype(np.float32) * 0.0)
    fore_a = a * fore_m
    inner_f = ndimage.binary_erosion((fore_m > 0.5) & (a > 0.97), iterations=2)

    def layer(alpha, inner):
        out = np.zeros((512, 512, 4), np.float32)
        out[..., :3] = _decontaminate(rgb, inner) * (alpha > 0.002)[..., None]  # nothing under the clear part
        out[..., 3] = alpha * (alpha > 0.002)
        return Image.fromarray((np.clip(out, 0, 1) * 255 + 0.5).astype(np.uint8))

    return {"fore": layer(fore_a, inner_f), "hand": layer(hand_a, inner_h), "plate": base.convert("RGBA"),
            "hand_mask": hand, "sleeve_w": sleeve_w}


def path(av: str) -> list[list[float]]:
    """Cubic Bezier the wrist follows from hanging below the frame to the held pose (Astra: it comes up
    from under the frame, out to her side and into the offer, rather than swinging round the elbow)."""
    spec = ARM[av]
    E, W = np.asarray(spec["elbow"], float), np.asarray(spec["wrist"], float)
    L = float(np.linalg.norm(W - E))
    e = g.EYES[av]
    p0 = E + (0, HANG * L)
    c1, c2 = spec.get("ctrl") or ((-2.0 * e, -0.1 * e), (-0.66 * e, 2.3 * e))
    p1 = E + c1
    p2 = W + c2
    return [list(map(float, p)) for p in (p0, p1, p2, W)]


def _frame_shoulder(av: str) -> tuple[float, float]:
    """The presenting side's shoulder (the body leans into a gesture from there)."""
    e, c, cx, w, y_sh = g._frame(av)
    return cx - w, y_sh


def bezier(P, s: float) -> np.ndarray:
    P = np.asarray(P, float)
    u = 1 - s
    return u ** 3 * P[0] + 3 * u * u * s * P[1] + 3 * u * s * s * P[2] + s ** 3 * P[3]


def pose(av: str, s: float, P=None) -> dict:
    """The joint transforms at path progress s (0 hanging, 1 held). Mirrors armPose() in web/js/ira_arm.js."""
    spec = ARM[av]
    P = P or path(av)
    E, W0 = np.asarray(spec["elbow"], float), np.asarray(spec["wrist"], float)
    F0 = W0 - E
    w = bezier(P, s)
    F = w - E
    da = math.atan2(F[1], F[0]) - math.atan2(F0[1], F0[0])
    k = float(np.linalg.norm(F0) / max(np.linalg.norm(F), 1e-3))
    H = math.radians(180 - spec["tilt"])
    psi = H * s - H  # the hand turns from pointing down to its held lean as the wrist travels
    sh = 0.66 + 0.34 * float(np.clip((s - 0.59) / 0.41, 0, 1)) ** 2 * (3 - 2 * float(np.clip((s - 0.59) / 0.41, 0, 1)))
    return {"elbow": E, "wrist": w, "da": da, "k": k, "psi": psi, "sh": sh}


def _rot(t: float) -> np.ndarray:
    c, s_ = math.cos(t), math.sin(t)
    return np.array([[c, -s_], [s_, c]])


def render(av: str, layers: dict, s: float) -> np.ndarray:
    """Plate, then hand, then forearm, sampled through the inverse joint transforms (as the shader does)."""
    from scipy import ndimage

    spec = ARM[av]
    q = pose(av, s)
    E0, W0 = np.asarray(spec["elbow"], float), np.asarray(spec["wrist"], float)
    f0 = (W0 - E0) / np.linalg.norm(W0 - E0)
    n0 = np.array([-f0[1], f0[0]])
    tilt = math.radians(spec["tilt"])
    u0 = np.array([-math.sin(tilt), -math.cos(tilt)])
    v0 = np.array([-u0[1], u0[0]])
    yy, xx = np.mgrid[0:512, 0:512].astype(np.float64)
    P = np.stack([xx, yy], -1)

    def sample(img, src):
        arr = np.asarray(img, dtype=np.float32) / 255.0
        pm = arr.copy()
        pm[..., :3] *= pm[..., 3:4]
        coords = [src[..., 1], src[..., 0]]
        return np.stack([ndimage.map_coordinates(pm[..., i], coords, order=1, cval=0) for i in range(4)], -1)

    # forearm: rotate back, then undo the stretch along the forearm (not behind the elbow: the cap stays round)
    d = (P - q["elbow"]) @ _rot(-q["da"]).T
    t, n = d @ f0, d @ n0
    t = np.where(t > 0, t * q["k"], t)
    fore = sample(layers["fore"], E0 + t[..., None] * f0 + n[..., None] * n0)
    d = (P - q["wrist"]) @ _rot(-q["psi"]).T
    a_, b_ = d @ u0, d @ v0
    hand = sample(layers["hand"], W0 + (a_ / q["sh"])[..., None] * u0 + b_[..., None] * v0)
    plate = np.asarray(layers["plate"], dtype=np.float32) / 255.0
    plate = plate.copy()
    plate[..., :3] *= plate[..., 3:4]
    out = hand + plate * (1 - hand[..., 3:4])
    out = fore + out * (1 - fore[..., 3:4])
    fade = 1 - np.clip((yy - FADE_TOP) / (512 - FADE_TOP), 0, 1) ** 2 * (3 - 2 * np.clip((yy - FADE_TOP) / (512 - FADE_TOP), 0, 1))
    return out * fade[..., None]


def clearance(av: str, layers: dict, steps: int = 101) -> float:
    """Smallest gap between the fingertips and the frame's left edge over the whole lift, counting only
    the part of the hand above the fade."""
    hand = np.asarray(layers["hand"], dtype=np.float32)[..., 3] / 255.0
    ys, xs = np.nonzero(hand > 0.3)
    pts = np.stack([xs, ys], -1).astype(float)
    spec = ARM[av]
    W0 = np.asarray(spec["wrist"], float)
    tilt = math.radians(spec["tilt"])
    u0 = np.array([-math.sin(tilt), -math.cos(tilt)])
    v0 = np.array([-u0[1], u0[0]])
    worst = 1e9
    for i in range(steps):
        q = pose(av, i / (steps - 1))
        rel = pts - W0
        a_, b_ = rel @ u0 * q["sh"], rel @ v0
        moved = q["wrist"] + (np.outer(a_, u0) + np.outer(b_, v0)) @ _rot(q["psi"]).T
        vis = moved[moved[:, 1] < FADE_TOP + 30]
        if len(vis):
            worst = min(worst, float(vis[:, 0].min()))
    return worst


# Crossed arms, measured on the idle frame. Two forearms: the front one (Ira: from her image-right elbow,
# its hand tucked against her other arm) and the rear one behind it (from her image-left elbow, its hand
# resting on her other upper arm). Each swings down about its elbow and leaves through the bottom fade;
# the hidden middle of the rear one is painted in (`tube`), since it shows once the front one has gone.
# `upper`: her upper arm on the rear side bends about the shoulder from the crossed pose to hanging.
CROSS = {
    "ira": {
        "front": {
            "elbow": (348, 450), "turn": -100.0, "stretch": 1.3,
            "poly": [(182, 398), (230, 395), (290, 397), (330, 399), (345, 415), (362, 438), (368, 458),
                     (360, 472), (340, 478), (300, 471), (250, 463), (210, 452), (186, 440), (180, 420)],
            "hand": [(146, 401), (165, 394), (191, 395), (191, 429), (170, 427), (149, 421)],
            "hang": [(340, 452), (396, 452), (398, 520), (338, 520)],
        },
        "rear": {
            "elbow": (102, 446), "turn": 108.0, "stretch": 1.3,
            "poly": [(92, 420), (120, 414), (150, 421), (183, 432), (188, 443), (202, 456), (182, 471),
                     (130, 473), (100, 466), (88, 446)],
            "hand": [(267, 384), (285, 371), (300, 359), (315, 355), (323, 362), (324, 381), (318, 398),
                     (300, 404), (274, 403)],
            "tube": ((170, 447), (284, 396), 19.0),
            "hang": [(120, 452), (182, 452), (186, 520), (118, 520)],
            "profile": (125, 418, 470),  # x, y top, y bottom: a cross-section of the visible rear sleeve
        },
        "upper": {"shoulder": (145, 253), "turn": -14.9, "x1": 190},
    },
}


def _tube(spec: dict, idle: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """The hidden middle of the rear forearm: a sleeve tube shaded like a cross-section of its visible part."""
    (ax, ay), (bx, by), r = spec["tube"]
    x, y0, y1 = spec["profile"]
    prof = idle[y0:y1, x, :3]
    yy, xx = np.mgrid[0:512, 0:512].astype(np.float32)
    ab = np.array([bx - ax, by - ay], np.float32)
    L = float(np.linalg.norm(ab))
    u = ab / L
    n = np.array([-u[1], u[0]], np.float32)
    if n[1] < 0:
        n = -n  # across the tube from its top edge to its bottom edge
    rx, ry = xx - ax, yy - ay
    t = rx * u[0] + ry * u[1]
    s = rx * n[0] + ry * n[1]
    inside = np.clip(r + 0.5 - np.abs(s), 0, 1) * np.clip(t + r, 0, 1) * np.clip(L + r - t, 0, 1)
    k = np.clip((s + r) / (2 * r), 0, 1) * (len(prof) - 1)
    rgb = prof[np.clip(k.astype(int), 0, len(prof) - 1)]
    return rgb, inside


def cross_cut(av: str, idle_im: Image.Image, rest_im: Image.Image) -> dict:
    spec = CROSS[av]
    idle = np.asarray(idle_im.convert("RGBA"), dtype=np.float32) / 255.0
    rest = np.asarray(rest_im.convert("RGBA"), dtype=np.float32) / 255.0
    a = idle[..., 3]

    def mask(arm):
        m = np.maximum(_poly(arm["poly"]), _poly(arm["hand"]))
        return g._soft(np.maximum(m, _disc(arm["elbow"], 20)), 0.9)

    front, rear = mask(spec["front"]), mask(spec["rear"])
    trgb, tin = _tube(spec["rear"], idle)
    hidden = tin * np.clip(front - 0.0, 0, 1)  # the tube only where the front forearm covers it
    rear_rgb = idle[..., :3] * (1 - hidden[..., None]) + trgb * hidden[..., None]
    rear_a = np.maximum(rear * a, hidden)

    def layer(rgb, alpha):
        out = np.zeros((512, 512, 4), np.float32)
        out[..., :3] = rgb * (alpha > 0.002)[..., None]
        out[..., 3] = alpha * (alpha > 0.002)
        return Image.fromarray((np.clip(out, 0, 1) * 255 + 0.5).astype(np.uint8))

    # the rest frame's hanging forearms (r: the rear side, g: the front side), hidden while crossed
    hang = np.zeros((512, 512, 4), np.float32)
    for i, k in enumerate(("rear", "front")):
        hang[..., i] = g._soft(_poly(spec[k]["hang"]), 3.0)
    hang[..., 3] = 1
    return {"front": layer(idle[..., :3], front * a), "rear": layer(rear_rgb, rear_a),
            "hang": Image.fromarray((hang * 255 + 0.5).astype(np.uint8)),
            "rest": rest_im.convert("RGBA")}


def _bend(P: np.ndarray, up: dict, ang: float) -> np.ndarray:
    """Points of the upper-arm region turned about the shoulder by ang (radians), fading to nothing at the
    shoulder and across the body (mirrors bendAt() in the shader)."""
    S = np.asarray(up["shoulder"], float)
    w = np.clip((P[..., 1] - S[1] - 40) / 140, 0, 1)
    w = w * w * (3 - 2 * w) * np.clip((up["x1"] - P[..., 0]) / 30, 0, 1)
    th = ang * w
    c, s_ = np.cos(th), np.sin(th)
    d = P - S
    return S + np.stack([c * d[..., 0] - s_ * d[..., 1], s_ * d[..., 0] + c * d[..., 1]], -1)


def _axis(arm: dict) -> np.ndarray:
    """A crossed forearm's direction: from its elbow to the middle of its hand."""
    c = np.mean(np.asarray(arm["hand"], float), axis=0) - np.asarray(arm["elbow"], float)
    return c / np.linalg.norm(c)


def cross_render(av: str, L: dict, uf: float, ur: float) -> np.ndarray:
    """The uncross at front/rear progress uf, ur (0 crossed, 1 hanging), as the shader draws it."""
    from scipy import ndimage

    spec = CROSS[av]
    up = spec["upper"]
    yy, xx = np.mgrid[0:512, 0:512].astype(np.float64)
    P = np.stack([xx, yy], -1)

    def sample(img, src):
        arr = np.asarray(img, dtype=np.float32) / 255.0
        pm = arr.copy()
        pm[..., :3] *= pm[..., 3:4]
        return np.stack([ndimage.map_coordinates(pm[..., i], [src[..., 1], src[..., 0]], order=1) for i in range(4)], -1)

    turn = math.radians(up["turn"])
    u = ur  # the rear side's upper arm moves with the rear forearm
    # one body, the rest frame: its upper arm turned out to where the crossed elbow is and back in as the
    # arm drops, so nothing cross-fades; its own hanging forearms show only once each arm is down
    src = _bend(P, up, (1 - u) * turn)
    out = sample(L["rest"], src)
    hang = np.asarray(L["hang"], dtype=np.float32) / 255.0
    from scipy import ndimage as _nd
    hl = _nd.map_coordinates(hang[..., 0], [src[..., 1], src[..., 0]], order=1)
    hr = hang[..., 1]
    out = out * (1 - hl * (1 - ur) - hr * (1 - uf))[..., None]
    for name, k in (("rear", ur), ("front", uf)):
        arm = spec[name]
        E = np.asarray(arm["elbow"], float)
        if name == "rear":
            E = _bend(E[None, None, :], up, u * turn)[0, 0]
        th = math.radians(arm["turn"]) * k
        st = 1 + (arm["stretch"] - 1) * k  # longer as it hangs: it no longer points across her
        d = P - E
        c, s_ = math.cos(-th), math.sin(-th)
        q = np.stack([c * d[..., 0] - s_ * d[..., 1], s_ * d[..., 0] + c * d[..., 1]], -1)
        E0 = np.asarray(arm["elbow"], float)
        f = _axis(arm)
        n = np.array([-f[1], f[0]])
        t = q @ f
        t = np.where(t > 0, t / st, t)
        spr = sample(L[name], E0 + t[..., None] * f + (q @ n)[..., None] * n)
        out = spr + out * (1 - spr[..., 3:4])
    fade = np.clip((yy - FADE_TOP) / (512 - FADE_TOP), 0, 1)
    return out * (1 - fade * fade * (3 - 2 * fade))[..., None]


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--assets", default="web/assets/ira")
    ap.add_argument("--av", default="ira")
    ap.add_argument("--explain", required=True)
    ap.add_argument("--base", required=True, help="the frame the explain frame was painted from")
    ap.add_argument("--idle", default="", help="crossed-arm companions: the idle frame, to cut the crossed forearms")
    ap.add_argument("--preview", default="", help="write a contact sheet of the lift here")
    ap.add_argument("--write", action="store_true", help="write the layers and rig.json into the assets")
    a = ap.parse_args()
    av = a.av
    layers = cut(av, Image.open(a.explain), Image.open(a.base))
    gap = clearance(av, layers)
    print(f"{av}: fingertip clearance over the lift {gap:.1f} px (need {FINGER_GAP})")
    if a.preview:
        steps = [0.0, 0.2, 0.35, 0.5, 0.65, 0.8, 0.9, 1.0]
        tiles = []
        for s in steps:
            im = render(av, layers, s)
            bg = np.empty_like(im[..., :3])
            bg[:] = (0.5, 0.55, 0.59)
            rgb = im[..., :3] + bg * (1 - im[..., 3:4])
            t = Image.fromarray((np.clip(rgb, 0, 1) * 255).astype(np.uint8))
            ImageDraw.Draw(t).text((6, 6), f"s={s:.2f}", fill=(255, 255, 0))
            tiles.append(t.crop((0, 160, 320, 512)))
        sheet = Image.new("RGB", (320 * len(tiles), 352))
        for i, t in enumerate(tiles):
            sheet.paste(t, (320 * i, 0))
        sheet.save(a.preview, quality=90)
        print("preview", a.preview)
    if gap < FINGER_GAP:
        raise SystemExit(f"{av}: the fingertips come within {gap:.1f} px of the edge; move the path's middle points")
    if a.write:
        dst = os.path.join(a.assets, av, "body", "v1")
        os.makedirs(dst, exist_ok=True)
        for k, name in (("plate", "arm_plate.webp"), ("fore", "arm_fore.webp"), ("hand", "arm_hand.webp")):
            g.save_exact(layers[k], os.path.join(dst, name))
        path_ = os.path.join(dst, "rig.json")
        rig = json.load(open(path_)) if os.path.exists(path_) else {"version": 1, "chin": g.CHIN[av]}
        spec = ARM[av]
        rig["arm"] = {
            "plate": "arm_plate.webp", "fore": "arm_fore.webp", "hand": "arm_hand.webp",
            "elbow": list(spec["elbow"]), "wrist": list(spec["wrist"]), "tilt": spec["tilt"],
            "path": [[round(x, 2) for x in p] for p in path(av)],
            "shoulder": [round(_frame_shoulder(av)[0], 1), round(_frame_shoulder(av)[1], 1)],
        }
        if a.idle and av in CROSS:
            C = cross_cut(av, Image.open(a.idle), Image.open(a.base))
            for k in ("front", "rear", "hang"):
                g.save_exact(C[k], os.path.join(dst, f"cross_{k}.webp"))
            cs = CROSS[av]
            rig["cross"] = {
                "hang": "cross_hang.webp",
                "upper": {"shoulder": list(cs["upper"]["shoulder"]), "turn": cs["upper"]["turn"], "x1": cs["upper"]["x1"]},
                **{k: {"src": f"cross_{k}.webp", "elbow": list(cs[k]["elbow"]), "axis": [round(float(x), 4) for x in _axis(cs[k])],
                       "turn": cs[k]["turn"], "stretch": cs[k]["stretch"]} for k in ("front", "rear")},
            }
        json.dump(rig, open(path_, "w"), indent=1)
        print("rig", av, rig["arm"], "cross" in rig)


if __name__ == "__main__":
    main()
