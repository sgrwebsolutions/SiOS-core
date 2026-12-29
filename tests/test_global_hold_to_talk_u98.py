"""Upgrade 98 tests: fail-closed global hold-to-talk in session & Control Center (ADR 0174)."""

from __future__ import annotations

import os
import struct
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from sios.ui.command_overlay import (
    build_labwc_rc_xml,
    read_summon_signal,
    read_summon_signal_mode,
    write_summon_signal,
)
from sios.ui.global_hold_to_talk import (
    GLOBAL_HTT_KEYS,
    GlobalHoldToTalkMonitor,
    is_valid_global_htt_key,
    normalize_global_htt_key,
)
from sios.ui.models_voice_api import get_voice_settings_live, update_voice_settings
from sios.ui.voice_overlay import VoiceOverlayController
from sios.voice.config import VoiceSettings
from sios.voice.stt import STTResult


class TestGlobalHoldToTalkU98(unittest.TestCase):
    def test_key_allowlist_is_fail_closed(self) -> None:
        self.assertTrue(is_valid_global_htt_key("RightAlt"))
        self.assertTrue(is_valid_global_htt_key("F8"))
        self.assertFalse(is_valid_global_htt_key("rm -rf /"))
        self.assertFalse(is_valid_global_htt_key(""))
        self.assertFalse(is_valid_global_htt_key(None))
        self.assertEqual(normalize_global_htt_key("bad-key"), "RightAlt")

    def test_evdev_ignores_non_target_keys_and_streams_press_release(self) -> None:
        events: list[str] = []
        mon = GlobalHoldToTalkMonitor(
            enabled=True,
            key="F8",
            on_press=lambda: events.append("press"),
            on_release=lambda: events.append("release"),
            on_cancel=lambda: events.append("cancel"),
            min_hold_s=0.05,
        )
        # Non-target key (e.g., KEY_A = 30) must be discarded immediately
        ev_a = struct.pack("llHHi", 0, 0, 1, 30, 1)
        self.assertEqual(mon.feed_evdev_bytes(ev_a, now=1.0), 0)
        self.assertEqual(events, [])

        # Target key F8 (66) press -> repeat -> release
        f8_code = GLOBAL_HTT_KEYS["F8"].evdev_code
        ev_press = struct.pack("llHHi", 0, 0, 1, f8_code, 1)
        ev_repeat = struct.pack("llHHi", 0, 0, 1, f8_code, 2)
        ev_rel = struct.pack("llHHi", 0, 0, 1, f8_code, 0)
        self.assertEqual(mon.feed_evdev_bytes(ev_press, now=1.0), 1)
        self.assertEqual(mon.feed_evdev_bytes(ev_repeat, now=1.1), 0)
        self.assertTrue(mon.holding)
        self.assertEqual(mon.feed_evdev_bytes(ev_rel, now=1.4), 1)
        self.assertFalse(mon.holding)
        self.assertEqual(events, ["press", "release"])

    def test_screen_lock_and_disable_cancel_active_hold_fail_closed(self) -> None:
        routed: list[str] = []
        ctrl = VoiceOverlayController(
            VoiceSettings(global_hold_to_talk_enabled=True, global_hold_to_talk_key="RightAlt"),
            start_capture_fn=lambda: True,
            stop_capture_fn=lambda: b"\x01\x00" * 1600,
            snapshot_pcm_fn=lambda _n: b"\x01\x00" * 800,
            stt_fn=lambda _b: STTResult(ok=True, text="check disk space", language="en", engine="test", model="tiny", latency_s=0.01),
            route_fn=lambda text, _cb: (routed.append(text) or {"reply": "40 GB free", "intent": "storage"}),
            speak_fn=lambda _t: True,
        )
        # Hold key -> overlay opens & streams; screen lock -> cancels without submitting
        self.assertTrue(ctrl.global_htt_monitor.inject_press(now=10.0))
        self.assertTrue(ctrl.state.listening)
        self.assertTrue(ctrl.state.global_htt_active)

        ctrl.on_screen_lock(True)
        self.assertFalse(ctrl.state.listening)
        self.assertFalse(ctrl.state.global_htt_active)
        self.assertEqual(routed, [])
        # Press while locked is ignored fail-closed
        self.assertFalse(ctrl.global_htt_monitor.inject_press(now=11.0))

        # Unlock -> press -> release submits transcript cleanly
        ctrl.on_screen_lock(False)
        self.assertTrue(ctrl.global_htt_monitor.inject_press(now=12.0))
        self.assertTrue(ctrl.state.listening)
        self.assertTrue(ctrl.global_htt_monitor.inject_release(now=12.5))
        self.assertEqual(routed, ["check disk space"])

        # Turning off global HTT rejects presses fail-closed
        ctrl.set_global_htt_enabled(False)
        self.assertFalse(ctrl.global_htt_monitor.inject_press(now=13.0))

    def test_summon_ipc_modes_and_labwc_rc_xml(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": td}):
                write_summon_signal(mode="htt_press")
                mtime1, mode1 = read_summon_signal_mode()
                self.assertGreater(mtime1, 0.0)
                self.assertEqual(mode1, "htt_press")

                write_summon_signal(mode="htt_release")
                _, mode2 = read_summon_signal_mode()
                self.assertEqual(mode2, "htt_release")

                write_summon_signal(voice=True)
                _, is_voice = read_summon_signal()
                self.assertTrue(is_voice)

        xml_on = build_labwc_rc_xml(global_htt_enabled=True, global_htt_key="F9")
        self.assertIn('key="F9"', xml_on)
        self.assertIn("sios ui --htt-press", xml_on)
        self.assertIn('onRelease="yes"', xml_on)
        self.assertIn("sios ui --htt-release", xml_on)

        xml_off = build_labwc_rc_xml(global_htt_enabled=False, global_htt_key="F9")
        self.assertNotIn("sios ui --htt-press", xml_off)
        self.assertIn("sios ui --summon", xml_off)

    def test_control_center_voice_settings_api_persists_and_rejects_invalid_key(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            code, data = get_voice_settings_live(base)
            self.assertEqual(code, 200)
            self.assertTrue(data["global_hold_to_talk_enabled"])
            self.assertEqual(data["global_hold_to_talk_key"], "RightAlt")

            code2, saved = update_voice_settings(
                base,
                {"global_hold_to_talk_enabled": False, "global_hold_to_talk_key": "F8"},
            )
            self.assertEqual(code2, 200)
            self.assertFalse(saved["global_hold_to_talk_enabled"])
            self.assertEqual(saved["global_hold_to_talk_key"], "F8")

            code3, err = update_voice_settings(base, {"global_hold_to_talk_key": "InvalidKey;sudo"})
            self.assertEqual(code3, 400)
            self.assertEqual(err["error"], "invalid_global_hold_to_talk_key")

            code4, err2 = update_voice_settings(base, {"global_hold_to_talk_enabled": "yes"})
            self.assertEqual(code4, 400)
            self.assertEqual(err2["error"], "invalid_global_hold_to_talk_enabled")


if __name__ == "__main__":
    unittest.main()
