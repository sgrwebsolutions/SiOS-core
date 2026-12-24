"""Stage 5b: liquid-glass form - owner shape rule, renderer choice and GL fallback."""

from __future__ import annotations

import math
import os
import tempfile
import unittest
from pathlib import Path

from sios.ui import glassform
from sios.ui.glassform import (
    ASSET_DIR,
    analyse_mask,
    check_artwork_shapes,
    choose_renderer,
    sprite_silhouette,
)


def _mask(fn, n: int = 120) -> list[list[bool]]:
    return [[fn((x - n / 2) / (n / 4), (y - n / 2) / (n / 4)) for x in range(n)] for y in range(n)]


class ShapeRuleTests(unittest.TestCase):
    def test_shipped_artwork_obeys_owner_shape_rule(self) -> None:
        reports = check_artwork_shapes()
        self.assertEqual(set(reports), {"home", "ready", "working"})
        for name, rep in reports.items():
            with self.subTest(form=name):
                self.assertTrue(rep.ok, f"{name}: {rep.reasons}")
                self.assertGreaterEqual(rep.aspect, 0.8)
                self.assertLessEqual(rep.aspect, 1.25)
                self.assertIn(rep.lobes, (3, 4, 5))

    def test_rejects_phallic_capsule(self) -> None:
        m = _mask(
            lambda x, y: (abs(x) < 0.35 and abs(y) < 1.3)
            or math.hypot(x, y - 1.3) < 0.35
            or math.hypot(x, y + 1.3) < 0.35
        )
        rep = analyse_mask(m)
        self.assertFalse(rep.ok)

    def test_rejects_two_ball_shape(self) -> None:
        m = _mask(lambda x, y: math.hypot(x + 0.6, y) < 0.62 or math.hypot(x - 0.6, y) < 0.62)
        rep = analyse_mask(m)
        self.assertFalse(rep.ok)
        # peanut / two-lobe horizontal blob like the rejected stage 5 pebble
        m2 = _mask(lambda x, y: math.hypot(x + 0.7, y) < 0.75 or math.hypot(x - 0.7, y) < 0.75)
        self.assertFalse(analyse_mask(m2).ok)

    def test_rejects_featureless_blob_and_long_protrusion(self) -> None:
        self.assertFalse(analyse_mask(_mask(lambda x, y: math.hypot(x, y) < 1.2)).ok)
        star = _mask(
            lambda x, y: math.hypot(x, y) < 0.8 or (abs(x) < 0.18 and -2.0 < y < 0)
        )
        self.assertFalse(analyse_mask(star).ok)

    def test_animation_frames_keep_shape_rule(self) -> None:
        try:
            from PIL import Image
        except ImportError:  # pragma: no cover
            self.skipTest("Pillow not installed")
        frames_dir = ASSET_DIR / "frames"
        checked = 0
        for form, sub in (("home", "home"), ("ready", "ready"), ("working", "liquid")):
            files = sorted((frames_dir / sub).glob("*.png"))
            self.assertGreater(len(files), 1, f"missing fallback frames for {form}")
            for f in files[::8]:
                im = Image.open(f).convert("RGBA")
                with tempfile.TemporaryDirectory() as td:
                    p = Path(td) / "f.png"
                    im.save(p)
                    rep = analyse_mask(sprite_silhouette(p))
                with self.subTest(form=form, frame=f.name):
                    self.assertTrue(rep.ok, f"{form}/{f.name}: {rep.reasons}")
                checked += 1
        self.assertGreater(checked, 10)


class RendererChoiceTests(unittest.TestCase):
    def test_auto_uses_frames_without_gpu(self) -> None:
        self.assertEqual(choose_renderer("auto", has_gpu=False), "frames")
        self.assertEqual(choose_renderer("auto", has_gpu=True), "gl")

    def test_previous_gl_failure_forces_frames(self) -> None:
        self.assertEqual(choose_renderer("auto", has_gpu=True, gl_failed_before=True), "frames")

    def test_explicit_override(self) -> None:
        self.assertEqual(choose_renderer("gl", has_gpu=False), "gl")
        self.assertEqual(choose_renderer("frames", has_gpu=True), "frames")

    def test_no_dri_device_means_no_gpu(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            self.assertFalse(glassform.hardware_gl_available(td))
            Path(td, "renderD128").touch()
            self.assertTrue(glassform.hardware_gl_available(td))
        self.assertFalse(glassform.hardware_gl_available("/nonexistent/dri"))


class GLFallbackTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.old = os.environ.get("XDG_RUNTIME_DIR")
        os.environ["XDG_RUNTIME_DIR"] = self.tmp.name
        self.old_r = os.environ.pop("SIOS_GLASS_RENDERER", None)

    def tearDown(self) -> None:
        if self.old is None:
            os.environ.pop("XDG_RUNTIME_DIR", None)
        else:
            os.environ["XDG_RUNTIME_DIR"] = self.old
        if self.old_r is not None:
            os.environ["SIOS_GLASS_RENDERER"] = self.old_r
        self.tmp.cleanup()

    def test_crash_marker_from_previous_start_switches_to_frames_once(self) -> None:
        from sios.ui.glasswidget import resolve_renderer

        marker = glassform.gl_failure_marker()
        marker.write_text("gl init in progress")  # left behind by a crashed GL start
        old = glassform.hardware_gl_available
        glassform.hardware_gl_available = lambda dri_dir="/dev/dri": True  # type: ignore[assignment]
        try:
            self.assertEqual(resolve_renderer(), "frames")
            self.assertFalse(marker.exists())
            self.assertEqual(resolve_renderer(), "gl")
        finally:
            glassform.hardware_gl_available = old  # type: ignore[assignment]

    def test_shader_and_assets_are_shipped(self) -> None:
        self.assertTrue((ASSET_DIR / "glass.frag").is_file())
        for n in ("home.png", "ready.png", "work_shell.png", "work_liquid.png"):
            self.assertTrue((ASSET_DIR / n).is_file(), n)

    def test_gl_renderer_errors_are_catchable(self) -> None:
        from sios.ui.glassgl import GlassGLError

        self.assertTrue(issubclass(GlassGLError, RuntimeError))


if __name__ == "__main__":
    unittest.main()
