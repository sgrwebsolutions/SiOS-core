"""Tests for Upgrade 88: Scroll-safe Breath GTK4 Settings drawer (ADR 0164)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from sios.ui.app import _BreathAppMixin

REPO_ROOT = Path(__file__).resolve().parents[1]


def _has_gtk4() -> bool:
    try:
        import gi

        gi.require_version("Gtk", "4.0")
        from gi.repository import Gtk  # noqa: F401

        return True
    except Exception:
        return False


class TestSettingsDrawerScrollU88(unittest.TestCase):
    """Verify Breath Settings drawer uses Gtk.ScrolledWindow and renders cleanly at 1024x768."""

    def test_01_source_wiring_and_theme_css(self) -> None:
        app_src = (REPO_ROOT / "src" / "sios" / "ui" / "app.py").read_text(encoding="utf-8")
        self.assertIn("def _compute_settings_max_height", app_src)
        self.assertIn("sios-settings-drawer", app_src)
        self.assertIn("sios-settings-scroll", app_src)
        self.assertIn("sios-settings-body", app_src)
        self.assertIn("self.settings_scroll = scroll", app_src)

        # Theme overlays cover Default/Dark/Warm/High-Contrast scrollbars
        dark_css = _BreathAppMixin._build_theme_css_overlays(dark_mode=True, warm_screen=False, high_contrast=False)
        warm_light_css = _BreathAppMixin._build_theme_css_overlays(dark_mode=False, warm_screen=True, high_contrast=False)
        warm_dark_css = _BreathAppMixin._build_theme_css_overlays(dark_mode=True, warm_screen=True, high_contrast=False)
        hc_css = _BreathAppMixin._build_theme_css_overlays(dark_mode=False, warm_screen=False, high_contrast=True)
        for css in (dark_css, warm_light_css, warm_dark_css, hc_css):
            self.assertIn("sios-settings-scroll", css)
            self.assertIn("scrollbar", css)

    def test_02_max_height_scaling_for_short_viewports(self) -> None:
        class _DummyWin:
            def __init__(self, h: int) -> None:
                self._h = h

            def get_height(self) -> int:
                return self._h

            def get_default_size(self) -> tuple[int, int]:
                return (1024, self._h)

        mixin = _BreathAppMixin()
        for win_h, expected_lo, expected_hi in (
            (1080, 440, 480),
            (800, 440, 480),
            (768, 440, 480),
            (600, 350, 390),
            (480, 220, 260),
            (0, 420, 460),
        ):
            mixin.win = _DummyWin(win_h)
            mh = mixin._compute_settings_max_height()
            self.assertGreaterEqual(mh, expected_lo, f"win_h={win_h} got {mh}")
            self.assertLessEqual(mh, expected_hi, f"win_h={win_h} got {mh}")

    @unittest.skipUnless(_has_gtk4(), "GTK4 not available")
    def test_03_live_gtk4_scrolled_settings_drawer_at_1024x768(self) -> None:
        probe = r'''
import json, os, sys
import gi
gi.require_version("Gtk", "4.0")
from gi.repository import Gtk, GLib

from sios.ui.app import launch_breath_ui

result = {"ok": False}

def _walk(widget):
    yield widget
    child = widget.get_first_child() if hasattr(widget, "get_first_child") else None
    while child is not None:
        yield from _walk(child)
        child = child.get_next_sibling()

def _collect_texts(widget):
    texts = []
    for w in _walk(widget):
        if hasattr(w, "get_label") and callable(w.get_label):
            lbl = w.get_label()
            if lbl:
                texts.append(str(lbl))
        if hasattr(w, "get_text") and callable(w.get_text) and not isinstance(w, Gtk.Entry):
            txt = w.get_text()
            if txt:
                texts.append(str(txt))
    return texts

orig_run = Gtk.Application.run

def _hook_run(self, *args, **kwargs):
    def _inspect():
        wins = self.get_windows()
        if not wins:
            return True
        win = wins[0]
        win.set_default_size(1024, 768)
        win.set_size_request(1024, 768)
        # Click the real Settings button
        clicked = False
        for w in _walk(win):
            if isinstance(w, Gtk.Button) and w.get_label() == "Settings" and w.get_visible():
                w.emit("clicked")
                clicked = True
                break
        if not clicked:
            attempts[0] += 1
            if attempts[0] < 12:
                GLib.timeout_add(250, _inspect)
                return False
            result["error"] = "Settings button not found"
            self.quit()
            return False

        def _after_layout():
            sb = None
            for w in _walk(win):
                if hasattr(w, "has_css_class") and w.has_css_class("sios-settings-drawer"):
                    sb = w
                    break
            if sb is None:
                result["error"] = "sios-settings-drawer not found"
                self.quit()
                return False
            scrolls = [w for w in _walk(sb) if isinstance(w, Gtk.ScrolledWindow)]
            texts = _collect_texts(sb)
            joined = " | ".join(texts)
            h_pol, v_pol = scrolls[0].get_policy() if scrolls else (None, None)
            alloc_h = sb.get_height()
            win_h = win.get_height() or 768
            result.update({
                "ok": True,
                "visible": bool(sb.get_visible()),
                "scrolled_count": len(scrolls),
                "h_policy_never": h_pol == Gtk.PolicyType.NEVER if scrolls else False,
                "v_policy_auto": v_pol == Gtk.PolicyType.AUTOMATIC if scrolls else False,
                "max_content_height": scrolls[0].get_max_content_height() if scrolls else 0,
                "drawer_height": alloc_h,
                "win_height": win_h,
                "has_header": "SiOS Settings" in joined,
                "has_close": "Close" in texts,
                "has_display_theme": ("Text size:" in joined and "Dark mode:" in joined),
                "has_sound_voice": ("Voice:" in joined and "Voice replies:" in joined),
                "has_ants": "Community fixes (Ants):" in joined,
                "has_borrow_power": "Borrow Power:" in joined,
                "has_self_improve": "Self-improvement:" in joined,
                "has_privacy_receipt": "Weekly privacy receipt:" in joined,
            })
            # Click Close button and verify drawer hides
            close_clicked = False
            for w in _walk(sb):
                if isinstance(w, Gtk.Button) and w.get_label() == "Close":
                    w.emit("clicked")
                    close_clicked = True
                    break
            result["close_clicked"] = close_clicked
            result["hidden_after_close"] = not bool(sb.get_visible())
            self.quit()
            return False

        GLib.timeout_add(450, _after_layout)
        return False

    attempts = [0]
    GLib.timeout_add(550, _inspect)
    return orig_run(self, *args, **kwargs)

Gtk.Application.run = _hook_run
launch_breath_ui()
print("PROBE_JSON:" + json.dumps(result))
'''
        with tempfile.TemporaryDirectory() as td:
            env = dict(os.environ)
            env["HOME"] = td
            env["SIOS_HOME"] = str(Path(td) / ".sios")
            env["SIOS_SKIP_WELCOME"] = "1"
            env["GSK_RENDERER"] = "cairo"
            env["GDK_BACKEND"] = "x11"
            env["PYTHONPATH"] = str(REPO_ROOT / "src")
            cmd = ["xvfb-run", "-a", "-s", "-screen 0 1024x768x24", sys.executable, "-c", probe]
            proc = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=30)
            out = proc.stdout + "\n" + proc.stderr
            marker = "PROBE_JSON:"
            self.assertIn(marker, out, f"Probe failed (rc={proc.returncode}): {out[-1200:]}")
            payload = json.loads(out.split(marker, 1)[1].splitlines()[0])
            self.assertTrue(payload.get("ok"), payload)
            self.assertTrue(payload.get("visible"), payload)
            self.assertGreaterEqual(payload.get("scrolled_count", 0), 1, payload)
            self.assertTrue(payload.get("h_policy_never"), payload)
            self.assertTrue(payload.get("v_policy_auto"), payload)
            self.assertLessEqual(payload.get("max_content_height", 9999), 480, payload)
            self.assertLess(payload.get("drawer_height", 9999), payload.get("win_height", 768) - 100, payload)
            for key in (
                "has_header",
                "has_close",
                "has_display_theme",
                "has_sound_voice",
                "has_ants",
                "has_borrow_power",
                "has_self_improve",
                "has_privacy_receipt",
                "close_clicked",
                "hidden_after_close",
            ):
                self.assertTrue(payload.get(key), f"Missing {key}: {payload}")


if __name__ == "__main__":
    unittest.main()
