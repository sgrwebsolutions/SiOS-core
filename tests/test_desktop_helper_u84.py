"""Upgrade 84 tests: Breath desktop polish, Hybrid workspace, and Native Manual Mode Helper (ADR 0160)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from sios.helper.detector import (
    HelperOffer,
    HelperSettings,
    StruggleDetector,
    StruggleEvent,
    SuppressionContext,
)
from sios.helper.flow import HelpFlowSession, HelpFlowState, helper_copy
from sios.helper.planner import IntentGuess, guess_intent
from sios.ui.app import _BreathAppMixin
from sios.ui.icons import file_icon_path, folder_icon_path


class TestDesktopHelperU84(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="sios-u84-")
        self.base = Path(self._td.name)

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_secret_path_suppressed_in_detector_without_logging(self) -> None:
        log_path = self.base / "helper.jsonl"
        det = StruggleDetector(log_path=log_path)
        dec = det.observe(StruggleEvent("app_launch_failed", "/home/alex/.ssh/id_rsa", "permission denied"))
        self.assertFalse(dec.should_offer)
        self.assertEqual(dec.reason, "suppressed:secret_path")
        self.assertEqual(det.recent_events(), [])
        self.assertFalse(log_path.exists())

    def test_quiet_hours_suppression_blocks_offer(self) -> None:
        det = StruggleDetector(log_path=self.base / "helper.jsonl")
        dec = det.observe(
            StruggleEvent("app_launch_failed", "SetupApp.exe", "could not launch"),
            context=SuppressionContext(quiet_hours=True),
        )
        self.assertFalse(dec.should_offer)
        self.assertEqual(dec.reason, "suppressed:quiet_hours")

    def test_disabled_toggle_blocks_offer(self) -> None:
        det = StruggleDetector(settings=HelperSettings(enabled=False), log_path=self.base / "helper.jsonl")
        dec = det.observe(StruggleEvent("app_launch_failed", "SetupApp.exe", "could not launch"))
        self.assertFalse(dec.should_offer)
        self.assertEqual(dec.reason, "disabled_globally")

    def test_snooze_pauses_future_offers_without_muting_task(self) -> None:
        det = StruggleDetector(log_path=self.base / "helper.jsonl")
        t0 = 10000.0
        dec1 = det.observe(StruggleEvent("app_launch_failed", "SetupApp.exe", "failed", timestamp=t0))
        self.assertTrue(dec1.should_offer)
        assert dec1.offer is not None

        flow = HelpFlowSession(det, log_path=self.base / "helper.jsonl")
        t1 = flow.start_offer(dec1.offer)
        self.assertEqual(t1.state, HelpFlowState.OFFERED)
        self.assertEqual(t1.prompt, "Do you want some help?")

        flow.decline_offer(snooze_s=1800.0, now=t0 + 1.0)
        self.assertNotIn(dec1.offer.task_key, det.settings.muted_tasks)

        dec2 = det.observe(StruggleEvent("app_launch_failed", "OtherApp.exe", "failed", timestamp=t0 + 600.0))
        self.assertFalse(dec2.should_offer)
        self.assertEqual(dec2.reason, "backoff_active")

        dec3 = det.observe(StruggleEvent("app_launch_failed", "OtherApp.exe", "failed", timestamp=t0 + 1900.0))
        self.assertTrue(dec3.should_offer)

    def test_step1_to_step2_to_step3_respects_confirm_and_fail_closed(self) -> None:
        det = StruggleDetector(log_path=self.base / "helper.jsonl")
        exe = self.base / "SampleInstaller.exe"
        exe.write_bytes(b"MZ" + b"\x00" * 64)

        dec = det.observe(StruggleEvent("app_launch_failed", str(exe), "cannot launch"))
        self.assertTrue(dec.should_offer)
        assert dec.offer is not None

        flow = HelpFlowSession(det, log_path=self.base / "helper.jsonl")
        turn1 = flow.start_offer(dec.offer)
        self.assertEqual(turn1.state, HelpFlowState.OFFERED)
        self.assertIn("Do you want some help?", turn1.prompt)

        turn2 = flow.accept_offer()
        self.assertEqual(turn2.state, HelpFlowState.CONFIRMING)
        self.assertIn("is this what you wanted to do?", turn2.prompt)
        self.assertIn("SampleInstaller.exe", turn2.prompt)

        called: list[str] = []

        def _deny(prompt: str) -> bool:
            called.append(prompt)
            return False

        turn3 = flow.execute_selected(confirm=_deny)
        self.assertEqual(turn3.state, HelpFlowState.DONE)
        assert turn3.result is not None
        self.assertFalse(turn3.result.ok)

    def test_secret_file_cannot_be_executed_by_helper(self) -> None:
        det = StruggleDetector(log_path=self.base / "helper.jsonl")
        flow = HelpFlowSession(det, log_path=self.base / "helper.jsonl")
        flow.selected_guess = IntentGuess(
            intent_phrase="Open id_rsa",
            goal_prompt="open ~/.ssh/id_rsa",
            action_kind="open_anything",
            target="/home/alex/.ssh/id_rsa",
            steps=["Open file"],
            confidence=0.9,
            params={"path": "/home/alex/.ssh/id_rsa"},
        )
        turn = flow.execute_selected(confirm=lambda _p: False)
        assert turn.result is not None
        self.assertFalse(turn.result.ok)
        self.assertEqual(turn.result.details.get("blocked"), "secret_path")

    def test_archive_intent_guess_and_copy_labels(self) -> None:
        offer = HelperOffer("h1", "app_launch_failed", "app_launch_failed:photos.zip", "photos.zip", "app_launch_failed", "cannot open")
        primary, alts = guess_intent(offer)
        self.assertIn("Extract and open photos.zip", primary.intent_phrase)
        self.assertEqual(primary.action_kind, "open_anything")
        self.assertGreaterEqual(len(alts), 1)

        copy = helper_copy("en")
        self.assertEqual(copy["not_now_btn"], "Not now")
        self.assertEqual(copy["snooze_btn"], "Don't ask for a while")
        self.assertEqual(copy["confirm_no"], "No, something else")

    def test_folder_icon_used_for_subdirectories(self) -> None:
        sub = self.base / "ProjectAlpha"
        sub.mkdir()
        self.assertEqual(file_icon_path(sub), folder_icon_path("ProjectAlpha"))
        docs = self.base / "Documents"
        docs.mkdir()
        self.assertEqual(file_icon_path(docs), folder_icon_path("Documents"))

    def test_theme_css_overlays_cover_all_three_modes(self) -> None:
        dark_css = _BreathAppMixin._build_theme_css_overlays(dark_mode=True, warm_screen=False, high_contrast=False)
        for cls in (".sios-glass-bar", ".sios-mode-pill", ".sios-hybrid-panel", ".sios-manual-topbar", "button.sios-tile", ".sios-helper-pill", ".sios-reply-box", "entry.sios-entry"):
            self.assertIn(cls, dark_css)

        hc_css = _BreathAppMixin._build_theme_css_overlays(dark_mode=False, warm_screen=False, high_contrast=True)
        for cls in (".sios-glass-bar", ".sios-mode-pill", ".sios-hybrid-panel", ".sios-manual-topbar", "button.sios-tile", ".sios-helper-pill"):
            self.assertIn(cls, hc_css)

        warm_css = _BreathAppMixin._build_theme_css_overlays(dark_mode=False, warm_screen=True, high_contrast=False)
        self.assertIn(".sios-hybrid-panel", warm_css)
        self.assertIn(".sios-helper-pill", warm_css)


if __name__ == "__main__":
    unittest.main()
