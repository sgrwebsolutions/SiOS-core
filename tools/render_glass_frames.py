#!/usr/bin/env python3
"""Pre-render the CPU fallback frames for the Breath evolved glass form.

Applies the same animation as assets/glass/glass.frag (breathing, organic
morph, sway) on the CPU to the sprite artwork and writes looping WebP frames
to src/sios/ui/assets/glass/frames/<form>/.  Needs numpy + Pillow (build only).

Frames are stored as 8-bit palette PNGs (256 colours incl. alpha): the ISO
ships no Pillow and no WebP loader for GdkPixbuf, and palette PNG cuts the set
from ~41 MB (RGBA PNG) to ~6 MB with no visible loss on these soft gradients.

    python3 tools/render_glass_frames.py
"""
from __future__ import annotations

import math
from pathlib import Path

import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
ASSET = ROOT / "src" / "sios" / "ui" / "assets" / "glass"
OUT = ASSET / "frames"

FPS = 12
LOOP_S = 8.0
N = int(FPS * LOOP_S)

SPRITES = {
    "home": ("home.png", (291.0, 219.0)),
    "ready": ("ready.png", (291.5, 239.0)),
    "working": ("work_shell.png", (290.5, 236.0)),
    "liquid": ("work_liquid.png", (290.5, 236.0)),
}


def periodic_time(i: int) -> float:
    """Map frame index to a shader time that loops seamlessly.

    The shader animates with several incommensurate sines; to loop we drive the
    phases directly, so this returns the loop phase in [0, 1).
    """
    return i / N


def warp_maps(h: int, w: int, cx: float, cy: float, phase: float):
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    qx = xx - cx
    qy = yy - cy
    th = phase * 2.0 * math.pi
    breathe = 1.0 + 0.016 * math.sin(th) + 0.006 * math.sin(2.0 * th + 1.0)
    px = qx / breathe
    py = qy / breathe
    dx = 7.0 * np.sin(py * 0.0110 + th) * np.cos(px * 0.0060 - 0.56 * th) + 3.0 * np.sin(
        px * 0.0170 + py * 0.0090 + 0.76 * th
    )
    dy = 7.0 * np.sin(px * 0.0100 - 0.85 * th) * np.cos(py * 0.0070 + 0.65 * th) + 3.0 * np.cos(
        py * 0.0150 - px * 0.0080 + 0.71 * th
    )
    ang = 0.035 * math.sin(0.6 * th)
    c, s = math.cos(ang), math.sin(ang)
    rx = c * px + s * py
    ry = -s * px + c * py
    return rx + dx + cx, ry + dy + cy


def sample(img: np.ndarray, sx: np.ndarray, sy: np.ndarray) -> np.ndarray:
    h, w = img.shape[:2]
    x0 = np.clip(np.floor(sx).astype(int), 0, w - 1)
    y0 = np.clip(np.floor(sy).astype(int), 0, h - 1)
    x1 = np.clip(x0 + 1, 0, w - 1)
    y1 = np.clip(y0 + 1, 0, h - 1)
    fx = np.clip(sx - x0, 0, 1)[..., None]
    fy = np.clip(sy - y0, 0, 1)[..., None]
    top = img[y0, x0] * (1 - fx) + img[y0, x1] * fx
    bot = img[y1, x0] * (1 - fx) + img[y1, x1] * fx
    return top * (1 - fy) + bot * fy


_BAYER4 = (
    np.array(
        [
            [0, 8, 2, 10],
            [12, 4, 14, 6],
            [3, 11, 1, 9],
            [15, 7, 13, 5],
        ],
        dtype=np.float32,
    )
    / 16.0
    - 0.5
)


def save_palette_png(im: "Image.Image", path: Path) -> None:
    """Write a smooth 256-colour palette PNG with Bayer 4x4 pre-dithering.

    Pillow's FASTOCTREE ignores Floyd-Steinberg dithering on RGBA images, which
    causes visible posterisation on soft glass gradients. Applying subtle 4x4
    ordered dithering to the RGB channels before quantising eliminates banding
    while keeping each frame compact (~28 KiB).
    """
    arr = np.asarray(im.convert("RGBA"), dtype=np.float32)
    h, w = arr.shape[:2]
    tiled = np.tile(_BAYER4, (h // 4 + 1, w // 4 + 1))[:h, :w, None]
    # Only dither visible pixels so fully transparent regions stay clean.
    mask = (arr[..., 3:4] > 0.5).astype(np.float32)
    arr[..., :3] = np.clip(arr[..., :3] + tiled * 11.0 * mask, 0.0, 255.0)
    dithered = Image.fromarray((arr + 0.5).astype(np.uint8), "RGBA")
    q = dithered.quantize(colors=256, method=Image.Quantize.FASTOCTREE, dither=Image.Dither.NONE)
    q.save(path, optimize=True)


def main() -> None:
    for form, (fname, (cx, cy)) in SPRITES.items():
        src = np.asarray(Image.open(ASSET / fname).convert("RGBA")).astype(np.float32) / 255.0
        # premultiply so interpolation doesn't bleed transparent colour
        src = np.dstack([src[..., :3] * src[..., 3:4], src[..., 3:4]])
        h, w = src.shape[:2]
        d = OUT / form
        d.mkdir(parents=True, exist_ok=True)
        for old in d.glob("*.png"):
            old.unlink()
        for i in range(N):
            sx, sy = warp_maps(h, w, cx, cy, periodic_time(i))
            out = sample(src, sx, sy)
            a = out[..., 3:4]
            rgb = np.where(a > 1e-4, out[..., :3] / np.maximum(a, 1e-4), 0)
            rgba = np.dstack([rgb, a])
            if form == "ready":
                pulse = 0.5 + 0.5 * math.sin(periodic_time(i) * 2 * math.pi * 2)
                rgba[..., :3] = np.clip(rgba[..., :3] * (1.0 + 0.06 + 0.05 * pulse), 0, 1)
            im = Image.fromarray((np.clip(rgba, 0, 1) * 255 + 0.5).astype(np.uint8), "RGBA")
            save_palette_png(im, d / f"{i:03d}.png")
        size = sum(p.stat().st_size for p in d.glob("*.png"))
        print(f"{form}: {N} frames, {size/1024:.0f} KiB")


if __name__ == "__main__":
    main()
