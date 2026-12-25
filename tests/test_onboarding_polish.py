"""First-run onboarding polish (ADR 0059)."""

from __future__ import annotations

import os
import tempfile
import time
import unittest
from pathlib import Path

from sios.first_boot import (
    FirstBootFlow,
    FirstBootStep,
    detect_default_language,
    load_progress,
    redo_setup,
    scan_sentence,
    should_run_first_boot,
    suggestions_for_tier,
    voice_preview_text,
)
from sios.hardware import HardwareProfile


def _hw(cores: int, ram_mb: int) -> HardwareProfile:
    return HardwareProfile(
        hostname="t", os_name="SiOS", os_version="1", kernel="6", arch="x86_64",
        cpu_model="c", cpu_cores=cores, cpu_threads=cores, ram_mb=ram_mb, ram_available_mb=ram_mb,
    )


class TestOnboardingPolish(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.old = os.environ.get("SIOS_HOME")
        os.environ["SIOS_HOME"] = self.tmp.name

    def tearDown(self) -> None:
        if self.old is None:
            os.environ.pop("SIOS_HOME", None)
        else:
            os.environ["SIOS_HOME"] = self.old
        self.tmp.cleanup()

    def test_language_auto_detect(self) -> None:
        self.assertEqual(detect_default_language({"LANG": "fr_FR.UTF-8"}), "fr")
        self.assertEqual(detect_default_language({"LANG": "ru_RU.UTF-8"}), "ru")
        self.assertEqual(detect_default_language({"LANG": "C"}), "en")

    def test_scan_sentence_uses_perf_tier(self) -> None:
        from sios.first_boot import run_hardware_scan

        scan = run_hardware_scan(hw=_hw(8, 16384), run_autopilot=False)
        text = scan_sentence(scan)
        self.assertIn("8 cores", text)
        self.assertIn("16 GB", text)
        self.assertIn("Strong mode", text)
        weak = run_hardware_scan(hw=_hw(2, 2048), run_autopilot=False)
        self.assertIn("Weak mode", scan_sentence(weak))

    def test_skip_defaults_stay_local_and_ants_off(self) -> None:
        flow = FirstBootFlow()
        flow.perform_scan(hw=_hw(4, 4096), run_autopilot=False)
        flow.finish_scan()
        while flow.step != FirstBootStep.READY:
            flow.skip_step()
        self.assertEqual(flow.choices.mode, "local")
        self.assertEqual(flow.choices.ants_level, "off")
        self.assertEqual(flow.choices.voice, "male")

    def test_voice_answers(self) -> None:
        flow = FirstBootFlow()
        flow.perform_scan(hw=_hw(4, 4096), run_autopilot=False)
        flow.finish_scan()
        flow.answer_by_voice("Français")
        self.assertEqual(flow.choices.language, "fr")
        flow.answer_by_voice("female voice")
        self.assertEqual(flow.choices.voice, "female")
        self.assertIn("female", voice_preview_text("female", "en"))

    def test_resume_after_power_cut(self) -> None:
        flow = FirstBootFlow()
        flow.perform_scan(hw=_hw(4, 4096), run_autopilot=False)
        flow.finish_scan()
        flow.choose_language("fr")
        saved = load_progress()
        self.assertIsNotNone(saved)
        resumed = FirstBootFlow()
        self.assertTrue(resumed.restore_progress())
        self.assertEqual(resumed.step, FirstBootStep.VOICE)
        self.assertEqual(resumed.choices.language, "fr")

    def test_redo_setup(self) -> None:
        flow = FirstBootFlow()
        flow.perform_scan(hw=_hw(4, 4096), run_autopilot=False)
        flow.finish_scan()
        flow.apply()
        self.assertFalse(should_run_first_boot())
        redo_setup()
        self.assertTrue(should_run_first_boot())
        self.assertIsNone(load_progress())

    def test_ready_chips_by_tier(self) -> None:
        self.assertEqual(len(suggestions_for_tier("weak")), 3)
        self.assertEqual(len(suggestions_for_tier("strong")), 3)
        self.assertNotEqual(suggestions_for_tier("weak"), suggestions_for_tier("strong"))

    def test_defaults_flow_under_90s(self) -> None:
        t0 = time.perf_counter()
        flow = FirstBootFlow()
        flow.perform_scan(run_autopilot=False)
        flow.finish_scan()
        while flow.step != FirstBootStep.READY:
            flow.skip_step()
        result = flow.apply()
        elapsed = time.perf_counter() - t0
        self.assertTrue(result["ok"])
        self.assertLess(elapsed, 90.0)
        ready = flow.ready_screen()
        self.assertEqual(ready["prompt"], "What do you want to do today?")
        self.assertEqual(len(ready["chips"]), 3)


if __name__ == "__main__":
    unittest.main()
