"""Body pose frames and a pen hand for each companion, made on a GPU with SDXL inpainting.

The companions are painted waist-up; several have crossed arms. To let them gesture and write, each
gets extra frames in which only the moving arm (and, for crossed arms, the band they cross) is repainted.
Everything else (head, neck, neckline, lapels, the still shoulder, her hair) stays the original, pixel for
pixel, so the face rig keeps animating the head and the body does not change clothes when she moves:

  pose_explain.webp  a presenting hand beside the shoulder, palm tilted up (offering an idea)
  pose_write.webp    the writing arm reaching down and out through the bottom right, toward the note pad
  hand_pen.webp      the hand that writes on the pad, with the pen tip position in rig.json

    python scripts/gen_avatar_body.py --assets web/assets/ira --out /content/art/out --ids ira,aria --n 2
    python scripts/gen_avatar_body.py ... --guides                        (guides and masks only, no GPU)
    python scripts/gen_avatar_body.py ... --pick ira:explain=1,write=0,hand=2   (copies the chosen set, merges rig.json)

Each explain candidate also gets a second pass on the hand alone, at four times the resolution
(explain_<k>_raw.webp is the frame before it). Needs a CUDA GPU (a T4 is enough: ~40 s an image),
diffusers, rembg, scipy. Directions from Astra's art review of v2 (docs/CLAUAST_RESULTS.md).
"""

from __future__ import annotations

import argparse
import json
import math
import os

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

# Chin line (y, 512 px frame) = lip seam centre + chin depth, from FACE in web/js/ira_avatar.js.
CHIN = {"ira": 193, "aria": 256, "diya": 272, "chloe": 201, "sora": 218, "maya": 241, "zara": 243,
        "meera": 305, "elena": 243, "tara": 238}
# Face centre x and eye distance (same source): where the shoulders are, and how big she is in frame.
CX = {"ira": 254.5, "aria": 258, "diya": 259.2, "chloe": 251.5, "sora": 258.5, "maya": 248.6, "zara": 250.4,
      "meera": 263.3, "elena": 254.6, "tara": 259.1}
EYES = {"ira": 54.6, "aria": 47.9, "diya": 63, "chloe": 57.2, "sora": 53.3, "maya": 57, "zara": 60.1,
        "meera": 70.1, "elena": 60, "tara": 59.6}
# What she wears, for the prompt; kept short enough that the whole prompt fits CLIP's 77 tokens.
LOOK = {
    "ira": "muted navy blue tailored blazer with notched lapels over an ivory scoop neck top",
    "zara": "warm ivory button front blouse with open collar and fitted cuffs, black square watch",
    "aria": "warm camel tan tailored blazer with notched lapels, cream crew neck top, fine gold chain",
    "diya": "cream tailored blazer over a white collared shirt",
    "chloe": "light gray tailored blazer over a lavender top",
    "sora": "black suit jacket over a light blue collared shirt",
    "maya": "camel tailored blazer over a black top, gold necklace",
    "meera": "dark brown tailored blazer over a rust orange blouse",
    "elena": "charcoal gray tailored blazer over a white collared shirt",
    "tara": "white tailored blazer, light blue shirt and tie",
}
CUFF = {"ira": "muted navy blue blazer cuff", "zara": "warm ivory blouse cuff", "aria": "camel tan blazer cuff",
        "diya": "cream blazer cuff", "chloe": "light gray blazer cuff", "sora": "black suit jacket cuff",
        "maya": "camel blazer cuff", "meera": "dark brown blazer cuff", "elena": "charcoal gray blazer cuff",
        "tara": "white blazer cuff"}
# Mid-tones sampled from each idle (jacket or blouse, the top under it); the guide paints arms in these.
OUTFIT = {"ira": ((40, 62, 111), (235, 226, 223)), "aria": ((180, 140, 110), (233, 216, 209)),
          "diya": ((228, 218, 196), (246, 246, 246)), "chloe": ((168, 168, 174), (196, 178, 220)),
          "sora": ((34, 34, 40), (190, 210, 234)), "maya": ((186, 138, 92), (30, 30, 32)),
          "zara": ((235, 221, 205), (235, 221, 205)), "meera": ((82, 56, 44), (190, 92, 42)),
          "elena": ((70, 70, 76), (240, 240, 240)), "tara": ((236, 236, 236), (186, 208, 232))}
# Crossed arms: the y where they begin (512 frame). Below it the band is repainted; above it the
# original clothing stays. Companions not listed have their arms down.
ARMS_TOP = {"ira": 350, "zara": 340, "tara": 330}
# Where the crossed arms end, when what is below them must stay (Zara's blouse is tucked into black jeans; carried
# down, the blouse replaced them). Not listed: the arms run into the bottom fade.
ARMS_BOTTOM = {"zara": 448}
# The presenting arm: wrist and elbow (512 frame), measured clear of each one's hair by Astra.
EXPLAIN_ARM = {"ira": ((113, 321), (139, 405)), "zara": ((102, 368), (138, 446)), "aria": ((100, 366), (130, 438))}
# The writing arm's elbow; the forearm then leaves through the bottom edge at WRITE_EXIT.
WRITE_ELBOW = {"ira": (360, 375), "zara": (365, 394), "aria": (367, 386)}
WRITE_EXIT = (480, 544)
# Lowest y of her own neckline, kept from the original.
NECK_Y = {"ira": 325, "zara": 340, "aria": 320}
# How far below the chin her long hair reaches, in eye distances (a cut at a fixed line read as a seam).
HAIR_END = {"ira": 4.4, "zara": 4.2, "aria": 4.8, "maya": 4.4, "elena": 3.6, "chloe": 2.4}
LONG_HAIR = {"ira", "aria", "zara", "maya", "elena", "tara", "chloe"}

PROMPT = {
    "explain": ("woman presenting with her right hand on image left, open palm tilted up, four relaxed fingers and "
                "separate thumb, bent elbow, other arm down, {look}, stylized 3D portrait, soft studio light, dark gray "
                "background"),
    "write": ("woman reaching diagonally down on image right, bent elbow, long sleeve exits bottom edge, hand below "
              "frame, other arm relaxed, {look}, stylized 3D portrait, soft studio light, dark gray background"),
    "repair": ("one open right hand presenting, palm tilted upward, relaxed wrist, four gently curved fingers of "
               "different lengths, separate thumb, warm skin, {cuff}, stylized 3D render, soft studio light, dark "
               "gray background"),
    "pen": ("close up of one hand holding a slim black pen in a tripod grip, index finger curved over barrel, thumb "
            "opposed, middle finger supporting, nib pointing lower left, {cuff} entering from right, stylized 3D "
            "render, soft studio light, gray background"),
}
NEG = {
    "explain": ("crossed arms, extra arms, extra hands, extra fingers, missing fingers, fused fingers, fist, gloves, "
                "bare forearm, short sleeves, waving, stiff salute, objects, books, sweater, chunky knit, haze, blur, "
                "text, watermark"),
    "write": ("crossed arms, extra arms, visible hands, raised hand, pen, paper, book, desk, gloves, sweater, chunky "
              "knit, haze, blur, text, watermark"),
    "pen": ("extra hands, extra fingers, fused fingers, missing fingers, floating pen, bent pen, second pen, pencil, "
            "paper, text, watermark, blur"),
}
NEG["repair"] = NEG["explain"]
# (strength, guidance) per pass: low enough that the guide's composition and colours hold.
STRENGTHS = {"explain": (0.70, 0.78), "write": (0.70, 0.76)}
CFG = 5.75
REPAIR = {"strength": 0.55, "cfg": 5.5, "steps": 26}
BG = (58, 58, 66)
ASSETS = "web/assets/ira"


# ---------------------------------------------------------------- geometry

def _frame(av: str) -> tuple[float, float, float, float, float]:
    """(eye distance, chin y, face centre x, shoulder half-width, shoulder line y) in the 512 frame."""
    e, c, cx = EYES[av], CHIN[av], CX[av]
    w = max(2.0 * e, 100.0)
    return e, c, cx, w, c + 1.1 * e


def explain_arm(av: str) -> tuple[tuple[float, float], tuple[float, float]]:
    """(wrist, elbow) of the presenting arm."""
    if av in EXPLAIN_ARM:
        return EXPLAIN_ARM[av]
    e, c, cx, _, _ = _frame(av)
    return (cx - 2.6 * e, c + 2.3 * e), (cx - 2.1 * e, c + 3.7 * e)


def write_elbow(av: str) -> tuple[float, float]:
    if av in WRITE_ELBOW:
        return WRITE_ELBOW[av]
    e, c, cx, _, _ = _frame(av)
    return cx + 2.0 * e, c + 2.9 * e


HAND_TILT = math.radians(35)  # the hand leans this far out from vertical, away from her body


def _hand_axes() -> tuple[np.ndarray, np.ndarray]:
    """u: wrist to fingertips (up and out to image left); v: across the palm toward her body (thumb side)."""
    u = np.array([-math.sin(HAND_TILT), -math.cos(HAND_TILT)])
    v = np.array([math.cos(HAND_TILT), -math.sin(HAND_TILT)])
    return u, v


def hand_centre(av: str) -> tuple[float, float]:
    (wx, wy), _ = explain_arm(av)
    u, _ = _hand_axes()
    k = 0.75 * EYES[av]
    return wx + u[0] * k, wy + u[1] * k


def hand_zone(av: str) -> np.ndarray:
    """Around the presenting hand and wrist (0..1, 512 px): the hand is in front of her hair there."""
    hx, hy = hand_centre(av)
    e = EYES[av]
    yy, xx = np.mgrid[0:512, 0:512].astype(np.float32)
    d = np.sqrt(((xx - hx) / (1.05 * e)) ** 2 + ((yy - hy) / (1.15 * e)) ** 2)
    return np.clip((1.15 - d) / 0.3, 0, 1)


def neck_mask(av: str) -> np.ndarray:
    """Her neck and neckline (0..1, 512 px), kept from the original: a repainted neck never matched the face
    above it and read as a pasted head."""
    e, c, cx, _, _ = _frame(av)
    y1 = NECK_Y.get(av, c + 0.9 * e)
    yy, xx = np.mgrid[0:512, 0:512].astype(np.float32)
    half = 0.42 * e + 0.25 * np.clip(yy - c, 0, None)  # widening down to the neckline
    side = np.clip((half - np.abs(xx - cx)) / (0.12 * e) + 0.5, 0, 1)
    low = np.clip((y1 - yy) / (0.15 * e) + 0.5, 0, 1)
    return side * low


# ---------------------------------------------------------------- drawing

def _capsule(d: ImageDraw.ImageDraw, a, b, r0: float, r1: float, fill) -> None:
    """A tapered rounded stroke from a (radius r0) to b (radius r1)."""
    n = max(2, int(math.dist(a, b) / 1.5))
    for i in range(n + 1):
        t = i / n
        x, y = a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t
        r = r0 + (r1 - r0) * t
        d.ellipse([x - r, y - r, x + r, y + r], fill=fill)


def _limb(d: ImageDraw.ImageDraw, pts: list, width: float, fill: tuple) -> None:
    edge = tuple(int(v * 0.62) for v in fill)  # a darker rim so the arm reads against the body
    lite = tuple(min(255, int(v * 1.12 + 8)) for v in fill)
    for (w, col) in ((width + 5, edge), (width, fill)):
        for a, b in zip(pts, pts[1:]):
            _capsule(d, a, b, w / 2, w / 2, col)
    for a, b in zip(pts, pts[1:]):  # a soft highlight down the upper side of the sleeve
        n = np.array([b[1] - a[1], a[0] - b[0]], dtype=np.float32)
        n = n / (np.linalg.norm(n) or 1) * width * 0.22
        _capsule(d, (a[0] - n[0], a[1] - n[1]), (b[0] - n[0], b[1] - n[1]), width * 0.12, width * 0.1, lite)


def _presenting_hand(d: ImageDraw.ImageDraw, wrist, e: float, skin: tuple) -> None:
    """An open right hand, palm to the viewer and tilted up, fingers apart and of different lengths, the thumb
    out toward her body. Proportions from Astra: palm 0.70e wide and 0.78e long, wrist 0.40e, wrist to
    fingertips 1.35 / 1.47 / 1.39 / 1.16 e (index, middle, ring, little), thumb 0.61e, 3-5 px between fingers."""
    u, v = _hand_axes()
    w = np.array(wrist, dtype=np.float64)
    edge = tuple(int(c * 0.66) for c in skin)
    shade = tuple(int(c * 0.86) for c in skin)
    lite = tuple(min(255, int(c * 1.07 + 6)) for c in skin)
    knuckle = w + 0.78 * e * u

    def rot(vec, deg):  # positive turns toward v (her body), negative toward the outside
        a = math.radians(deg)
        return np.array([vec[0] * math.cos(a) - vec[1] * math.sin(a), vec[0] * math.sin(a) + vec[1] * math.cos(a)])

    # little, ring, middle, index: across the knuckles from the outside to the thumb side, fanned apart
    # her style draws plump hands: fingers ~0.19e wide and ~8 % shorter than a real hand's
    fingers = [(-0.31, 1.1, -20), (-0.105, 1.31, -7), (0.105, 1.38, 5), (0.31, 1.27, 15)]
    palm = [w - 0.22 * e * v, w + 0.24 * e * v, knuckle + 0.41 * e * v, knuckle - 0.41 * e * v]
    out = 1.6
    # wrist and palm, outlined
    for pad, col in ((out, edge), (0.0, skin)):
        _capsule(d, tuple(w - 0.3 * e * u), tuple(w + 0.15 * e * u), 0.2 * e + pad, 0.23 * e + pad, col)
        c0 = (w + knuckle) / 2
        d.polygon([tuple(p + (p - c0) / (np.linalg.norm(p - c0) or 1) * pad) for p in palm], fill=col)
    # the thumb, out toward her body and a little up
    t0 = w + 0.18 * e * u + 0.2 * e * v
    tm = t0 + rot(u, 52) * 0.32 * e
    t1 = tm + rot(u, 30) * 0.27 * e  # two joints, bending up toward the fingers
    for pad, col in ((out, edge), (0.0, skin)):
        _capsule(d, tuple(t0), tuple(tm), 0.13 * e + pad, 0.105 * e + pad, col)
        _capsule(d, tuple(tm), tuple(t1), 0.105 * e + pad, 0.085 * e + pad, col)
    # each finger outlined in turn, so its edge shows against the one before it
    for off, reach, deg in fingers:
        base = knuckle + off * e * v - 0.12 * e * u
        bend = rot(u, deg)
        mid = base + bend * 0.5 * (reach - 0.66) * e
        tip = mid + rot(bend, -4 if off < 0 else 4) * 0.5 * (reach - 0.66) * e  # a slight curl
        for pad, col in ((out, edge), (0.0, skin)):
            _capsule(d, tuple(base), tuple(mid), 0.097 * e + pad, 0.088 * e + pad, col)
            _capsule(d, tuple(mid), tuple(tip), 0.088 * e + pad, 0.075 * e + pad, col)
        d.ellipse([tip[0] - 0.03 * e, tip[1] - 0.03 * e, tip[0] + 0.03 * e, tip[1] + 0.03 * e], fill=lite)
    c0 = w + 0.45 * e * u
    d.ellipse([c0[0] - 0.17 * e, c0[1] - 0.13 * e, c0[0] + 0.17 * e, c0[1] + 0.13 * e], fill=shade)  # the palm's hollow


def _median(im: Image.Image, x: float, y: float, r: int = 6) -> tuple:
    a = np.asarray(im.convert("RGB"))[max(0, int(y) - r):int(y) + r, max(0, int(x) - r):int(x) + r].reshape(-1, 3)
    return tuple(int(v) for v in np.median(a, axis=0))


def skin_of(src: Image.Image, av: str) -> tuple:
    """Her skin mid-tone: the bridge of the nose (the cheeks carry blush, under the chin is shadow)."""
    e, c, cx = EYES[av], CHIN[av], CX[av]
    return _median(flat(src), cx, c - 1.55 * e, 4)


def flat(im: Image.Image) -> Image.Image:
    bg = Image.new("RGBA", im.size, BG + (255,))
    bg.alpha_composite(im)
    return bg.convert("RGB")


def _soft(mask: np.ndarray, blur: float) -> np.ndarray:
    im = Image.fromarray((np.clip(mask, 0, 1) * 255).astype(np.uint8)).filter(ImageFilter.GaussianBlur(blur))
    return np.asarray(im, dtype=np.float32) / 255.0


def _grow(mask: np.ndarray, px: int) -> np.ndarray:
    from scipy import ndimage

    return ndimage.binary_dilation(mask > 0.5, iterations=px).astype(np.float32)


# ---------------------------------------------------------------- what is repainted

def arm_layer(av: str, pose: str, src: Image.Image) -> tuple[Image.Image, np.ndarray, np.ndarray]:
    """The new arms drawn on a transparent layer: (RGBA layer, its coverage 0..1, the hand's coverage)."""
    e, c, cx, w, y_sh = _frame(av)
    jacket = OUTFIT[av][0]
    skin = skin_of(src, av)
    arm = 0.7 * e
    layer = Image.new("RGBA", (512, 512), (0, 0, 0, 0))
    hand = Image.new("RGBA", (512, 512), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    crossed = av in ARMS_TOP
    if pose == "explain":
        wrist, elbow = explain_arm(av)
        sh = (cx - w + 0.45 * arm, y_sh + 0.5 * arm)
        u, _ = _hand_axes()
        cuff = (wrist[0] - u[0] * 0.18 * e, wrist[1] - u[1] * 0.18 * e)
        if crossed:  # the other forearm now hangs down from where it crossed
            top = ARMS_TOP[av] - 0.3 * e
            _limb(d, [(cx + w - 0.2 * arm, top), (cx + w + 0.05 * arm, 540)], arm * 0.95, jacket)
        if crossed:
            _limb(d, [sh, elbow], arm, jacket)
            _limb(d, [elbow, cuff], arm * 0.86, jacket)
        else:  # her upper arm already hangs where it should: the forearm rises from the elbow
            _limb(d, [(elbow[0] + 0.1 * arm, elbow[1] + 0.25 * arm), elbow, cuff], arm * 0.86, jacket)
        _, v = _hand_axes()
        d.line([(cuff[0] - v[0] * 0.33 * e, cuff[1] - v[1] * 0.33 * e), (cuff[0] + v[0] * 0.33 * e, cuff[1] + v[1] * 0.33 * e)],
               fill=tuple(int(x * 0.8) for x in jacket), width=max(2, int(0.1 * e)))  # the cuff's edge
        _presenting_hand(ImageDraw.Draw(hand), wrist, e, skin)
    else:
        elbow = write_elbow(av)
        sh = (cx + w - 0.45 * arm, y_sh + 0.5 * arm)
        if crossed:
            top = ARMS_TOP[av] - 0.3 * e
            _limb(d, [(cx - w + 0.2 * arm, top), (cx - w - 0.05 * arm, 540)], arm * 0.95, jacket)
        _limb(d, [sh, elbow], arm * 1.04, jacket)
        _limb(d, [elbow, WRITE_EXIT], arm, jacket)
    layer = layer.filter(ImageFilter.GaussianBlur(1.6))
    hand = hand.filter(ImageFilter.GaussianBlur(0.8))  # the hand stays crisp: blurred, it came back a mitten
    layer.alpha_composite(hand)
    cov = np.asarray(layer.getchannel("A"), dtype=np.float32) / 255.0
    hcov = np.asarray(hand.getchannel("A"), dtype=np.float32) / 255.0
    return layer, cov, hcov


def pose_mask(av: str, pose: str, src: Image.Image) -> np.ndarray:
    """Where the body is repainted (0..1, 512 px): the new arm and hand grown by 14 px, the column the moving
    arm used to hang in, and for crossed arms the band they crossed. Never the neckline or her hair."""
    e, c, cx, w, y_sh = _frame(av)
    _, cov, _ = arm_layer(av, pose, src)
    yy, xx = np.mgrid[0:512, 0:512].astype(np.float32)
    m = _grow(cov, 14)
    # Crossed arms: the whole side the moving arm hung in. Arms down: her upper arm already hangs where it should,
    # so only below the elbow, where the forearm hung; the jacket under her hair stays the original's (repainted
    # beside kept hair, it came back a patchwork of the two).
    elbow_y = (explain_arm(av)[1] if pose == "explain" else write_elbow(av))[1]
    top = y_sh - 0.2 * e if av in ARMS_TOP else elbow_y - 0.25 * e
    if pose == "explain":
        m = np.maximum(m, ((xx < cx - 0.75 * w) & (yy > top)).astype(np.float32))
    else:
        m = np.maximum(m, ((xx > cx + 0.75 * w) & (yy > top)).astype(np.float32))
    if av in ARMS_TOP:
        m = np.maximum(m, ((yy >= ARMS_TOP[av]) & (yy < ARMS_BOTTOM.get(av, 512))).astype(np.float32))
    m[:, :36] = 0
    m = _soft(m, 3.5)
    return m * (1 - neck_mask(av)) * (1 - kept_hair(src, av, pose))


def guide(src: Image.Image, av: str, pose: str) -> Image.Image:
    """The original, with the masked part painted over in the new pose: below where crossed arms began, her
    clothing carried straight down from the row above them; the new arms and hand on top. Outside the mask
    it is the original, so the model sees her real clothes around what it paints."""
    im = np.asarray(flat(src), dtype=np.float32).copy()
    alpha = np.asarray(src.getchannel("A"), dtype=np.float32) / 255.0
    m = pose_mask(av, pose, src)
    e, c, cx, w, y_sh = _frame(av)
    if av in ARMS_TOP:
        y0 = ARMS_TOP[av]
        row = im[y0 - 6].copy()
        row[hair_mask(src, av)[y0 - 6] > 0.3] = OUTFIT[av][0]  # hair at that row does not run on down
        inside = alpha[y0 - 6] > 0.5
        y1 = ARMS_BOTTOM.get(av, 512)
        im[y0:y1] = np.where(inside[None, :, None], row[None, :, :], np.array(BG, dtype=np.float32))
    else:  # arms down: where the moving arm hung is her jacket's side, then background
        jacket = np.array(OUTFIT[av][0], dtype=np.float32)
        yy, xx = np.mgrid[0:512, 0:512]
        side = (xx < cx - 0.75 * w) if pose == "explain" else (xx > cx + 0.75 * w)
        zone = side & (yy > y_sh) & (m > 0.5)
        im[zone & (alpha > 0.5)] = jacket
        im[zone & (alpha <= 0.5)] = BG
    # texture in the repainted area so the model paints fabric instead of keeping flat colour
    rng = np.random.default_rng(3)
    im = im + rng.normal(0, 7, im.shape[:2])[..., None] * (m[..., None] > 0.2)
    body = Image.fromarray(im.clip(0, 255).astype(np.uint8)).filter(ImageFilter.GaussianBlur(1.2))
    layer, _, _ = arm_layer(av, pose, src)
    body = body.convert("RGBA")
    body.alpha_composite(layer)
    out = np.asarray(body.convert("RGB"), dtype=np.float32)
    orig = np.asarray(flat(src), dtype=np.float32)
    mm = m[..., None]
    return Image.fromarray((orig * (1 - mm) + out * mm).clip(0, 255).astype(np.uint8))


# ---------------------------------------------------------------- hair

def hair_mask(src: Image.Image, av: str) -> np.ndarray:
    """Where her own hair lies over the body (0..1, 512 px): hair-coloured pixels below the chin that hang
    from the hair beside her face."""
    from scipy import ndimage

    if av not in LONG_HAIR:
        return np.zeros((512, 512), dtype=np.float32)
    rgba = np.asarray(src.convert("RGBA"), dtype=np.float32)
    rgb, alpha = rgba[..., :3], rgba[..., 3] > 160
    e, c, cx = EYES[av], CHIN[av], CX[av]
    rows = np.nonzero(alpha.any(axis=1))[0]
    top = int(rows.min()) if len(rows) else 0
    crown = rgb[top + 4:top + int(0.45 * e), int(cx - 0.8 * e):int(cx + 0.8 * e)].reshape(-1, 3)
    crown = crown[alpha[top + 4:top + int(0.45 * e), int(cx - 0.8 * e):int(cx + 0.8 * e)].reshape(-1)]
    if not len(crown):
        return np.zeros((512, 512), dtype=np.float32)
    hair = np.median(crown, axis=0)
    jacket = np.asarray(OUTFIT[av][0], dtype=np.float32)
    dh = np.linalg.norm(rgb - hair, axis=-1)
    dj = np.linalg.norm(rgb - jacket, axis=-1)
    m = alpha & (dh < 62) & (dh < 0.6 * dj)  # a little wider than v2, for the highlights
    yy, xx = np.mgrid[0:512, 0:512]
    m &= (yy > c - 0.2 * e) & (yy < c + HAIR_END.get(av, 3.0) * e) & (np.abs(xx - cx) > 0.62 * e)
    m = ndimage.binary_closing(m, iterations=2)
    # only what hangs from the hair beside the face, not stray brown in the jacket
    lab, _ = ndimage.label(m)
    keep = set(np.unique(lab[int(c - 0.2 * e) + 1:int(c + 0.3 * e), :])) - {0}
    m = np.isin(lab, list(keep))
    m = ndimage.binary_opening(m, iterations=1)
    m = ndimage.binary_dilation(m, iterations=1)  # fine strands at the edge
    # small gaps between strands stay with the hair, and specks are dropped: islands of repaint inside the hair
    # came back as pale flecks
    holes = ndimage.binary_fill_holes(m) & ~m
    lab, n = ndimage.label(holes)
    if n:
        sizes = ndimage.sum(holes, lab, range(1, n + 1))
        m |= np.isin(lab, [i + 1 for i, z in enumerate(sizes) if z < 80])
    m = _soft(m.astype(np.float32), 1.0) > 0.5
    lab, n = ndimage.label(m)
    if n:
        sizes = ndimage.sum(m, lab, range(1, n + 1))
        m = np.isin(lab, [i + 1 for i, z in enumerate(sizes) if z >= 150])
    return _soft(m.astype(np.float32), 1.2)


def kept_hair(src: Image.Image, av: str, pose: str = "") -> np.ndarray:
    """Her hair that stays the original's: all of it, less the presenting hand's place."""
    h = hair_mask(src, av)
    return h * (1 - hand_zone(av)) if pose == "explain" else h


# ---------------------------------------------------------------- colour

def _srgb_to_lab(rgb: np.ndarray) -> np.ndarray:
    c = rgb / 255.0
    c = np.where(c > 0.04045, ((c + 0.055) / 1.055) ** 2.4, c / 12.92)
    m = np.array([[0.4124, 0.3576, 0.1805], [0.2126, 0.7152, 0.0722], [0.0193, 0.1192, 0.9505]])
    xyz = c @ m.T / np.array([0.95047, 1.0, 1.08883])
    f = np.where(xyz > 216 / 24389, np.cbrt(xyz), (24389 / 27 * xyz + 16) / 116)
    return np.stack([116 * f[..., 1] - 16, 500 * (f[..., 0] - f[..., 1]), 200 * (f[..., 1] - f[..., 2])], -1)


def _lab_to_srgb(lab: np.ndarray) -> np.ndarray:
    fy = (lab[..., 0] + 16) / 116
    fx, fz = fy + lab[..., 1] / 500, fy - lab[..., 2] / 200
    f = np.stack([fx, fy, fz], -1)
    xyz = np.where(f ** 3 > 216 / 24389, f ** 3, (116 * f - 16) / (24389 / 27)) * np.array([0.95047, 1.0, 1.08883])
    m = np.array([[3.2406, -1.5372, -0.4986], [-0.9689, 1.8758, 0.0415], [0.0557, -0.2040, 1.0570]])
    c = np.clip(xyz @ m.T, 0, 1)
    c = np.where(c > 0.0031308, 1.055 * c ** (1 / 2.4) - 0.055, 12.92 * c)
    return c * 255.0


def match_colours(gen: Image.Image, src: Image.Image, av: str, m: np.ndarray, amount: float = 0.7) -> Image.Image:
    """Pull the repainted clothing toward the original's colours, in Lab: per garment (jacket, top), match the
    robust median and spread (the spread ratio held to 0.8..1.25), blended in at `amount`. Skin, hair and
    transparent pixels are left alone."""
    e, c, cx, _, _ = _frame(av)
    a = np.asarray(gen.convert("RGBA"), dtype=np.float32)
    s = np.asarray(src.convert("RGBA"), dtype=np.float32)
    la, ls = _srgb_to_lab(a[..., :3]), _srgb_to_lab(s[..., :3])
    skin = _srgb_to_lab(np.array(skin_of(src, av), dtype=np.float32))
    anchors = [_srgb_to_lab(np.array(x, dtype=np.float32)) for x in dict.fromkeys(OUTFIT[av])]
    hair = hair_mask(src, av) > 0.1
    yy = np.mgrid[0:512, 0:512][0]

    def classes(lab, ok):
        ok = ok & (np.linalg.norm(lab - skin, axis=-1) > 18)
        dist = np.stack([np.linalg.norm(lab - an, axis=-1) for an in anchors], -1)
        return [ok & (dist.argmin(-1) == i) & (dist.min(-1) < 45) for i in range(len(anchors))]

    ref = classes(ls, (s[..., 3] > 150) & ~hair & (yy > c + 0.5 * e))
    tgt = classes(la, (a[..., 3] > 150) & (m > 0.5) & ~hair)
    out = la.copy()
    for r, t in zip(ref, tgt):
        if r.sum() < 200 or t.sum() < 200:
            continue
        mr, mt = np.median(ls[r], 0), np.median(la[t], 0)
        sr = np.percentile(ls[r], 84, 0) - np.percentile(ls[r], 16, 0) + 1e-3
        st = np.percentile(la[t], 84, 0) - np.percentile(la[t], 16, 0) + 1e-3
        k = np.clip(sr / st, 0.8, 1.25)
        out[t] = la[t] * (1 - amount) + ((la[t] - mt) * k + mr) * amount
    rgb = _lab_to_srgb(out)
    return Image.fromarray(np.concatenate([rgb, a[..., 3:]], -1).round().clip(0, 255).astype(np.uint8), "RGBA")


def match_fade(src: Image.Image, out: Image.Image, m: np.ndarray) -> Image.Image:
    """The idle frames already fade out toward the bottom; the repainted body follows the same fade, so the
    waist does not brighten when she gestures."""
    s = np.asarray(src.getchannel("A"), dtype=np.float32)
    o = np.asarray(out.convert("RGBA"), dtype=np.float32).copy()
    env = s.max(axis=1) / 255.0  # the most opaque pixel in each row of the original
    env = np.minimum.accumulate(np.where(np.arange(512) > 300, env, 1.0))  # only ever fading, downward
    f = 1 - m + m * env[:, None]
    o[..., 3] *= f
    return Image.fromarray(o.round().clip(0, 255).astype(np.uint8), "RGBA")


def polish(gen: Image.Image, m: np.ndarray) -> Image.Image:
    """Clean the background remover's cut-out where it is repainted: holes inside the body are filled (a palm
    came back half see-through), and edge pixels take their colour from the opaque pixels next to them
    instead of the pale halo around the cut."""
    from scipy import ndimage

    a = np.asarray(gen.convert("RGBA"), dtype=np.float32).copy()
    al = a[..., 3]
    region = m > 0.05
    solid = al > 128
    filled = ndimage.binary_fill_holes(solid) & ~solid & region
    al[filled] = 255.0
    op = (al > 245).astype(np.float32)
    w = ndimage.uniform_filter(op, 5)
    edge = region & (al > 0) & (al <= 245) & (w > 0.02)
    for ch in range(3):
        mean = ndimage.uniform_filter(a[..., ch] * op, 5) / np.maximum(w, 1e-6)
        a[..., ch] = np.where(edge, mean, a[..., ch])
    a[..., 3] = al
    return Image.fromarray(a.round().clip(0, 255).astype(np.uint8), "RGBA")


def blend(src: Image.Image, gen: Image.Image, m: np.ndarray) -> Image.Image:
    """Mix two cut-outs by m (0..1) in premultiplied alpha, so a transparent edge never brings in the colour
    hidden under it. Where m is 0 the result is the original, pixel for pixel."""
    a = np.asarray(src.convert("RGBA"), dtype=np.float32) / 255.0
    b = np.asarray(gen.convert("RGBA"), dtype=np.float32) / 255.0
    mm = m[..., None]
    alpha = a[..., 3:] * (1 - mm) + b[..., 3:] * mm
    prem = a[..., :3] * a[..., 3:] * (1 - mm) + b[..., :3] * b[..., 3:] * mm
    rgb = np.where(alpha > 1e-6, prem / np.maximum(alpha, 1e-6), 0)
    out = (np.concatenate([rgb, alpha], -1) * 255.0).round().clip(0, 255).astype(np.uint8)
    out = np.where(mm <= 0, np.asarray(src.convert("RGBA")), out)
    return Image.fromarray(out, "RGBA")


# ---------------------------------------------------------------- generation

def load_pipe():
    import torch
    from diffusers import AutoencoderKL, AutoPipelineForInpainting

    vae = AutoencoderKL.from_pretrained("madebyollin/sdxl-vae-fp16-fix", torch_dtype=torch.float16)
    pipe = AutoPipelineForInpainting.from_pretrained("diffusers/stable-diffusion-xl-1.0-inpainting-0.1", vae=vae,
                                                     torch_dtype=torch.float16, variant="fp16").to("cuda")
    pipe.set_progress_bar_config(disable=True)
    return pipe


def cut(img_rgb: Image.Image, session) -> Image.Image:
    from rembg import remove

    return remove(img_rgb, session=session)  # RGBA


def _run(pipe, prompt, neg, image, mask, strength, cfg, steps, seed):
    import torch

    return pipe(prompt=prompt, negative_prompt=neg, image=image, mask_image=mask, strength=strength,
                guidance_scale=cfg, num_inference_steps=steps,
                generator=torch.Generator("cuda").manual_seed(seed)).images[0]


def repair_hand(pipe, av: str, big: Image.Image, seed: int) -> Image.Image:
    """Inpaint the hand and wrist again on a 176 px crop of the frame, enlarged to 1024, then put it back."""
    hx, hy = hand_centre(av)
    e = EYES[av]
    s = 2  # the 1024 render
    half = 88 * s
    x0 = int(np.clip(hx * s - half, 0, 1024 - 2 * half))
    y0 = int(np.clip(hy * s - half, 0, 1024 - 2 * half))
    crop = big.crop((x0, y0, x0 + 2 * half, y0 + 2 * half)).resize((1024, 1024), Image.LANCZOS)
    k = 1024 / (2 * half)
    cxp, cyp = (hx * s - x0) * k, (hy * s - y0) * k
    rx, ry = 1.05 * e * s * k, 1.15 * e * s * k
    mask = Image.new("L", (1024, 1024), 0)
    ImageDraw.Draw(mask).ellipse([cxp - rx, cyp - ry, cxp + rx, cyp + ry], fill=255)
    mask = mask.filter(ImageFilter.GaussianBlur(18))
    fixed = _run(pipe, PROMPT["repair"].format(cuff=CUFF[av]), NEG["repair"], crop, mask, REPAIR["strength"],
                 REPAIR["cfg"], REPAIR["steps"], seed)
    back = fixed.resize((2 * half, 2 * half), Image.LANCZOS)
    paste = mask.resize((2 * half, 2 * half), Image.LANCZOS)
    out = big.copy()
    out.paste(back, (x0, y0), paste)
    return out


def make_pose(pipe, sess, av: str, src: Image.Image, pose: str, seed: int, steps: int, strength: float,
              repair: bool = True) -> tuple[Image.Image, Image.Image | None]:
    """(final frame, the frame before the hand pass or None)."""
    m = pose_mask(av, pose, src)
    init = guide(src, av, pose).resize((1024, 1024), Image.LANCZOS)
    mask = Image.fromarray((m * 255).astype(np.uint8)).resize((1024, 1024), Image.LANCZOS)
    out = _run(pipe, PROMPT[pose].format(look=LOOK[av]), NEG[pose], init, mask, strength, CFG, steps, seed)

    def finish(big: Image.Image) -> Image.Image:
        gen = polish(cut(big, sess).resize((512, 512), Image.LANCZOS), m)
        gen = match_colours(gen, src, av, m)
        return match_fade(src, blend(src, gen, m), m)

    if pose == "explain" and repair:
        return finish(repair_hand(pipe, av, out, seed + 1)), finish(out)
    return finish(out), None


def make_hand(pipe, sess, av: str, seed: int, steps: int) -> tuple[Image.Image, list[int]] | None:
    # Paint-over of the composition the pad needs: the pen tip at the lower left (it sits on the last letter),
    # the barrel behind the index finger and against the thumb, the sleeve leaving at the right edge.
    src = Image.open(os.path.join(ASSETS, av, "idle.webp")).convert("RGBA")
    e, c, cx = EYES[av], CHIN[av], CX[av]
    skin, sleeve = skin_of(src, av), OUTFIT[av][0]
    edge = tuple(int(v * 0.72) for v in skin)
    canvas = Image.new("RGB", (1024, 1024), (205, 205, 210))
    d = ImageDraw.Draw(canvas)
    _limb(d, [(700, 470), (1100, 560)], 190, sleeve)                              # forearm in the sleeve
    for pad, col in ((4, edge), (0, skin)):
        d.ellipse([470 - pad, 340 - pad, 730 + pad, 600 + pad], fill=col)          # back of the hand
        _capsule(d, (560, 560), (470, 640), 46 + pad, 40 + pad, col)               # middle finger, under the pen
    d.line([(250, 790), (760, 250)], fill=(25, 25, 30), width=24)                   # the pen
    for pad, col in ((4, edge), (0, skin)):
        _capsule(d, (600, 420), (440, 560), 44 + pad, 34 + pad, col)               # index finger, over the barrel
        _capsule(d, (520, 600), (430, 610), 40 + pad, 34 + pad, col)               # thumb, opposed
    canvas = canvas.filter(ImageFilter.GaussianBlur(3))
    mask = Image.new("L", (1024, 1024), 255)
    out = _run(pipe, PROMPT["pen"].format(cuff=CUFF[av]), NEG["pen"], canvas, mask, 0.72, CFG, steps, seed)
    return finish_hand(cut(out, sess))


def finish_hand(rgba: Image.Image) -> tuple[Image.Image, list[int]] | None:
    """Crop the cut-out hand, fade the sleeve at the right edge and find the pen tip in what is left.
    None when the cut-out is empty or mostly gone (the background remover kept nothing)."""
    bb = rgba.getchannel("A").point(lambda v: 255 if v > 24 else 0).getbbox()
    if not bb or (bb[2] - bb[0]) < 64 or (bb[3] - bb[1]) < 64:
        return None
    rgba = rgba.crop(bb)
    rgba.thumbnail((256, 256), Image.LANCZOS)
    w, h = rgba.size
    al = np.asarray(rgba.getchannel("A"), dtype=np.float32)
    # the sleeve fades out instead of ending in a hard cut at the crop edge; only the sleeve (lower right),
    # not the top of the pen that also reaches the right edge
    fade = np.clip((w - np.arange(w)) / (0.22 * w), 0, 1)[None, :]
    rows = np.clip((np.arange(h) - 0.3 * h) / (0.12 * h), 0, 1)[:, None]
    rgba.putalpha(Image.fromarray((al * (1 - rows * (1 - fade))).astype(np.uint8)))
    final = np.asarray(rgba.getchannel("A"))
    if (final > 128).mean() < 0.06:
        return None
    ys, xs = np.nonzero(final > 128)
    # the pen tip: the opaque point furthest down and to the left, in the sprite as it will be shown
    k = int(np.argmax(ys - xs))
    tip = [int(xs[k]), int(ys[k])]
    if not (0 <= tip[0] < w and 0 <= tip[1] < h):
        return None
    return rgba, tip


def save_exact(im: Image.Image, path: str) -> None:
    """Lossless WebP that keeps the colour under transparent pixels: the protected head stays identical."""
    im.save(path, lossless=True, quality=100, method=6, exact=True)


def sheet(row: list[Image.Image], path: str, cell: int = 256) -> None:
    s = Image.new("RGB", (cell * len(row), cell), (34, 34, 40))
    for i, im in enumerate(row):
        t = im.copy()
        t.thumbnail((cell, cell))
        bg = Image.new("RGBA", (cell, cell), (34, 34, 40, 255))
        bg.alpha_composite(t.convert("RGBA"), ((cell - t.width) // 2, (cell - t.height) // 2))
        s.paste(bg.convert("RGB"), (i * cell, 0))
    s.save(path, quality=80)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--assets", default="web/assets/ira")
    ap.add_argument("--out", default="out")
    ap.add_argument("--ids", default="ira")
    ap.add_argument("--n", type=int, default=2, help="seeds per strength (explain); write uses half")
    ap.add_argument("--steps", type=int, default=30)
    ap.add_argument("--only", default="explain,write,hand")
    ap.add_argument("--no-repair", action="store_true", help="skip the second pass on the explaining hand")
    ap.add_argument("--hand-seed", type=int, default=500, help="first pen-hand seed (another run: new hands)")
    ap.add_argument("--guides", action="store_true", help="only write the guides and masks (no GPU) to check them")
    ap.add_argument("--pick", default="", help="av:explain=i,write=j,hand=k;av2:... copy chosen candidates into the rig")
    a = ap.parse_args()
    global ASSETS
    ASSETS = a.assets
    if a.pick:
        for spec in a.pick.split(";"):
            av, rest = spec.split(":")
            choice = dict(x.split("=") for x in rest.split(","))
            dst = os.path.join(a.assets, av, "body", "v1")
            os.makedirs(dst, exist_ok=True)
            # a partial pick (say, only a new hand) keeps what the rig already has
            path = os.path.join(dst, "rig.json")
            rig = json.load(open(path)) if os.path.exists(path) else {}
            rig.update({"version": 1, "chin": CHIN[av]})
            rig.setdefault("poses", {})
            for pose in ("explain", "write"):
                if pose in choice:
                    im = Image.open(os.path.join(a.out, av, f"{pose}_{choice[pose]}.webp")).convert("RGBA")
                    assert im.size == (512, 512), (av, pose, im.size)
                    save_exact(im, os.path.join(dst, f"pose_{pose}.webp"))
                    rig["poses"][pose] = f"pose_{pose}.webp"
            if "hand" in choice:
                im = Image.open(os.path.join(a.out, av, f"hand_{choice['hand']}.webp")).convert("RGBA")
                meta = json.load(open(os.path.join(a.out, av, f"hand_{choice['hand']}.json")))
                tip = meta["tip"]
                assert 0 <= tip[0] < im.width and 0 <= tip[1] < im.height, (av, "hand tip outside the sprite", tip)
                save_exact(im, os.path.join(dst, "hand_pen.webp"))
                rig["hand"] = {"src": "hand_pen.webp", "size": list(im.size), "tip": tip}
            json.dump(rig, open(path, "w"), indent=1)
            print("rig", av, rig)
        return
    if a.guides:
        os.makedirs(a.out, exist_ok=True)
        for av in a.ids.split(","):
            src = Image.open(os.path.join(a.assets, av, "idle.webp")).convert("RGBA")
            row = [src]
            for pose in ("explain", "write"):
                m = pose_mask(av, pose, src)
                row += [Image.fromarray((m * 255).astype(np.uint8)).convert("RGBA"), guide(src, av, pose)]
            sheet(row, os.path.join(a.out, f"guides_{av}.jpg"))
        return
    from rembg import new_session

    pipe, sess = load_pipe(), new_session("isnet-general-use")
    only = set(a.only.split(","))
    seeds = [7 + 1000 * i for i in range(max(1, a.n))]
    for av in a.ids.split(","):
        os.makedirs(os.path.join(a.out, av), exist_ok=True)
        src = Image.open(os.path.join(a.assets, av, "idle.webp")).convert("RGBA")
        row = [src]
        for pose in ("explain", "write"):
            if pose not in only:
                continue
            if pose == "write" and av not in ARMS_TOP:
                # arms down, hands already below the frame: writing on the pad looks the same as resting, so the
                # body stays and only the pen hand moves
                print(av, "write skipped: arms already down", flush=True)
                continue
            k = 0
            for strength in STRENGTHS[pose]:
                for seed in (seeds if pose == "explain" else seeds[:max(1, len(seeds) // 2)]):
                    im, raw = make_pose(pipe, sess, av, src, pose, seed=seed, steps=a.steps, strength=strength,
                                        repair=not a.no_repair)
                    save_exact(im, os.path.join(a.out, av, f"{pose}_{k}.webp"))
                    if raw is not None:
                        save_exact(raw, os.path.join(a.out, av, f"{pose}_{k}_raw.webp"))
                        row.append(raw)
                    row.append(im)
                    print(av, pose, k, f"strength {strength} seed {seed}", flush=True)
                    k += 1
        if "hand" in only:
            for i in range(a.n):
                made = make_hand(pipe, sess, av, seed=a.hand_seed + 1000 * i, steps=a.steps)
                if made is None:
                    print(av, "hand", i, "rejected: the cut-out is empty", flush=True)
                    continue
                im, tip = made
                save_exact(im, os.path.join(a.out, av, f"hand_{i}.webp"))
                json.dump({"tip": tip}, open(os.path.join(a.out, av, f"hand_{i}.json"), "w"))
                mark = im.copy()
                ImageDraw.Draw(mark).ellipse([tip[0] - 5, tip[1] - 5, tip[0] + 5, tip[1] + 5], outline=(255, 40, 40, 255), width=2)
                row.append(mark)
                print(av, "hand", i, tip, flush=True)
        sheet(row, os.path.join(a.out, f"sheet_{av}.jpg"))


if __name__ == "__main__":
    main()
