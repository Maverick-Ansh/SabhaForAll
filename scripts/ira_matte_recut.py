"""Re-cut the Ira companion frames whose automatic cutout was damaged.

The companion art was rendered on a dark purple backdrop and cut out automatically. For Diya and Sora
that cutout confused dark hair and a dark, blue-lit jacket with the backdrop: it punched holes through
the hair, the bun and the jacket's shoulder, and left the lower sleeve speckled. On a dark stage the
stage colour showed through every hole, as a purple smear and a ragged outline.

The colour under the holes still holds the full original render (the encoder kept it), so the
figure can be cut out again properly:

1. BiRefNet (through rembg) mattes the idle frame's full render.
2. Every frame takes that same alpha: the frames are pixel-aligned renders that differ only in the
   face, so blending moods can never make the outline flicker.
3. Newly covered pixels are smoothed: under the old holes the encoder kept the colour only as coarse
   8 px blocks, a mosaic once visible. Edge colours are re-estimated (pymatting's multilevel foreground
   estimation), which removes the purple backdrop a soft hair edge otherwise carries onto any stage.
   Everywhere the old cutout was solid (the face, the expressions) each frame keeps its own pixels.
4. The picker badge is the same crop of the re-cut idle frame.

Needs rembg and pymatting (pip install "rembg[cpu]" pymatting); runs once, on any machine, and the
re-cut frames are what the repo ships. SRC holds the original frames (git show b6c1146:web/assets/ira/...):

    python scripts/ira_matte_recut.py SRC_DIR web/assets/ira [diya sora]

Then rebuild their closed-eye frames (scripts/ira_blink_rebuild.py): this re-cut copies the old ones.
"""
import os
import sys

import numpy as np
from PIL import Image

FRAMES = ["idle", "warm", "focused", "think", "excited", "blink", "talk"]
DAMAGED = ("diya", "sora")
BADGES = {"diya": (132.8, 54.7, 250.0), "sora": (146.6, 37.0, 219.2)}  # x, y, size of the badge crop in idle


def load(path):
    return np.asarray(Image.open(path).convert("RGBA")).astype(np.float32)


def save(path, rgb, alpha):
    img = np.dstack([rgb, alpha[..., None] * 255.0])
    Image.fromarray(np.clip(img + 0.5, 0, 255).astype(np.uint8)).save(path, quality=92, method=6, alpha_quality=100)


def matte(rgb, session):
    from rembg import remove

    a = np.asarray(remove(Image.fromarray(rgb.astype(np.uint8)), session=session, only_mask=True)).astype(np.float32) / 255.0
    # Clean the near-black and near-white ends so the stage never shows through a solid jacket at 2 %.
    return np.clip((a - 0.02) / 0.96, 0.0, 1.0)


def deblock(img, alpha):
    """The frame's colour with newly covered pixels smoothed.

    Where the cutout had dropped a pixel the encoder kept its colour only as coarse 8 px blocks, which
    show as a mosaic once the pixel is visible again. Those pixels (and only those, weighted by how much
    coverage they gained) take a blurred colour: hair and cloth stay soft, the face stays sharp."""
    from scipy import ndimage as ndi

    old = img[..., 3] / 255.0
    gained = np.clip((alpha - old) / np.maximum(alpha, 1e-3), 0.0, 1.0)
    gained = ndi.gaussian_filter(gained, 1.5)[..., None]
    smooth = ndi.gaussian_filter(img[..., :3], (2.6, 2.6, 0))
    return img[..., :3] * (1 - gained) + smooth * gained


def recut(src, dst, avatar, session):
    from pymatting import estimate_foreground_ml

    idle = load(os.path.join(src, avatar, "idle.webp"))
    alpha = matte(idle[..., :3], session)
    fg_idle = estimate_foreground_ml(deblock(idle, alpha) / 255.0, alpha) * 255.0
    edge = alpha < 0.985  # the soft rim: colours from the foreground estimate; inside: each frame's own pixels
    os.makedirs(os.path.join(dst, avatar), exist_ok=True)
    for frame in FRAMES:
        path = os.path.join(src, avatar, frame + ".webp")
        if not os.path.isfile(path):
            continue
        img = load(path)
        rgb = np.where(edge[..., None], fg_idle, deblock(img, alpha))
        save(os.path.join(dst, avatar, frame + ".webp"), rgb, alpha)
    x, y, size = BADGES[avatar]
    full = Image.fromarray(np.clip(np.dstack([np.where(edge[..., None], fg_idle, deblock(idle, alpha)), alpha[..., None] * 255.0]) + 0.5, 0, 255).astype(np.uint8))
    full.convert("RGBa").resize((160, 160), Image.LANCZOS, box=(x, y, x + size, y + size)).convert("RGBA").save(
        os.path.join(dst, avatar, "badge.webp"), quality=92, method=6, alpha_quality=100
    )
    old = idle[..., 3] / 255.0
    print(f"{avatar}: alpha > 0.5 on {int((alpha > 0.5).sum())} px (cutout had {int((old > 0.5).sum())}); "
          f"{int(((alpha > 0.5) & (old < 0.5)).sum())} px of hair and jacket restored")


def main():
    from rembg import new_session

    src, dst = sys.argv[1], sys.argv[2]
    avatars = sys.argv[3:] or list(DAMAGED)
    session = new_session("birefnet-general")
    for av in avatars:
        recut(src, dst, av, session)


if __name__ == "__main__":
    main()
