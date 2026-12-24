"""Unit tests for Stage 5 'Need a hand?' helper detector, planner, and execution."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from sios.helper import (
    HelperSettings,
    StruggleDetector,
    StruggleEvent,
    SuppressionContext,
    execute_plan,
    infer_plan,
)


class TestHelperStage5(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.log_path = Path(self._tmp.name) / "helper_log.jsonl"
        self._old_home = os.environ.get("SIOS_HOME")
        os.environ["SIOS_HOME"] = self._tmp.name

    def tearDown(self) -> None:
        if self._old_home is None:
            os.environ.pop("SIOS_HOME", None)
        else:
            os.environ["SIOS_HOME"] = self._old_home
        self._tmp.cleanup()

    def test_detects_exe_launch_failure_immediately(self) -> None:
        det = StruggleDetector(log_path=self.log_path)
        dec = det.observe(StruggleEvent("app_launch_failed", "/home/sios/Downloads/PhotoshopSetup.exe", "exit 127", 127, 1000.0))
        self.assertTrue(dec.should_offer)
        self.assertIsNotNone(dec.offer)
        self.assertEqual(dec.offer.pill_text, "Need a hand?")
        plan = infer_plan(dec.offer)
        self.assertIn("PhotoshopSetup.exe", plan.intent_question)
        self.assertTrue(plan.intent_question.endswith("right?"))
        self.assertGreaterEqual(len(plan.steps), 3)
        self.assertEqual(plan.action_kind, "open_anything")

    def test_detects_repeated_action_3x(self) -> None:
        det = StruggleDetector(log_path=self.log_path)
        d1 = det.observe(StruggleEvent("repeated_action", "game.AppImage", timestamp=100.0))
        d2 = det.observe(StruggleEvent("repeated_action", "game.AppImage", timestamp=110.0))
        d3 = det.observe(StruggleEvent("repeated_action", "game.AppImage", timestamp=120.0))
        self.assertFalse(d1.should_offer)
        self.assertFalse(d2.should_offer)
        self.assertTrue(d3.should_offer)
        self.assertEqual(d3.reason, "repeated_action_3x")

    def test_detects_repeated_failed_commands(self) -> None:
        det = StruggleDetector(log_path=self.log_path)
        d1 = det.observe(StruggleEvent("command_failed", "wine setup.exe", exit_code=1, timestamp=200.0))
        d2 = det.observe(StruggleEvent("command_failed", "wine setup.exe", exit_code=1, timestamp=210.0))
        self.assertFalse(d1.should_offer)
        self.assertTrue(d2.should_offer)
        plan = infer_plan(d2.offer)
        self.assertEqual(plan.action_kind, "fix_command")

    def test_detects_settings_wandering(self) -> None:
        det = StruggleDetector(log_path=self.log_path)
        for i, page in enumerate(["display", "network", "audio"]):
            self.assertFalse(det.observe(StruggleEvent("settings_wandering", page, timestamp=300.0 + i * 5)).should_offer)
        d4 = det.observe(StruggleEvent("settings_wandering", "bluetooth", timestamp=320.0))
        self.assertTrue(d4.should_offer)
        self.assertEqual(d4.reason, "settings_wandering")

    def test_detects_error_dialog(self) -> None:
        det = StruggleDetector(log_path=self.log_path)
        self.assertFalse(det.observe(StruggleEvent("error_dialog", "About SiOS", "Version 0.2", timestamp=400.0)).should_offer)
        d = det.observe(StruggleEvent("error_dialog", "Installer", "Missing DLL msvcp140.dll", timestamp=405.0))
        self.assertTrue(d.should_offer)

    def test_suppressed_during_fullscreen_games_and_calls(self) -> None:
        det = StruggleDetector(log_path=self.log_path)
        ev = StruggleEvent("app_launch_failed", "app.exe", timestamp=500.0)
        self.assertEqual(det.observe(ev, context=SuppressionContext(game_running=True)).reason, "suppressed:game_running")
        self.assertEqual(det.observe(ev, context=SuppressionContext(fullscreen=True)).reason, "suppressed:fullscreen")
        self.assertEqual(det.observe(ev, context=SuppressionContext(call_active=True)).reason, "suppressed:call_active")

    def test_cooldown_and_exponential_backoff_after_no_thanks(self) -> None:
        det = StruggleDetector(HelperSettings(cooldown_s=60.0, backoff_base_s=300.0, backoff_factor=3.0), log_path=self.log_path)
        d1 = det.observe(StruggleEvent("app_launch_failed", "a.exe", timestamp=1000.0))
        self.assertTrue(d1.should_offer)
        # Cooldown blocks immediate re-offer
        d_cool = det.observe(StruggleEvent("app_launch_failed", "b.exe", timestamp=1020.0))
        self.assertFalse(d_cool.should_offer)
        self.assertEqual(d_cool.reason, "cooldown_active")
        # User clicks No thanks -> 300s backoff
        w1 = det.record_no_thanks(d1.offer, now=1005.0)
        self.assertEqual(w1, 300.0)
        d_back = det.observe(StruggleEvent("app_launch_failed", "c.exe", timestamp=1200.0))
        self.assertFalse(d_back.should_offer)
        self.assertEqual(d_back.reason, "backoff_active")
        # After backoff expires, offer allowed again; second No thanks -> 900s
        d2 = det.observe(StruggleEvent("app_launch_failed", "c.exe", timestamp=1350.0))
        self.assertTrue(d2.should_offer)
        w2 = det.record_no_thanks(d2.offer, now=1355.0)
        self.assertEqual(w2, 900.0)

    def test_per_task_mute_and_global_off_switch(self) -> None:
        det = StruggleDetector(HelperSettings(cooldown_s=1.0, backoff_base_s=1.0), log_path=self.log_path)
        d1 = det.observe(StruggleEvent("app_launch_failed", "noisy.exe", timestamp=1000.0))
        self.assertTrue(d1.should_offer)
        det.record_no_thanks(d1.offer, now=1001.0, mute_task=True)
        d_muted = det.observe(StruggleEvent("app_launch_failed", "noisy.exe", timestamp=2000.0))
        self.assertFalse(d_muted.should_offer)
        self.assertEqual(d_muted.reason, "muted_for_task")
        # Another task still works
        d_other = det.observe(StruggleEvent("app_launch_failed", "other.exe", timestamp=2005.0))
        self.assertTrue(d_other.should_offer)
        # Global off switch disables everything
        det.set_enabled(False)
        d_off = det.observe(StruggleEvent("app_launch_failed", "third.exe", timestamp=3000.0))
        self.assertFalse(d_off.should_offer)
        self.assertEqual(d_off.reason, "disabled_globally")

    def test_execute_plan_logs_to_journal_and_helper_log(self) -> None:
        det = StruggleDetector(log_path=self.log_path)
        dec = det.observe(StruggleEvent("app_launch_failed", "/tmp/demo_installer.exe", timestamp=5000.0))
        plan = infer_plan(dec.offer)
        res = execute_plan(plan, dry_run=True, log_path=self.log_path)
        self.assertTrue(res.ok)
        self.assertIsNotNone(res.journal_id)
        lines = [json.loads(ln) for ln in self.log_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        actions = [ln["action"] for ln in lines]
        self.assertIn("offer", actions)
        self.assertIn("execute_plan", actions)


if __name__ == "__main__":
    unittest.main()
