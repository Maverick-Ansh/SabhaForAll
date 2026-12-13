"""Repair the hair mattes of the Ira companion frames.

The companion art was rendered on a dark purple backdrop and cut out automatically. The cutout
confused dark hair with the dark backdrop and punched holes in it (Diya's crown and braid, Sora's
bun), so the hair dissolved into dark stage backgrounds and the rim light sparkled in the holes.
The colour under those holes still holds the original render, so the hair can be keyed back:
hair is neutral, the backdrop is purple (blue well above red and green).

For each companion the idle frame gives the repaired alpha and the clean hair colour. Every
expression frame is pixel-aligned with idle, so the same hair is pasted into all of them: blending
two frames can never make the hair flicker. The picker badge is a crop of the idle frame (boxes
found by template matching), so it gets the same hair.

Only Diya and Sora were damaged. Ira, Aria and Chloe have light or brown hair the cutout kept,
and the closing would only nudge a few real gaps between hair and shoulders, so they are left as
they are.

    python scripts/ira_matte_repair.py web/assets/ira [--dry out_dir]
"""
import os
import sys

import numpy as np
from PIL import Image
from scipy import ndimage as ndi

FRAMES = ["idle", "warm", "focused", "think", "excited", "blink", "talk"]
RADIUS = 26  # widest bite (px) the cutout took out of the hair that still counts as a hole
DAMAGED = ("diya", "sora")
BADGES = {"diya": (132.8, 54.7, 250.0), "sora": (146.6, 37.0, 219.2)}  # x, y, size of the badge crop in idle


def load(path):
    return np.asarray(Image.open(path).convert("RGBA")).astype(np.float32)


def purple(c):
    return c[..., 2] - 0.5 * (c[..., 0] + c[..., 1])


def disk(r):
    y, x = np.ogrid[-r : r + 1, -r : r + 1]
    return x * x + y * y <= r * r


def repair_alpha(idle):
    """Returns (alpha, colour) for the idle frame with the hair holes keyed back in."""
    rgb, a = idle[..., :3], idle[..., 3] / 255.0
    solid = a > 0.5
    figure = ndi.binary_closing(a > 0.04, structure=disk(4))
    dist = ndi.distance_transform_edt(~figure)

    # Local backdrop colour: transparent pixels well clear of the figure, spread by normalised blur.
    far = (a < 0.02) & (dist > 18)
    w = ndi.gaussian_filter(far.astype(np.float32), 22)
    bg = np.stack([ndi.gaussian_filter(rgb[..., i] * far, 22) / np.maximum(w, 1e-4) for i in range(3)], -1)

    # Hair is neutral and the backdrop purple, so purpleness unmixes coverage linearly.
    pb = np.maximum(purple(bg), 6.0)
    key = np.clip(1.0 - purple(ndi.gaussian_filter(rgb, (0.8, 0.8, 0))) / pb, 0, 1)
    lum = np.abs(rgb.mean(-1) - bg.mean(-1))
    key = np.maximum(key, np.clip((lum - 8.0) / 18.0, 0, 1))
    key = np.clip((key - 0.25) / 0.6, 0, 1)

    # Only holes and bites inside the figure's own outline (a morphological closing of what the
    # cutout kept), never past it: the outer edge stays the cutout's clean edge, and the blocky
    # smears the WebP encoder leaves in transparent rows outside the figure are never keyed in.
    pad = 24
    big = np.pad(solid, pad)
    closed = ndi.binary_fill_holes(ndi.binary_closing(big, structure=disk(RADIUS)))[pad:-pad, pad:-pad]
    region = closed & ~ndi.binary_erosion(solid, structure=disk(1))
    # The encoder crushed the hidden pixels into 8 px blocks: a wide blur then a contrast curve turns
    # the stair-stepped outline into a smooth one.
    soft = ndi.gaussian_filter(key * region, 2.2)
    add = np.clip((soft - 0.22) / 0.5, 0, 1) ** 1.2 * ndi.binary_erosion(closed, structure=disk(1))

    alpha = np.maximum(a, add)
    # Decontaminate the colour of newly covered pixels: remove the backdrop that shows through.
    al = np.maximum(alpha, 0.35)[..., None]
    # The hidden colour is blocky too: restored hair takes a smoothed colour (hair is soft anyway).
    smooth_rgb = ndi.gaussian_filter(rgb, (2.4, 2.4, 0))
    fg = np.clip((smooth_rgb - (1.0 - alpha[..., None]) * bg) / al, 0, 255)
    gain = np.clip((alpha - a) / np.maximum(alpha, 1e-3), 0, 1)[..., None]
    colour = rgb * (1 - gain) + fg * gain
    return alpha, colour, alpha - a


def main():
    root = sys.argv[1]
    out = sys.argv[3] if len(sys.argv) > 3 and sys.argv[2] == "--dry" else root
    for av in DAMAGED:
        src = os.path.join(root, av, "idle.webp")
        idle = load(src)
        alpha, colour, gained = repair_alpha(idle)
        print(f"{av}: +{int((gained > 0.3).sum())} px of hair restored")
        for frame in FRAMES:
            path = os.path.join(root, av, frame + ".webp")
            if not os.path.isfile(path):
                continue
            img = load(path)
            a = img[..., 3] / 255.0
            take = np.clip((alpha - a) / np.maximum(alpha, 1e-3), 0, 1)[..., None]
            rgb = img[..., :3] * (1 - take) + colour * take
            res = np.dstack([rgb, np.maximum(a, alpha)[..., None] * 255.0])
            os.makedirs(os.path.join(out, av), exist_ok=True)
            Image.fromarray(np.clip(res + 0.5, 0, 255).astype(np.uint8)).save(
                os.path.join(out, av, frame + ".webp"), quality=90, method=6, alpha_quality=100
            )
        # Badge: the repaired idle cropped like the original badge (premultiplied, so no dark fringe).
        x, y, size = BADGES[av]
        fixed = Image.fromarray(np.clip(np.dstack([colour, alpha[..., None] * 255.0]) + 0.5, 0, 255).astype(np.uint8))
        crop = fixed.convert("RGBa").resize((160, 160), Image.LANCZOS, box=(x, y, x + size, y + size)).convert("RGBA")
        old = load(os.path.join(root, av, "badge.webp"))
        new = np.asarray(crop).astype(np.float32)
        take = np.clip((new[..., 3] - old[..., 3]) / np.maximum(new[..., 3], 1.0), 0, 1)[..., None]
        res = np.dstack([old[..., :3] * (1 - take) + new[..., :3] * take, np.maximum(old[..., 3], new[..., 3])[..., None]])
        Image.fromarray(np.clip(res + 0.5, 0, 255).astype(np.uint8)).save(
            os.path.join(out, av, "badge.webp"), quality=90, method=6, alpha_quality=100
        )


if __name__ == "__main__":
    main()
