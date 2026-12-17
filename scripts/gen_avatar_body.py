"""Body pose frames and a pen hand for each companion, made on a GPU with SDXL inpainting.

The companions are painted waist-up; several have crossed arms. To let them gesture and write, each
gets extra frames in which only the moving arm (and, for crossed arms, the band they cross) is repainted.
Everything else (head, neck, neckline, lapels, the shoulders, her hair) stays the original, pixel for pixel,
so the face rig keeps animating the head and the body does not change clothes when she moves:

  pose_explain.webp  a presenting hand beside the shoulder, palm up (offering an idea)
  pose_write.webp    crossed-arm companions: both arms down (the "rest" frame), hands below the frame on the pad
  hand_pen.webp      the hand that writes on the pad, with the pen tip position in rig.json

Crossed arms take two steps, so both poses share one torso:

    python scripts/gen_avatar_body.py --out /content/art/out --ids ira --only rest --n 4
    python scripts/gen_avatar_body.py --out /content/art/out --ids ira --only explain --base ira=out/ira/rest_1.webp \
        --tilts 72,76,80 --seeds 7 --strengths 0.78

Arms-down companions need only the second step, from their idle frame (they get no write frame: their hands
are already below it). Also:

    python scripts/gen_avatar_body.py ... --guides                        (guides and masks only, no GPU)
    python scripts/gen_avatar_body.py ... --pick ira:explain=1,write=rest_1,hand=2   (copies the chosen set, merges rig.json)

Each explain candidate also gets a second pass on the hand alone, at four times the resolution
(explain_<k>_raw.webp is the frame before it); explain_<k>.json records strength, seed, tilt and base. Needs a
CUDA GPU (a T4 is enough: ~40 s an image), diffusers, rembg, scipy. Directions from Astra's art reviews.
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
    "zara": "warm ivory button front blouse with open collar and fitted cuffs, tucked into black jeans",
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
# Jackets close to her skin tone (Aria's camel) are painted darker in the guide, with a band of the top
# showing at the cuff: in the jacket's own mid-tone the model read the forearm as bare skin (three of four
# v5 frames came back with a bare forearm or a bracelet).
GUIDE_SLEEVE = {"aria": (128, 90, 60), "maya": (140, 96, 58)}
CUFF_BAND = {"aria", "maya"}
# Crossed arms: the y where they begin (512 frame). Below it the band is repainted; above it the
# original clothing stays. Companions not listed have their arms down. A crossed-arm companion first gets a
# "rest" frame (both arms hanging, shoulders untouched); the explain frame is then made from that rest frame
# (--base), so both poses share one torso.
ARMS_TOP = {"ira": 350, "zara": 340, "tara": 330}
# Where the crossed arms end, when what is below them must stay (Zara's blouse is tucked into black jeans; carried
# down, the blouse replaced them). Not listed: the arms run into the bottom fade.
ARMS_BOTTOM = {"zara": (460, 448)}  # (image left, image right): her left sleeve and cuff reach y=457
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
    "explain": ("Front view of woman presenting, right hand on image left, empty gently cupped palm facing ceiling, "
                "relaxed fingers together extending left slightly upward, bent elbow, long sleeve to wrist, other arm "
                "down, {look}, soft stylized 3D portrait, charcoal background"),
    "rest": ("Front view of woman standing relaxed, both arms hanging straight down at her sides, long sleeves, "
             "hands below frame, {look}, soft stylized 3D portrait, charcoal background"),
    "write": ("woman reaching diagonally down on image right, bent elbow, long sleeve exits bottom edge, hand below "
              "frame, other arm relaxed, {look}, stylized 3D portrait, soft studio light, dark gray background"),
    "repair": ("One right hand offering, palm facing ceiling, top surface visible at a shallow angle, four relaxed "
               "fingers close together extending left slightly upward, thumb raised behind index, soft wrist bend, "
               "{cuff}, soft stylized 3D, charcoal background"),
    "pen": ("close up of one hand holding a slim black pen in a tripod grip, index finger curved over barrel, thumb "
            "opposed, middle finger supporting, nib pointing lower left, {cuff} entering from right, stylized 3D "
            "render, soft studio light, gray background"),
}
NEG = {
    "explain": ("waving, high five, stop gesture, palm facing camera, upright fingers, splayed fingers, pointing index, "
                "extra fingers, missing fingers, fused fingers, crossed arms, extra arms, extra hands, bare forearm, "
                "bare arm, short sleeves, bracelet, objects, cup, tray, chest pockets, epaulets, brass buttons, text"),
    "rest": ("crossed arms, folded arms, raised hand, visible hands, extra arms, chest pockets, pocket flaps, "
             "epaulets, brass buttons, gold buttons, belt bag, objects, haze, blur, text, watermark"),
    "write": ("crossed arms, extra arms, visible hands, raised hand, pen, paper, book, desk, gloves, sweater, chunky "
              "knit, haze, blur, text, watermark"),
    "pen": ("extra hands, extra fingers, fused fingers, missing fingers, floating pen, bent pen, second pen, pencil, "
            "paper, text, watermark, blur"),
}
NEG["repair"] = NEG["explain"]
# (strength, guidance) per pass: low enough that the guide's composition and colours hold.
STRENGTHS = {"explain": (0.70, 0.78), "rest": (0.70, 0.76), "write": (0.70, 0.76)}
CFG = 5.75
REPAIR = {"strength": 0.48, "cfg": 5.5, "steps": 26}  # Astra: 0.42-0.50 keeps the gesture, fixes the fingers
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


# Companions whose source frame is an uncrossed rest frame (--base): from there on they are arms-down.
UNCROSSED: set[str] = set()


def crossed(av: str) -> bool:
    return av in ARMS_TOP and av not in UNCROSSED


# The presenting hand: how far it leans from vertical toward image left. At 35 degrees it read as a wave; Astra's
# v3 review: 72-80, a shallow palm-up offering with the fingers extending left and a little up.
HAND_TILT = math.radians(76)
HAND_MARGIN = 26  # px kept clear between the fingertips and the left edge of the frame


def set_tilt(deg: float) -> None:
    global HAND_TILT
    HAND_TILT = math.radians(deg)


def _hand_axes() -> tuple[np.ndarray, np.ndarray]:
    """u: wrist to fingertips (out to image left, a little up); v: across the hand toward the thumb (up)."""
    u = np.array([-math.sin(HAND_TILT), -math.cos(HAND_TILT)])
    v = np.array([math.cos(HAND_TILT), -math.sin(HAND_TILT)])
    return u, v


def _hand_only(av: str, wrist, elbow) -> np.ndarray:
    """Coverage (0..1) of the presenting hand alone, drawn at this wrist."""
    im = Image.new("L", (512, 512), 0)
    fa = np.asarray(wrist, dtype=np.float64) - np.asarray(elbow, dtype=np.float64)
    fa = fa / (np.linalg.norm(fa) or 1)
    _presenting_hand(ImageDraw.Draw(im), wrist, EYES[av], 255, fa)
    return np.asarray(im, dtype=np.float32) / 255.0


def explain_arm(av: str) -> tuple[tuple[float, float], tuple[float, float]]:
    """(wrist, elbow) of the presenting arm. The wrist moves right if the fingertips would come closer than
    HAND_MARGIN to the frame's left edge."""
    if av in EXPLAIN_ARM:
        wrist, elbow = EXPLAIN_ARM[av]
    else:
        e, c, cx, _, _ = _frame(av)
        wrist, elbow = (cx - 2.6 * e, c + 2.3 * e), (cx - 2.1 * e, c + 3.7 * e)
    cols = np.nonzero(_hand_only(av, wrist, elbow).max(axis=0) > 0.3)[0]
    if len(cols) and cols.min() < HAND_MARGIN:
        wrist = (wrist[0] + HAND_MARGIN - float(cols.min()), wrist[1])
    return wrist, elbow


def write_elbow(av: str) -> tuple[float, float]:
    if av in WRITE_ELBOW:
        return WRITE_ELBOW[av]
    e, c, cx, _, _ = _frame(av)
    return cx + 2.0 * e, c + 2.9 * e


def hand_cov(av: str) -> np.ndarray:
    wrist, elbow = explain_arm(av)
    return _hand_only(av, wrist, elbow)


def hand_centre(av: str) -> tuple[float, float]:
    ys, xs = np.nonzero(hand_cov(av) > 0.3)
    return float(xs.mean()), float(ys.mean())


def hand_zone(av: str) -> np.ndarray:
    """Around the presenting hand (0..1, 512 px): the hand is in front of her hair there."""
    return _soft(_grow(hand_cov(av), 10), 3.0)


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


def _presenting_hand(d: ImageDraw.ImageDraw, wrist, e: float, skin, forearm) -> None:
    """An open right hand offering, palm up, seen from the front: the palm foreshortened to a narrow shape, the
    fingers close together extending to image left and a little up, the thumb raised behind the index finger.
    The wrist and cuff follow the forearm; the palm and fingers follow the hand. Proportions from Astra's v3
    review: palm 0.76e long and ~0.5e wide as projected, wrist 0.38e, fingers ~0.14e thick fanned over 10
    degrees, thumb joints +38 / +14 degrees. `skin` is an RGB tuple, or one grey value for a coverage mask."""
    u, v = _hand_axes()
    w = np.array(wrist, dtype=np.float64)
    fa = np.asarray(forearm, dtype=np.float64)

    def tone(k: float, add: float = 0.0):
        if isinstance(skin, int):
            return skin
        return tuple(int(min(255, c * k + add)) for c in skin)

    edge, under, lite = tone(0.66), tone(0.80), tone(1.07, 6)
    knuckle = w + 0.76 * e * u

    def rot(vec, deg):  # positive turns toward v (up, the thumb side), negative toward the little finger
        a = math.radians(deg)
        return np.array([vec[0] * math.cos(a) - vec[1] * math.sin(a), vec[0] * math.sin(a) + vec[1] * math.cos(a)])

    # little, ring, middle, index (bottom to top): elevations of about 7, 11, 14, 17 degrees at 76 degrees of tilt
    fingers = [(-0.18, 1.10, -7), (-0.06, 1.31, -3), (0.06, 1.38, 0), (0.18, 1.27, 3)]
    palm = [w - 0.19 * e * v, w + 0.19 * e * v, knuckle + 0.25 * e * v, knuckle - 0.25 * e * v]
    out = 1.6
    c0 = (w + knuckle) / 2
    for pad, col in ((out, edge), (0.0, tone(1.0))):
        _capsule(d, tuple(w - 0.3 * e * fa), tuple(w + 0.06 * e * u), 0.19 * e + pad, 0.19 * e + pad, col)
        d.polygon([tuple(p + (p - c0) / (np.linalg.norm(p - c0) or 1) * pad) for p in palm], fill=col)
    # the underside along the little-finger edge in shade; the thumb mound catching the light
    d.polygon([tuple(w - 0.19 * e * v), tuple(knuckle - 0.25 * e * v), tuple(knuckle - 0.13 * e * v),
               tuple(w - 0.07 * e * v)], fill=under)
    m0 = w + 0.3 * e * u + 0.08 * e * v
    d.ellipse([m0[0] - 0.14 * e, m0[1] - 0.08 * e, m0[0] + 0.14 * e, m0[1] + 0.08 * e], fill=lite)
    # the thumb, raised behind the index finger (drawn before the fingers so the index overlaps it)
    t0 = w + 0.18 * e * u + 0.13 * e * v
    tm = t0 + rot(u, 38) * 0.28 * e
    t1 = tm + rot(u, 14) * 0.23 * e
    for pad, col in ((out, edge), (0.0, tone(1.0))):
        _capsule(d, tuple(t0), tuple(tm), 0.095 * e + pad, 0.08 * e + pad, col)
        _capsule(d, tuple(tm), tuple(t1), 0.08 * e + pad, 0.065 * e + pad, col)
    # each finger outlined in turn, little finger first, so the one above overlaps the one below
    for off, reach, deg in fingers:
        base = knuckle + off * e * v - 0.10 * e * u
        bend = rot(u, deg)
        mid = base + bend * 0.5 * (reach - 0.66) * e
        tip = mid + rot(bend, 3) * 0.5 * (reach - 0.66) * e  # a gentle common upward curl
        for pad, col in ((out, edge), (0.0, tone(1.0))):
            _capsule(d, tuple(base), tuple(mid), 0.075 * e + pad, 0.068 * e + pad, col)
            _capsule(d, tuple(mid), tuple(tip), 0.068 * e + pad, 0.06 * e + pad, col)
        d.ellipse([tip[0] - 0.025 * e, tip[1] - 0.025 * e, tip[0] + 0.025 * e, tip[1] + 0.025 * e], fill=lite)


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
    if pose == "rest":  # both forearms hang down from where they crossed
        top = ARMS_TOP[av] - 0.3 * e
        _limb(d, [(cx - w + 0.2 * arm, top), (cx - w - 0.05 * arm, 540)], arm * 0.95, jacket)
        _limb(d, [(cx + w - 0.2 * arm, top), (cx + w + 0.05 * arm, 540)], arm * 0.95, jacket)
    elif pose == "explain":
        wrist, elbow = explain_arm(av)
        fa = np.asarray(wrist, dtype=np.float64) - np.asarray(elbow, dtype=np.float64)
        fa = fa / (np.linalg.norm(fa) or 1)
        across = np.array([-fa[1], fa[0]])
        cuff = tuple(np.asarray(wrist) - 0.16 * e * fa)  # the sleeve follows the forearm, not the hand
        sleeve = GUIDE_SLEEVE.get(av, jacket)
        if crossed(av):
            sh = (cx - w + 0.45 * arm, y_sh + 0.5 * arm)
            top = ARMS_TOP[av] - 0.3 * e  # the other forearm now hangs down from where it crossed
            _limb(d, [(cx + w - 0.2 * arm, top), (cx + w + 0.05 * arm, 540)], arm * 0.95, jacket)
            _limb(d, [sh, elbow], arm, sleeve)
            _limb(d, [elbow, cuff], arm * 0.86, sleeve)
        else:  # her upper arm already hangs where it should: the forearm rises from the elbow
            _limb(d, [(elbow[0] + 0.1 * arm, elbow[1] + 0.25 * arm), elbow, cuff], arm * 0.86, sleeve)
        d.line([tuple(np.asarray(cuff) - across * 0.3 * e), tuple(np.asarray(cuff) + across * 0.3 * e)],
               fill=tuple(int(x * 0.8) for x in sleeve), width=max(2, int(0.1 * e)))  # the cuff's edge
        if av in CUFF_BAND:  # a band of her top at the cuff, between the sleeve and the hand
            band = tuple(np.asarray(cuff) - 0.24 * e * fa)  # where the hand's heel ends over the sleeve
            d.line([tuple(np.asarray(band) - across * 0.27 * e), tuple(np.asarray(band) + across * 0.27 * e)],
                   fill=tuple(OUTFIT[av][1]), width=max(3, int(0.18 * e)))
        _presenting_hand(ImageDraw.Draw(hand), wrist, e, skin, fa)
    else:
        elbow = write_elbow(av)
        sh = (cx + w - 0.45 * arm, y_sh + 0.5 * arm)
        if crossed(av):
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


def _band(av: str) -> tuple[np.ndarray, int, tuple[int, int]]:
    """The crossed-arms band: (mask, top y, (bottom y on image left, bottom y on image right))."""
    yy, xx = np.mgrid[0:512, 0:512]
    top = ARMS_TOP[av]
    lb, rb = ARMS_BOTTOM.get(av, (512, 512))
    bottom = np.where(xx < CX[av], lb, rb)
    return ((yy >= top) & (yy < bottom)).astype(np.float32), top, (lb, rb)


def pose_mask(av: str, pose: str, src: Image.Image) -> np.ndarray:
    """Where the body is repainted (0..1, 512 px): the new arm and hand grown by 14 px, where the moving arm
    used to hang, and for crossed arms the band they crossed. Never the neckline, her hair or (rest) her
    shoulders."""
    e, c, cx, w, y_sh = _frame(av)
    _, cov, hcov = arm_layer(av, pose, src)
    yy, xx = np.mgrid[0:512, 0:512].astype(np.float32)
    m = _grow(cov, 14)
    if pose != "rest":
        # Crossed arms: the side the moving arm hung in, from a little below the shoulder cap (Astra: the
        # shoulder moved inward 29 px when it was repainted). Arms down: her upper arm already hangs where it
        # should, so only below the elbow, where the forearm hung; the jacket under her hair stays the original's.
        elbow_y = (explain_arm(av)[1] if pose == "explain" else write_elbow(av))[1]
        top = y_sh + 30 if crossed(av) else elbow_y - 0.25 * e
        side = (xx < cx - 0.75 * w) if pose == "explain" else (xx > cx + 0.75 * w)
        m = np.maximum(m, (side & (yy > top)).astype(np.float32))
    if crossed(av):
        m = np.maximum(m, _band(av)[0])
    # the left edge stays out of the repaint, except where the hand reaches (it was clipped there)
    m[:, :36] *= _grow(hcov, 12)[:, :36]
    m = _soft(m, 3.5)
    return m * (1 - neck_mask(av)) * (1 - kept_hair(src, av, pose))


def guide(src: Image.Image, av: str, pose: str) -> Image.Image:
    """The original, with the masked part painted over in the new pose: below where crossed arms began, her
    clothing carried straight down from the row above them; the new arms and hand on top. Outside the mask
    it is the original, so the model sees her real clothes around what it paints."""
    im = np.asarray(flat(src), dtype=np.float32).copy()
    orig = im.copy()
    alpha = np.asarray(src.getchannel("A"), dtype=np.float32) / 255.0
    m = pose_mask(av, pose, src)
    e, c, cx, w, y_sh = _frame(av)
    bg = np.array(BG, dtype=np.float32)
    if crossed(av):
        _, y0, (lb, rb) = _band(av)
        row = im[y0 - 6].copy()
        row[hair_mask(src, av)[y0 - 6] > 0.3] = OUTFIT[av][0]  # hair at that row does not run on down
        inside = alpha[y0 - 6] > 0.5
        ylo = min(lb, rb)
        im[y0:ylo] = np.where(inside[None, :, None], row[None, :, :], bg)
        # where the old arm reached lower on one side (Zara's left cuff), what lies just below it (her jeans)
        for cols, yb in ((np.arange(512) < cx, lb), (np.arange(512) >= cx, rb)):
            if ylo < yb < 511:
                below = np.where((alpha[yb + 1] > 0.5)[:, None], orig[yb + 1], bg)
                im[ylo:yb, cols] = below[cols][None, :, :]
    elif pose != "rest":  # arms down: where the moving arm hung is her jacket's side, then background
        jacket = np.array(OUTFIT[av][0], dtype=np.float32)
        yy, xx = np.mgrid[0:512, 0:512]
        side = (xx < cx - 0.75 * w) if pose == "explain" else (xx > cx + 0.75 * w)
        zone = side & (yy > y_sh) & (m > 0.5)
        im[zone & (alpha > 0.5)] = jacket
        im[zone & (alpha <= 0.5)] = bg
    # texture in the repainted area so the model paints fabric instead of keeping flat colour
    rng = np.random.default_rng(3)
    im = im + rng.normal(0, 7, im.shape[:2])[..., None] * (m[..., None] > 0.2)
    body = Image.fromarray(im.clip(0, 255).astype(np.uint8)).filter(ImageFilter.GaussianBlur(1.2))
    layer, _, _ = arm_layer(av, pose, src)
    body = body.convert("RGBA")
    body.alpha_composite(layer)
    out = np.asarray(body.convert("RGB"), dtype=np.float32)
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
    """Her hair that stays the original's: all of it, less where the presenting arm goes. The forearm passes in
    front of her hair too (Aria's falls across its path: kept, it left a gap between the hand and the elbow,
    and the model painted a floating hand)."""
    h = hair_mask(src, av)
    if pose != "explain":
        return h
    _, cov, _ = arm_layer(av, "explain", src)
    return h * (1 - np.maximum(hand_zone(av), _soft(_grow(cov, 6), 2.0)))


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
    robust median and spread (the spread ratio held to 0.8..1.25), blended in at `amount`. The change fades in
    with the mask and with how surely a pixel is that garment, so there is no edge where it starts (a hard
    switch left a seam across her shirt where the crossed arms began). Skin, hair and transparent pixels are
    left alone."""
    e, c, cx, _, _ = _frame(av)
    a = np.asarray(gen.convert("RGBA"), dtype=np.float32)
    s = np.asarray(src.convert("RGBA"), dtype=np.float32)
    la, ls = _srgb_to_lab(a[..., :3]), _srgb_to_lab(s[..., :3])
    skin = _srgb_to_lab(np.array(skin_of(src, av), dtype=np.float32))
    anchors = [_srgb_to_lab(np.array(x, dtype=np.float32)) for x in dict.fromkeys(OUTFIT[av])]
    hair = hair_mask(src, av)
    yy = np.mgrid[0:512, 0:512][0]

    def classes(lab, ok):
        ok = ok & (np.linalg.norm(lab - skin, axis=-1) > 18)
        dist = np.stack([np.linalg.norm(lab - an, axis=-1) for an in anchors], -1)
        return [ok & (dist.argmin(-1) == i) & (dist.min(-1) < 45) for i in range(len(anchors))]

    def weights(lab, alpha):  # soft membership per garment, 0..1
        dist = np.stack([np.linalg.norm(lab - an, axis=-1) for an in anchors], -1)
        near = np.clip((55 - dist) / 20, 0, 1) * (dist <= dist.min(-1, keepdims=True) + 6)
        near = near / np.maximum(near.sum(-1, keepdims=True), 1)
        not_skin = np.clip((np.linalg.norm(lab - skin, axis=-1) - 12) / 12, 0, 1)
        return near * (not_skin * np.clip((alpha - 100) / 100, 0, 1) * (1 - hair))[..., None]

    ref = classes(ls, (s[..., 3] > 150) & (hair < 0.1) & (yy > c + 0.5 * e))
    tgt = classes(la, (a[..., 3] > 150) & (m > 0.5) & (hair < 0.1))
    wts = weights(la, a[..., 3]) * np.clip(m, 0, 1)[..., None] * amount
    out = la.copy()
    for i, (r, t) in enumerate(zip(ref, tgt)):
        if r.sum() < 200 or t.sum() < 200:
            continue
        mr, mt = np.median(ls[r], 0), np.median(la[t], 0)
        sr = np.percentile(ls[r], 84, 0) - np.percentile(ls[r], 16, 0) + 1e-3
        st = np.percentile(la[t], 84, 0) - np.percentile(la[t], 16, 0) + 1e-3
        k = np.clip(sr / st, 0.8, 1.25)
        out = out + wts[..., i:i + 1] * (((la - mt) * k + mr) - la)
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


def polish(gen: Image.Image, m: np.ndarray, max_hole: int = 40) -> Image.Image:
    """Clean the background remover's cut-out where it is repainted. Tiny holes inside the body are filled,
    their colour taken from the opaque pixels around them first (filled as they were, they came back black,
    red and grey); larger openings are real space between fingers, thumb and body and stay open. Edge pixels
    take their colour from the opaque pixels next to them instead of the pale halo around the cut."""
    from scipy import ndimage

    a = np.asarray(gen.convert("RGBA"), dtype=np.float32).copy()
    al = a[..., 3]
    region = m > 0.05
    solid = al > 128
    holes = ndimage.binary_fill_holes(solid) & ~solid & region
    lab, n = ndimage.label(holes)
    if n:
        sizes = ndimage.sum(holes, lab, range(1, n + 1))
        holes = np.isin(lab, [i + 1 for i, z in enumerate(sizes) if z <= max_hole])
    op = (al > 245).astype(np.float32)
    for size in (5, 9, 15):  # widen until every hole pixel has opaque neighbours
        w = ndimage.uniform_filter(op, size)
        todo = holes & (w > 0.02)
        for ch in range(3):
            mean = ndimage.uniform_filter(a[..., ch] * op, size) / np.maximum(w, 1e-6)
            a[..., ch] = np.where(todo, mean, a[..., ch])
        al[todo] = 255.0
        holes &= ~todo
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


def repair_hand(pipe, av: str, big: Image.Image, seed: int, hcov: np.ndarray) -> Image.Image:
    """Inpaint the hand and wrist again on a 176 px crop of the frame, enlarged to 1024, then put it back. Only
    the hand's own outline grown by 8 px is repainted (a broad ellipse let the pass change her shoulder and
    hair)."""
    hx, hy = hand_centre(av)
    s = 2  # the 1024 render
    half = 88 * s
    x0 = int(np.clip(hx * s - half, 0, 1024 - 2 * half))
    y0 = int(np.clip(hy * s - half, 0, 1024 - 2 * half))
    crop = big.crop((x0, y0, x0 + 2 * half, y0 + 2 * half)).resize((1024, 1024), Image.LANCZOS)
    m512 = Image.fromarray((np.clip(_grow(hcov, 8), 0, 1) * 255).astype(np.uint8))
    mask = (m512.resize((1024, 1024), Image.LANCZOS).crop((x0, y0, x0 + 2 * half, y0 + 2 * half))
            .resize((1024, 1024), Image.LANCZOS).filter(ImageFilter.GaussianBlur(10)))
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
        _, _, hcov = arm_layer(av, pose, src)
        return finish(repair_hand(pipe, av, out, seed + 1, hcov)), finish(out)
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


def _floats(text: str) -> list[float]:
    return [float(x) for x in text.split(",") if x.strip()]


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--assets", default="web/assets/ira")
    ap.add_argument("--out", default="out")
    ap.add_argument("--ids", default="ira")
    ap.add_argument("--n", type=int, default=2, help="seeds per strength (explain); rest and write use half")
    ap.add_argument("--seeds", default="", help="explicit seeds, comma separated (overrides --n)")
    ap.add_argument("--strengths", default="", help="explain strengths, comma separated (default 0.70,0.78)")
    ap.add_argument("--tilts", default="76", help="presenting-hand tilts from vertical, degrees, comma separated")
    ap.add_argument("--steps", type=int, default=30)
    ap.add_argument("--only", default="rest,explain,hand")
    ap.add_argument("--base", default="", help="av=path,...: an approved rest frame to make the explain frame from")
    ap.add_argument("--no-repair", action="store_true", help="skip the second pass on the explaining hand")
    ap.add_argument("--hand-seed", type=int, default=500, help="first pen-hand seed (another run: new hands)")
    ap.add_argument("--guides", action="store_true", help="only write the guides and masks (no GPU) to check them")
    ap.add_argument("--pick", default="",
                    help="av:explain=i,write=j,hand=k;av2:... copy chosen candidates into the rig "
                         "(a value that is not a number is a file name in the output folder, e.g. write=rest_0)")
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
                    name = f"{pose}_{choice[pose]}" if choice[pose].isdigit() else choice[pose]
                    im = Image.open(os.path.join(a.out, av, f"{name}.webp")).convert("RGBA")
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
    bases = dict(x.split("=", 1) for x in a.base.split(",") if x.strip())
    UNCROSSED.update(bases)

    def source(av: str) -> Image.Image:
        return Image.open(bases.get(av) or os.path.join(a.assets, av, "idle.webp")).convert("RGBA")

    tilts = _floats(a.tilts) or [76.0]
    if a.guides:
        os.makedirs(a.out, exist_ok=True)
        for av in a.ids.split(","):
            src = source(av)
            row = [src]
            for pose in ("rest", "explain") if crossed(av) else ("explain",):
                for t in (tilts if pose == "explain" else [tilts[0]]):
                    set_tilt(t)
                    m = pose_mask(av, pose, src)
                    row += [Image.fromarray((m * 255).astype(np.uint8)).convert("RGBA"), guide(src, av, pose)]
            sheet(row, os.path.join(a.out, f"guides_{av}.jpg"))
        return
    from rembg import new_session

    pipe, sess = load_pipe(), new_session("isnet-general-use")
    only = set(a.only.split(","))
    seeds = [int(x) for x in a.seeds.split(",") if x.strip()] or [7 + 1000 * i for i in range(max(1, a.n))]
    for av in a.ids.split(","):
        os.makedirs(os.path.join(a.out, av), exist_ok=True)
        src = source(av)
        row = [src]
        for pose in ("rest", "explain", "write"):
            if pose not in only:
                continue
            if pose == "rest" and not crossed(av):
                continue  # only crossed arms need an uncrossed body first
            if pose == "write" and not crossed(av):
                # arms down, hands already below the frame: writing on the pad looks the same as resting, so the
                # body stays and only the pen hand moves
                print(av, "write skipped: arms already down", flush=True)
                continue
            strengths = (_floats(a.strengths) or STRENGTHS[pose]) if pose == "explain" else STRENGTHS[pose]
            k = 0
            for t in (tilts if pose == "explain" else [tilts[0]]):
                set_tilt(t)
                for strength in strengths:
                    for seed in (seeds if pose == "explain" else seeds[:max(1, len(seeds) // 2)]):
                        im, raw = make_pose(pipe, sess, av, src, pose, seed=seed, steps=a.steps, strength=strength,
                                            repair=not a.no_repair)
                        save_exact(im, os.path.join(a.out, av, f"{pose}_{k}.webp"))
                        meta = {"pose": pose, "strength": strength, "seed": seed, "tilt": t,
                                "base": bases.get(av, "idle")}
                        json.dump(meta, open(os.path.join(a.out, av, f"{pose}_{k}.json"), "w"))
                        if raw is not None:
                            save_exact(raw, os.path.join(a.out, av, f"{pose}_{k}_raw.webp"))
                            row.append(raw)
                        row.append(im)
                        print(av, pose, k, f"strength {strength} seed {seed} tilt {t:g}", flush=True)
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
