"""Regression tests for the 6 real-world bugs uncovered by the SIO-29 Real-World Proof Sweep."""

from __future__ import annotations

import os
import unittest
from unittest.mock import patch

from sios.games.catalog import GAME_CATALOG, HardwareSnapshot, assess_hardware_fit
from sios.helper.detector import HelperOffer, HelperSettings, StruggleDetector
from sios.helper.flow import HelpFlowSession
from sios.helper.screen import read_focused_window_x11
from sios.hw_autopilot.recipes import LiveHardwareExecutor
from sios.opener.ladder import _gpu_supports_dxvk
from sios.voice.stt import _WORKER_SCRIPT


class RealProofRegressionTests(unittest.TestCase):
    def test_bug1_stt_worker_has_vad_fallback_for_non_silent_empty_transcript(self) -> None:
        self.assertIn("vad_filter=True", _WORKER_SCRIPT)
        self.assertIn("if not text and audio.size > 0", _WORKER_SCRIPT)

    def test_bug2_games_no_gpu_emits_explicit_reason_not_empty_parens(self) -> None:
        cs2 = next(g for g in GAME_CATALOG if g.slug == "counter-strike-2")
        hw = HardwareSnapshot(
            cpu_cores=8, ram_gb=15.0, gpu_vendor="none",
            gpu_name="Software llvmpipe", vram_gb=2.0, vulkan_ok=True, free_disk_gb=60.0,
        )
        verdict = assess_hardware_fit(cs2, hw)
        self.assertEqual(verdict.tier, "too_weak")
        self.assertTrue(verdict.reasons, "Expected non-empty reason list when gpu_vendor == 'none'")
        self.assertTrue(any("GPU" in r for r in verdict.reasons))

    def test_bug3_opener_gpu_supports_dxvk_uses_valid_hw_autopilot_api(self) -> None:
        # Must not fail with ImportError on collect_inventory; returns bool cleanly.
        res = _gpu_supports_dxvk()
        self.assertIsInstance(res, bool)

    def test_bug4_hw_autopilot_live_executor_falls_back_to_pactl(self) -> None:
        ex = LiveHardwareExecutor()
        calls: list[list[str]] = []

        def fake_which(cmd: str) -> str | None:
            return "/usr/bin/pactl" if cmd == "pactl" else None

        def fake_run_ok(cmd: list[str], timeout: float = 10.0) -> bool:
            calls.append(cmd)
            return True

        with patch("sios.hw_autopilot.recipes.shutil.which", side_effect=fake_which), patch(
            "sios.hw_autopilot.recipes._run_ok", side_effect=fake_run_ok
        ):
            self.assertTrue(ex.unmute_sink("0"))
            self.assertTrue(ex.mute_sink("0"))
            self.assertTrue(ex.set_default_sink("0"))

        self.assertEqual(
            calls,
            [
                ["pactl", "set-sink-mute", "0", "0"],
                ["pactl", "set-sink-mute", "0", "1"],
                ["pactl", "set-default-sink", "0"],
            ],
        )

    def test_bug5_screen_x11_falls_back_to_getwindowfocus(self) -> None:
        def fake_run_quick(cmd: list[str]) -> tuple[int, str]:
            if cmd == ["xdotool", "getactivewindow"]:
                return 1, ""
            if cmd == ["xdotool", "getwindowfocus"]:
                return 0, "2097156"
            if cmd == ["xdotool", "getwindowname", "2097156"]:
                return 0, "Display Settings"
            if cmd == ["xprop", "-id", "2097156", "WM_CLASS"]:
                return 0, 'WM_CLASS(STRING) = "settings", "Settings"'
            return 1, ""

        with patch.dict(os.environ, {"DISPLAY": ":99"}), patch(
            "sios.helper.screen._run_quick", side_effect=fake_run_quick
        ):
            win = read_focused_window_x11()
        self.assertIsNotNone(win)
        assert win is not None
        self.assertEqual(win.title, "Display Settings")
        self.assertEqual(win.app_id, "Settings")

    def test_bug6_helper_flow_goal_engine_branch_uses_real_goal_engine(self) -> None:
        det = StruggleDetector(settings=HelperSettings(enabled=True, cooldown_s=0.0))
        flow = HelpFlowSession(det, lang="en")
        offer = HelperOffer(
            offer_id="reg-test-1",
            reason="failed_click",
            task_key="disk",
            target="disk",
            event_kind="failed_click",
            detail="check disk space",
        )
        flow.start_offer(offer)
        flow.accept_offer()
        flow.set_custom_goal("check my disk space")
        turn = flow.execute_selected(dry_run=True)
        self.assertIsNotNone(turn.result)
        assert turn.result is not None
        self.assertTrue(turn.result.ok)
        self.assertEqual(turn.result.action_kind, "goal_engine")


if __name__ == "__main__":
    unittest.main()


class RealProofArea8RegressionTests(unittest.TestCase):
    """Bugs found while proving manual mode + helper on the real GTK4 shell (area 8)."""

    def test_bug7_atspi_labels_fall_back_to_gi_bindings(self) -> None:
        # pyatspi is not installed on most minimal systems; gi.repository.Atspi must be used instead.
        from sios.helper import screen

        with patch.object(screen, "_read_atspi_labels_pyatspi", return_value=None), patch.object(
            screen, "_read_atspi_labels_gi", return_value=["SiOS", "Quick Settings"]
        ):
            self.assertEqual(screen.read_atspi_labels(), ["SiOS", "Quick Settings"])

    def test_bug8_make_text_bigger_guesses_display_scaling(self) -> None:
        from sios.helper.planner import guess_intent

        for q in ("how do i make text bigger", "comment agrandir le texte", "как сделать текст крупнее"):
            offer = HelperOffer(
                offer_id="reg-text",
                reason="help_query_in_search",
                task_key="help_query_in_search:" + q,
                target=q,
                event_kind="help_query_in_search",
                detail="User typed a help question in manual search",
            )
            guess, _alts = guess_intent(offer)
            self.assertEqual(guess.action_kind, "quick_setting", q)
            self.assertEqual(guess.target, "display_scale", q)
            self.assertIn("display scaling", guess.intent_phrase.lower(), q)

    def test_bug9_sios_undo_restores_quick_setting(self) -> None:
        import tempfile

        from sios import journal
        from sios.config import load_config
        from sios.ui.manual import QuickSettingsBackend

        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"SIOS_HOME": tmp}):
            qs = QuickSettingsBackend(dry_run=True)
            before = qs.state.display_scale
            qs.set_display_scale(1.5 if before != 1.5 else 1.25)
            self.assertNotEqual(load_config()["quick_settings"]["display_scale"], before)
            msg = journal.undo_last()
            self.assertTrue(msg.startswith("Undone:"), msg)
            self.assertEqual(load_config()["quick_settings"]["display_scale"], before)

    def test_bug10_display_scale_changes_shell_css(self) -> None:
        from sios.ui.app import BREATH_CSS, scale_css_px

        scaled = scale_css_px(BREATH_CSS, 1.25)
        self.assertIn("font-size: 32.5px", scaled)
        self.assertNotEqual(scaled, BREATH_CSS)
        self.assertEqual(scale_css_px("margin: -2px;", 2.0), "margin: -4.0px;")
