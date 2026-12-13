"""Rebuild a companion's closed-eye frame (blink.webp) from her own open eyes.

Four of the five blink frames were hand-patched: a flat skin-coloured oval pasted over each eye with
a stitched lash line drawn on top. The oval's edge showed whenever she blinked, and on Diya it
stopped short of the iris, so a brown crescent stayed visible with her eyes "shut". Ira's frame is a
real render and keeps it.

For each eye of the idle frame:
1. Find the eye: every pixel near the iris that is not skin (sclera, iris, lashes, liner), grown
   from the old patch so nothing the artist missed stays behind.
2. Fill it with lid skin: the smooth (harmonic) surface through the skin colours around the eye,
   so the lid meets the face with no edge at all, plus a little shading for the lid's curve.
3. Draw the shut lash line: a downward arc between the eye's corners, tapered, with short lashes
   on its outer half and the wing the open eye's liner has.

Everything outside the eyes is the idle frame, byte for byte, so blending the frame in a blink can
never show a seam. Usage (runs once; the rebuilt frames are what the repo ships):

    python scripts/ira_blink_rebuild.py web/assets/ira [aria diya chloe sora] [--sheet out.png]
"""
import os
import sys

import numpy as np
from PIL import Image
from scipy import ndimage as ndi

# The face rig's landmarks (web/js/ira_avatar.js FACE): iris centres and the lip seam.
FACE = {
    "aria": dict(eyes=[[229.2, 184.5], [276.2, 175.4]], brows=[166.4, 155.5], seam=[235, 281]),
    "diya": dict(eyes=[[228.2, 181], [291.2, 181]], brows=[150, 150], seam=[230.5, 288]),
    "chloe": dict(eyes=[[222.2, 127.6], [279.2, 122.6]], brows=[103.6, 95.5], seam=[228, 275]),
    "sora": dict(eyes=[[230.2, 145.2], [283.2, 139.2]], brows=[121.8, 113.5], seam=[235, 282]),
}
# How each closed eye is drawn: where the shut line sits in the opening (0 top, 1 bottom), how far it
# sags, and whether the open eye's liner ends in a wing.
STYLE = {
    "aria": dict(line=0.64, sag=0.26, wing=0.5, lashes=3),
    "diya": dict(line=0.62, sag=0.28, wing=1.0, lashes=4),
    "chloe": dict(line=0.64, sag=0.28, wing=0.7, lashes=4),
    "sora": dict(line=0.62, sag=0.26, wing=0.8, lashes=3),
}
DAMAGED = tuple(FACE)


def load(path):
    return np.asarray(Image.open(path).convert("RGBA")).astype(np.float32)


def to_lab(rgb):
    import cv2

    return cv2.cvtColor(np.clip(rgb, 0, 255).astype(np.uint8), cv2.COLOR_RGB2LAB).astype(np.float32)


def scale_of(face):
    (lx, ly), (rx, ry) = face["eyes"]
    hw = (face["seam"][1] - face["seam"][0]) / 2
    return 0.5 * (np.hypot(rx - lx, ry - ly) / 56 + hw / 23.5)


def eye_mask(idle, old, e, s, brow):
    """Sclera, iris, lashes and liner of one eye: the pixels near it that are not skin, never the brow.

    Not skin means dark (iris, pupil, lashes, liner), pale and grey (sclera) or far off the skin's hue
    (a blue iris). A shadowed eye socket is darker skin of the same hue, so it stays and keeps its shading."""
    h, w = idle.shape[:2]
    yy, xx = np.mgrid[0:h, 0:w]
    dy = yy - e[1]
    up = min(14 * s, e[1] - brow - 5 * s)  # stop short of the brow, or the fill drags its dark down
    d = np.hypot((xx - e[0]) / (26 * s), dy / np.where(dy < 0, up, 16 * s))
    lab = to_lab(idle[..., :3])
    ring = (d > 1.0) & (d < 1.4) & (dy > -up)
    dist = np.linalg.norm(lab[ring] - np.median(lab[ring], axis=0), axis=1)
    sl, sa, sb = np.median(lab[ring][dist < np.percentile(dist, 55)], axis=0)
    l, a, b = lab[..., 0], lab[..., 1] - 128, lab[..., 2] - 128
    sa, sb = sa - 128, sb - 128
    c, sc = np.hypot(a, b), np.hypot(sa, sb)
    hue = (a * sa + b * sb) / np.maximum(c * sc, 1e-3)
    dark = l < sl - 38
    pale = (c < 0.45 * sc) & (l > sl - 25)
    odd = (c > 10) & (hue < 0.3)
    cand = (dark | pale | odd) & (d < 1.0)
    # The old patch marks the eye the artist meant to cover; the eye itself is what is not skin within
    # a few pixels of it (Diya's patch stopped short of her iris).
    patch = ndi.binary_fill_holes(ndi.binary_closing((np.abs(idle[..., :3] - old[..., :3]).max(axis=2) > 20) & (d < 1.0), iterations=2))
    patch = ndi.binary_opening(patch, iterations=1)
    reach = ndi.binary_dilation(patch, iterations=5)
    mask = ndi.binary_propagation(patch & cand, mask=cand & reach) | (patch & cand)
    mask = ndi.binary_fill_holes(ndi.binary_closing(mask, iterations=2))
    # Then every faint lash tip and liner edge touching it, and two pixels of margin.
    near = (l < sl - 18) | pale | odd
    mask = mask | (ndi.binary_dilation(mask, iterations=3) & near)
    mask = ndi.binary_dilation(mask, iterations=2) & (d < 1.0)
    skin = ~(near | ndi.binary_dilation(dark, iterations=1))
    return mask, skin


def lid_fill(img, mask, skin):
    """Harmonic fill from clean skin only.

    A harmonic surface never gets darker than its boundary, so the boundary is cleaned first: any
    pixel round the mask that is not skin (a stray lash tip, the liner's soft edge) takes the local
    skin colour, a normalised blur of the skin pixels alone."""
    w = (skin & ~mask).astype(np.float32)
    est = np.zeros(img.shape[:2] + (3,), np.float32)
    have = np.zeros(img.shape[:2], bool)
    for sig in (3.0, 6.0, 12.0):
        wb = ndi.gaussian_filter(w, sig)
        e = np.stack([ndi.gaussian_filter(w * img[..., c], sig) for c in range(3)], -1) / np.maximum(wb, 1e-6)[..., None]
        take = (wb > 0.2) & ~have
        est[take] = e[take]
        have |= take
    zone = ndi.binary_dilation(mask, iterations=8)
    dirty = ~skin & ~mask & zone & have
    clean = img.copy()
    clean[dirty, :3] = est[dirty]
    region = mask | (ndi.binary_dilation(mask, iterations=4) & dirty)
    out = img.copy()
    out[region] = harmonic_fill(clean, region)[region]
    return out


def smooth_fill(img, mask):
    """Biharmonic fill: matches the surrounding skin's colour and its slope, so no edge shows."""
    from skimage.restoration import inpaint_biharmonic

    out = img.copy()
    ys, xs = np.nonzero(mask)
    y0, y1, x0, x1 = ys.min() - 8, ys.max() + 9, xs.min() - 8, xs.max() + 9
    out[y0:y1, x0:x1, :3] = inpaint_biharmonic(img[y0:y1, x0:x1, :3] / 255.0, mask[y0:y1, x0:x1], channel_axis=-1) * 255.0
    return out


def harmonic_fill(img, mask):
    """The smoothest surface through the colours around the mask: lid skin with no edge."""
    from scipy.sparse import coo_matrix
    from scipy.sparse.linalg import spsolve

    ys, xs = np.nonzero(mask)
    idx = -np.ones(mask.shape, dtype=np.int64)
    idx[ys, xs] = np.arange(len(ys))
    rows, cols, vals = [], [], []
    rhs = np.zeros((len(ys), img.shape[2]))
    for dy, dx in ((1, 0), (-1, 0), (0, 1), (0, -1)):
        j = idx[ys + dy, xs + dx]
        inside = j >= 0
        rows += list(np.nonzero(inside)[0])
        cols += list(j[inside])
        vals += [-1.0] * int(inside.sum())
        rhs[~inside] += img[ys[~inside] + dy, xs[~inside] + dx]
    n = len(ys)
    rows += list(range(n))
    cols += list(range(n))
    vals += [4.0] * n
    a = coo_matrix((vals, (rows, cols)), shape=(n, n)).tocsr()
    out = img.copy()
    out[ys, xs] = np.column_stack([spsolve(a, rhs[:, c]) for c in range(img.shape[2])])
    return out


def stroke(shape, pts, widths):
    """Anti-aliased coverage of a tapered polyline."""
    h, w = shape
    pts = np.asarray(pts, np.float32)
    widths = np.asarray(widths, np.float32)
    x0, y0 = np.floor(pts.min(0) - widths.max() - 2).astype(int)
    x1, y1 = np.ceil(pts.max(0) + widths.max() + 2).astype(int)
    x0, y0, x1, y1 = max(x0, 0), max(y0, 0), min(x1, w), min(y1, h)
    yy, xx = np.mgrid[y0:y1, x0:x1].astype(np.float32) + 0.5
    cover = np.zeros((h, w), np.float32)
    local = np.zeros(xx.shape, np.float32)
    for (ax, ay), (bx, by), wa, wb in zip(pts[:-1], pts[1:], widths[:-1], widths[1:]):
        vx, vy = bx - ax, by - ay
        t = np.clip(((xx - ax) * vx + (yy - ay) * vy) / max(vx * vx + vy * vy, 1e-6), 0, 1)
        dist = np.hypot(xx - ax - t * vx, yy - ay - t * vy)
        local = np.maximum(local, np.clip((wa + (wb - wa) * t) / 2 - dist + 0.5, 0, 1))
    cover[y0:y1, x0:x1] = local
    return cover


def close_eye(img, mask, skin, e, s, style, side):
    """Lid skin over the eye, then the shut lash line. side: -1 her right eye (viewer's left), +1 the other."""
    ys, xs = np.nonzero(mask)
    row = np.abs(ys - e[1]) <= 2 * s
    inner_x = xs[row].max() - 2 if side < 0 else xs[row].min() + 2  # the corner nearer the nose
    outer_x = xs[row].min() + 2 if side < 0 else xs[row].max() - 2
    top, bottom = np.percentile(ys, 4) + 2, np.percentile(ys, 97) - 2
    y_line = top + style["line"] * (bottom - top)
    span = outer_x - inner_x
    inner_x, outer_x = inner_x + 0.1 * span, outer_x - 0.03 * span
    lash = np.percentile(img[ys, xs, :3], 8, axis=0)  # the liner's colour

    out = lid_fill(img, mask, skin)
    # Lid shading: a soft shadow along the lash line and a faint highlight on the lid's crown.
    yy, xx = np.mgrid[0:img.shape[0], 0:img.shape[1]].astype(np.float32)
    t = np.clip((xx - inner_x) / (outer_x - inner_x), 0, 1)
    sag = style["sag"] * (bottom - top)
    curve = y_line + sag * (4 * t * (1 - t) - 0.5)
    above = curve - yy
    soft = ndi.gaussian_filter(mask.astype(np.float32), 1.2)
    shade = 1 - 0.13 * np.exp(-np.maximum(above, 0) ** 2 / (9 * s * s)) * (above > -1)
    crown = 1 + 0.035 * np.exp(-(((xx - (inner_x + outer_x) / 2) / (0.35 * abs(outer_x - inner_x))) ** 2
                                  + ((yy - (top + y_line) / 2) / (0.3 * (bottom - top))) ** 2))
    out[..., :3] = out[..., :3] * (1 + (shade * crown - 1)[..., None] * soft[..., None])

    n = 40
    tt = np.linspace(0, 1, n)
    px = inner_x + (outer_x - inner_x) * tt
    py = y_line + sag * (4 * tt * (1 - tt) - 0.5)
    width = s * (0.8 + 1.9 * np.sin(np.pi * np.clip(tt * 0.85 + 0.1, 0, 1)) ** 0.7)
    cover = stroke(img.shape[:2], np.column_stack([px, py]), width)
    # Short lashes on the outer half, angled down and outward.
    dirx = np.sign(outer_x - inner_x)
    for k in range(style["lashes"]):
        u = 0.55 + 0.4 * k / max(style["lashes"] - 1, 1)
        i = int(u * (n - 1))
        ln = s * (2.0 + 1.4 * u)
        ang = np.deg2rad(60 - 35 * u)
        bx, by = px[i] + dirx * np.cos(ang) * ln, py[i] + np.sin(ang) * ln
        cover = np.maximum(cover, 0.6 * stroke(img.shape[:2], [[px[i], py[i]], [bx, by]], [1.2 * s, 0.3 * s]))
    if style["wing"] > 0:
        ln = 4.5 * s * style["wing"]
        wx, wy = px[-1] + dirx * ln * 0.85, py[-1] - ln * 0.55
        mx, my = px[-1] + dirx * ln * 0.45, py[-1] - ln * 0.12
        cover = np.maximum(cover, stroke(img.shape[:2], [[px[-1], py[-1]], [mx, my], [wx, wy]], [1.6 * s, 1.1 * s, 0.3 * s]))
    cover = ndi.gaussian_filter(cover, 0.45)  # the render's own softness, not vector ink
    out[..., :3] = out[..., :3] * (1 - cover[..., None]) + lash * cover[..., None]
    return out


def rebuild(root, avatar):
    idle = load(os.path.join(root, avatar, "idle.webp"))
    old = load(os.path.join(root, avatar, "blink.webp"))
    face, style = FACE[avatar], STYLE[avatar]
    s = scale_of(face)
    out = idle.copy()
    for side, e, brow in zip((-1, 1), face["eyes"], face["brows"]):
        mask, skin = eye_mask(idle, old, e, s, brow)
        out = close_eye(out, mask, skin, e, s, style, side)
    out[..., 3] = idle[..., 3]
    return idle, old, out


def save(path, rgba):
    Image.fromarray(np.clip(rgba + 0.5, 0, 255).astype(np.uint8)).save(path, quality=92, method=6, alpha_quality=100)


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    sheet_at = sys.argv[sys.argv.index("--sheet") + 1] if "--sheet" in sys.argv else None
    if sheet_at:
        args = [a for a in args if a != sheet_at]
    root, names = args[0], args[1:] or list(DAMAGED)
    tiles = []
    for avatar in names:
        idle, old, new = rebuild(root, avatar)
        if not sheet_at or "--write" in sys.argv:
            save(os.path.join(root, avatar, "blink.webp"), new)
        (lx, ly), (rx, ry) = FACE[avatar]["eyes"]
        cx, cy = int((lx + rx) / 2), int((ly + ry) / 2)
        for im in (idle, old, new):
            rgb = im[..., :3] * (im[..., 3:] / 255) + 20 * (1 - im[..., 3:] / 255)
            tiles.append(Image.fromarray(np.clip(rgb, 0, 255).astype(np.uint8)).crop((cx - 70, cy - 40, cx + 70, cy + 40)).resize((420, 240), Image.LANCZOS))
        print(f"{avatar}: rebuilt; changed {int((np.abs(new - idle).max(axis=2) > 2).sum())} px")
    if sheet_at:
        sheet = Image.new("RGB", (420 * 3, 240 * len(names)))
        for i, t in enumerate(tiles):
            sheet.paste(t, ((i % 3) * 420, (i // 3) * 240))
        sheet.save(sheet_at)


if __name__ == "__main__":
    main()
