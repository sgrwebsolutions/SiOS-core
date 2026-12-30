"""GTK widget that shows the Breath evolved liquid-glass form.

Two renderers share one look:
* ``gl``     - Gtk.GLArea + the GLSL shader (assets/glass/glass.frag), live morph.
* ``frames`` - pre-rendered loop of the same animation (assets/glass/frames),
               drawn with Cairo; a single still frame when motion is off.

The GL path falls back to frames automatically on any error, and a marker file
written before the GL context is created makes the next start skip GL if the
previous attempt crashed the process.
"""

from __future__ import annotations

import math
import os
import time
from pathlib import Path
from typing import Any, Callable

from sios.ui.glassform import ASSET_DIR, choose_renderer, gl_failure_marker

FRAME_DIR = ASSET_DIR / "frames"

# Shared decoded-frame cache. A full 96-frame loop is about 100 MB of RGBA,
# so weak PCs keep a single still frame (glass_lite) and other tiers keep at
# most one loop per form.
_FRAME_CACHE: dict[str, list[Any]] = {}
_SCALED_FRAME_CACHE: dict[tuple[str, int, int, int], Any] = {}
_SCALED_CACHE_LIMIT = 64

# Per-tier animation budgets (Upgrade 103 / ADR 0179):
# weak = still sprite (0 FPS), mid = 2 FPS software / 10 FPS GL, strong = 4 FPS software / 15 FPS GL.
TIER_FPS_CAP: dict[str, dict[str, int]] = {
    "weak": {"frames": 0, "gl": 0},
    "mid": {"frames": 2, "gl": 10},
    "strong": {"frames": 4, "gl": 15},
}
IDLE_PAUSE_SECONDS: dict[str, float] = {
    "weak": 0.0,
    "mid": 6.0,
    "strong": 10.0,
}
ACTIVE_ANIM_STATES = frozenset({"working", "listening", "speaking"})


def tier_for_ram(ram_gb: float) -> str:
    if ram_gb < 3.0:
        return "weak"
    if ram_gb < 6.0:
        return "mid"
    return "strong"


def effective_animation_fps(*, base_fps: int, ram_gb: float, software_frames: bool) -> int:
    """Cap animation FPS by hardware tier and renderer."""
    if base_fps <= 0:
        return 0
    tier = tier_for_ram(ram_gb)
    cap = TIER_FPS_CAP[tier]["frames" if software_frames else "gl"]
    return min(int(base_fps), cap)


def idle_pause_seconds(ram_gb: float, *, software_frames: bool = True) -> float:
    """Return idle seconds after which passive breathing animation pauses."""
    tier = tier_for_ram(ram_gb)
    if tier == "weak":
        return 0.0
    if software_frames:
        return IDLE_PAUSE_SECONDS["mid"]
    return IDLE_PAUSE_SECONDS[tier]


def should_animate(
    *,
    animated: bool,
    idle_s: float,
    pause_after_s: float,
    window_active: bool,
    state: str,
) -> bool:
    """Return True only when the glass form should advance animation frames."""
    if not animated:
        return False
    norm_state = (state or "home").strip().lower()
    if norm_state in ACTIVE_ANIM_STATES:
        return window_active or norm_state == "working"
    if not window_active:
        return False
    if pause_after_s > 0.0 and idle_s >= pause_after_s:
        return False
    return True


def glass_lite_enabled() -> bool:
    """Weak PCs use one prerendered still: no animation loop, no live blur."""
    flag = os.environ.get("SIOS_GLASS_LITE", "").strip().lower()
    if flag in {"1", "true", "yes"}:
        return True
    if flag in {"0", "false", "no"}:
        return False
    if os.environ.get("SIOS_ONBOARD_TIER", "") == "weak":
        return True
    try:
        from sios.hardware import detect_hardware
        from sios.perf.profile import build_diet_plan

        hw = detect_hardware()
        plan = build_diet_plan(
            ram_gb=hw.ram_mb / 1024.0,
            cores=max(1, hw.cpu_cores),
            has_gpu=bool(getattr(hw, "gpus", None)),
        )
        return plan.ui_style == "glass_lite"
    except Exception:
        return False


def release_frame_cache(form: str | None = None) -> None:
    if form is None:
        _FRAME_CACHE.clear()
        _SCALED_FRAME_CACHE.clear()
    else:
        _FRAME_CACHE.pop(form, None)
        for k in [k for k in _SCALED_FRAME_CACHE if k[0] == form]:
            _SCALED_FRAME_CACHE.pop(k, None)


_STILL_SPRITE_FILES: dict[str, str] = {
    "home": "home.png",
    "ready": "ready.png",
    "working": "work_shell.png",
    "liquid": "work_liquid.png",
}


def still_sprite_path(form: str) -> Path | None:
    """Return the full-RGBA still sprite for *form* when available (zero banding on Weak PCs)."""
    fname = _STILL_SPRITE_FILES.get(form)
    if not fname:
        return None
    candidate = ASSET_DIR / fname
    return candidate if candidate.is_file() else None


def _cached_pixbufs(form: str, files: list[Path]) -> list[Any]:
    lite = glass_lite_enabled()
    key = f"{form}:{'still' if lite else 'loop'}"
    cached = _FRAME_CACHE.get(key)
    if cached:
        return cached
    import gi

    gi.require_version("GdkPixbuf", "2.0")
    from gi.repository import GdkPixbuf

    if lite:
        still = still_sprite_path(form)
        use = [still] if still is not None else files[:1]
    else:
        # Decimate software-Cairo frame loops to ~16 frames (~17 MiB vs ~100 MiB RGBA)
        stride = max(1, len(files) // 16) if len(files) > 16 else 1
        use = files[::stride]
    loaded = [GdkPixbuf.Pixbuf.new_from_file(str(f)) for f in use]
    _FRAME_CACHE[key] = loaded
    return loaded

# form display size: sprite pixels per widget "unit".  Each form is drawn at
# FORM_PX sprite pixels per `size` logical pixels.
FORM_UNITS = {
    # sprite pixels that correspond to the widget height
    # (smaller value = bigger form).  Sized so the form fills roughly the same
    # share of the screen as in the owner's "Breath evolved" mockup.
    "home": 480.0,
    "ready": 450.0,
    "working": 520.0,
}

MODE_IDS = {"home": 0, "working": 1, "ready": 2, "listening": 3, "speaking": 4, "mini": 0}


def frame_files(form: str) -> list[Path]:
    d = FRAME_DIR / form
    if not d.is_dir():
        return []
    return sorted(d.glob("*.png"))


class GlassFormView:
    """Wraps either a GLArea or a DrawingArea in a Gtk.Stack."""

    def __init__(
        self,
        Gtk: Any,
        *,
        form: str,
        width: int,
        height: int,
        renderer: str,
        animated: bool,
        state_getter: Callable[[], tuple[str, float]],
    ) -> None:
        self.Gtk = Gtk
        self.form = form  # home / ready / working
        self.renderer = renderer
        self.animated = animated and not glass_lite_enabled()
        self.state_getter = state_getter
        self.t0 = time.monotonic()
        self.gl_area: Any = None
        self.gl_renderer: Any = None
        self.frames: list[Any] = []
        self.liquid_frames: list[Any] = []
        self.frame_area: Any = None
        self.failed = False
        self._last_render_key: tuple[Any, ...] | None = None
        self._gdk: Any = None
        self._gdk_pixbuf: Any = None

        stack = Gtk.Stack()
        stack.set_size_request(width, height)
        stack.set_halign(Gtk.Align.CENTER)
        stack.set_valign(Gtk.Align.CENTER)
        self.stack = stack
        self._build_frames(width, height)
        if renderer == "gl":
            self._build_gl(width, height)
        stack.set_visible_child_name("gl" if self.gl_area is not None else "frames")

    @property
    def widget(self) -> Any:
        return self.stack

    @property
    def active_renderer(self) -> str:
        return "gl" if self.stack.get_visible_child_name() == "gl" else "frames"

    # -- frames -------------------------------------------------------------
    def _build_frames(self, width: int, height: int) -> None:
        Gtk = self.Gtk
        da = Gtk.DrawingArea()
        da.set_content_width(width)
        da.set_content_height(height)
        da.set_draw_func(self._draw_frame)
        self.frame_area = da
        self.stack.add_named(da, "frames")

    def _load_frames(self) -> None:
        if self.frames:
            return
        import gi

        gi.require_version("GdkPixbuf", "2.0")
        from gi.repository import GdkPixbuf

        state, _ = self.state_getter()
        form = self._frame_form(state)
        files = frame_files(form)
        if not files:
            # fall back to the still sprite
            from sios.ui.glassform import SPRITES

            name = {"home": "home", "ready": "ready", "working": "shell"}[form]
            files = [ASSET_DIR / SPRITES[name]]
        self.frames = _cached_pixbufs(form, files)
        self.frames_form = form

    def _frame_form(self, state: str) -> str:
        if self.form == "working":
            return "working"
        if self.form == "ready":
            return "ready"
        return "home"

    def _load_liquid(self) -> None:
        if self.liquid_frames:
            return
        import gi

        gi.require_version("GdkPixbuf", "2.0")
        from gi.repository import GdkPixbuf

        files = frame_files("liquid") or [ASSET_DIR / "work_liquid.png"]
        self.liquid_frames = _cached_pixbufs("liquid", files)

    def compute_render_key(self, now: float | None = None) -> tuple[Any, ...]:
        """Return a comparable key for render-only-on-change dirty detection."""
        state, progress = self.state_getter()
        form = self._frame_form(state)
        elapsed = max(0.0, (time.monotonic() if now is None else now) - self.t0)
        if self.active_renderer == "gl":
            tick = int(elapsed * 30.0) if self.animated else 0
            return ("gl", form, state, round(float(progress), 3), tick)
        n = len(self.frames)
        idx = int(elapsed * FRAME_FPS) % n if (self.animated and n > 1) else 0
        wave_tick = int(elapsed * FRAME_FPS) if (self.animated and form == "working") else 0
        return ("frames", form, state, round(float(progress), 3), idx, wave_tick)

    def needs_redraw(self, now: float | None = None) -> bool:
        """Return True iff the visible frame, state, or progress changed since last draw."""
        return self.compute_render_key(now) != self._last_render_key

    def _get_gdk_mods(self) -> tuple[Any, Any]:
        if self._gdk is None or self._gdk_pixbuf is None:
            import gi

            gi.require_version("GdkPixbuf", "2.0")
            from gi.repository import Gdk, GdkPixbuf

            self._gdk = Gdk
            self._gdk_pixbuf = GdkPixbuf
        return self._gdk, self._gdk_pixbuf

    def _scaled_pixbuf(self, form: str, idx: int, pb: Any, scale: float, GdkPixbuf: Any) -> Any:
        sw = max(1, int(round(pb.get_width() * scale)))
        sh = max(1, int(round(pb.get_height() * scale)))
        key = (form, idx, sw, sh)
        cached = _SCALED_FRAME_CACHE.get(key)
        if cached is not None:
            return cached
        if len(_SCALED_FRAME_CACHE) >= _SCALED_CACHE_LIMIT:
            _SCALED_FRAME_CACHE.clear()
        scaled = pb.scale_simple(sw, sh, GdkPixbuf.InterpType.BILINEAR)
        if scaled is None:
            return pb
        _SCALED_FRAME_CACHE[key] = scaled
        return scaled

    def _draw_frame(self, _area: Any, cr: Any, width: int, height: int) -> None:
        try:
            Gdk, GdkPixbuf = self._get_gdk_mods()

            state, progress = self.state_getter()
            form = self._frame_form(state)
            if self.frames and getattr(self, "frames_form", None) != form:
                self.frames = []
            self._load_frames()
            n = len(self.frames)
            if n == 0:
                return
            now = time.monotonic()
            elapsed = now - self.t0
            idx = int(elapsed * FRAME_FPS) % n if (self.animated and n > 1) else 0
            wave_tick = int(elapsed * FRAME_FPS) if (self.animated and form == "working") else 0
            self._last_render_key = ("frames", form, state, round(float(progress), 3), idx, wave_tick)
            pb = self.frames[idx]
            units = FORM_UNITS[form]
            scale = height / units
            cx, cy = SPRITE_CENTERS[form]
            x = width / 2.0 - cx * scale
            y = height / 2.0 - cy * scale

            def paint(p: Any) -> None:
                sp = self._scaled_pixbuf(form, idx, p, scale, GdkPixbuf)
                cr.save()
                if sp is not p:
                    Gdk.cairo_set_source_pixbuf(cr, sp, round(x), round(y))
                else:
                    cr.translate(x, y)
                    cr.scale(scale, scale)
                    Gdk.cairo_set_source_pixbuf(cr, p, 0, 0)
                cr.paint()
                cr.restore()

            if form == "working":
                self._load_liquid()
                liq = self.liquid_frames[idx % len(self.liquid_frames)]
                prog = min(1.0, max(0.0, progress))
                top, bot = 37.0, 435.0
                level = bot - (bot - top) * prog
                t = elapsed if self.animated else 0.0
                fade = min(1.0, prog / 0.12) * min(1.0, (1.0 - prog) / 0.12)

                def surf(sx: float) -> float:
                    xn = (sx - cx) / 170.0
                    return level + fade * (4.0 * math.sin(xn * 2.2 + t * 1.6) + 1.8 * math.sin(xn * 4.1 - t * 2.3))

                xs = list(range(0, liq.get_width() + 8, 8))
                cr.save()
                cr.translate(x, y)
                cr.scale(scale, scale)
                cr.move_to(xs[0], surf(xs[0]))
                for sx in xs[1:]:
                    cr.line_to(sx, surf(sx))
                cr.line_to(liq.get_width() + 20, liq.get_height() + 20)
                cr.line_to(-20, liq.get_height() + 20)
                cr.close_path()
                cr.clip()
                Gdk.cairo_set_source_pixbuf(cr, liq, 0, 0)
                cr.paint()
                cr.restore()
                if 0.02 < prog < 0.985:
                    cr.save()
                    cr.translate(x, y)
                    cr.scale(scale, scale)
                    cr.move_to(xs[0], surf(xs[0]))
                    for sx in xs[1:]:
                        cr.line_to(sx, surf(sx))
                    cr.set_line_width(3.0)
                    cr.set_source_rgba(1.0, 0.94, 0.93, 0.7)
                    cr.stroke()
                    cr.restore()
            paint(pb)
        except Exception:
            pass

    # -- GL --------------------------------------------------------------------
    def _build_gl(self, width: int, height: int) -> None:
        Gtk = self.Gtk
        area = Gtk.GLArea()
        area.set_size_request(width, height)
        try:
            area.set_has_depth_buffer(False)
            area.set_has_stencil_buffer(False)
        except Exception:
            pass
        area.connect("realize", self._on_realize)
        area.connect("render", self._on_render)
        self.gl_area = area
        self.stack.add_named(area, "gl")

    def _fallback(self, why: str) -> None:
        self.failed = True
        try:
            gl_failure_marker().write_text(why[:500], encoding="utf-8")
        except OSError:
            pass
        self.stack.set_visible_child_name("frames")

    def _on_realize(self, area: Any) -> None:
        marker = gl_failure_marker()
        try:
            marker.write_text("gl init in progress", encoding="utf-8")
        except OSError:
            pass
        try:
            area.make_current()
            if area.get_error() is not None:
                raise RuntimeError(str(area.get_error()))
            from sios.ui.glassgl import GlassGLRenderer

            self.gl_renderer = GlassGLRenderer()
            self.gl_renderer.init()
        except Exception as exc:  # noqa: BLE001
            self._fallback(f"realize: {exc}")
            return
        try:
            marker.unlink()
        except OSError:
            pass

    def _on_render(self, area: Any, _ctx: Any) -> bool:
        if self.failed or self.gl_renderer is None:
            return True
        try:
            state, progress = self.state_getter()
            mode = MODE_IDS.get(state, 0)
            form = self._frame_form(state)
            tex = {"home": "home", "ready": "ready", "working": "shell"}[form]
            if self.form == "home" and state in ("listening", "speaking"):
                mode = MODE_IDS[state]
            scale_factor = area.get_scale_factor()
            w = int(area.get_width() * scale_factor)
            h = int(area.get_height() * scale_factor)
            now = time.monotonic()
            t = (now - self.t0) if self.animated else 0.0
            tick = int(t * 30.0) if self.animated else 0
            self._last_render_key = ("gl", form, state, round(float(progress), 3), tick)
            units = FORM_UNITS[form]
            self.gl_renderer.draw(
                w, h, mode=mode if form != "working" else 1, time_s=t, progress=progress,
                form=tex, sprite_units=(h / units),
            )
        except Exception as exc:  # noqa: BLE001
            self._fallback(f"render: {exc}")
        return True

    def queue_draw(self) -> None:
        if self.active_renderer == "gl" and self.gl_area is not None:
            self.gl_area.queue_render()
        else:
            self.frame_area.queue_draw()

    def get_mapped(self) -> bool:
        return bool(self.stack.get_mapped())


FRAME_FPS = 12.0

SPRITE_CENTERS = {
    "home": (291.0, 219.0),
    "ready": (291.5, 239.0),
    "working": (290.5, 236.0),
}


def resolve_renderer() -> str:
    marker = gl_failure_marker()
    failed_before = marker.exists()
    if failed_before:
        try:
            marker.unlink()
        except OSError:
            pass
    return choose_renderer(gl_failed_before=failed_before)
