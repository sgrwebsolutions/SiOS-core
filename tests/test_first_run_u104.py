"""Upgrade 104 (ADR 0180): Streamlined 1-screen first-run state machine, skip paths, defaults, privacy & verified offline hints."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from sios.accessibility.settings import load_settings as load_a11y_settings
from sios.ants.settings import get_level as get_ants_level
from sios.config import load_config
from sios.core.chat_router import route_chat_message
from sios.first_boot import (
    FirstBootFlow,
    FirstBootStep,
    detect_default_language,
    load_progress,
    run_hardware_scan,
    should_run_first_boot,
    suggestions_for_tier,
    wifi_needed,
)
from sios.hardware import HardwareProfile
from sios.voice.config import load_voice_settings


def _hw(cores: int, ram_mb: int) -> HardwareProfile:
    return HardwareProfile(
        hostname="alex-pc",
        os_name="SiOS",
        os_version="1.0",
        kernel="6.12",
        arch="x86_64",
        cpu_model="Generic CPU",
        cpu_cores=cores,
        cpu_threads=cores,
        ram_mb=ram_mb,
        ram_available_mb=ram_mb,
    )


class TestFirstRunU104(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sios-u104-test-")
        self._orig_home = os.environ.get("HOME")
        self._orig_sios = os.environ.get("SIOS_HOME")
        self._orig_llm = os.environ.get("SIOS_LLM")
        home = Path(self._tmp.name) / "home"
        sios_home = Path(self._tmp.name) / "sios_home"
        home.mkdir()
        sios_home.mkdir()
        os.environ["HOME"] = str(home)
        os.environ["SIOS_HOME"] = str(sios_home)
        os.environ["SIOS_LLM"] = "mock"

    def tearDown(self) -> None:
        for k, v in (("HOME", self._orig_home), ("SIOS_HOME", self._orig_sios), ("SIOS_LLM", self._orig_llm)):
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self._tmp.cleanup()

    def test_single_screen_quick_start_defaults_and_privacy_fail_closed(self) -> None:
        self.assertTrue(should_run_first_boot())
        scan = run_hardware_scan(
            hw=_hw(4, 4096),
            audio_probe=lambda: (True, ["speakers"]),
            mic_probe=lambda: (True, ["USB Mic"]),
            net_probe=lambda: (True, ["eth0"]),
            run_autopilot=False,
        )
        flow = FirstBootFlow(scan=scan)
        st = flow.welcome_state()
        self.assertEqual(st["screens_before_glass_bar"], 1)
        self.assertEqual(st["mode"], "local")
        self.assertEqual(st["ants_level"], "off")
        self.assertFalse(st["wake_word_enabled"])
        self.assertFalse(st["large_text"])
        self.assertFalse(st["high_contrast"])
        self.assertFalse(st["show_wifi"])  # online -> Wi-Fi must not be offered
        self.assertEqual(len(st["try_saying"]), 3)

        # Complete in 1 click/step with zero manual choices
        res = flow.complete_quick_start()
        self.assertTrue(res["ok"])
        self.assertEqual(flow.step, FirstBootStep.READY)
        self.assertFalse(should_run_first_boot())
        self.assertIsNone(load_progress())

        # No network, sharing, or wake-word enabled without explicit consent
        cfg = load_config()
        self.assertTrue(cfg["first_boot_onboarding_done"])
        self.assertEqual(cfg["mode"], "local")
        self.assertEqual(get_ants_level(), "off")
        vs = load_voice_settings()
        self.assertTrue(vs.enabled)
        self.assertEqual(vs.gender, "male")
        self.assertFalse(vs.wake_word_enabled)
        a11y = load_a11y_settings()
        self.assertFalse(a11y["large_text"])
        self.assertFalse(a11y["high_contrast"])

    def test_wifi_offered_only_when_offline_and_wireless_present(self) -> None:
        fake_net = Path(self._tmp.name) / "sys_net"
        (fake_net / "eth0").mkdir(parents=True)
        (fake_net / "wlan0" / "wireless").mkdir(parents=True)

        online_scan = run_hardware_scan(
            hw=_hw(2, 2048),
            audio_probe=lambda: (False, []),
            mic_probe=lambda: (False, []),
            net_probe=lambda: (True, ["eth0"]),
            run_autopilot=False,
        )
        offline_scan = run_hardware_scan(
            hw=_hw(2, 2048),
            audio_probe=lambda: (False, []),
            mic_probe=lambda: (False, []),
            net_probe=lambda: (False, []),
            run_autopilot=False,
        )
        self.assertFalse(wifi_needed(online_scan, sys_net_dir=fake_net))
        self.assertTrue(wifi_needed(offline_scan, sys_net_dir=fake_net))

        # Offline without any wireless NIC -> still False
        wired_only = Path(self._tmp.name) / "sys_net_wired"
        (wired_only / "eth0").mkdir(parents=True)
        self.assertFalse(wifi_needed(offline_scan, sys_net_dir=wired_only))

    def test_language_keyboard_guess_and_one_tap_cycle(self) -> None:
        self.assertEqual(detect_default_language({"LANG": "C", "XKB_DEFAULT_LAYOUT": "fr"}), "fr")
        self.assertEqual(detect_default_language({"LANG": "C", "KEYMAP": "ru"}), "ru")
        self.assertEqual(detect_default_language({"LANG": "C"}, keyboard_layout="azerty"), "fr")
        self.assertEqual(detect_default_language({"LANG": "C"}, keyboard_layout="us"), "en")

        flow = FirstBootFlow(scan=run_hardware_scan(hw=_hw(4, 4096), run_autopilot=False))
        flow.set_language("en")
        self.assertEqual(flow.cycle_language(), "fr")
        self.assertEqual(flow.cycle_language(), "ru")
        self.assertEqual(flow.cycle_language(), "en")

    def test_inline_opt_ins_voice_wake_word_accessibility_and_privacy(self) -> None:
        flow = FirstBootFlow(scan=run_hardware_scan(hw=_hw(8, 16384), run_autopilot=False))
        flow.set_language("fr")
        flow.set_voice("female")
        flow.set_wake_word(True)
        flow.set_accessibility(large_text=True, high_contrast=True)
        flow.set_mode("connected")
        flow.set_ants("full")

        # Verify progress resume retains inline choices before apply
        resumed = FirstBootFlow(scan=flow.scan)
        self.assertTrue(resumed.restore_progress())
        self.assertEqual(resumed.choices.language, "fr")
        self.assertEqual(resumed.choices.voice, "female")
        self.assertTrue(resumed.choices.wake_word_enabled)
        self.assertTrue(resumed.choices.large_text)
        self.assertTrue(resumed.choices.high_contrast)

        res = flow.complete_quick_start()
        self.assertTrue(res["ok"])
        self.assertEqual(load_config()["mode"], "connected")
        self.assertEqual(get_ants_level(), "full")
        vs = load_voice_settings()
        self.assertTrue(vs.enabled)
        self.assertEqual(vs.gender, "female")
        self.assertTrue(vs.wake_word_enabled)
        self.assertEqual(vs.stt_language, "fr")
        a11y = load_a11y_settings()
        self.assertTrue(a11y["large_text"])
        self.assertTrue(a11y["high_contrast"])

    def test_all_try_saying_hints_work_offline_against_real_router(self) -> None:
        base = Path(os.environ["SIOS_HOME"])
        home = Path(os.environ["HOME"])
        for tier in ("weak", "mid", "strong"):
            chips = suggestions_for_tier(tier)
            self.assertEqual(len(chips), 3)
            for phrase in chips:
                res = route_chat_message(phrase, base_dir=base, home_dir=home)
                self.assertTrue(
                    res.handled and res.intent != "unmatched",
                    f"Tier {tier!r} hint {phrase!r} failed offline routing: intent={res.intent!r}",
                )
                self.assertTrue(bool((res.reply or "").strip()), f"Empty reply for {phrase!r}")


if __name__ == "__main__":
    unittest.main()
