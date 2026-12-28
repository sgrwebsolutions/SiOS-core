"""Upgrade 85: First-Boot Welcome (OOBE) & Live Voice Polish tests (ADR 0161)."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from sios.ants.settings import get_level as get_ants_level
from sios.config import load_config
from sios.core.human_settings import get_human_settings
from sios.first_boot import (
    ANTS_HONEST_SUMMARY,
    PRIVACY_VERIFY_LINK,
    VOICE_OPTIONS,
    FirstBootFlow,
    FirstBootStep,
    mic_status_note,
    run_hardware_scan,
    welcome_hardware_detail,
)
from sios.hardware import GpuInfo, HardwareProfile
from sios.ui.native_chat import handle_native_chat
from sios.voice.config import VoiceSettings, load_voice_settings
from sios.voice.tts import AudioPlaybackHandle, TTSResult, VoiceSynthesizer


class TestFirstBootAndVoiceU85(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sios-u85-test-")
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

    def _sample_hw(self) -> HardwareProfile:
        return HardwareProfile(
            hostname="alex-pc",
            os_name="SiOS",
            os_version="1.0",
            kernel="6.12",
            arch="x86_64",
            cpu_model="Generic CPU",
            cpu_cores=8,
            cpu_threads=16,
            ram_mb=15360,
            ram_available_mb=11000,
            gpus=[GpuInfo(name="Integrated GPU", vendor="AMD", memory_mb=2048)],
            storage_total_gb=512.0,
            storage_free_gb=240.0,
        )

    def test_welcome_copy_is_jargon_free_and_covers_hardware(self) -> None:
        scan = run_hardware_scan(
            hw=self._sample_hw(),
            audio_probe=lambda: (True, ["speakers"]),
            mic_probe=lambda: (False, []),
            net_probe=lambda: (True, ["eth0"]),
            run_autopilot=False,
        )
        detail = welcome_hardware_detail(scan)
        mic_note = mic_status_note(scan)
        combined = " ".join(
            [
                scan.friendly_summary,
                detail,
                mic_note,
                PRIVACY_VERIFY_LINK,
                ANTS_HONEST_SUMMARY,
                *[f"{o['label']} {o['detail']}" for o in VOICE_OPTIONS],
            ]
        ).lower()
        for banned in ("qwen", "m5", "f3", "sqlite", "systemd", "vram", "sios privacy"):
            self.assertNotIn(banned, combined)
        self.assertIn("8 cores", detail)
        self.assertIn("15 GB memory", detail)
        self.assertIn("AMD graphics ready", detail)
        self.assertIn("240 GB free space", detail)
        self.assertIn("local AI selected", detail)
        self.assertEqual([o["label"] for o in VOICE_OPTIONS], ["Calm Male", "Warm Female", "Quiet / Text only"])
        self.assertIn("No mic detected", mic_note)

    def test_welcome_flow_persists_all_stores_and_keeps_ants_off(self) -> None:
        scan = run_hardware_scan(
            hw=self._sample_hw(),
            audio_probe=lambda: (True, ["speakers"]),
            mic_probe=lambda: (True, ["USB Mic"]),
            net_probe=lambda: (True, ["eth0"]),
            run_autopilot=False,
        )
        flow = FirstBootFlow(scan=scan, old_os_label="Windows")
        self.assertEqual(flow.finish_scan(), FirstBootStep.LANGUAGE)
        self.assertEqual(flow.choose_language("en"), FirstBootStep.VOICE)
        self.assertEqual(flow.choose_voice("Warm Female"), FirstBootStep.MODE)
        self.assertEqual(flow.choose_mode("local"), FirstBootStep.ANTS)
        self.assertEqual(flow.choose_ants(False), FirstBootStep.IMPORT)
        self.assertEqual(flow.choose_import("not_now"), FirstBootStep.READY)
        res = flow.apply()
        self.assertTrue(res["ok"])
        self.assertEqual(res["ready_prompt"], "What do you want to do today?")

        cfg = load_config()
        vs = load_voice_settings()
        hs = get_human_settings()["settings"]
        self.assertTrue(cfg["first_boot_onboarding_done"])
        self.assertEqual(cfg["mode"], "local")
        self.assertEqual(get_ants_level(), "off")
        self.assertTrue(vs.enabled)
        self.assertEqual(vs.gender, "female")
        self.assertFalse(hs["voice_muted"])
        self.assertEqual(hs["voice_gender"], "female")

    def test_welcome_quiet_mode_persists_voice_disabled(self) -> None:
        flow = FirstBootFlow()
        flow.perform_scan(hw=self._sample_hw(), run_autopilot=False)
        flow.finish_scan()
        flow.choose_language("en")
        flow.choose_voice("Quiet / Text only")
        flow.choose_mode("local")
        flow.choose_ants(False)
        flow.apply()
        self.assertFalse(load_voice_settings().enabled)
        self.assertTrue(get_human_settings()["settings"]["voice_muted"])

    def test_natural_voice_control_chat_commands_and_non_hijack(self) -> None:
        cases = [
            ("use the female voice", lambda: load_voice_settings().gender == "female"),
            ("switch to calm male voice", lambda: load_voice_settings().gender == "male"),
            ("switch to warm female voice", lambda: load_voice_settings().gender == "female"),
            ("use the male voice", lambda: load_voice_settings().gender == "male"),
            ("speak faster", lambda: get_human_settings()["settings"]["voice_speed"] == "faster"),
            ("talk slower", lambda: get_human_settings()["settings"]["voice_speed"] == "slower"),
            ("normal voice speed", lambda: get_human_settings()["settings"]["voice_speed"] == "normal"),
            ("stop talking", lambda: get_human_settings()["settings"]["voice_muted"] is True and not load_voice_settings().enabled),
            ("unmute your voice", lambda: get_human_settings()["settings"]["voice_muted"] is False and load_voice_settings().enabled),
            ("be quiet", lambda: get_human_settings()["settings"]["voice_muted"] is True and not load_voice_settings().enabled),
            ("turn voice back on", lambda: get_human_settings()["settings"]["voice_muted"] is False and load_voice_settings().enabled),
        ]
        for phrase, check in cases:
            out = handle_native_chat(phrase)
            self.assertTrue(check(), f"Voice command failed: {phrase!r} -> {out}")

        before = load_voice_settings()
        for unrelated in ("what voice is this?", "talk about music", "stop the timer"):
            out = handle_native_chat(unrelated)
            self.assertNotEqual(out.get("intent"), "human_setting_apply", f"Hijacked: {unrelated!r}")
            after = load_voice_settings()
            self.assertEqual((after.gender, after.speed, after.enabled), (before.gender, before.speed, before.enabled))

    def test_barge_in_cancels_long_running_playback_without_orphan(self) -> None:
        synth = VoiceSynthesizer(VoiceSettings(enabled=True, gender="female"))
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        try:
            synth.attach_playback(AudioPlaybackHandle(proc))
            self.assertTrue(synth.is_speaking)
            t0 = time.monotonic()
            stopped = synth.stop_speaking()
            elapsed = time.monotonic() - t0
            self.assertTrue(stopped)
            self.assertFalse(synth.is_speaking)
            self.assertGreaterEqual(synth.barge_in_count, 1)
            self.assertIsNotNone(proc.poll())
            self.assertLess(elapsed, 2.0)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=1.0)

    def test_barge_in_cancels_inflight_synthesis_before_playback(self) -> None:
        synth = VoiceSynthesizer(VoiceSettings(enabled=True, gender="male"))

        def _slow_synth(text: str, output_path: Path | str) -> TTSResult:
            synth.stop_speaking()
            return TTSResult(
                ok=True,
                engine="mock",
                voice_label="Calm Male",
                output_path=str(output_path),
                latency_s=0.01,
                audio_duration_s=1.0,
                sample_rate=22050,
                message="mock",
            )

        synth.synthesize_to_wav = _slow_synth  # type: ignore[method-assign]
        res = synth.speak("Hello there.")
        self.assertFalse(res.ok)
        self.assertIn("Interrupted", res.message)
        self.assertFalse(synth.is_speaking)


if __name__ == "__main__":
    unittest.main()
