"""Build a new Ira companion from one portrait: every frame the face rig needs, plus its FACE numbers.

The five companions maya, zara, meera, elena and tara were made with this pipeline (on a Colab T4, about
8 s each once the models are loaded). From one screenshot of a stylised portrait it makes:

1. idle: the portrait scaled and placed in the 512 frame (eyes at a chosen spot and spacing, like the
   other companions). If the portrait smiles with an open mouth, idle closes the lips, because the rig
   parts the lips along a seam and needs them closed at rest.
2. warm, focused, think, excited, blink, talk and the six 2D-fallback mouth shapes: LivePortrait
   expression edits of idle. Each edit is kept only where it differs from LivePortrait's own neutral
   re-render of idle (grown a little and feathered); every other pixel is idle's, so hair, body and
   outline are byte-identical across frames and blending moods never makes them shimmer.
3. One alpha for all frames: BiRefNet (through rembg) on idle. Where the figure runs into the
   screenshot's edge, or ends in a flat cut inside it (white space under crossed arms), the alpha fades
   out instead of stopping hard. Edge colours come from pymatting's foreground estimate.
4. FACE numbers for web/js/ira_avatar.js from LivePortrait's 203-point landmarks: iris centres are
   points 197/198, the lip seam corners and centre are means of (48, 84), (90, 102) and (96, 66), the
   brows means of (151, 150, 160) and (170, 180), chin = lowest landmark - seam centre - 1. On the five
   older companions these land within 2 px of their hand-measured eyes and seam.

LivePortrait's eyebrow slider knits the brows when negative, which reads as worry, so "focused" moves
the two brow keypoints down directly (CUSTOM below). Needs a CUDA GPU, a LivePortrait checkout with its
weights (KwaiVGI/LivePortrait: insightface/* and liveportrait/*), rembg[gpu], pymatting and onnx:

    LIVEPORTRAIT=/content/LivePortrait python scripts/ira_companion_build.py SHOT.png maya \\
        --trim 4,2,4,2 --eye-d 57 --eye-mid 256,150 --out web/assets/ira

It prints the FACE entry and the mouth-patch position (DEFAULT_PATCHES, assets/ira/visemes.json).
The settings used for the shipped five are in PLAN. The pipeline ran as notebook cells; this file is
those cells gathered into one script. The flat-bottom fade and the short top fade were added while
building elena and tara, so a re-run can fade maya's, zara's and meera's lowest rows a little differently.
"""
import argparse
import contextlib
import io
import json
import os
import sys

import numpy as np
from PIL import Image
from scipy import ndimage as ndi

# Framing used for the shipped companions: screenshot chrome to trim (l, t, r, b), eye spacing and eye
# midpoint in the 512 frame, edge-fade length, and any recipe changes.
PLAN = {
    "maya": dict(trim=(4, 2, 4, 2), eye_d=57, eye_mid=(256, 150), fade=26),
    "zara": dict(trim=(2, 2, 2, 10), eye_d=60, eye_mid=(256, 160), fade=26),
    "meera": dict(trim=(2, 2, 2, 58), eye_d=70, eye_mid=(256, 198), fade=60),  # bust: closer, long soft fade
    "elena": dict(trim=(3, 3, 3, 3), eye_d=60, eye_mid=(256, 160), fade=48),
    "tara": dict(trim=(2, 2, 2, 2), eye_d=60, eye_mid=(256, 150), fade=40, blink_eye=0.08),  # low-res lids smear fully shut
}
SCALE = 2.3  # LivePortrait crop scale

# LivePortrait settings per frame; se = idle's eye-open ratio. Head pose never changes.
RECIPES = {
    "warm": lambda se: dict(smile=0.75, eye=se * 0.92),
    "focused": lambda se: dict(custom=dict(b1=-22, b2=-22, knit=4), eye=se * 0.85),
    "think": lambda se: dict(eyebrow=12, eyeball_direction_x=14, eyeball_direction_y=16, lip_variation_one=-9, lip_variation_zero=0.04),
    "excited": lambda se: dict(smile=1.05, eyebrow=16, lip=0.32, eye=min(se * 1.12, 0.8)),
    "blink": lambda se: dict(eye=0.0),
    "talk": lambda se: dict(lip=0.3),
    "m_aa": lambda se: dict(lip=0.55),
    "m_mid": lambda se: dict(lip=0.28),
    "m_ee": lambda se: dict(lip=0.14, lip_variation_two=12),
    "m_oo": lambda se: dict(lip=0.35, lip_variation_zero=0.06, lip_variation_one=-16, smile=-0.25),
    "m_fv": lambda se: dict(lip=0.1, lip_variation_two=4),
}
ZERO = dict(input_head_pitch_variation=0.0, input_head_yaw_variation=0.0, input_head_roll_variation=0.0, mov_x=0.0,
            mov_y=0.0, mov_z=1.0, lip_variation_zero=0.0, lip_variation_one=0.0, lip_variation_two=0.0,
            lip_variation_three=0.0, smile=0.0, wink=0.0, eyebrow=0.0, eyeball_direction_x=0.0, eyeball_direction_y=0.0)
ORDER = ["input_head_pitch_variation", "input_head_yaw_variation", "input_head_roll_variation", "mov_x", "mov_y", "mov_z",
         "lip_variation_zero", "lip_variation_one", "lip_variation_two", "lip_variation_three", "smile", "wink",
         "eyebrow", "eyeball_direction_x", "eyeball_direction_y"]


class Rig:
    """LivePortrait's image-retargeting pipeline, with a hook for direct brow keypoint moves."""

    def __init__(self, root):
        import types
        import importlib.util

        if importlib.util.find_spec("gradio") is None:  # only gr.Error / gr.Info are used on this path
            sys.modules["gradio"] = types.SimpleNamespace(Error=Exception, Info=lambda *a, **k: None, Warning=lambda *a, **k: None)
        sys.path.insert(0, root)
        cwd = os.getcwd()
        os.chdir(root)
        from src.gradio_pipeline import GradioPipeline
        from src.config.crop_config import CropConfig
        from src.config.argument_config import ArgumentConfig
        from src.config.inference_config import InferenceConfig
        import src.gradio_pipeline as g, src.utils.cropper as c, src.live_portrait_wrapper as w

        for m in (g, c, w):
            m.log = lambda *a, **k: None
        pf = lambda C, kw: C(**{k: v for k, v in kw.items() if hasattr(C, k)})
        args = ArgumentConfig()
        self.gp = GradioPipeline(inference_cfg=pf(InferenceConfig, args.__dict__), crop_cfg=pf(CropConfig, args.__dict__), args=args)
        os.chdir(cwd)
        self.custom = {}
        orig = self.gp.update_delta_new_eyebrow

        def brow(eyebrow, delta, **kw):
            c = self.custom
            if not c:
                return orig(eyebrow, delta, **kw)
            delta[0, 1, 1] += c.get("b1", 0) * 0.001  # brow keypoint 1, + lifts
            delta[0, 2, 1] -= c.get("b2", 0) * 0.001  # brow keypoint 2, + lifts
            delta[0, 1, 0] -= c.get("knit", 0) * 0.001
            delta[0, 2, 0] += c.get("knit", 0) * 0.001
            return delta

        self.gp.update_delta_new_eyebrow = brow
        self.neutral = {}

    def ratios(self, path):
        return self.gp.init_retargeting_image(SCALE, 0.0, 0.0, path)

    def raw(self, path, eye=None, lip=None, custom=None, **kw):
        se, sl = self.ratios(path)
        a = dict(ZERO, **kw)
        if custom:
            a["eyebrow"] = 1.0
        self.custom = custom or {}
        try:
            with contextlib.redirect_stdout(io.StringIO()):  # it prints a tensor on every lip edit
                _, full = self.gp.execute_image_retargeting(se if eye is None else eye, sl if lip is None else lip,
                                                            *[a[k] for k in ORDER], path, SCALE)
        finally:
            self.custom = {}
        return np.asarray(full).astype(np.float32)

    def edit(self, path, base, thr=10.0, grow=3, soft=2.2, **kw):
        """The edit, kept only where it differs from the neutral re-render: the rest stays `base`."""
        if path not in self.neutral:
            self.neutral[path] = self.raw(path)
        e = self.raw(path, **kw)
        d = np.abs(e - self.neutral[path]).max(axis=2) > thr
        d = ndi.binary_opening(d, iterations=1)
        d = ndi.binary_dilation(ndi.binary_closing(d, iterations=3), iterations=grow)
        m = np.clip(ndi.gaussian_filter(d.astype(np.float32), soft) * 1.4, 0, 1)[..., None]
        return base * (1 - m) + e * m

    def landmarks(self, path):
        img = np.asarray(Image.open(path).convert("RGB"))
        # lmk_crop is already in image space (203 points)
        return np.asarray(self.gp.cropper.crop_source_image(img, self.gp.cropper.crop_cfg)["lmk_crop"], np.float64)


def place(rig, src, trim, eye_d, eye_mid, tmp):
    """The portrait scaled so its eyes sit eye_d apart around eye_mid; outside it, its edge pixels repeat."""
    im = np.asarray(Image.open(src).convert("RGB"))
    l, t, r, b = trim
    im = im[t:im.shape[0] - b, l:im.shape[1] - r]
    Image.fromarray(im).save(tmp)
    lm = rig.landmarks(tmp)
    el, er = lm[197], lm[198]
    s = eye_d / np.hypot(*(er - el))
    mid = (el + er) / 2
    h, w = im.shape[:2]
    W, H = round(w * s), round(h * s)
    rs = np.asarray(Image.fromarray(im).resize((W, H), Image.LANCZOS))
    ox, oy = int(round(eye_mid[0] - mid[0] * W / w)), int(round(eye_mid[1] - mid[1] * H / h))
    c = rs[max(-oy, 0):, max(-ox, 0):][:512 - max(oy, 0), :512 - max(ox, 0)]
    pt, pl = max(oy, 0), max(ox, 0)
    pb, pr = 512 - pt - c.shape[0], 512 - pl - c.shape[1]
    out = np.pad(c, ((pt, pb), (pl, pr), (0, 0)), mode="edge")
    inside = np.pad(np.ones(c.shape[:2], np.float32), ((pt, pb), (pl, pr)))
    return out, inside


def matte(rgb, inside, session, fade=26.0, top=10.0):
    from rembg import remove

    a = np.asarray(remove(Image.fromarray(rgb.astype(np.uint8)), session=session, only_mask=True)).astype(np.float32) / 255.0
    a = np.clip((a - 0.02) / 0.96, 0, 1) * inside
    ys, xs = np.nonzero(inside > 0.5)
    y0, y1, x0, x1 = ys.min(), ys.max(), xs.min(), xs.max()
    yy, xx = np.mgrid[0:512, 0:512].astype(np.float32)
    sm = lambda d, L: (lambda t: t * t * (3 - 2 * t))(np.clip(d / L, 0, 1))
    f = np.ones_like(a)
    # Fade wherever the figure runs into the screenshot's edge; hair cut by the top edge needs only a little.
    if y1 < 511 and a[y1 - 2, x0:x1].max() > 0.5:
        f *= sm(y1 - yy, fade)
    if x0 > 0 and a[y0:y1, x0 + 2].max() > 0.5:
        f *= sm(xx - x0, fade)
    if x1 < 511 and a[y0:y1, x1 - 2].max() > 0.5:
        f *= sm(x1 - xx, fade)
    if y0 > 0 and a[y0 + 2, x0:x1].max() > 0.5:
        f *= sm(yy - y0, top)
    a = a * f
    # A body cut flat inside the screenshot (white space under crossed arms) fades out too.
    rows = (a > 0.5).sum(1)
    hit = np.nonzero(rows > 40)[0]
    if len(hit):
        y_end = int(hit.max())
        if y_end < 490 and rows[max(y_end - 3, 0)] > 100:
            a = a * sm(y_end + 1 - yy, fade)
    return a


def face_numbers(lm):
    el, er = lm[197], lm[198]
    bl, br = lm[[151, 150, 160]].mean(0), lm[[170, 180]].mean(0)
    sl, sc, sr = lm[[48, 84]].mean(0), lm[[90, 102]].mean(0), lm[[96, 66]].mean(0)
    r1 = lambda p: [round(float(p[0]), 1), round(float(p[1]), 1)]
    return dict(seam=[r1(sl), r1(sc), r1(sr)], eyes=[r1(el), r1(er)], brows=[r1(bl), r1(br)],
                chin=int(round(lm[:, 1].max() - sc[1] - 1)))


def save_webp(path, rgba):
    Image.fromarray(np.clip(rgba + 0.5, 0, 255).astype(np.uint8)).save(path, quality=92, method=6, alpha_quality=100)


def build(rig, session, src, av, out_root, work, trim, eye_d, eye_mid, fade=26.0, blink_eye=0.0, mouth_alpha=None):
    from pymatting import estimate_foreground_ml

    base, inside = place(rig, src, trim, eye_d, eye_mid, os.path.join(work, "_trim.png"))
    p0 = os.path.join(work, f"{av}_src512.png")
    Image.fromarray(base).save(p0)
    _, sl0 = rig.ratios(p0)
    frames = {}
    if sl0 > 0.06:  # an open smile: the rig needs closed lips at rest
        idle = rig.edit(p0, base.astype(np.float32), lip=0.0)
    else:
        idle = base.astype(np.float32)
    pi = os.path.join(work, f"{av}_idle.png")
    Image.fromarray(np.clip(idle + 0.5, 0, 255).astype(np.uint8)).save(pi)
    se, _ = rig.ratios(pi)
    recipes = dict(RECIPES, blink=lambda se: dict(eye=blink_eye))
    for k, fn in recipes.items():
        frames[k] = rig.edit(pi, idle, **fn(se))
    alpha = matte(np.clip(base, 0, 255), inside, session, fade)
    fg = estimate_foreground_ml(idle / 255.0, alpha.astype(np.float64)) * 255.0
    edge = (alpha < 0.985)[..., None]
    rgba = {k: np.dstack([np.where(edge, fg, v), alpha * 255.0]) for k, v in dict(idle=idle, **frames).items()}
    face = face_numbers(rig.landmarks(pi))

    d = os.path.join(out_root, av)
    os.makedirs(d, exist_ok=True)
    for k in ["idle", "warm", "focused", "think", "excited", "blink", "talk"]:
        save_webp(os.path.join(d, k + ".webp"), rgba[k])
    # 2D-fallback mouth sprites: 112 x 84 around the lips, with the same soft oval as the other companions.
    cx, cy = face["seam"][1]
    px, py = int(round(cx - 56)), int(round(cy - 38))
    if mouth_alpha is None:
        mouth_alpha = np.asarray(Image.open(os.path.join(out_root, "chloe", "m_closed.webp")).convert("RGBA"))[..., 3] / 255.0
    for v, k in [("closed", "idle"), ("aa", "m_aa"), ("mid", "m_mid"), ("ee", "m_ee"), ("oo", "m_oo"), ("fv", "m_fv")]:
        sp = rgba[k][py:py + 84, px:px + 112].copy()
        sp[..., 3] *= mouth_alpha
        save_webp(os.path.join(d, f"m_{v}.webp"), sp)
    # Picker badge: a square round the head, sized from the eye spacing.
    (lx, ly), (rx, ry) = face["eyes"]
    e = np.hypot(rx - lx, ry - ly)
    size = 4.05 * e
    bx, by = (lx + rx) / 2 - size / 2, (ly + ry) / 2 - 1.98 * e
    full = Image.fromarray(np.clip(rgba["idle"] + 0.5, 0, 255).astype(np.uint8))
    full.convert("RGBa").resize((160, 160), Image.LANCZOS, box=(bx, by, bx + size, by + size)).convert("RGBA").save(
        os.path.join(d, "badge.webp"), quality=92, method=6, alpha_quality=100)
    return face, [px, py]


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("src")
    ap.add_argument("id")
    ap.add_argument("--out", default="web/assets/ira")
    ap.add_argument("--work", default="/tmp/ira_build")
    ap.add_argument("--trim", default=None, help="l,t,r,b pixels of screenshot chrome to drop")
    ap.add_argument("--eye-d", type=float, default=None)
    ap.add_argument("--eye-mid", default=None, help="x,y")
    ap.add_argument("--fade", type=float, default=None)
    ap.add_argument("--blink-eye", type=float, default=None)
    a = ap.parse_args()
    p = dict(PLAN.get(a.id, dict(trim=(3, 3, 3, 3), eye_d=57, eye_mid=(256, 150), fade=26)))
    if a.trim:
        p["trim"] = tuple(int(v) for v in a.trim.split(","))
    if a.eye_d:
        p["eye_d"] = a.eye_d
    if a.eye_mid:
        p["eye_mid"] = tuple(float(v) for v in a.eye_mid.split(","))
    if a.fade:
        p["fade"] = a.fade
    if a.blink_eye is not None:
        p["blink_eye"] = a.blink_eye
    os.makedirs(a.work, exist_ok=True)
    from rembg import new_session

    rig = Rig(os.environ.get("LIVEPORTRAIT", "LivePortrait"))
    session = new_session("birefnet-general")
    out = os.path.abspath(a.out)
    face, patch = build(rig, session, os.path.abspath(a.src), a.id, out, a.work, p["trim"], p["eye_d"], p["eye_mid"],
                        p.get("fade", 26.0), p.get("blink_eye", 0.0))
    print(json.dumps(dict(id=a.id, face=face, patch=dict(x=patch[0], y=patch[1])), indent=1))


if __name__ == "__main__":
    main()
