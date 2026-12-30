"""Breath evolved liquid-glass light form: shape model, safety rule, and renderer choice.

The form is a smooth union of four soft lobes (plus a small core) - the glossy,
iridescent peach -> lavender liquid-glass shape from the original "Breath evolved"
mocup the owner chose.  It morphs slowly and continuously ("breathing").

Owner shape rule (24 Dec 2026): never phallic.  The form must stay compact
(bounding-box aspect ratio between 0.8 and 1.25), have 3-5 balanced lobes, no
single long protrusion and never look like two balls.  ``check_shape_safety``
enforces this and is covered by unit tests.
"""

from __future__ import annotations

import math
import os
from dataclasses import dataclass
from pathlib import Path

ASSET_DIR = Path(__file__).resolve().parent / "assets" / "glass"
SHADER_PATH = ASSET_DIR / "glass.frag"
FRAME_DIR = ASSET_DIR / "frames"

# --- shape model (mirrors the lobe layout in assets/glass/glass.frag) ---------
LOBE_ANGLES = (1.5708, 3.1416 + 0.25, -1.5708 + 0.15, -0.15)
LOBE_DIST = (0.62, 0.64, 0.62, 0.62)
LOBE_RAD = (0.34, 0.36, 0.35, 0.34)
CORE_RAD = 0.36
SMOOTH_K = 0.22
FOLD_DISP = 0.05  # max surface displacement from the folded-silk ripples

ASPECT_MIN = 0.80
ASPECT_MAX = 1.25
MIN_LOBES = 3
MAX_LOBES = 5


def _smin(a: float, b: float, k: float) -> float:
    h = min(1.0, max(0.0, 0.5 + 0.5 * (b - a) / k))
    return b * (1.0 - h) + a * h - k * h * (1.0 - h)


def lobe_centers(t: float) -> list[tuple[float, float, float]]:
    """Return [(x, y, r)] of the four lobes at animation time t (seconds)."""
    rot = 0.35 + 0.10 * math.sin(t * 0.23)
    out = []
    for i in range(4):
        a = LOBE_ANGLES[i] + rot + 0.10 * math.sin(t * 0.31 + i * 1.7)
        dd = LOBE_DIST[i] * (1.0 + 0.05 * math.sin(t * 0.27 + i * 2.1))
        rr = LOBE_RAD[i] * (1.0 + 0.04 * math.sin(t * 0.37 + i))
        out.append((math.cos(a) * dd, math.sin(a) * dd, rr))
    return out


def shape2d(x: float, y: float, t: float) -> float:
    """Approximate 2D signed distance of the silhouette (lobes projected on xy)."""
    d = 1e9
    for i, (cx, cy, rr) in enumerate(lobe_centers(t)):
        s = math.hypot(x - cx, y - cy) - rr
        d = s if i == 0 else _smin(d, s, SMOOTH_K)
    d = _smin(d, math.hypot(x, y) - CORE_RAD, 0.25)
    return d - FOLD_DISP  # worst case: ripples push the surface outward


@dataclass
class ShapeReport:
    time: float
    aspect: float
    lobes: int
    components: int
    protrusion: float
    lobe_balance: float
    ok: bool
    reasons: list[str]


def _components(mask: list[list[bool]]) -> int:
    n = len(mask)
    seen = [[False] * n for _ in range(n)]
    count = 0
    for y in range(n):
        for x in range(n):
            if mask[y][x] and not seen[y][x]:
                count += 1
                stack = [(x, y)]
                seen[y][x] = True
                while stack:
                    cx, cy = stack.pop()
                    for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                        nx, ny = cx + dx, cy + dy
                        if 0 <= nx < n and 0 <= ny < n and mask[ny][nx] and not seen[ny][nx]:
                            seen[ny][nx] = True
                            stack.append((nx, ny))
    return count


def check_shape_safety(t: float, n: int = 96) -> ShapeReport:
    """Evaluate the owner's shape rule for the silhouette at time t."""
    extent = 1.5
    step = 2.0 * extent / (n - 1)
    mask = [[shape2d(-extent + ix * step, -extent + iy * step, t) < 0.0 for ix in range(n)] for iy in range(n)]
    pts = [(-extent + ix * step, -extent + iy * step) for iy in range(n) for ix in range(n) if mask[iy][ix]]
    reasons: list[str] = []
    if not pts:
        return ShapeReport(t, 0.0, 0, 0, 0.0, 0.0, False, ["empty"])
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    w = max(xs) - min(xs) + step
    h = max(ys) - min(ys) + step
    aspect = w / h if h > 0 else 99.0
    if not (ASPECT_MIN <= aspect <= ASPECT_MAX):
        reasons.append(f"aspect {aspect:.2f} outside [{ASPECT_MIN}, {ASPECT_MAX}]")

    comps = _components(mask)
    if comps != 1:
        reasons.append(f"{comps} separate pieces")

    cx = sum(xs) / len(xs)
    cy = sum(ys) / len(ys)
    samples = 180
    radii = []
    for k in range(samples):
        ang = 2.0 * math.pi * k / samples
        dx, dy = math.cos(ang), math.sin(ang)
        r = 0.0
        s = 0.0
        while s < 2.0 * extent:
            if shape2d(cx + dx * s, cy + dy * s, t) >= 0.0:
                break
            r = s
            s += step * 0.25
        radii.append(r)
    sm = [sum(radii[(k + j) % samples] for j in range(-3, 4)) / 7.0 for k in range(samples)]
    mean_r = sum(sm) / samples
    # minima / maxima of the radial profile
    peaks = []
    for k in range(samples):
        prev = sm[(k - 1) % samples]
        nxt = sm[(k + 1) % samples]
        if sm[k] >= prev and sm[k] > nxt and sm[k] > mean_r * 1.02:
            peaks.append(k)
    # keep only peaks separated from neighbours by a visible valley (>= 3% dip)
    kept: list[int] = []
    for p in peaks:
        if not kept:
            kept.append(p)
            continue
        q = kept[-1]
        valley = min(sm[j % samples] for j in range(q, p + 1))
        if valley < 0.97 * min(sm[p], sm[q]):
            kept.append(p)
        elif sm[p] > sm[q]:
            kept[-1] = p
    if len(kept) > 1:
        q, p = kept[-1], kept[0] + samples
        valley = min(sm[j % samples] for j in range(q, p + 1))
        if valley >= 0.97 * min(sm[kept[0]], sm[kept[-1]]):
            if sm[kept[0]] > sm[kept[-1]]:
                kept.pop()
            else:
                kept.pop(0)
    lobes = len(kept)
    peak_vals = [sm[k] for k in kept]
    if not (MIN_LOBES <= lobes <= MAX_LOBES):
        reasons.append(f"{lobes} lobes (need {MIN_LOBES}-{MAX_LOBES})")
    if lobes == 2:
        reasons.append("two-ball shape")

    med = sorted(sm)[samples // 2]
    protrusion = max(sm) / med if med > 0 else 99.0
    if protrusion > 1.45:
        reasons.append(f"long protrusion {protrusion:.2f}")

    balance = (min(peak_vals) / max(peak_vals)) if peak_vals else 0.0
    if peak_vals and balance < 0.70:
        reasons.append(f"unbalanced lobes {balance:.2f}")

    return ShapeReport(t, aspect, lobes, comps, protrusion, balance, not reasons, reasons)


# --- renderer selection -------------------------------------------------------
def hardware_gl_available(dri_dir: str = "/dev/dri") -> bool:
    """True only when a DRM render node exists.

    A bare card0 (QEMU std VGA and other display-only devices) is not a GPU.
    Treating it as one made the Breath shell start the GL path, fall back to
    software frames, and keep the mid-tier animation rate.
    """
    try:
        return any(name.startswith("renderD") for name in os.listdir(dri_dir))
    except OSError:
        return False


def choose_renderer(
    requested: str | None = None,
    *,
    has_gpu: bool | None = None,
    gl_failed_before: bool = False,
) -> str:
    """Return "gl" or "frames".

    * ``SIOS_GLASS_RENDERER=gl|frames`` (or *requested*) forces a path.
    * auto: use the GL shader only when a DRM GPU exists and GL did not fail
      earlier in this boot; otherwise play the pre-rendered frame loop (cheap on
      weak / GPU-less PCs, identical look).
    """
    req = (requested or os.environ.get("SIOS_GLASS_RENDERER", "auto")).strip().lower()
    if req in ("gl", "frames"):
        return req
    if gl_failed_before:
        return "frames"
    if has_gpu is None:
        has_gpu = hardware_gl_available()
    return "gl" if has_gpu else "frames"


def gl_failure_marker() -> Path:
    runtime = os.environ.get("XDG_RUNTIME_DIR") or "/tmp"
    return Path(runtime) / "sios-glass-gl-failed"


SPRITES = {
    "home": "home.png",
    "ready": "ready.png",
    "shell": "work_shell.png",
    "liquid": "work_liquid.png",
}


# --- silhouette analysis of the shipped artwork ---------------------------------
def read_png_alpha(path: Path) -> tuple[int, int, list[list[int]]]:
    """Minimal stdlib PNG reader: returns (w, h, alpha rows 0..255)."""
    import struct
    import zlib

    data = Path(path).read_bytes()
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("not a PNG")
    pos = 8
    idat = b""
    w = h = depth = ctype = 0
    while pos < len(data):
        ln, typ = struct.unpack(">I4s", data[pos : pos + 8])
        body = data[pos + 8 : pos + 8 + ln]
        if typ == b"IHDR":
            w, h, depth, ctype, _cm, _fm, interlace = struct.unpack(">IIBBBBB", body)
            if depth != 8 or interlace != 0 or ctype not in (4, 6):
                raise ValueError("unsupported PNG format")
        elif typ == b"IDAT":
            idat += body
        elif typ == b"IEND":
            break
        pos += 12 + ln
    raw = zlib.decompress(idat)
    ch = 4 if ctype == 6 else 2
    stride = w * ch
    rows: list[list[int]] = []
    prev = bytearray(stride)
    p = 0
    for _y in range(h):
        f = raw[p]
        line = bytearray(raw[p + 1 : p + 1 + stride])
        p += 1 + stride
        for i in range(stride):
            a = line[i - ch] if i >= ch else 0
            b = prev[i]
            c = prev[i - ch] if i >= ch else 0
            if f == 1:
                line[i] = (line[i] + a) & 255
            elif f == 2:
                line[i] = (line[i] + b) & 255
            elif f == 3:
                line[i] = (line[i] + (a + b) // 2) & 255
            elif f == 4:
                pa, pb, pc = abs(b - c), abs(a - c), abs(a + b - 2 * c)
                pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                line[i] = (line[i] + pr) & 255
        rows.append(list(line[ch - 1 :: ch]))
        prev = line
    return w, h, rows


def _largest_component(mask: list[list[bool]]) -> list[list[bool]]:
    h = len(mask)
    w = len(mask[0])
    seen = [[False] * w for _ in range(h)]
    best: list[tuple[int, int]] = []
    for y in range(h):
        for x in range(w):
            if mask[y][x] and not seen[y][x]:
                comp = []
                stack = [(x, y)]
                seen[y][x] = True
                while stack:
                    cx, cy = stack.pop()
                    comp.append((cx, cy))
                    for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                        nx, ny = cx + dx, cy + dy
                        if 0 <= nx < w and 0 <= ny < h and mask[ny][nx] and not seen[ny][nx]:
                            seen[ny][nx] = True
                            stack.append((nx, ny))
                if len(comp) > len(best):
                    best = comp
    out = [[False] * w for _ in range(h)]
    for x, y in best:
        out[y][x] = True
    return out


def _fill_holes(mask: list[list[bool]]) -> list[list[bool]]:
    h = len(mask)
    w = len(mask[0])
    outside = [[False] * w for _ in range(h)]
    stack = []
    for x in range(w):
        for y in (0, h - 1):
            if not mask[y][x] and not outside[y][x]:
                outside[y][x] = True
                stack.append((x, y))
    for y in range(h):
        for x in (0, w - 1):
            if not mask[y][x] and not outside[y][x]:
                outside[y][x] = True
                stack.append((x, y))
    while stack:
        cx, cy = stack.pop()
        for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            nx, ny = cx + dx, cy + dy
            if 0 <= nx < w and 0 <= ny < h and not mask[ny][nx] and not outside[ny][nx]:
                outside[ny][nx] = True
                stack.append((nx, ny))
    return [[mask[y][x] or not outside[y][x] for x in range(w)] for y in range(h)]


def sprite_silhouette(path: Path, step: int = 3, thresh: int = 110) -> list[list[bool]]:
    """Binary silhouette of a sprite (largest filled component), downsampled."""
    w, h, alpha = read_png_alpha(path)
    mask = [[alpha[y][x] >= thresh for x in range(0, w, step)] for y in range(0, h, step)]
    return _fill_holes(_largest_component(mask))


def analyse_mask(mask: list[list[bool]], label: str = "") -> ShapeReport:
    """Apply the owner's shape rule to a binary silhouette."""
    h = len(mask)
    w = len(mask[0]) if h else 0
    reasons: list[str] = []
    pts = [(x, y) for y in range(h) for x in range(w) if mask[y][x]]
    if not pts:
        return ShapeReport(0.0, 0.0, 0, 0, 0.0, 0.0, False, [f"{label}: empty"])
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    bw = max(xs) - min(xs) + 1
    bh = max(ys) - min(ys) + 1
    aspect = bw / bh
    if not (ASPECT_MIN <= aspect <= ASPECT_MAX):
        reasons.append(f"aspect {aspect:.2f} outside [{ASPECT_MIN}, {ASPECT_MAX}]")
    # solidity: a shape with a long thin protrusion has low area / bbox area? not used
    cx = sum(xs) / len(xs)
    cy = sum(ys) / len(ys)
    samples = 360
    radii = []
    maxs = max(w, h) * 1.5
    for k in range(samples):
        ang = 2.0 * math.pi * k / samples
        dx, dy = math.cos(ang), math.sin(ang)
        r = 0.0
        s = 0.0
        while s < maxs:
            xi, yi = int(round(cx + dx * s)), int(round(cy + dy * s))
            if not (0 <= xi < w and 0 <= yi < h) or not mask[yi][xi]:
                break
            r = s
            s += 0.5
        radii.append(r)
    win = 9
    sm = [sum(radii[(k + j) % samples] for j in range(-win, win + 1)) / (2 * win + 1) for k in range(samples)]
    mean_r = sum(sm) / samples
    peaks = [
        k for k in range(samples)
        if sm[k] >= sm[(k - 1) % samples] and sm[k] > sm[(k + 1) % samples] and sm[k] > mean_r * 1.02
    ]
    dip = 0.96
    kept: list[int] = []
    for p in peaks:
        if not kept:
            kept.append(p)
            continue
        q = kept[-1]
        valley = min(sm[j % samples] for j in range(q, p + 1))
        if valley < dip * min(sm[p], sm[q]):
            kept.append(p)
        elif sm[p] > sm[q]:
            kept[-1] = p
    if len(kept) > 1:
        q, p = kept[-1], kept[0] + samples
        valley = min(sm[j % samples] for j in range(q, p + 1))
        if valley >= dip * min(sm[kept[0]], sm[kept[-1]]):
            if sm[kept[0]] > sm[kept[-1]]:
                kept.pop()
            else:
                kept.pop(0)
    lobes = len(kept)
    peak_vals = [sm[k] for k in kept]
    if not (MIN_LOBES <= lobes <= MAX_LOBES):
        reasons.append(f"{lobes} lobes (need {MIN_LOBES}-{MAX_LOBES})")
    med = sorted(sm)[samples // 2]
    protrusion = max(sm) / med if med > 0 else 99.0
    if protrusion > 1.45:
        reasons.append(f"long protrusion {protrusion:.2f}")
    balance = (min(peak_vals) / max(peak_vals)) if peak_vals else 0.0
    if peak_vals and balance < 0.70:
        reasons.append(f"unbalanced lobes {balance:.2f}")
    rep = ShapeReport(0.0, aspect, lobes, 1, protrusion, balance, not reasons, reasons)
    return rep


def check_artwork_shapes() -> dict[str, ShapeReport]:
    """Run the shape rule on every shipped form sprite."""
    out = {}
    for name, sprite in (("home", "home"), ("ready", "ready"), ("working", "liquid")):
        # the working shell is a transparent glass outline; the liquid sprite
        # carries the full silhouette of the working form.
        out[name] = analyse_mask(sprite_silhouette(ASSET_DIR / SPRITES[sprite]), name)
    return out
