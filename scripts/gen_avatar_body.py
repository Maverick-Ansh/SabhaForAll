"""Body pose frames and a pen hand for each companion, made on a GPU with SDXL inpainting.

The companions are painted waist-up; several have crossed arms. To let them gesture and write, each
gets extra frames where only the body below the chin is repainted (the head stays pixel-identical,
so the face rig keeps animating it), plus a cut-out hand holding a pen for the note pad:

  pose_explain.webp  a raised open hand, the "explaining" gesture
  pose_write.webp    the writing arm reaching down to the pad at the lower right
  hand_pen.webp      the hand that writes on the pad, with the pen tip position in rig.json

    python scripts/gen_avatar_body.py --assets web/assets/ira --out /content/art/out --ids ira,aria --n 3
    python scripts/gen_avatar_body.py ... --pick ira:explain=1,write=0,hand=2   (writes the chosen set + rig.json)

Needs a CUDA GPU (a T4 is enough: ~35 s an image), diffusers, rembg.
"""

from __future__ import annotations

import argparse
import json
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
LOOK = {
    "ira": "young woman with long brown hair, royal blue blazer over a white top",
    "aria": "young woman with wavy brown hair, beige blazer over a white t-shirt",
    "diya": "young indian woman with black hair in a low bun, cream blazer over a white collared shirt",
    "chloe": "young woman with a blonde bob, light gray blazer over a lavender top",
    "sora": "young east asian woman with short black hair, black suit jacket over a light blue collared shirt",
    "maya": "young woman with long wavy brown hair, camel blazer over a black top, gold necklace",
    "zara": "young woman with long wavy brown hair, white long-sleeve blouse, black wristwatch",
    "meera": "young woman with dark hair in a bun, dark brown blazer over a rust orange blouse",
    "elena": "young woman with wavy light brown hair, charcoal gray blazer over a white collared shirt",
    "tara": "young woman with shoulder-length brown hair, white blazer, light blue shirt and tie",
}
SLEEVE = {"ira": "royal blue blazer", "aria": "beige blazer", "diya": "cream blazer", "chloe": "light gray blazer",
          "sora": "black suit jacket", "maya": "camel blazer", "zara": "white blouse", "meera": "dark brown blazer",
          "elena": "charcoal gray blazer", "tara": "white blazer"}
# Flat colours for the paint-over guides (jacket, top), matching LOOK.
OUTFIT = {"ira": ((38, 68, 150), (240, 240, 240)), "aria": ((188, 160, 126), (240, 238, 232)),
          "diya": ((228, 218, 196), (246, 246, 246)), "chloe": ((168, 168, 174), (196, 178, 220)),
          "sora": ((34, 34, 40), (190, 210, 234)), "maya": ((186, 138, 92), (30, 30, 32)),
          "zara": ((236, 230, 220), (236, 230, 220)), "meera": ((82, 56, 44), (190, 92, 42)),
          "elena": ((70, 70, 76), (240, 240, 240)), "tara": ((236, 236, 236), (186, 208, 232))}
STYLE = "3d animated movie character, pixar style render, soft studio lighting, upper body portrait, plain dark gray background"
POSE = {
    "explain": "raising one hand at chest height with an open palm in a friendly explaining gesture, "
               "her other arm relaxed down at her side, natural hand with five fingers",
    "write": "her arm reaching down and out of the bottom right corner of the picture as if writing on a notepad "
             "below the frame, the hand not visible, her other arm relaxed down at her side",
}
NEG = ("crossed arms, folded arms, holding a folder, holding a tablet, phone, extra fingers, missing fingers, fused "
       "fingers, extra arms, extra hands, deformed hands, blurry, text, watermark, frame, cropped head, double head")
BG = (58, 58, 66)
# Long hair falls over the shoulders: it is kept, pixel for pixel, over the repainted body (a cut at the
# mask line read as a seam). Short hair and buns end above the body, and a dark jacket next to dark hair
# would be mistaken for hair, so they are left out.
LONG_HAIR = {"ira", "aria", "zara", "maya", "elena", "tara", "chloe"}
ASSETS = "web/assets/ira"


def body_mask(chin: int, pose: str) -> Image.Image:
    """Where the body is repainted (512 px): everything from just under the chin down, feathered at the top."""
    m = Image.new("L", (512, 512), 0)
    top = chin + 26
    x1 = 512 if pose == "write" else 476
    ImageDraw.Draw(m).rectangle([36, top, x1, 512], fill=255)
    return m.filter(ImageFilter.GaussianBlur(9))


def neck_mask(av: str) -> np.ndarray:
    """Her neck and the top of the neckline (0..1, 512 px), kept from the original: a repainted neck never
    quite matched the face above it and read as a seam. Soft at the sides and the bottom."""
    e, c, cx = EYES[av], CHIN[av], CX[av]
    yy, xx = np.mgrid[0:512, 0:512].astype(np.float32)
    side = np.clip((0.42 * e - np.abs(xx - cx)) / (0.12 * e) + 0.5, 0, 1)
    low = np.clip((c + 0.9 * e - yy) / (0.25 * e) + 0.5, 0, 1)
    return side * low


def _median(im: Image.Image, x: float, y: float, r: int = 6) -> tuple:
    a = np.asarray(im.convert("RGB"))[max(0, int(y) - r):int(y) + r, max(0, int(x) - r):int(x) + r].reshape(-1, 3)
    return tuple(int(v) for v in np.median(a, axis=0))


def _limb(d: ImageDraw.ImageDraw, pts: list, width: float, fill: tuple) -> None:
    edge = tuple(int(v * 0.62) for v in fill)  # a darker rim so the arm reads against the jacket
    for w, col in ((width + 6, edge), (width, fill)):
        d.line(pts, fill=col, width=int(w), joint="curve")
        for x, y in (pts[0], pts[-1]):
            d.ellipse([x - w / 2, y - w / 2, x + w / 2, y + w / 2], fill=col)


def guide(src: Image.Image, av: str, pose: str) -> Image.Image:
    """A rough paint-over of the new pose in her outfit colours, so the model is steered to the gesture
    instead of redrawing the crossed arms it sees in the original."""
    im = flat(src)
    e, c, cx = EYES[av], CHIN[av], CX[av]
    jacket, top = OUTFIT[av]
    skin = _median(im, cx - 0.5 * e, c - 0.9 * e, 4)  # cheek, not the shadow under the chin
    w = max(2.0 * e, 100.0)                       # shoulder half-width
    y_sh = c + 1.1 * e
    d = ImageDraw.Draw(im)
    # clear the old body below the shoulders, then a plain torso with sloping shoulders: jacket, the
    # top showing in a V
    d.rectangle([36, y_sh + 0.25 * w, 512, 512], fill=BG)
    d.polygon([(cx - 0.42 * w, c + 0.45 * e), (cx + 0.42 * w, c + 0.45 * e), (cx + 0.92 * w, y_sh + 0.1 * w),
               (cx + w, y_sh + 0.45 * w), (cx + w * 1.02, 512), (cx - w * 1.02, 512), (cx - w, y_sh + 0.45 * w),
               (cx - 0.92 * w, y_sh + 0.1 * w)], fill=jacket)
    d.polygon([(cx - 0.32 * w, c + 0.5 * e), (cx + 0.32 * w, c + 0.5 * e), (cx + 6, 512), (cx - 6, 512)], fill=top)
    arm = 0.38 * w
    sh_l, sh_r = (cx - w + arm / 2, y_sh + arm / 2), (cx + w - arm / 2, y_sh + arm / 2)
    if pose == "explain":
        # the hand low enough that raised fingers stay well inside the repainted area (higher, the model
        # drew a finger that ran into the mask edge and was cut off)
        elbow, hand = (cx - w - 0.02 * w, y_sh + 1.45 * w), (cx - 0.46 * w, y_sh + 0.8 * w)
        _limb(d, [sh_r, (cx + w + 0.04 * w, 512 + arm)], arm, jacket)
        _limb(d, [sh_l, elbow], arm, jacket)
        _limb(d, [elbow, hand], arm * 0.88, jacket)
        r = 0.19 * w
        d.ellipse([hand[0] - r, hand[1] - 2.0 * r, hand[0] + r, hand[1] + 0.25 * r], fill=skin)  # open palm, fingers up
        for k in range(4):  # finger gaps
            fx = hand[0] - 0.6 * r + k * 0.4 * r
            d.line([(fx, hand[1] - 1.95 * r), (fx, hand[1] - 1.3 * r)], fill=tuple(int(v * 0.8) for v in skin), width=2)
    else:  # write: the near arm goes down and out at the bottom right, the hand is on the pad below
        elbow = (cx + w + 0.1 * w, y_sh + 1.15 * w)
        _limb(d, [sh_l, (cx - w - 0.04 * w, 512 + arm)], arm, jacket)
        _limb(d, [sh_r, elbow], arm, jacket)
        _limb(d, [elbow, (530, 505)], arm * 0.88, jacket)
    im = im.filter(ImageFilter.GaussianBlur(2))
    # a little texture, so the model paints fabric instead of keeping flat colour (flat in = soft out)
    a = np.asarray(im, dtype=np.float32)
    rng = np.random.default_rng(3)
    noise = rng.normal(0, 9, a.shape[:2])[..., None]
    region = np.zeros(a.shape[:2], dtype=np.float32)
    region[int(c + 0.4 * e):, :] = 1
    im = Image.fromarray((a + noise * region[..., None]).clip(0, 255).astype(np.uint8))
    nk = neck_mask(av)[..., None]
    im = Image.fromarray((np.asarray(flat(src), dtype=np.float32) * nk + np.asarray(im, dtype=np.float32) * (1 - nk))
                         .clip(0, 255).astype(np.uint8))
    return keep_hair(src, im, av)


def hair_mask(src: Image.Image, av: str) -> np.ndarray:
    """Where her own hair lies over the body (0..1, 512 px): hair-coloured pixels below the chin that
    hang from the hair above, on the outer sides of the torso. Empty for short hair."""
    if av not in LONG_HAIR:
        return np.zeros((512, 512), dtype=np.float32)
    from scipy import ndimage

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
    m = alpha & (dh < 56) & (dh < 0.6 * dj)
    yy, xx = np.mgrid[0:512, 0:512]
    m &= (yy > c - 0.2 * e) & (yy < c + 3.0 * e) & (np.abs(xx - cx) > 0.62 * e)
    m = ndimage.binary_closing(m, iterations=2)
    # only what hangs from the hair beside the face, not stray brown in the jacket
    lab, n = ndimage.label(m)
    keep = set(np.unique(lab[int(c - 0.2 * e) + 1:int(c + 0.3 * e), :])) - {0}
    m = np.isin(lab, list(keep))
    m = ndimage.binary_opening(m, iterations=1)
    soft = np.asarray(Image.fromarray((m * 255).astype(np.uint8)).filter(ImageFilter.GaussianBlur(1.2)), dtype=np.float32)
    return soft / 255.0


def keep_hair(src: Image.Image, im: Image.Image, av: str) -> Image.Image:
    """Put her own hair back over a repainted (flat RGB) image."""
    h = hair_mask(src, av)[..., None]
    if not h.any():
        return im
    a = np.asarray(flat(src), dtype=np.float32)
    b = np.asarray(im.convert("RGB"), dtype=np.float32)
    return Image.fromarray((b * (1 - h) + a * h).clip(0, 255).astype(np.uint8))


def flat(im: Image.Image) -> Image.Image:
    bg = Image.new("RGBA", im.size, BG + (255,))
    bg.alpha_composite(im)
    return bg.convert("RGB")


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


def make_pose(pipe, sess, av: str, src: Image.Image, pose: str, seed: int, steps: int, mode: str = "guide") -> Image.Image:
    """mode guide: denoise a paint-over of the pose. mode clear: the body area is blanked and drawn fresh."""
    import torch

    chin = CHIN[av]
    keep = 1 - neck_mask(av)
    m512 = Image.fromarray((np.asarray(body_mask(chin, pose), dtype=np.float32) * keep).astype(np.uint8))
    if mode == "guide":
        init, strength = guide(src, av, pose), 0.88
    else:
        init = flat(src)
        init.paste(Image.new("RGB", (512, 512), BG), (0, 0), m512.point(lambda v: 255 if v > 127 else 0))
        init = keep_hair(src, init, av)
        strength = 1.0
    big = init.resize((1024, 1024), Image.LANCZOS)
    out = pipe(prompt=f"{STYLE}, {LOOK[av]}, {POSE[pose]}, sharp focus, detailed fabric", negative_prompt=NEG, image=big,
               mask_image=m512.resize((1024, 1024)), strength=strength, guidance_scale=7.0, num_inference_steps=steps,
               generator=torch.Generator("cuda").manual_seed(seed)).images[0]
    gen = cut(out, sess).resize((512, 512), Image.LANCZOS)
    m = np.asarray(m512, dtype=np.float32) / 255.0 * (1 - hair_mask(src, av))
    return blend(src, gen, m)


def blend(src: Image.Image, gen: Image.Image, m: np.ndarray) -> Image.Image:
    """Mix two cut-outs by m (0..1) in premultiplied alpha, so a transparent edge never brings in the colour
    hidden under it. Where m is 0 (the head, her long hair, the neck) the result is the original, pixel for
    pixel."""
    a = np.asarray(src.convert("RGBA"), dtype=np.float32) / 255.0
    b = np.asarray(gen.convert("RGBA"), dtype=np.float32) / 255.0
    m = m[..., None]
    alpha = a[..., 3:] * (1 - m) + b[..., 3:] * m
    prem = a[..., :3] * a[..., 3:] * (1 - m) + b[..., :3] * b[..., 3:] * m
    rgb = np.where(alpha > 1e-6, prem / np.maximum(alpha, 1e-6), 0)
    out = (np.concatenate([rgb, alpha], -1) * 255.0).round().clip(0, 255).astype(np.uint8)
    orig = np.asarray(src.convert("RGBA"))
    out = np.where(m <= 0, orig, out)
    return Image.fromarray(out, "RGBA")


def make_hand(pipe, sess, av: str, seed: int, steps: int) -> tuple[Image.Image, list[int]] | None:
    import torch

    # Paint-over of the composition the pad needs: the pen tip at the lower left (it sits on the last
    # letter), the hand above and to the right of it, the sleeve leaving at the right edge.
    src = Image.open(os.path.join(ASSETS, av, "idle.webp")).convert("RGBA")
    s, cx, c = EYES[av] / 55.0, CX[av], CHIN[av]
    skin, sleeve = _median(flat(src), cx - 0.5 * EYES[av], c - 0.9 * EYES[av], 4), OUTFIT[av][0]
    canvas = Image.new("RGB", (1024, 1024), (205, 205, 210))
    d = ImageDraw.Draw(canvas)
    _limb(d, [(700, 470), (1100, 560)], 190, sleeve)                      # forearm in the sleeve
    d.ellipse([430, 330, 720, 600], fill=skin)                              # the hand
    d.ellipse([380, 500, 520, 600], fill=skin)                              # thumb and fingers around the pen
    d.line([(250, 790), (760, 250)], fill=(25, 25, 30), width=24)           # one pen through the grip, tip at lower left
    canvas = canvas.filter(ImageFilter.GaussianBlur(4))
    mask = Image.new("L", (1024, 1024), 255)
    out = pipe(prompt=("3d animated movie render, pixar style, close-up of a young woman's hand holding a slim black "
                       f"pen, writing, the pen tip pointing down to the lower left, {SLEEVE[av]} sleeve cuff at the "
                       "right edge, plain light gray background, soft lighting, natural hand with five fingers"),
               negative_prompt=NEG + ", paper, notebook, text, two hands, pencil", image=canvas, mask_image=mask,
               strength=0.8, guidance_scale=7.0, num_inference_steps=steps,
               generator=torch.Generator("cuda").manual_seed(seed)).images[0]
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
    # the sleeve fades out instead of ending in a hard cut at the crop edge
    fade = np.clip((w - np.arange(w)) / (0.22 * w), 0, 1)[None, :]
    rgba.putalpha(Image.fromarray((al * fade).astype(np.uint8)))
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
    s.save(path, quality=72)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--assets", default="web/assets/ira")
    ap.add_argument("--out", default="out")
    ap.add_argument("--ids", default="ira,aria")
    ap.add_argument("--n", type=int, default=3)
    ap.add_argument("--steps", type=int, default=30)
    ap.add_argument("--only", default="explain,write,hand")
    ap.add_argument("--modes", default="guide,clear", help="pose methods to try: guide (paint-over), clear (blank)")
    ap.add_argument("--guides", action="store_true", help="only write the paint-over guides (no GPU) to check them")
    ap.add_argument("--pick", default="", help="av:explain=i,write=j,hand=k;av2:... copy chosen candidates into the rig")
    a = ap.parse_args()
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
    global ASSETS
    ASSETS = a.assets
    if a.guides:
        os.makedirs(a.out, exist_ok=True)
        for av in a.ids.split(","):
            src = Image.open(os.path.join(a.assets, av, "idle.webp")).convert("RGBA")
            hm = Image.fromarray((hair_mask(src, av) * 255).astype(np.uint8)).convert("RGBA")
            sheet([src, hm, guide(src, av, "explain"), guide(src, av, "write")], os.path.join(a.out, f"guides_{av}.jpg"))
        return
    from rembg import new_session

    pipe, sess = load_pipe(), new_session("isnet-general-use")
    only = set(a.only.split(","))
    modes = a.modes.split(",")
    for av in a.ids.split(","):
        os.makedirs(os.path.join(a.out, av), exist_ok=True)
        src = Image.open(os.path.join(a.assets, av, "idle.webp")).convert("RGBA")
        row = [src]
        for pose in ("explain", "write"):
            if pose not in only:
                continue
            k = 0  # candidates are numbered across methods: explain_0.. guide seeds, then clear seeds
            for mode in modes:
                if pose == "write" and mode == "clear":
                    continue  # drawn fresh, the arm wanders anywhere; the paint-over puts it on the pad
                for i in range(a.n):
                    im = make_pose(pipe, sess, av, src, pose, seed=1000 * i + 7, steps=a.steps, mode=mode)
                    save_exact(im, os.path.join(a.out, av, f"{pose}_{k}.webp"))
                    row.append(im)
                    print(av, pose, k, mode, flush=True)
                    k += 1
        if "hand" in only:
            for i in range(a.n):
                made = make_hand(pipe, sess, av, seed=500 + 1000 * i, steps=a.steps)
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
