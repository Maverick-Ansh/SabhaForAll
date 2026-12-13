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
    "aria": dict(eyes=[[229.2, 184.5], [276.2, 175.4]], seam=[235, 281]),
    "diya": dict(eyes=[[228.2, 181], [291.2, 181]], seam=[230.5, 288]),
    "chloe": dict(eyes=[[222.2, 127.6], [279.2, 122.6]], seam=[228, 275]),
    "sora": dict(eyes=[[230.2, 145.2], [283.2, 139.2]], seam=[235, 282]),
}
# How each closed eye is drawn: where the shut line sits in the opening (0 top, 1 bottom), how far it
# sags, and whether the open eye's liner ends in a wing.
STYLE = {
    "aria": dict(line=0.62, sag=0.28, wing=0.6, lashes=5),
    "diya": dict(line=0.6, sag=0.3, wing=1.0, lashes=6),
    "chloe": dict(line=0.62, sag=0.3, wing=0.8, lashes=6),
    "sora": dict(line=0.6, sag=0.28, wing=0.9, lashes=5),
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


def eye_mask(idle, old, e, s):
    """Sclera, iris, lashes and liner of one eye: the non-skin pixels around it, grown from the old patch."""
    h, w = idle.shape[:2]
    yy, xx = np.mgrid[0:h, 0:w]
    dy = yy - e[1]
    d = np.hypot((xx - e[0]) / (27 * s), dy / np.where(dy < 0, 18 * s, 20 * s))
    lab = to_lab(idle[..., :3])
    ring = (d > 1.0) & (d < 1.4)
    dist = np.linalg.norm(lab[ring] - np.median(lab[ring], axis=0), axis=1)
    skin = np.median(lab[ring][dist < np.percentile(dist, 55)], axis=0)
    off = np.linalg.norm(lab - skin, axis=2)
    seed = (np.abs(idle[..., :3] - old[..., :3]).max(axis=2) > 30) & (d < 1.0)
    cand = (off > 20) & (d < 1.0)
    mask = ndi.binary_propagation(seed & cand, mask=cand) | seed
    mask = ndi.binary_fill_holes(ndi.binary_closing(mask, iterations=2))
    return ndi.binary_dilation(mask, iterations=2) & (d < 1.08), skin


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


def close_eye(img, mask, e, s, style, side):
    """Lid skin over the eye, then the shut lash line. side: -1 her right eye (viewer's left), +1 the other."""
    ys, xs = np.nonzero(mask)
    row = np.abs(ys - e[1]) <= 2 * s
    inner_x = xs[row].max() - 2 if side < 0 else xs[row].min() + 2  # the corner nearer the nose
    outer_x = xs[row].min() + 2 if side < 0 else xs[row].max() - 2
    top, bottom = np.percentile(ys, 4) + 2, np.percentile(ys, 97) - 2
    y_line = top + style["line"] * (bottom - top)
    lash = np.percentile(img[ys, xs, :3], 3, axis=0)  # the liner's colour, its darkest few percent

    out = harmonic_fill(img, mask)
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
    width = s * (0.7 + 1.7 * np.sin(np.pi * np.clip(tt * 0.92 + 0.04, 0, 1)) ** 0.8)
    cover = stroke(img.shape[:2], np.column_stack([px, py]), width)
    # Short lashes on the outer half, angled down and outward.
    dirx = np.sign(outer_x - inner_x)
    for k in range(style["lashes"]):
        u = 0.45 + 0.5 * k / max(style["lashes"] - 1, 1)
        i = int(u * (n - 1))
        ln = s * (2.6 + 1.6 * u)
        ang = np.deg2rad(55 - 30 * u)
        bx, by = px[i] + dirx * np.cos(ang) * ln, py[i] + np.sin(ang) * ln
        cover = np.maximum(cover, 0.85 * stroke(img.shape[:2], [[px[i], py[i]], [bx, by]], [1.1 * s, 0.25 * s]))
    if style["wing"] > 0:
        ln = 5.5 * s * style["wing"]
        wx, wy = px[-1] + dirx * ln * 0.85, py[-1] - ln * 0.55
        mx, my = px[-1] + dirx * ln * 0.45, py[-1] - ln * 0.12
        cover = np.maximum(cover, stroke(img.shape[:2], [[px[-1], py[-1]], [mx, my], [wx, wy]], [1.6 * s, 1.1 * s, 0.3 * s]))
    out[..., :3] = out[..., :3] * (1 - cover[..., None]) + lash * cover[..., None]
    return out


def rebuild(root, avatar):
    idle = load(os.path.join(root, avatar, "idle.webp"))
    old = load(os.path.join(root, avatar, "blink.webp"))
    face, style = FACE[avatar], STYLE[avatar]
    s = scale_of(face)
    out = idle.copy()
    for side, e in zip((-1, 1), face["eyes"]):
        mask, _ = eye_mask(idle, old, e, s)
        out = close_eye(out, mask, e, s, style, side)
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
