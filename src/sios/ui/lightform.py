"""Cairo renderer for the Breath evolved pebble light form.

Design invariant (owner requirement):
The light form is ALWAYS wide and rounded (pebble / cloud / flat-bottomed dome),
NEVER tall, elongated, or pointy. We enforce width / height >= 1.55 across all
states and animation phases and verify this in unit tests.
"""

from __future__ import annotations

import math
from typing import Any


def pebble_bounds(state: str, phase: float, width: float, height: float) -> tuple[float, float, float, float]:
    """Return (cx, cy, rx, ry) for the light form, guaranteeing rx / ry >= 1.55."""
    cx = width * 0.5
    cy = height * 0.52

    if state == "working":
        # Wide flat-bottomed glass dome (aspect ~ 2.05)
        rx = min(width * 0.42, height * 0.86)
        ry = rx / 2.02
    elif state == "ready":
        # Wide blooming pebble (aspect ~ 1.78)
        pulse = 1.0 + 0.03 * math.sin(phase * 1.4)
        rx = min(width * 0.40, height * 0.78) * pulse
        ry = rx / 1.76
    elif state == "listening":
        pulse = 1.0 + 0.035 * math.sin(phase * 3.0)
        rx = min(width * 0.36, height * 0.72) * pulse
        ry = rx / 1.66
    elif state == "mini":
        rx = min(width * 0.42, height * 0.72)
        ry = rx / 1.62
    else:
        # home (idle breathing)
        breath = 1.0 + 0.025 * math.sin(phase * 1.2)
        rx = min(width * 0.35, height * 0.70) * breath
        ry = rx / 1.62

    # Hard geometric invariant: always wide and rounded
    if ry > 0 and (rx / ry) < 1.55:
        ry = rx / 1.55
    return cx, cy, rx, ry


def _trace_pebble_path(cr: Any, cx: float, cy: float, rx: float, ry: float, state: str, phase: float) -> None:
    """Trace a smooth closed cubic-Bezier wide pebble or flat-bottomed dome."""
    cr.new_path()
    if state == "working":
        # Flat-bottomed rounded glass dome (matches G2-working.png)
        bottom_y = cy + ry * 0.78
        top_y = cy - ry * 0.96
        cr.move_to(cx - rx * 0.62, bottom_y)
        cr.curve_to(cx - rx * 1.04, bottom_y, cx - rx * 1.02, cy - ry * 0.10, cx - rx * 0.56, cy - ry * 0.62)
        cr.curve_to(cx - rx * 0.22, top_y, cx + rx * 0.22, top_y, cx + rx * 0.56, cy - ry * 0.62)
        cr.curve_to(cx + rx * 1.02, cy - ry * 0.10, cx + rx * 1.04, bottom_y, cx + rx * 0.62, bottom_y)
        cr.close_path()
        return

    # Wide organic double-lobed pebble (matches G1-home.png & G3-ready.png)
    wobble = 0.04 * math.sin(phase * 1.1) if state != "mini" else 0.0
    waist_top = 0.66 if state == "ready" else (0.78 + wobble)
    waist_bot = 0.72 if state == "ready" else (0.82 - wobble)
    left_y = cy - ry * (0.04 if state != "ready" else 0.0)
    right_y = cy + ry * (0.06 if state != "ready" else 0.0)

    cr.move_to(cx - rx, left_y)
    # Top-left lobe -> soft waist
    cr.curve_to(cx - rx, cy - ry * 1.06, cx - rx * 0.28, cy - ry * 1.08, cx, cy - ry * waist_top)
    # Soft waist -> top-right lobe
    cr.curve_to(cx + rx * 0.30, cy - ry * 1.04, cx + rx, cy - ry * 0.98, cx + rx, right_y)
    # Bottom-right lobe -> bottom waist
    cr.curve_to(cx + rx, cy + ry * 1.02, cx + rx * 0.30, cy + ry * 1.06, cx, cy + ry * waist_bot)
    # Bottom waist -> bottom-left lobe
    cr.curve_to(cx - rx * 0.30, cy + ry * 1.08, cx - rx, cy + ry * 1.02, cx - rx, left_y)
    cr.close_path()


def draw_lightform(
    cr: Any,
    width: float,
    height: float,
    *,
    state: str = "home",
    phase: float = 0.0,
    progress: float = 0.5,
) -> None:
    """Draw the Breath evolved coral->periwinkle glossy pebble light form on a Cairo context."""
    import cairo

    cx, cy, rx, ry = pebble_bounds(state, phase, width, height)

    # 1. Soft outer ambient glow / drop shadow
    glow = cairo.RadialGradient(cx, cy + ry * 0.12, rx * 0.25, cx, cy + ry * 0.12, rx * 1.28)
    glow.add_color_stop_rgba(0.0, 0.96, 0.64, 0.64, 0.22 if state != "ready" else 0.34)
    glow.add_color_stop_rgba(0.55, 0.58, 0.67, 0.98, 0.14 if state != "ready" else 0.24)
    glow.add_color_stop_rgba(1.0, 0.58, 0.67, 0.98, 0.0)
    cr.save()
    cr.set_source(glow)
    cr.rectangle(0, 0, width, height)
    cr.fill()
    cr.restore()

    # 2. Listening concentric shimmer halo
    if state == "listening":
        for i in range(2):
            t = (phase * 0.6 + i * 0.5) % 1.0
            scale = 1.02 + t * 0.28
            alpha = (1.0 - t) * 0.35
            cr.save()
            _trace_pebble_path(cr, cx, cy, rx * scale, ry * scale, "home", phase)
            cr.set_source_rgba(0.62, 0.69, 0.97, alpha)
            cr.set_line_width(2.2)
            cr.stroke()
            cr.restore()

    # 3. Main shape body
    cr.save()
    _trace_pebble_path(cr, cx, cy, rx, ry, state, phase)

    if state == "working":
        # Frosted translucent glass vessel
        vessel = cairo.LinearGradient(cx, cy - ry, cx, cy + ry)
        vessel.add_color_stop_rgba(0.0, 1.0, 1.0, 1.0, 0.68)
        vessel.add_color_stop_rgba(1.0, 0.92, 0.93, 0.97, 0.52)
        cr.set_source(vessel)
        cr.fill_preserve()

        # Clip to dome and fill coral->periwinkle liquid from bottom up to progress
        cr.save()
        cr.clip()
        p = max(0.05, min(1.0, float(progress)))
        bottom_y = cy + ry * 0.78
        top_y = cy - ry * 0.96
        fill_y = bottom_y - (bottom_y - top_y) * p

        liq = cairo.LinearGradient(cx - rx, fill_y, cx + rx, bottom_y)
        liq.add_color_stop_rgba(0.0, 1.0, 0.61, 0.50, 0.92)    # coral
        liq.add_color_stop_rgba(0.52, 0.91, 0.63, 0.78, 0.92)  # warm rose
        liq.add_color_stop_rgba(1.0, 0.57, 0.68, 0.98, 0.94)   # periwinkle
        cr.set_source(liq)
        cr.rectangle(cx - rx * 1.1, fill_y, rx * 2.2, bottom_y - fill_y + 4)
        cr.fill()

        # Crisp luminous horizontal fill line / meniscus
        cr.set_source_rgba(1.0, 1.0, 1.0, 0.72)
        cr.set_line_width(2.2)
        cr.move_to(cx - rx * 1.05, fill_y)
        cr.line_to(cx + rx * 1.05, fill_y)
        cr.stroke()
        cr.restore()

        # Glass rim stroke
        _trace_pebble_path(cr, cx, cy, rx, ry, state, phase)
        cr.set_source_rgba(1.0, 1.0, 1.0, 0.88)
        cr.set_line_width(2.2)
        cr.stroke()
    else:
        # Coral -> rose -> periwinkle glossy gradient
        shift = 0.08 * math.sin(phase * 2.4) if state == "listening" else 0.0
        grad = cairo.LinearGradient(cx - rx * (0.95 + shift), cy - ry * 0.35, cx + rx * (0.95 - shift), cy + ry * 0.45)
        grad.add_color_stop_rgba(0.0, 1.0, 0.66, 0.54, 0.95)     # coral
        grad.add_color_stop_rgba(0.46, 0.93, 0.68, 0.80, 0.92)   # soft rose
        grad.add_color_stop_rgba(1.0, 0.58, 0.69, 0.98, 0.96)    # periwinkle
        cr.set_source(grad)
        cr.fill_preserve()

        # Soft white translucent glass rim
        cr.set_source_rgba(1.0, 1.0, 1.0, 0.82)
        cr.set_line_width(2.4 if state != "mini" else 1.5)
        cr.stroke()

    cr.restore()

    # 4. Glossy inner specular highlight arc (top-left glass sheen)
    cr.save()
    _trace_pebble_path(cr, cx, cy, rx * 0.88, ry * 0.82, state, phase)
    cr.clip()
    sheen = cairo.RadialGradient(cx - rx * 0.42, cy - ry * 0.52, rx * 0.04, cx - rx * 0.30, cy - ry * 0.30, rx * 0.72)
    sheen.add_color_stop_rgba(0.0, 1.0, 1.0, 1.0, 0.62)
    sheen.add_color_stop_rgba(0.55, 1.0, 1.0, 1.0, 0.18)
    sheen.add_color_stop_rgba(1.0, 1.0, 1.0, 1.0, 0.0)
    cr.set_source(sheen)
    cr.rectangle(cx - rx, cy - ry, rx * 2, ry * 2)
    cr.fill()
    cr.restore()
