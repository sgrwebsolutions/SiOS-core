"""Upgrade 80 tests: Everyday PC controls, unified settings, real timers/reminders,
honest Quick Settings, model swap proposal, Open Tab nonce, Settings drawer & app names (ADR 0156).
"""

from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from sios.accessibility.settings import load_settings as load_acc_settings
from sios.core.chat_router import route_chat_message
from sios.core.everyday_controls import (
    adjust_brightness,
    adjust_volume,
    execute_power_action,
    lock_screen,
    parse_everyday_control_request,
    set_command_runner,
    set_wifi_state,
    take_screenshot,
)
from sios.core.human_settings import get_human_settings
from sios.core.pending_confirm import ALLOWED_CHAT_CONFIRM_ACTIONS
from sios.core.timers_reminders import (
    check_due_items,
    create_timer,
    list_timers_and_reminders,
    parse_timer_or_reminder_request,
)
from sios.opener.resolve import Opener
from sios.ui.manual import NotificationCenter, QuickSettingsBackend
from sios.ui.native_chat import handle_native_chat


class EverydayControlsU80Tests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="sios-u80-")
        self.home = Path(self._td.name) / ".sios"
        self.home.mkdir(parents=True, exist_ok=True)
        self._orig_home = os.environ.get("HOME")
        self._orig_sios_home = os.environ.get("SIOS_HOME")
        os.environ["HOME"] = str(Path(self._td.name))
        os.environ["SIOS_HOME"] = str(self.home)
        set_command_runner(None)

    def tearDown(self) -> None:
        set_command_runner(None)
        if self._orig_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = self._orig_home
        if self._orig_sios_home is None:
            os.environ.pop("SIOS_HOME", None)
        else:
            os.environ["SIOS_HOME"] = self._orig_sios_home
        self._td.cleanup()

    # ------------------------------------------------------------------
    # Issue 1: Unified human settings persistence & cross-surface sync
    # ------------------------------------------------------------------
    def test_01_human_settings_unify_with_config_voice_accessibility_and_dnd(self) -> None:
        r_big = handle_native_chat("make text bigger", base_dir=self.home)
        self.assertTrue(r_big["ok"])
        self.assertEqual(r_big["intent"], "human_setting_apply")
        self.assertNotIn("preview", r_big["reply"].lower())
        self.assertEqual(get_human_settings(self.home)["settings"]["text_size"], "large")

        cfg = json.loads((self.home / "config.json").read_text(encoding="utf-8"))
        self.assertAlmostEqual(cfg["quick_settings"]["display_scale"], 1.25)
        self.assertTrue(load_acc_settings(self.home)["large_text"])

        # Mute voice via chat syncs VoiceSettings.enabled = False
        r_mute = handle_native_chat("mute your voice", base_dir=self.home)
        self.assertTrue(r_mute["ok"])
        self.assertTrue(get_human_settings(self.home)["settings"]["voice_muted"])
        cfg2 = json.loads((self.home / "config.json").read_text(encoding="utf-8"))
        self.assertFalse(cfg2["voice"]["enabled"])

        # Quiet mode syncs NotificationCenter DND
        r_q = handle_native_chat("turn on quiet mode", base_dir=self.home)
        self.assertTrue(r_q["ok"])
        self.assertTrue(get_human_settings(self.home)["settings"]["quiet_mode"])
        nc = NotificationCenter()
        self.assertTrue(nc.dnd_enabled)

        # Toggling DND from Notifications syncs back to human_settings
        nc.set_dnd(False)
        self.assertFalse(get_human_settings(self.home)["settings"]["quiet_mode"])

        # Quick Settings display scale syncs back to human_settings.text_size
        qs = QuickSettingsBackend(dry_run=True)
        qs.set_display_scale(1.5)
        self.assertEqual(get_human_settings(self.home)["settings"]["text_size"], "extra_large")

        # Undo restores previous human setting
        r_undo = handle_native_chat("undo that setting", base_dir=self.home)
        self.assertTrue(r_undo["ok"])
        self.assertEqual(r_undo["intent"], "human_setting_undo")

    # ------------------------------------------------------------------
    # Issue 2: Everyday PC controls via handle_native_chat (fake runner)
    # ------------------------------------------------------------------
    def test_02_everyday_controls_immediate_and_confirmed_with_fake_runner(self) -> None:
        calls: list[list[str]] = []

        def fake_runner(cmd: list[str]) -> tuple[int, str]:
            calls.append(list(cmd))
            if cmd[:2] == ["wpctl", "get-volume"]:
                return 0, "Volume: 0.50"
            if cmd[:2] == ["brightnessctl", "get"]:
                return 0, "50"
            if cmd[:2] == ["brightnessctl", "max"]:
                return 0, "100"
            if cmd[0] == "grim":
                Path(cmd[1]).write_bytes(b"PNGFAKE")
                return 0, ""
            return 0, "ok"

        set_command_runner(fake_runner)

        # Volume up / down / mute
        r_vup = handle_native_chat("volume up", base_dir=self.home)
        self.assertTrue(r_vup["ok"])
        self.assertIn("60%", r_vup["reply"])
        self.assertTrue(any(c[:2] == ["wpctl", "set-volume"] for c in calls))

        r_vdown = handle_native_chat("turn down the volume", base_dir=self.home)
        self.assertTrue(r_vdown["ok"])
        self.assertIn("40%", r_vdown["reply"])

        r_vmute = handle_native_chat("mute sound", base_dir=self.home)
        self.assertTrue(r_vmute["ok"])
        self.assertIn("muted", r_vmute["reply"].lower())

        # Brightness
        r_br = handle_native_chat("set brightness to 75%", base_dir=self.home)
        self.assertTrue(r_br["ok"])
        self.assertIn("75%", r_br["reply"])
        self.assertTrue(any(c[:2] == ["brightnessctl", "set"] for c in calls))

        # Wi-Fi on (immediate)
        r_won = handle_native_chat("turn on wi-fi", base_dir=self.home)
        self.assertTrue(r_won["ok"])
        self.assertIn("on", r_won["reply"].lower())
        self.assertIn(["nmcli", "radio", "wifi", "on"], calls)

        # Wi-Fi off (asks yes/no, then executes)
        r_woff = handle_native_chat("turn off wi-fi", base_dir=self.home)
        self.assertTrue(r_woff["pending_proposal"])
        self.assertNotIn(["nmcli", "radio", "wifi", "off"], calls)
        r_woff_yes = handle_native_chat("yes", base_dir=self.home)
        self.assertTrue(r_woff_yes["ok"])
        self.assertIn(["nmcli", "radio", "wifi", "off"], calls)

        # Screenshot
        r_shot = handle_native_chat("take a screenshot", base_dir=self.home)
        self.assertTrue(r_shot["ok"])
        self.assertIn("screenshot", r_shot["reply"].lower())
        self.assertTrue(any(c[0] == "grim" for c in calls))

        # Lock screen
        r_lock = handle_native_chat("lock the screen", base_dir=self.home)
        self.assertTrue(r_lock["ok"])
        self.assertIn(["loginctl", "lock-session"], calls)

        # Sleep / Restart / Shut down all ask yes/no before running systemctl
        for phrase, expected_cmd in (
            ("put my pc to sleep", ["systemctl", "suspend"]),
            ("restart my computer", ["systemctl", "reboot"]),
            ("shut down the pc", ["systemctl", "poweroff"]),
        ):
            prop = handle_native_chat(phrase, base_dir=self.home)
            self.assertTrue(prop["pending_proposal"], phrase)
            self.assertNotIn(expected_cmd, calls)
            yes = handle_native_chat("yes", base_dir=self.home)
            self.assertTrue(yes["ok"], phrase)
            self.assertIn(expected_cmd, calls)

        # Declining a disruptive proposal executes nothing
        calls.clear()
        prop_no = handle_native_chat("shut down", base_dir=self.home)
        self.assertTrue(prop_no["pending_proposal"])
        declined = handle_native_chat("no", base_dir=self.home)
        self.assertTrue(declined["ok"])
        self.assertEqual(calls, [])

    def test_03_everyday_controls_report_missing_tools_honestly(self) -> None:
        set_command_runner(lambda cmd: (127, f"{cmd[0]}: not found"))
        self.assertFalse(adjust_volume(action="up", base_dir=self.home)["ok"])
        self.assertFalse(adjust_brightness(action="up", base_dir=self.home)["ok"])
        self.assertFalse(set_wifi_state(True, base_dir=self.home)["ok"])
        self.assertFalse(take_screenshot(base_dir=self.home)["ok"])
        self.assertFalse(lock_screen()["ok"])
        self.assertFalse(execute_power_action("sleep")["ok"])

    # ------------------------------------------------------------------
    # Issue 3: Quick Settings honestly report failures & keep state synced
    # ------------------------------------------------------------------
    def test_04_quick_settings_report_real_failures_without_lying(self) -> None:
        qs = QuickSettingsBackend(dry_run=False, runner=lambda cmd: (1, "no hardware"))
        orig_wifi = qs.state.wifi_enabled
        orig_bt = qs.state.bluetooth_enabled
        orig_vol = qs.state.volume_pct
        orig_br = qs.state.brightness_pct
        orig_kb = qs.state.keyboard_layout

        res_wifi = qs.set_wifi(not orig_wifi)
        self.assertFalse(res_wifi["ok"])
        self.assertEqual(qs.state.wifi_enabled, orig_wifi)
        self.assertTrue(res_wifi.get("message"))

        res_bt = qs.set_bluetooth(not orig_bt)
        self.assertFalse(res_bt["ok"])
        self.assertEqual(qs.state.bluetooth_enabled, orig_bt)

        res_vol = qs.set_volume(25)
        self.assertFalse(res_vol["ok"])
        self.assertEqual(qs.state.volume_pct, orig_vol)

        res_br = qs.set_brightness(30)
        self.assertFalse(res_br["ok"])
        self.assertEqual(qs.state.brightness_pct, orig_br)

        res_kb = qs.set_keyboard_layout("fr")
        self.assertFalse(res_kb["ok"])
        self.assertEqual(qs.state.keyboard_layout, orig_kb)

    # ------------------------------------------------------------------
    # Issue 4: Real persistent timers & reminders (not 5-min focus clamp)
    # ------------------------------------------------------------------
    def test_05_real_timers_and_reminders_persist_list_cancel_and_fire(self) -> None:
        # 30-second timer (previously impossible due to 5-min focus clamp!)
        r_tmr = handle_native_chat("set a timer for 30 seconds for tea", base_dir=self.home)
        self.assertTrue(r_tmr["ok"])
        self.assertEqual(r_tmr["intent"], "timer_start")
        self.assertIn("30 seconds", r_tmr["reply"])

        # 2-minute timer
        r_tmr2 = handle_native_chat("set a timer for 2 minutes", base_dir=self.home)
        self.assertEqual(r_tmr2["intent"], "timer_start")
        self.assertIn("2 minutes", r_tmr2["reply"])

        # List timers
        r_list = handle_native_chat("show my timers", base_dir=self.home)
        self.assertEqual(r_list["intent"], "timer_list")
        self.assertIn("2 active timers", r_list["reply"])

        # Cancel specific timer
        r_can = handle_native_chat("cancel the tea timer", base_dir=self.home)
        self.assertEqual(r_can["intent"], "timer_cancel")
        self.assertIn("tea", r_can["reply"].lower())
        self.assertEqual(list_timers_and_reminders(kind="timer", base_dir=self.home)["count"], 1)

        # Timed reminder (relative)
        r_rem = handle_native_chat("remind me in 10 minutes to call Alex", base_dir=self.home)
        self.assertEqual(r_rem["intent"], "reminder_set")
        self.assertIn("call Alex", r_rem["reply"])

        # Timed reminder (clock time)
        r_rem2 = handle_native_chat("remind me at 3:30 pm to check the oven", base_dir=self.home)
        self.assertEqual(r_rem2["intent"], "reminder_set")
        self.assertIn("check the oven", r_rem2["reply"])

        # Untimed reminder is saved honestly as a note
        r_untimed = handle_native_chat("remind me to buy milk", base_dir=self.home)
        self.assertEqual(r_untimed["intent"], "reminder_add")
        self.assertIn("note", r_untimed["reply"].lower())

        # Firing due items across simulated time advance
        now = time.time()
        create_timer(2, label="Quick Check", base_dir=self.home, now=now)
        self.assertEqual(check_due_items(base_dir=self.home, now=now + 1), [])
        fired = check_due_items(base_dir=self.home, now=now + 3)
        self.assertTrue(any(it["label"] == "Quick Check" for it in fired))
        # Single-fire: does not refire
        self.assertEqual(check_due_items(base_dir=self.home, now=now + 4), [])

        # Focus shield remains its own thing
        r_focus = route_chat_message("help me focus for 25 minutes", base_dir=self.home)
        self.assertTrue(r_focus.handled)
        self.assertEqual(r_focus.intent, "focus_shield_preview")

    # ------------------------------------------------------------------
    # Issue 5: Model swap is a real yes/no proposal (not a dead end)
    # ------------------------------------------------------------------
    def test_06_model_swap_proposes_yes_no_and_handles_already_best_and_offline(self) -> None:
        # Connected mode with different active model -> proposes yes/no
        (self.home / "config.json").write_text(json.dumps({"mode": "connected"}), encoding="utf-8")
        (self.home / "brain_state.json").write_text(
            json.dumps({"active_model": "older-small:1b", "installed_models": {"older-small:1b": {}}}),
            encoding="utf-8",
        )
        r_prop = handle_native_chat("update my AI model", base_dir=self.home)
        self.assertTrue(r_prop["ok"])
        self.assertEqual(r_prop["intent"], "model_lifecycle_plan")
        self.assertTrue(r_prop["pending_proposal"])
        self.assertIn("yes or no", r_prop["reply"].lower())

        # Confirming yes runs execute_model_swap with confirm=True
        with patch("sios.core.model_lifecycle_transfer.execute_model_swap") as mock_swap:
            mock_swap.return_value = {
                "ok": True,
                "executed": True,
                "message": "Swapped local AI with verified knowledge bundle.",
            }
            r_yes = handle_native_chat("yes", base_dir=self.home)
            self.assertTrue(r_yes["ok"])
            self.assertEqual(r_yes["intent"], "model_lifecycle_swap_executed")
            mock_swap.assert_called_once()
            self.assertTrue(mock_swap.call_args.kwargs.get("confirm"))

        # Offline mode when target isn't locally installed -> honest message, no proposal
        (self.home / "config.json").write_text(json.dumps({"mode": "local"}), encoding="utf-8")
        r_off = handle_native_chat("update my AI model", base_dir=self.home)
        self.assertFalse(r_off["pending_proposal"])
        self.assertIn("offline", r_off["reply"].lower())

        # Already on recommended model -> honest message, no proposal
        rec_model = r_off["data"]["target_model"]
        (self.home / "config.json").write_text(json.dumps({"mode": "connected"}), encoding="utf-8")
        (self.home / "brain_state.json").write_text(
            json.dumps({"active_model": rec_model, "installed_models": {rec_model: {}}}),
            encoding="utf-8",
        )
        r_same = handle_native_chat("update my AI model", base_dir=self.home)
        self.assertFalse(r_same["pending_proposal"])
        self.assertIn("already running", r_same["reply"].lower())

    # ------------------------------------------------------------------
    # Issue 6 & 7: Router precedence, non-hijack, and app display names
    # ------------------------------------------------------------------
    def test_07_router_precedence_does_not_hijack_unrelated_chat(self) -> None:
        self.assertIsNone(parse_timer_or_reminder_request("remind me what I was doing"))
        self.assertIsNone(parse_everyday_control_request("turn off ants"))
        self.assertIsNone(parse_everyday_control_request("restart the download"))
        self.assertIsNone(parse_everyday_control_request("what's the volume of this file"))

        r_ants = route_chat_message("turn off ants", base_dir=self.home)
        self.assertNotEqual(r_ants.intent, "everyday_control_shutdown_proposal")

        r_dl = route_chat_message("restart the download", base_dir=self.home)
        self.assertNotEqual(r_dl.intent, "everyday_control_restart_proposal")

        r_vol = route_chat_message("what's the volume of this file", base_dir=self.home)
        self.assertNotEqual(r_vol.intent, "everyday_control_volume")

    def test_08_app_display_names_are_properly_cased(self) -> None:
        self.assertEqual(Opener._display_app_name("steam"), "Steam")
        self.assertEqual(Opener._display_app_name("gimp"), "GIMP")
        self.assertEqual(Opener._display_app_name("vlc"), "VLC")
        self.assertEqual(Opener._display_app_name("obs"), "OBS Studio")
        self.assertEqual(Opener._display_app_name("firefox"), "Firefox")

    def test_09_high_risk_actions_still_excluded_from_chat_confirm(self) -> None:
        for forbidden in ("delete_file", "wipe_memory", "install_disk", "firewall_change", "privileged_exec", "rollback_os"):
            self.assertNotIn(forbidden, ALLOWED_CHAT_CONFIRM_ACTIONS)


if __name__ == "__main__":
    unittest.main()
