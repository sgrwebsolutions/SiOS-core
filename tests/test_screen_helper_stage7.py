"""Unit tests for Stage 7 Milestone 4: Screen-Aware Helper (ADR 0026)."""

from __future__ import annotations

import time
import unittest

from sios.helper.detector import SuppressionContext
from sios.helper.screen import FocusedWindow, ScreenObserver, infer_screen_assistance


class ScreenAwareHelperTests(unittest.TestCase):
    def test_wine_error_dialog_infers_concrete_plan(self) -> None:
        win = FocusedWindow(
            title="Wine Error — Setup.exe",
            app_id="wine",
            a11y_labels=["Missing DLL vcruntime140.dll", "OK"],
            backend="wlr-foreign-toplevel",
        )
        offer = infer_screen_assistance(win)
        self.assertIsNotNone(offer)
        assert offer is not None
        self.assertEqual(offer.pill_text, "Need a hand?")
        self.assertTrue(offer.confirm_question.endswith(", is this what you wanted to do?"))
        self.assertIn("setup.exe", offer.confirm_question.lower())
        self.assertTrue(offer.plan_steps)

    def test_audio_settings_dummy_output_infers_fix_sound(self) -> None:
        win = FocusedWindow(
            title="Sound Settings",
            app_id="pavucontrol",
            a11y_labels=["Output Devices", "Dummy Output", "Muted"],
            backend="wlr-foreign-toplevel",
        )
        offer = infer_screen_assistance(win)
        self.assertIsNotNone(offer)
        assert offer is not None
        self.assertEqual(offer.goal_prompt, "fix my sound")
        self.assertIn("is this what you wanted to do?", offer.confirm_question)

    def test_suppressed_during_games_and_calls(self) -> None:
        win = FocusedWindow(title="Wine Error — game.exe", app_id="wine", a11y_labels=["Failed"])
        self.assertIsNone(infer_screen_assistance(win, suppression=SuppressionContext(game_running=True)))
        self.assertIsNone(infer_screen_assistance(win, suppression=SuppressionContext(call_active=True)))
        self.assertIsNone(infer_screen_assistance(win, suppression=SuppressionContext(fullscreen=True)))

    def test_privacy_redacts_sensitive_windows_and_off_switch_clears_memory(self) -> None:
        samples = [
            FocusedWindow(title="My Bank — Password Reset", app_id="firefox", a11y_labels=["Enter OTP code"]),
            FocusedWindow(title="Sound Settings", app_id="pavucontrol", a11y_labels=["Dummy Output"]),
        ]
        idx = {"i": 0}

        def provider() -> FocusedWindow:
            w = samples[idx["i"]]
            idx["i"] = min(idx["i"] + 1, len(samples) - 1)
            return w

        obs = ScreenObserver(enabled=True, max_items=5, max_age_s=60.0, provider=provider)
        # First sample is sensitive -> redacted & no offer
        self.assertIsNone(obs.evaluate())
        self.assertEqual(obs.history()[0].title, "[redacted]")
        self.assertEqual(obs.history()[0].a11y_labels, [])

        # Second sample triggers offer
        offer = obs.evaluate()
        self.assertIsNotNone(offer)

        # Turning off clears in-memory rolling window immediately
        obs.set_enabled(False)
        self.assertEqual(obs.history(), [])
        self.assertIsNone(obs.evaluate())

    def test_rolling_window_prunes_old_snapshots(self) -> None:
        now = time.time()
        old = FocusedWindow(title="Old Window", app_id="app", timestamp=now - 300.0)
        obs = ScreenObserver(enabled=True, max_age_s=120.0, provider=lambda: old)
        obs.sample()
        self.assertEqual(obs.history(now=now), [])


if __name__ == "__main__":
    unittest.main()
