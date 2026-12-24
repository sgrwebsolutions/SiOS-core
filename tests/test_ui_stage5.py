"""Unit tests for Stage 5 Breath evolved UI state machine, pebble geometry, SVG icons, and session fallback."""

from __future__ import annotations

import unittest

from sios.helper.detector import HelperOffer
from sios.ui.icons import FILE_ICONS, FOLDER_ICONS, file_icon_path, folder_icon_path
from sios.ui.lightform import draw_lightform, pebble_bounds
from sios.ui.session import run_session_supervisor
from sios.ui.state import (
    THEMES,
    ComfortMotion,
    HelperUIState,
    UIController,
    UIScreen,
    fps_for_motion,
    motion_for_comfort,
)


class TestUIStage5(unittest.TestCase):
    def test_ui_state_machine_transitions(self) -> None:
        ctrl = UIController()
        self.assertEqual(ctrl.screen, UIScreen.HOME)
        self.assertEqual(ctrl.theme.name, "light")
        self.assertIn("evening", THEMES)  # structured for future dark/evening variant

        # Prompt routes to working
        self.assertEqual(ctrl.submit_prompt("I wanna run Cyberpunk"), "chat")
        self.assertEqual(ctrl.screen, UIScreen.WORKING)
        ctrl.update_progress(0.65, "Setting up Cyberpunk 2077...")
        self.assertAlmostEqual(ctrl.progress, 0.65)

        # Ready state
        ctrl.finish_ready("Everything is ready. You wanna play now?", "Play now", "Later")
        self.assertEqual(ctrl.screen, UIScreen.READY)
        self.assertEqual(ctrl.ready_primary_label, "Play now")

        # Manual mode trigger phrase
        ctrl.go_home()
        self.assertEqual(ctrl.submit_prompt("I wanna use the PC manually"), "manual")
        self.assertEqual(ctrl.screen, UIScreen.MANUAL)

        # Helper pill -> plan -> dismiss
        offer = HelperOffer("h1", "app_launch_failed", "app_launch_failed:setup.exe", "setup.exe", "app_launch_failed", "")
        ctrl.show_helper_offer(offer)
        self.assertEqual(ctrl.helper_state, HelperUIState.PILL)
        plan = ctrl.accept_helper_pill()
        self.assertIsNotNone(plan)
        self.assertEqual(ctrl.helper_state, HelperUIState.PLAN)
        ctrl.dismiss_helper()
        self.assertEqual(ctrl.helper_state, HelperUIState.HIDDEN)

    def test_comfort_motion_degrades_gracefully(self) -> None:
        self.assertEqual(motion_for_comfort("quiet", ram_gb=16.0), ComfortMotion.MINIMAL)
        self.assertEqual(fps_for_motion(ComfortMotion.MINIMAL), 0)
        self.assertEqual(motion_for_comfort("balanced", ram_gb=2.0), ComfortMotion.MINIMAL)
        self.assertEqual(motion_for_comfort("balanced", ram_gb=4.0), ComfortMotion.REDUCED)
        self.assertEqual(fps_for_motion(ComfortMotion.REDUCED), 10)
        self.assertEqual(motion_for_comfort("balanced", ram_gb=8.0), ComfortMotion.FULL)
        self.assertEqual(fps_for_motion(ComfortMotion.FULL), 30)

    def test_pebble_lightform_is_always_wide_and_rounded(self) -> None:
        # Owner design rule: NEVER tall, elongated, or phallic; always wide rounded pebble/dome.
        for state in ("home", "listening", "working", "ready", "mini"):
            for phase in (0.0, 0.7, 1.5, 3.1, 5.0):
                cx, cy, rx, ry = pebble_bounds(state, phase, 480.0, 280.0)
                self.assertGreater(rx, 0)
                self.assertGreater(ry, 0)
                self.assertGreaterEqual(rx / ry, 1.55, f"state={state} phase={phase} too tall: {rx/ry:.2f}")

    def test_cairo_offscreen_lightform_renders_cleanly(self) -> None:
        import cairo
        for state in ("home", "listening", "working", "ready", "mini"):
            surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, 320, 200)
            cr = cairo.Context(surf)
            draw_lightform(cr, 320.0, 200.0, state=state, phase=0.5, progress=0.6)
            data = bytes(surf.get_data())
            self.assertTrue(any(b != 0 for b in data), f"blank render for {state}")

    def test_svg_icons_exist_and_are_distinct(self) -> None:
        self.assertEqual(set(FOLDER_ICONS.keys()), {"Documents", "Photos", "Music", "Downloads", "Videos", "Games"})
        for label in FOLDER_ICONS:
            p = folder_icon_path(label)
            self.assertTrue(p.is_file(), f"missing {p}")
            txt = p.read_text(encoding="utf-8")
            self.assertIn("<svg", txt)
            self.assertIn("L33.5 17.5", txt)  # shared subtle folder-tab mark

        # Distinct file icons: PDF differs from Documents; App/.exe differs from Videos
        pdf_svg = file_icon_path("report.pdf").read_text(encoding="utf-8")
        doc_svg = folder_icon_path("Documents").read_text(encoding="utf-8")
        self.assertNotEqual(pdf_svg, doc_svg)
        self.assertIn(">PDF<", pdf_svg)

        app_svg = file_icon_path("PhotoshopSetup.exe").read_text(encoding="utf-8")
        vid_svg = folder_icon_path("Videos").read_text(encoding="utf-8")
        self.assertNotEqual(app_svg, vid_svg)
        self.assertNotIn("L42.5 32.8", app_svg)  # App must NOT reuse Videos' play triangle

        self.assertEqual(file_icon_path("photo.png").name, FILE_ICONS["image"])
        self.assertEqual(file_icon_path("notes.txt").name, FILE_ICONS["generic"])

    def test_session_supervisor_restarts_then_falls_back_to_tty_chat(self) -> None:
        calls = {"ui": 0, "fallback": 0}
        t = [0.0]

        def clock() -> float:
            t[0] += 5.0
            return t[0]

        def failing_ui() -> int:
            calls["ui"] += 1
            return 1

        def fallback() -> int:
            calls["fallback"] += 1
            return 0

        dec = run_session_supervisor(failing_ui, fallback, max_crashes=3, window_s=60.0, clock=clock, sleep=lambda _s: None)
        self.assertEqual(dec.mode, "fallback_tty_chat")
        self.assertEqual(calls["ui"], 3)
        self.assertEqual(calls["fallback"], 1)

        # Clean exit does not trigger fallback
        calls2 = {"fallback": 0}
        dec2 = run_session_supervisor(lambda: 0, lambda: calls2.__setitem__("fallback", 1) or 0, sleep=lambda _s: None)
        self.assertEqual(dec2.mode, "ui_exited_clean")
        self.assertEqual(calls2["fallback"], 0)


if __name__ == "__main__":
    unittest.main()
