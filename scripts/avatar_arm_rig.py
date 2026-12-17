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
import subprocess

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
        # the path's middle control points (px from the elbow, px from the wrist): Astra's (36,442), (96,444).
        # Over an 800 ms minimum-jerk lift the forearm turns with one peak of 433 deg/s (ceiling 520), the
        # wrist peaks at 609 px/s (ceiling 800), the forearm foreshortens to 63 px, and the fingertips stay
        # 21 px clear of the edge, 15 px at the motion's extremes (EXTREMES; the floor is 12)
        "ctrl": ((-110, -10), (-23, 110)),
    },
}
ARM["aria"] = {
    # measured on v5e explain_0 (strength 0.72, seed 7). The cuff's near rim is a U, from (88, 376) down to
    # (100, 392) and up to (119, 366): the skin inside it is her wrist coming out of the sleeve, so the hand's
    # outline and the forearm's meet along it, and the wrist joint is the middle of the opening
    "elbow": (138, 462),
    "wrist": (104, 380),
    "fore": [(84, 376), (89, 387), (98, 394), (107, 392), (115, 385), (120, 374), (122, 360), (127, 372), (133, 392),
             (142, 415), (150, 438), (156, 458), (152, 474), (138, 480), (126, 474), (118, 456), (108, 433), (98, 410),
             (90, 396), (85, 386)],
    "hand_box": (24, 310, 126, 396),
    "hand_poly": [(30, 340), (45, 321), (60, 321), (82, 333), (106, 339), (122, 348), (121, 362), (118, 374),
                  (113, 383), (106, 390), (99, 393), (92, 388), (87, 379), (70, 373), (45, 365), (29, 356)],
    "tilt": 56.0,  # wrist to fingers (from 50 to the hand's middle, 55 to the fingertips; the palm's long axis is 75)
    # her forearm is shorter than Ira's (89 px to 121) and swings through 157 degrees, so the middle points are
    # fitted (least squares) to a path whose angle about the elbow advances evenly while its length dips 50 px
    # mid-lift (the forearm toward the camera): the turn then has one broad peak, 388-478 deg/s with the
    # motion's variation (ceiling 520), the wrist at 380-420 px/s
    "ctrl": ((-68, 15), (-21, 88)),
    "clean_matte": True,
    # px the wrist reaches under the cuff (inside its outline, OUTLINE_KEEP px clear of its edge): the cuff's
    # right wall is 7 px thick, and mid-lift the hand moves that far against the forearm there
    "cuff_reach": 12,
    # where her left outline passes from the hand to the cuff, the two soft edges meet on the outline itself:
    # over the live poses one pixel there, 3 px in, dips to 73 % in one pose of 2253 (s .81). Excused only
    # there (hand-sprite centre and radius), only within 3 px of the outline and never under the floor:
    # (centre, radius, floor). A see-through pixel anywhere else counts, however faint
    "outline_creases": [((87, 383), 2, 0.70)],
}
HANG = 1.15        # hanging forearm length over the held one: the held forearm leans toward the camera
FINGER_GAP = 12    # px the fingertips keep from the left edge whenever they are above the fade
OUTLINE_KEEP = 1   # px inside the arm's outer outline the hand never fills under the forearm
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


# The body frames come with their bottom fade painted into the alpha. Layers cut from them and moved
# separately cannot keep it: each faded layer let the one under it show through (the shirt and the hidden
# sleeve under her crossed forearms showed through their faded ends), and the stage fades them again. So
# the layers are stored opaque, and the fade is put back once, on the composited body: rig.json "fade" is
# that curve, which the shader applies (fadeAt) before its own stage fade.
def fade_curve(im: Image.Image) -> list[float]:
    """The frame's baked bottom fade: y0, then c1..c3 of f = 1 + c1 t + c2 t^2 + c3 t^3, t = (y - y0) / (512 - y0),
    f = 1 above y0. Measured as the most opaque pixel in each row, only ever falling below y=300 (match_fade)."""
    a = np.asarray(im.convert("RGBA"), dtype=np.float32)[..., 3] / 255.0
    env = np.minimum.accumulate(np.where(np.arange(512) > 300, a.max(axis=1), 1.0))
    below = np.nonzero(env < 0.995)[0]
    if not len(below):
        return [512.0, 0.0, 0.0, 0.0]
    y0 = float(max(below[0] - 2, 301))
    ys = np.arange(int(y0), 512, dtype=np.float64)
    t = (ys - y0) / (512 - y0)
    c, *_ = np.linalg.lstsq(np.stack([t, t * t, t ** 3], -1), env[ys.astype(int)] - 1.0, rcond=None)
    return [y0] + [round(float(x), 5) for x in c]


def fade_at(fc, y) -> np.ndarray:
    y0, c1, c2, c3 = fc
    if y0 >= 512:  # no fade
        return np.ones_like(np.asarray(y, np.float64))
    t = np.clip((np.asarray(y, np.float64) - y0) / (512 - y0), 0, 1)
    return np.clip(1 + t * (c1 + t * (c2 + t * c3)), 0, 1)


def unfade(rgba: np.ndarray, fc) -> np.ndarray:
    """Alpha without the baked fade (RGBA float, straight alpha). The colour under a faded pixel is intact."""
    out = rgba.copy()
    f = fade_at(fc, np.arange(512))[:, None]
    out[..., 3] = np.clip(rgba[..., 3] / np.maximum(f, 1e-3), 0, 1)
    return out


def _to_image(rgb: np.ndarray, alpha: np.ndarray) -> Image.Image:
    """A layer for the shader: straight alpha, nothing stored under the clear part (small files)."""
    out = np.zeros((512, 512, 4), np.float32)
    out[..., :3] = rgb * (alpha > 0.002)[..., None]
    out[..., 3] = alpha * (alpha > 0.002)
    return Image.fromarray((np.clip(out, 0, 1) * 255 + 0.5).astype(np.uint8))


def cut(av: str, explain: Image.Image, base: Image.Image) -> dict:
    from scipy import ndimage

    spec = ARM[av]
    fc = fade_curve(base)
    ex = unfade(np.asarray(explain.convert("RGBA"), dtype=np.float32) / 255.0, fc)
    rgb, a = ex[..., :3], ex[..., 3]

    # the hand: skin-coloured, inside its box, above the cuff
    skin = np.asarray(g.skin_of(base, av)[:3], dtype=np.float32) / 255.0
    d = _lab(rgb) - _lab(skin[None, None, :])
    dist = np.sqrt((0.6 * d[..., 0]) ** 2 + d[..., 1] ** 2 + d[..., 2] ** 2)
    x0, y0, x1, y1 = spec["hand_box"]
    box = np.zeros_like(a)
    box[y0:y1, x0:x1] = 1
    if spec.get("hand_poly"):
        # a jacket close to her skin (Aria's camel) passes the colour test too: the hand is also kept to its
        # outline, which ends at the cuff
        box = box * (g._grow(_poly(spec["hand_poly"]), 2) > 0.5)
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
    if spec.get("clean_matte"):
        # the generated frame's matte is dotted round the hand: its edge from the mask, not from that alpha.
        # The wrist carries on under the cuff, so no gap opens at the cuff as the hand turns and foreshortens
        # against the forearm (Astra: 8 px at 40 % mid-lift where it reached only 4 px under the cuff's thin
        # wall), but never within OUTLINE_KEEP px of the sleeve's outline: there the hand showed through the
        # sleeve's soft edge, and filling the cuff's narrow tip gave the hand a copy of it, a horn that parted
        # from the real tip as the two turned and pinched a see-through pinhole between them. And only where
        # the painting is: the cuff's outline runs past her silhouette on the left, and the hand carried a
        # sliver of skin out there with a gap between it and the hand (Astra's notch at (87, 382))
        sleeve = ndimage.binary_erosion(_poly(spec["fore"]) > 0.5, iterations=OUTLINE_KEEP)
        under_cuff = ndimage.binary_dilation(hand, iterations=spec.get("cuff_reach", 4)) & sleeve & (a > 0.5)
        hand_a = g._soft((ndimage.binary_erosion(hand & (a > 0.5), iterations=1) | under_cuff).astype(np.float32), 0.8)
    else:
        hand_a = a * g._soft(ndimage.binary_erosion(hand, iterations=1).astype(np.float32), 0.7)

    # the forearm: the measured outline and a round elbow cap that turns into itself
    sleeve_w = 2 * np.min([math.dist(spec["elbow"], p) for p in spec["fore"][6:]])
    fore_m = np.maximum(_poly(spec["fore"]), _disc(spec["elbow"], 0.48 * sleeve_w))
    # with clean_matte the forearm leaves the wrist's skin to the hand (it showed as a pale ring round the cuff
    # once the hand turned against it); Ira's layers were cut without it
    fore_m = g._soft(fore_m, 1.0) * (1 - g._soft(hand.astype(np.float32), 0.7) * (1.0 if spec.get("clean_matte") else 0.0))
    fore_a = a * fore_m
    inner_f = ndimage.binary_erosion((fore_m > 0.5) & (a > 0.97), iterations=2)
    if spec.get("clean_matte"):
        # where the wrist's soft edge met the forearm's, neither covered the painting (Astra: 42 % at
        # (112, 386), a faint grey line up the cuff): at the cuff the hand takes whatever the forearm leaves,
        # so together they are as opaque as the painting. Only at the cuff, so the hand carries no fringe of
        # jacket anywhere else.
        junction = ndimage.binary_dilation(hand, iterations=3) & (g._grow(_poly(spec["fore"]), 3) > 0.5)
        if spec.get("hand_poly"):
            # nor along the arm's outer outline: beside the cuff's thin tip the fill took the jacket behind it
            # and wrapped the hand round the outside of the cuff (the same pinhole). The arm's outline is the
            # hand's and the forearm's together, closed over the thin rim between them, which stays filled
            arm = ndimage.binary_closing((_poly(spec["fore"]) > 0.5) | (_poly(spec["hand_poly"]) > 0.5), iterations=3)
            junction &= ~ndimage.binary_dilation(~arm, iterations=OUTLINE_KEEP)
        need = np.clip((a - fore_a) / np.maximum(1 - fore_a, 1e-3), 0, 1)
        hand_a = np.where(junction, np.maximum(hand_a, need), hand_a)

    plate = unfade(np.asarray(base.convert("RGBA"), dtype=np.float32) / 255.0, fc)
    return {"fore": _to_image(_decontaminate(rgb, inner_f), fore_a), "hand": _to_image(_decontaminate(rgb, inner_h), hand_a),
            "plate": _to_image(plate[..., :3], plate[..., 3]), "hand_mask": hand, "sleeve_w": sleeve_w, "fade": fc}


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


def pose(av: str, s: float, P=None, ox: float = 0.0, oy: float = 0.0, dpsi: float = 0.0, hand: float | None = None) -> dict:
    """The joint transforms at path progress s (0 hanging, 1 held), with the motion's offsets (ox, oy px on the
    wrist, dpsi rad on the hand, hand: the hand's own progress when it trails the path). Mirrors armPose() in
    web/js/ira_arm.js."""
    spec = ARM[av]
    P = P or path(av)
    E, W0 = np.asarray(spec["elbow"], float), np.asarray(spec["wrist"], float)
    F0 = W0 - E
    w = bezier(P, s) + (ox, oy)
    F = w - E
    da = math.atan2(F[1], F[0]) - math.atan2(F0[1], F0[0])
    k = float(np.linalg.norm(F0) / max(np.linalg.norm(F), 1e-3))
    H = math.radians(180 - spec["tilt"])
    psi = H * (s if hand is None else hand) - H + dpsi  # the hand turns from pointing down to its held lean
    u = float(np.clip((s - 0.59) / 0.41, 0, 1))
    sh = 0.66 + 0.34 * u * u * (3 - 2 * u)
    return {"elbow": E, "wrist": w, "da": da, "k": k, "psi": psi, "sh": sh}


def _rot(t: float) -> np.ndarray:
    c, s_ = math.cos(t), math.sin(t)
    return np.array([[c, -s_], [s_, c]])


def _sample(img, src):
    """Bilinear, premultiplied, as the shader samples a layer; src: source (x, y) per output pixel."""
    from scipy import ndimage

    arr = np.asarray(img, dtype=np.float32) / 255.0
    pm = arr.copy()
    pm[..., :3] *= pm[..., 3:4]
    coords = [src[..., 1], src[..., 0]]
    return np.stack([ndimage.map_coordinates(pm[..., i], coords, order=1, cval=0) for i in range(4)], -1)


def _posed(av: str, layers: dict, q: dict, box=(0, 0, 512, 512)):
    """The hand and the forearm posed by joint transforms q (premultiplied RGBA) over the pixels of box
    (x0, y0, x1, y1), and where each pixel samples the hand sprite."""
    spec = ARM[av]
    E0, W0 = np.asarray(spec["elbow"], float), np.asarray(spec["wrist"], float)
    f0 = (W0 - E0) / np.linalg.norm(W0 - E0)
    n0 = np.array([-f0[1], f0[0]])
    tilt = math.radians(spec["tilt"])
    u0 = np.array([-math.sin(tilt), -math.cos(tilt)])
    v0 = np.array([-u0[1], u0[0]])
    x0, y0, x1, y1 = box
    yy, xx = np.mgrid[y0:y1, x0:x1].astype(np.float64)
    P = np.stack([xx, yy], -1)
    # forearm: rotate back, then undo the stretch along the forearm (not behind the elbow: the cap stays round)
    d = (P - q["elbow"]) @ _rot(-q["da"]).T
    t, n = d @ f0, d @ n0
    t = np.where(t > 0, t * q["k"], t)
    fore = _sample(layers["fore"], E0 + t[..., None] * f0 + n[..., None] * n0)
    d = (P - q["wrist"]) @ _rot(-q["psi"]).T
    a_, b_ = d @ u0, d @ v0
    # foreshortened only in front of the wrist: the part inside the sleeve is the forearm's, and shrinking it
    # toward the wrist pulled it out from under the cuff's wall (as the forearm keeps its round end)
    src = W0 + np.where(a_ > 0, a_ / q["sh"], a_)[..., None] * u0 + b_[..., None] * v0
    return _sample(layers["hand"], src), fore, src


def render(av: str, layers: dict, s: float, parts: bool = False, q: dict | None = None):
    """Plate, then hand, then forearm, sampled through the inverse joint transforms (as the shader does).
    parts: the posed hand and forearm alone (premultiplied RGBA), before the plate and the fades.
    q: joint transforms to use instead of the nominal pose at s (a live pose, see live_poses)."""
    spec = ARM[av]
    q = q or pose(av, s)
    E0 = np.asarray(spec["elbow"], float)
    f0 = (np.asarray(spec["wrist"], float) - E0) / np.linalg.norm(np.asarray(spec["wrist"], float) - E0)
    n0 = np.array([-f0[1], f0[0]])
    yy = np.mgrid[0:512, 0:512][0].astype(np.float64)
    hand, fore, _ = _posed(av, layers, q)
    sample = _sample
    if parts:
        return hand, fore
    plate = np.asarray(layers["plate"], dtype=np.float32) / 255.0
    plate = plate.copy()
    plate[..., :3] *= plate[..., 3:4]
    # the cuff's soft shadow on the hand where it comes out of the sleeve (the shader's contact shadow)
    hand = hand.copy()
    hand[..., :3] *= 1 - CONTACT * _contact(layers, q, f0, n0, E0, sample)[..., None]  # colour only, as the shader
    out = hand + plate * (1 - hand[..., 3:4])
    out = fore + out * (1 - fore[..., 3:4])
    return out * (fade_at(layers["fade"], yy) * stage_fade(yy))[..., None]


CONTACT = 0.15     # how dark the cuff's shadow on the hand is
CONTACT_SHIFT = 4  # px the shadow falls past the cuff, toward the fingers


def _contact(layers, q, f0, n0, E0, sample) -> np.ndarray:
    """The forearm's coverage moved a few px down the hand and blurred: where the hand is in the cuff's shadow."""
    from scipy import ndimage

    yy, xx = np.mgrid[0:512, 0:512].astype(np.float64)
    tilt_dir = q["wrist"] - q["elbow"]
    tilt_dir = tilt_dir / max(np.linalg.norm(tilt_dir), 1e-6)
    P = np.stack([xx, yy], -1) - CONTACT_SHIFT * tilt_dir
    d = (P - q["elbow"]) @ _rot(-q["da"]).T
    t, n = d @ f0, d @ n0
    t = np.where(t > 0, t * q["k"], t)
    cov = sample(layers["fore"], E0 + t[..., None] * f0 + n[..., None] * n0)[..., 3]
    return ndimage.gaussian_filter(cov, 1.6)


def stage_fade(y) -> np.ndarray:
    t = np.clip((np.asarray(y, np.float64) - FADE_TOP) / (512 - FADE_TOP), 0, 1)
    return 1 - t * t * (3 - 2 * t)


def hand_points(layers: dict) -> np.ndarray:
    hand = np.asarray(layers["hand"], dtype=np.float32)[..., 3] / 255.0
    ys, xs = np.nonzero(hand > 0.3)
    return np.stack([xs, ys], -1).astype(float)


def hand_hull(layers: dict) -> list[list[float]]:
    """The hand sprite's outline as a convex polygon (rig.json "hull"): enough for the motion tests to check
    the fingertips against the frame edge without decoding the sprite."""
    from scipy.spatial import ConvexHull

    pts = hand_points(layers)
    h = ConvexHull(pts)
    return [[float(x), float(y)] for x, y in pts[h.vertices]]


def clearance(av: str, layers: dict, steps: int = 101, offsets=((0.0, 0.0, 0.0, 0.0),), P=None) -> float:
    """Smallest gap between the fingertips and the frame's left edge over the whole lift, counting only
    the part of the hand above the fade. offsets: (ox, oy, dpsi, hand lag) combinations to try, so the
    per-gesture variation, accents, drift and the trailing hand are covered too."""
    pts = hand_points(layers)
    spec = ARM[av]
    W0 = np.asarray(spec["wrist"], float)
    tilt = math.radians(spec["tilt"])
    u0 = np.array([-math.sin(tilt), -math.cos(tilt)])
    v0 = np.array([-u0[1], u0[0]])
    worst = 1e9
    for ox, oy, dpsi, lag in offsets:
        for i in range(steps):
            s = i / (steps - 1)
            vw = _vary_w(s)
            q = pose(av, s, P, ox * vw - LEAN, oy * vw, dpsi * vw, float(np.clip(s - lag, 0, 1)))
            rel = pts - W0
            a_, b_ = rel @ u0, rel @ v0
            a_ = np.where(a_ > 0, a_ * q["sh"], a_)  # foreshortened in front of the wrist only (as _posed)
            moved = q["wrist"] + (np.outer(a_, u0) + np.outer(b_, v0)) @ _rot(q["psi"]).T
            vis = moved[moved[:, 1] < FADE_TOP + 30]
            if len(vis):
                worst = min(worst, float(vis[:, 0].min()))
    return worst


def _vary_w(s: float) -> float:
    """How much of the per-gesture variation applies at s (ira_arm.js: smooth(0.5, 1, s))."""
    u = float(np.clip((s - 0.5) / 0.5, 0, 1))
    return u * u * (3 - 2 * u)


# The extremes the motion can add on top of the path (ira_arm.js ARM), as (ox, oy, dpsi, hand lag): the
# variation (x 2, y 7 px, 4 degrees), accents (out 2, up 7), drift (1.5 and 2 px, 1.05 degrees), the arrival
# (up 2.5 px, 2 degrees) and the hand trailing by up to 12 of its 104 degrees; and the lean into the gesture,
# 2 px toward the edge, at every s.
LEAN = 2.0
EXTREMES = [(ox, oy, sp * math.radians(4 + 2 + 1.05), sl * 12 / 104)
            for ox in (-2 - 2 - 1.5, 2 + 1.5) for oy in (-7 - 7 - 2.5 - 2, 7 + 2) for sp in (-1, 1) for sl in (-1, 1)]


# Crossed arms, measured on the idle frame. Two forearms: the front one (Ira: from her image-right elbow,
# its hand tucked against her other arm) and the rear one behind it (from her image-left elbow, its hand
# resting on her other upper arm). Each swings down about its elbow and leaves through the bottom fade;
# the hidden middle of the rear one is painted in (`tube`), since it shows once the front one has gone.
# `upper`: her upper arm on the rear side bends about the shoulder from the crossed pose to hanging.
CROSS = {
    "ira": {
        "front": {
            "elbow": (348, 450), "turn": -100.0, "stretch": 1.3,
            # the top edge follows the sleeve's own (395 at x 205 down to 401 at 250-300): above it is the shadow
            # the forearm casts on her jacket, which stays on the jacket when the forearm swings away
            "poly": [(182, 398), (205, 395), (232, 397), (250, 400), (290, 400), (304, 402), (330, 399), (345, 415), (362, 438), (368, 458),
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
            # the hidden sleeve: a quadratic centreline from inside the visible sleeve (a) through c to under
            # the wrist (b), its width tapering from the elbow side to the wrist; `join`: px it overlaps the
            # visible parts at both ends, blended, so neither join shows as a seam (Astra: 44-50 px wide,
            # 6-8 px overlap, a curved centreline, not a straight ribbon)
            "tube": {"a": (174, 446), "c": (232, 441), "b": (282, 400), "w": (45.0, 40.0), "join": 7.0},
            "hang": [(120, 452), (182, 452), (186, 520), (118, 520)],
        },
        # the bend fades out across x1 - width .. x1 (Astra: over 155-235; over 160-190 it folded the jacket
        # back on itself, the warp's Jacobian went negative at (170, 420))
        "upper": {"shoulder": (145, 253), "turn": -14.9, "x1": 235, "width": 80},
    },
}


def _qbez(a, c, b, t):
    t = np.asarray(t, np.float64)[..., None]
    a, c, b = (np.asarray(v, np.float64) for v in (a, c, b))
    return (1 - t) ** 2 * a + 2 * (1 - t) * t * c + t * t * b


def _tube(spec: dict, idle: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """The hidden middle of the rear forearm: a tapering sleeve on a curved centreline, shaded across its width
    like a cross-section of the visible sleeve where the two meet. Returns its colour and its coverage."""
    from scipy import ndimage
    from scipy.spatial import cKDTree

    tb = spec["tube"]
    a, c, b = tb["a"], tb["c"], tb["b"]
    w0, w1 = tb["w"]
    ts = np.linspace(0, 1, 400)
    line = _qbez(a, c, b, ts)
    tan = np.gradient(line, axis=0)
    tan /= np.linalg.norm(tan, axis=1, keepdims=True)
    nrm = np.stack([-tan[:, 1], tan[:, 0]], -1)
    nrm[nrm[:, 1] < 0] *= -1  # across the sleeve from its top edge to its bottom edge
    yy, xx = np.mgrid[0:512, 0:512].astype(np.float64)
    P = np.stack([xx, yy], -1).reshape(-1, 2)
    dist, idx = cKDTree(line).query(P)
    d = P - line[idx]
    s = np.einsum("ij,ij->i", d, nrm[idx])  # signed distance across
    along = np.einsum("ij,ij->i", d, tan[idx])  # past either end
    t = ts[idx]
    r = 0.5 * (w0 + (w1 - w0) * t)
    inside = np.clip(r + 0.5 - np.abs(s), 0, 1)
    end = np.where((idx == 0) | (idx == len(ts) - 1), np.clip(r * 0.6 + 0.5 - np.abs(along), 0, 1), 1.0)
    inside = (inside * end).reshape(512, 512)
    # the profile: a cut across the visible sleeve, 8 px back from where the tube starts
    p0 = np.asarray(a, float) - 8 * tan[0]
    k = np.linspace(-1, 1, 64)
    pts = p0[None, :] + (k * 0.5 * w0)[:, None] * nrm[0][None, :]
    prof = np.stack([ndimage.map_coordinates(idle[..., i], [pts[:, 1], pts[:, 0]], order=1, mode="nearest") for i in range(3)], -1)
    # where the cut runs past the sleeve (the shadow below it, the hand above) it carries on in the sleeve's own
    # colour, or the tube took a dark outline along its edge
    lab = _lab(prof[None])[0]
    mid = np.median(lab[16:48], axis=0)
    ok = np.linalg.norm((lab - mid) * [0.5, 1, 1], axis=-1) < 8  # its own shading is within 5
    # the unbroken run of sleeve round the middle of the cut, less a sample at each end that runs out of it
    # (a sample half on the shadow passes the colour test)
    i0 = i1 = len(prof) // 2
    if ok[i0]:
        while i0 > 0 and ok[i0 - 1]:
            i0 -= 1
        while i1 < len(prof) - 1 and ok[i1 + 1]:
            i1 += 1
        i0 += 2 if i0 > 0 else 0
        i1 -= 2 if i1 < len(prof) - 1 else 0
        prof = prof[np.clip(np.arange(len(prof)), i0, max(i0, i1))]
    kk = np.clip((s / np.maximum(r, 1e-3) + 1) / 2, 0, 1) * (len(prof) - 1)
    rgb = prof[np.clip(np.round(kk).astype(int), 0, len(prof) - 1)].reshape(512, 512, 3)
    return rgb.astype(np.float32), inside.astype(np.float32)


def _skin(rgb: np.ndarray, skin: np.ndarray) -> np.ndarray:
    d = _lab(rgb) - _lab(skin[None, None, :])
    return np.sqrt((0.6 * d[..., 0]) ** 2 + d[..., 1] ** 2 + d[..., 2] ** 2)


def cross_cut(av: str, idle_im: Image.Image, rest_im: Image.Image) -> dict:
    from scipy import ndimage

    spec = CROSS[av]
    fc = fade_curve(rest_im)
    idle = unfade(np.asarray(idle_im.convert("RGBA"), dtype=np.float32) / 255.0, fc)
    rgb, a = idle[..., :3], idle[..., 3]

    def mask(arm):
        m = np.maximum(_poly(arm["poly"]), _poly(arm["hand"]))
        return g._soft(np.maximum(m, _disc(arm["elbow"], 20)), 0.9)

    # the rear hand's fingers reach under the front forearm's top edge: they stay on the rear sprite (on the
    # front one they turned away with it, a loose flesh-coloured streak)
    skin = np.asarray(g.skin_of(rest_im, av)[:3], dtype=np.float32) / 255.0
    zone = g._grow(_poly(spec["rear"]["hand"]), 4) > 0.5
    fingers = ndimage.binary_closing((_skin(rgb, skin) < 30) & zone & (a > 0.3), iterations=1)
    fingers = ndimage.binary_dilation(fingers, iterations=1)
    # the front hand is its skin alone: its polygon also took the dark fold of the jacket above it and the
    # rear sleeve under it, a dark cut-out once the plate showed round them
    dist = _skin(rgb, skin)
    fh = ndimage.binary_fill_holes(ndimage.binary_closing((dist < 34) & (g._grow(_poly(spec["front"]["hand"]), 2) > 0.5) & (a > 0.3), iterations=2))
    lab, n = ndimage.label(fh)
    if n:
        fh = lab == (1 + int(np.argmax(ndimage.sum(fh, lab, range(1, n + 1)))))
    fa = spec["front"]
    front = np.maximum(_poly(fa["poly"]), _disc(fa["elbow"], 20))
    front = np.maximum(g._soft(front, 0.9), g._soft(fh.astype(np.float32), 0.6))
    front = front * (1 - g._soft(fingers.astype(np.float32), 0.6))
    rear = mask(spec["rear"])
    # the cut-out's edge is cleaned only where the painting itself is see-through (her silhouette): inside the
    # body the mask's edge is a cut through her own pixels, and refilling it brightened the shadow round the
    # tucked hand into a pale rim
    inner_front = ndimage.binary_erosion(a > 0.97, iterations=2)

    trgb, tin = _tube(spec["rear"], rgb)
    # the tube shows where the front forearm covered the rear one, and blends into the visible sleeve over
    # `join` px past the front's edge (never over her fingers)
    tb = spec["rear"]["tube"]
    outside = ndimage.distance_transform_edt(front < 0.5)
    feather = np.clip(1 - outside / tb["join"], 0, 1)
    keep_skin = 1 - g._soft(fingers.astype(np.float32), 1.0)
    w = tin * np.maximum(front, feather * keep_skin)
    rear_rgb = rgb * (1 - w[..., None]) + trgb * w[..., None]
    # The rear sprite also owns the sleeve wherever the front one no longer does, or the plate showed through
    # (Astra: a pale wedge under the front hand and along the front forearm's lower edge, both sprites clear):
    # the strip of sleeve between the tucked front hand and the rear forearm, and the tube's whole run, not
    # only where it lies under the front forearm. Never skin: the front hand's own skin stays on the front.
    skin_any = g._soft((fh | fingers).astype(np.float32), 0.8)
    # sleeve-coloured only (the shadow folds beside the hand are her jacket's, and stay on the plate)
    sl = _lab(rgb)
    ref = np.median(sl[ndimage.binary_erosion(_poly(spec["rear"]["poly"]) > 0.5, iterations=4) & (a > 0.97)], axis=0)
    sleeve = np.linalg.norm((sl - ref) * [0.5, 1, 1], axis=-1) < 12
    under = (g._grow(_poly(spec["rear"]["poly"]), 6) > 0.5) & (g._grow(_poly(fa["hand"]), 4) > 0.5) & (dist >= 34) & sleeve
    own = np.maximum(np.maximum(rear, g._soft(under.astype(np.float32), 0.8) * (1 - skin_any)), tin * (1 - skin_any))
    # under the front forearm the rear sprite is the tube or nothing (not the front forearm's own pixels)
    rear_a = np.maximum(own * a * (1 - front * (1 - tin)), tin * front)

    hang = np.zeros((512, 512, 4), np.float32)
    for i, k in enumerate(("rear", "front")):
        hang[..., i] = g._soft(_poly(spec[k]["hang"]), 3.0)
    hang[..., 3] = 1
    plate = unfade(np.asarray(rest_im.convert("RGBA"), dtype=np.float32) / 255.0, fc)
    return {"front": _to_image(_decontaminate(rgb, inner_front), front * a), "rear": _to_image(rear_rgb, rear_a),
            "hang": Image.fromarray((hang * 255 + 0.5).astype(np.uint8)),
            "rest": _to_image(plate[..., :3], plate[..., 3]), "fade": fc, "fingers": fingers}


def _bend(P: np.ndarray, up: dict, ang: float) -> np.ndarray:
    """Points of the upper-arm region turned about the shoulder by ang (radians), fading to nothing at the
    shoulder and across the body (mirrors bendAt() in the shader)."""
    S = np.asarray(up["shoulder"], float)
    w = np.clip((P[..., 1] - S[1] - 40) / 140, 0, 1)
    w = w * w * (3 - 2 * w) * np.clip((up["x1"] - P[..., 0]) / up.get("width", 30), 0, 1)
    th = ang * w
    c, s_ = np.cos(th), np.sin(th)
    d = P - S
    return S + np.stack([c * d[..., 0] - s_ * d[..., 1], s_ * d[..., 0] + c * d[..., 1]], -1)


def bend_folds(up: dict, ang: float) -> int:
    """Pixels where the bend folds the plate onto itself (its Jacobian determinant is not positive)."""
    yy, xx = np.mgrid[0:512, 0:512].astype(np.float64)
    Q = _bend(np.stack([xx, yy], -1), up, ang)
    dxx, dxy = np.gradient(Q[..., 0], axis=1), np.gradient(Q[..., 0], axis=0)
    dyx, dyy = np.gradient(Q[..., 1], axis=1), np.gradient(Q[..., 1], axis=0)
    return int(((dxx * dyy - dxy * dyx) <= 0.05).sum())


def sleeve_holes(av: str, C: dict, floor: float = 0.19) -> int:
    """Pixels of the crossed rear sleeve (its tube) that neither forearm sprite covers while the body there is
    more than `floor` opaque: where the plate would show through her crossed arms (Astra: a pale wedge)."""
    _, tin = _tube(CROSS[av]["rear"], np.zeros((512, 512, 3), np.float32))
    fa = np.asarray(C["front"], dtype=np.float32)[..., 3] / 255.0
    ra = np.asarray(C["rear"], dtype=np.float32)[..., 3] / 255.0
    yy = np.arange(512, dtype=np.float64)[:, None]
    shown = (fade_at(C["fade"], yy) * stage_fade(yy)) > floor
    return int(((tin > 0.5) & (fa < 0.05) & (ra < 0.05) & shown).sum())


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
    # one body, the rest frame: its upper arm turned out to where the crossed elbow is and back in as the
    # arm drops, so nothing cross-fades; its own hanging forearms show only once each arm is down
    src = _bend(P, up, (1 - ur) * turn)
    out = sample(L["rest"], src)
    hang = np.asarray(L["hang"], dtype=np.float32) / 255.0
    hl = ndimage.map_coordinates(hang[..., 0], [src[..., 1], src[..., 0]], order=1)
    hr = hang[..., 1]
    out = out * np.clip(1 - hl * (1 - ur) - hr * (1 - uf), 0, 1)[..., None]
    for name, k in (("rear", ur), ("front", uf)):
        arm = spec[name]
        E = np.asarray(arm["elbow"], float)
        if name == "rear":
            E = _bend(E[None, None, :], up, ur * turn)[0, 0]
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
    return out * (fade_at(L["fade"], yy) * stage_fade(yy))[..., None]


def live_poses(av: str) -> list:
    """Every distinct pose the live arm takes, as joint transforms for _posed: arm_poses.mjs runs the motion
    planner in web/js/ira_arm.js (lifts and holds with each random draw at either end, speech with accents,
    the fastest re-raise) and writes out armPose() for each frame. The nominal pose(s) leaves out what the
    live arm adds (the elbow's coupling and dip, the wrist's offsets, the hand's lag and turn), and the cuff's
    seams opened only there (Astra: 8 px at 40 % on a frame the nominal check passed)."""
    spec = ARM[av]
    rig = {"elbow": list(spec["elbow"]), "wrist": list(spec["wrist"]), "tilt": spec["tilt"],
           "path": [[float(x), float(y)] for x, y in path(av)]}
    here = os.path.dirname(os.path.abspath(__file__))
    out = subprocess.run(["node", os.path.join(here, "arm_poses.mjs")], input=json.dumps(rig), capture_output=True,
                         text=True, check=True).stdout
    return [{"elbow": np.array(r[0:2]), "wrist": np.array(r[2:4]), "da": r[4], "k": r[5], "psi": r[6], "sh": r[7], "s": r[8]}
            for r in json.loads(out)]


SEAM_WIN = 48     # px round the wrist: where the hand and the forearm meet
SEAM_SHOWS = 0.25  # a seam: more than this of what is behind shows through (after the fades)
SEAM_SIDE = 0.9    # ... between arm at least this opaque on both sides
SEAM_REACH = 3     # ... within this many px


def _valley(u: np.ndarray, lo: float = SEAM_SIDE, reach: int = SEAM_REACH) -> np.ndarray:
    """Pixels with opaque arm (>= lo) on both sides along a row, a column or a diagonal, within reach px:
    a line between two parts, not the arm's soft outline (which only falls away on one side)."""
    H, W = u.shape
    p = np.pad(u, reach)
    out = np.zeros(u.shape, bool)
    for dx, dy in ((1, 0), (0, 1), (1, 1), (1, -1)):
        fwd, back = np.zeros_like(u), np.zeros_like(u)
        for t in range(1, reach + 1):
            fwd = np.maximum(fwd, p[reach + dy * t:reach + dy * t + H, reach + dx * t:reach + dx * t + W])
            back = np.maximum(back, p[reach - dy * t:reach - dy * t + H, reach - dx * t:reach - dx * t + W])
        out |= (fwd >= lo) & (back >= lo)
    return out


def arm_seams(av: str, layers: dict, poses=None) -> dict:
    """See-through seams in the moving arm over every live pose: pixels inside the arm's own outline (hand and
    forearm together, at least 3 px in) where more than SEAM_SHOWS of what is behind shows through once the
    fades are applied, with arm at least SEAM_SIDE opaque on both sides of them within SEAM_REACH px: where
    two soft edges meet and neither sprite covers, a thin line of whatever is behind. (Low in the frame the
    fades hide what is behind and the arm alike, so a seam there shows only as much as the fade leaves.)
    The only pixels excused are a declared crease on the outline (ARM[av] "outline_creases": hand-sprite
    centre, radius and floor), only within 3 px of the outline and never under its floor.
    {"poses", "bad": poses with a counted pixel, "worst": (px, lowest opacity, s, where), "excused": px}."""
    from scipy import ndimage

    poses = live_poses(av) if poses is None else poses
    creases = ARM[av].get("outline_creases", [])
    worst, bad, excused = (0, 1.0, None, None), 0, 0
    for q in poses:
        wx, wy = (int(v) for v in q["wrist"])
        box = (max(0, wx - SEAM_WIN), max(0, wy - SEAM_WIN), min(512, wx + SEAM_WIN), min(512, wy + SEAM_WIN))
        if box[2] <= box[0] or box[3] <= box[1]:
            continue  # the wrist is out of the frame
        hand, fore, src = _posed(av, layers, q, box)
        u = fore[..., 3] + hand[..., 3] * (1 - fore[..., 3])
        yy = np.arange(box[1], box[3], dtype=np.float64)[:, None]
        shows = (1 - u) * fade_at(layers["fade"], yy) * stage_fade(yy)
        filled = ndimage.binary_fill_holes(u > 0.5)
        weak = ndimage.binary_erosion(filled, iterations=2) & (shows > SEAM_SHOWS) & _valley(u)
        if creases and weak.any():
            edge = ~ndimage.binary_erosion(filled, iterations=3)
            for (cx, cy), rad, floor in creases:
                ok = weak & edge & (np.hypot(src[..., 0] - cx, src[..., 1] - cy) <= rad) & (u >= floor)
                excused += int(ok.sum())
                weak &= ~ok
        n = int(weak.sum())
        if n:
            bad += 1
            lo = float(u[weak].min())
            if (n, -lo) > (worst[0], -worst[1]):
                ys, xs = np.nonzero(weak)
                worst = (n, round(lo, 3), q.get("s"), (int(xs[0]) + box[0], int(ys[0]) + box[1]))
    return {"poses": len(poses), "bad": bad, "worst": worst, "excused": excused}


# The seam check's own tests: faint scratches planted in the hand, each 3 px at 68-70 % opacity, placed in the
# wrist's own frame (px along the hand's axis u0, across it v0) so the same spot is planted on every companion's
# hand. "behind the wrist" is Astra's (sixth review): (111,388), (112,387), (113,386) on Aria's hand, about 10.5 px
# behind the wrist joint where the hand runs under the cuff; the old location-blind tolerance passed it.
SCRATCHES = {
    "behind the wrist (Astra's)": (((-10.28, -2.72), 0.68), ((-10.55, -1.33), 0.69), ((-10.82, 0.06), 0.70)),
    "in front of the wrist": (((7.0, -1.0), 0.68), ((7.0, 0.0), 0.69), ((7.0, 1.0), 0.70)),
}


def scratched(av: str, hand: Image.Image, pts) -> Image.Image | None:
    """The hand with one of SCRATCHES planted in it, or None where that spot is not on this hand (every pixel of
    a scratch must land where the hand is opaque, or there is nothing to scratch)."""
    spec = ARM[av]
    tilt = math.radians(spec["tilt"])
    u0 = np.array([-math.sin(tilt), -math.cos(tilt)])
    v0 = np.array([-u0[1], u0[0]])
    out = np.asarray(hand).copy()
    for (along, across), alpha in pts:
        x, y = np.round(np.asarray(spec["wrist"], float) + along * u0 + across * v0).astype(int)
        if out[y, x, 3] < 0.9 * 255:
            return None
        out[y, x, 3] = round(alpha * 255)
    return Image.fromarray(out)


def fade_ok(fade) -> bool:
    """The page's own test of a baked fade (fadeOk in web/js/ira_arm.js): f(t) = 1 + c1 t + c2 t^2 + c3 t^3
    stays in [-0.05, 1.01] and never rises more than 0.005 above the lowest value above it."""
    y0, c1, c2, c3 = fade
    if y0 >= 512:
        return True
    lo = 1.0
    for i in range(65):
        t = i / 64
        f = 1 + t * (c1 + t * (c2 + t * c3))
        if not (-0.05 <= f <= 1.01) or f > lo + 0.005:
            return False
        lo = min(lo, f)
    return True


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
    gap = clearance(av, layers, offsets=EXTREMES)
    print(f"{av}: fingertip clearance over the lift {clearance(av, layers):.1f} px nominal, {gap:.1f} px at the "
          f"motion's extremes (need {FINGER_GAP})")
    # every check before anything is written (the preview included), so a refused cut leaves no output that
    # looks like an accepted one
    refused = None
    if gap < FINGER_GAP:
        refused = f"{av}: the fingertips come within {gap:.1f} px of the edge; move the path's middle points"
    elif not fade_ok(layers["fade"]):
        refused = f"{av}: the baked fade {layers['fade']} brightens lower down or leaves [0, 1]; the page would refuse it"
    else:
        poses = live_poses(av)
        seams = arm_seams(av, layers, poses)
        # the check's own tests: every scratch that lands on this hand must count
        planted = {name: arm_seams(av, dict(layers, hand=h), poses)["bad"]
                   for name, pts in SCRATCHES.items() if (h := scratched(av, layers["hand"], pts)) is not None}
        print(f"{av}: see-through seams over {seams['poses']} live poses: {seams['bad']} with any "
              f"(worst {seams['worst']}); {seams['excused']} px excused on declared outline creases; planted "
              f"scratches count in " + ", ".join(f"{n} of {seams['poses']} ({k})" for k, n in planted.items()))
        if seams["bad"]:
            refused = f"{av}: the hand and forearm leave a see-through seam: {seams['worst']}; check the cuff's matte"
        elif not planted or not all(planted.values()):
            refused = f"{av}: the seam check missed a scratch planted in the hand ({planted}); it cannot be trusted"
    C = None
    if refused is None and a.idle and av in CROSS:
        C = cross_cut(av, Image.open(a.idle), Image.open(a.base))
        up = CROSS[av]["upper"]
        folds = bend_folds(up, math.radians(up["turn"]))
        holes = sleeve_holes(av, C)
        print(f"{av}: the shoulder bend folds {folds} px; {holes} px of the crossed sleeve are covered by neither forearm")
        if folds:
            refused = f"{av}: the shoulder bend folds the plate onto itself; widen upper.width"
        elif holes:
            refused = f"{av}: the plate shows through the crossed sleeve; check rear.tube and the masks"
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
        # a refused cut's sheet is kept for diagnosis, under a name that says so
        out = a.preview if refused is None else "{0}.rejected{1}".format(*os.path.splitext(a.preview))
        sheet.save(out, quality=90)
        print("preview", out)
    if refused:
        raise SystemExit(refused)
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
            "fade": layers["fade"],
            "hull": [[round(x, 1) for x in p] for p in hand_hull(layers)],
        }
        if C is not None:
            for k in ("front", "rear", "hang"):
                g.save_exact(C[k], os.path.join(dst, f"cross_{k}.webp"))
            cs = CROSS[av]
            rig["cross"] = {
                "hang": "cross_hang.webp",
                "upper": {"shoulder": list(cs["upper"]["shoulder"]), "turn": cs["upper"]["turn"], "x1": cs["upper"]["x1"],
                          "width": cs["upper"].get("width", 30)},
                **{k: {"src": f"cross_{k}.webp", "elbow": list(cs[k]["elbow"]), "axis": [round(float(x), 4) for x in _axis(cs[k])],
                       "turn": cs[k]["turn"], "stretch": cs[k]["stretch"]} for k in ("front", "rear")},
            }
        json.dump(rig, open(path_, "w"), indent=1)
        print("rig", av, rig["arm"], "cross" in rig)


if __name__ == "__main__":
    main()
