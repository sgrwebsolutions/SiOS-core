"""Unit tests for Upgrade 105: Everyday PC tasks (ADR 0181).

Uses fresh EN/FR/RU examples (disjoint from dev7_everyday_blind.json) and fake
command runners so host desktop state is never mutated.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from sios.core.chat_router import route_chat_message
from sios.core.dialogue_state import clear_dialogue_state
from sios.core.everyday_controls import set_command_runner, take_screenshot
from sios.core.everyday_tasks import (
    connect_wifi,
    control_bluetooth,
    execute_app_lifecycle,
    execute_forget_wifi,
    execute_print_file,
    get_battery_status,
    list_printers,
    parse_everyday_task,
    set_default_app_for_type,
    set_default_browser,
    set_do_not_disturb,
    set_night_light,
    set_power_profile,
    switch_audio_output,
)
from sios.core.human_settings import get_human_settings


class EverydayTasksU105Tests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="sios-u105-")
        self.root = Path(self._td.name)
        self.base = self.root / "sios_home"
        self.home = self.root / "home"
        self.base.mkdir(parents=True, exist_ok=True)
        for sub in ("Documents", "Downloads", "Desktop", "Pictures"):
            (self.home / sub).mkdir(parents=True, exist_ok=True)
        (self.home / "Documents" / "report.pdf").write_text("pdf-data", encoding="utf-8")
        clear_dialogue_state(self.base)

    def tearDown(self) -> None:
        set_command_runner(None)
        self._td.cleanup()

    def test_01_audio_output_switch_and_missing_tools(self) -> None:
        calls: list[list[str]] = []

        def fake_ok(cmd: list[str]) -> tuple[int, str]:
            calls.append(cmd)
            if cmd == ["pactl", "list", "short", "sinks"]:
                return 0, "1\talsa_output.pci-analog-speakers\tpipewire\n2\tbluez_output.usb_headset\tpipewire"
            if cmd[:2] == ["pactl", "set-default-sink"]:
                return 0, ""
            return 127, "not found"

        res = switch_audio_output("headset", base_dir=self.base, runner=fake_ok)
        self.assertTrue(res["ok"])
        self.assertEqual(res["sink"], "bluez_output.usb_headset")
        self.assertIn(["pactl", "set-default-sink", "bluez_output.usb_headset"], calls)

        res_miss = switch_audio_output("speakers", base_dir=self.base, runner=lambda c: (127, f"{c[0]}: not found"))
        self.assertFalse(res_miss["ok"])
        self.assertIn("Next step:", res_miss["message"])

    def test_02_night_light_and_missing_gamma_tool(self) -> None:
        seen: list[list[str]] = []

        def fake_rs(cmd: list[str]) -> tuple[int, str]:
            seen.append(cmd)
            if cmd[0] == "redshift":
                return 0, ""
            return 127, "not found"

        on_res = set_night_light(True, temp_k=3800, base_dir=self.base, runner=fake_rs)
        self.assertTrue(on_res["ok"])
        self.assertEqual(on_res["tool"], "redshift")
        off_res = set_night_light(False, base_dir=self.base, runner=fake_rs)
        self.assertTrue(off_res["ok"])
        self.assertIn(["redshift", "-x"], seen)

        no_tool = set_night_light(True, base_dir=self.base, runner=lambda c: (127, "not found"))
        self.assertFalse(no_tool["ok"])
        self.assertTrue(no_tool.get("preference_saved"))
        self.assertIn("Next step:", no_tool["message"])

    def test_03_bluetooth_adapter_missing_and_pair_connect(self) -> None:
        no_adp = control_bluetooth("status", base_dir=self.base, runner=lambda c: (0, "No default controller available"))
        self.assertFalse(no_adp["ok"])
        self.assertFalse(no_adp.get("adapter_present", True))
        self.assertIn("No Bluetooth adapter", no_adp["message"])
        self.assertIn("Next step:", no_adp["message"])

        no_bin = control_bluetooth("on", base_dir=self.base, runner=lambda c: (127, "bluetoothctl: not found"))
        self.assertFalse(no_bin["ok"])
        self.assertIn("Next step:", no_bin["message"])

        calls: list[list[str]] = []

        def fake_bt(cmd: list[str]) -> tuple[int, str]:
            calls.append(cmd)
            if cmd == ["bluetoothctl", "show"]:
                return 0, "Controller AA:BB:CC:DD:EE:FF\n\tPowered: yes"
            if cmd == ["bluetoothctl", "devices"]:
                return 0, "Device 11:22:33:44:55:66 StudioBuds"
            return 0, "OK"

        res = control_bluetooth("pair", device="StudioBuds", base_dir=self.base, runner=fake_bt)
        self.assertTrue(res["ok"])
        self.assertIn(["bluetoothctl", "pair", "11:22:33:44:55:66"], calls)
        self.assertIn(["bluetoothctl", "connect", "11:22:33:44:55:66"], calls)

    def test_04_screenshot_modes_area_window_and_missing(self) -> None:
        calls: list[list[str]] = []

        def fake_area(cmd: list[str]) -> tuple[int, str]:
            calls.append(cmd)
            if cmd == ["slurp"]:
                return 0, "10,20 300x200"
            if cmd[:3] == ["grim", "-g", "10,20 300x200"]:
                Path(cmd[3]).write_bytes(b"\x89PNG\r\n")
                return 0, ""
            return 127, "not found"

        area = take_screenshot(mode="area", base_dir=self.base, runner=fake_area)
        self.assertTrue(area["ok"])
        self.assertEqual(area["tool"], "grim+slurp")
        self.assertTrue(Path(area["path"]).is_file())
        self.assertIn(area["path"], area["message"])

        win = take_screenshot(
            mode="window",
            base_dir=self.base,
            runner=lambda c: (0, "") if c[0] == "scrot" and "-u" in c else (127, "not found"),
        )
        self.assertTrue(win["ok"])
        self.assertEqual(win["tool"], "scrot")

        miss = take_screenshot(mode="full", base_dir=self.base, runner=lambda c: (127, "not found"))
        self.assertFalse(miss["ok"])
        self.assertIn("Next step:", miss["message"])

    def test_05_printers_list_and_confirmed_print_with_secret_guard(self) -> None:
        def fake_cups(cmd: list[str]) -> tuple[int, str]:
            if cmd == ["lpstat", "-p"]:
                return 0, "printer OfficeLaser is idle."
            if cmd == ["lpstat", "-d"]:
                return 0, "system default destination: OfficeLaser"
            if cmd[0] == "lp":
                return 0, "request id is OfficeLaser-42"
            return 127, "not found"

        listed = list_printers(runner=fake_cups)
        self.assertTrue(listed["ok"])
        self.assertEqual(listed["printers"], ["OfficeLaser"])

        # Secret path must fail closed
        sec = execute_print_file("~/.ssh/id_rsa", home_dir=self.home, runner=fake_cups)
        self.assertFalse(sec["ok"])
        self.assertIn("refused", sec["message"].lower())

        # Valid file inside home prints cleanly
        ok_p = execute_print_file("Documents/report.pdf", home_dir=self.home, runner=fake_cups)
        self.assertTrue(ok_p["ok"])
        self.assertIn("report.pdf", ok_p["message"])

        # Chat route proposes confirmation first, never prints without yes
        set_command_runner(fake_cups)
        prop = route_chat_message("Please print report.pdf from Documents", base_dir=self.base, home_dir=self.home, enable_ai_planner=False)
        self.assertTrue(prop.handled)
        self.assertEqual(prop.intent, "everyday_control_print_file_proposal")
        self.assertFalse(prop.data.get("mutated"))

    def test_06_battery_power_profile_wifi_defaults_and_dnd(self) -> None:
        def fake_upower(cmd: list[str]) -> tuple[int, str]:
            if cmd == ["upower", "-e"]:
                return 0, "/org/freedesktop/UPower/devices/battery_BAT0"
            if cmd[0] == "upower" and cmd[1] == "-i":
                return 0, "  state: discharging\n  percentage: 74%\n  time to empty: 4.2 hours"
            return 127, "not found"

        bat = get_battery_status(runner=fake_upower)
        self.assertTrue(bat["ok"])
        self.assertEqual(bat["percentage"], "74")

        pp = set_power_profile("power-saver", base_dir=self.base, runner=lambda c: (0, "") if c[:2] == ["powerprofilesctl", "set"] else (127, "not found"))
        self.assertTrue(pp["ok"])
        self.assertEqual(pp["tool"], "powerprofilesctl")

        wc = connect_wifi("StudioWiFi", base_dir=self.base, runner=lambda c: (0, "successfully activated") if c[:4] == ["nmcli", "dev", "wifi", "connect"] else (127, "not found"))
        self.assertTrue(wc["ok"])

        wf = execute_forget_wifi("StudioWiFi", base_dir=self.base, runner=lambda c: (0, "deleted") if c[:4] == ["nmcli", "connection", "delete", "id"] else (127, "not found"))
        self.assertTrue(wf["ok"])

        br = set_default_browser("Chromium", runner=lambda c: (0, "") if c == ["xdg-settings", "set", "default-web-browser", "chromium.desktop"] else (127, "not found"))
        self.assertTrue(br["ok"])

        dm = set_default_app_for_type("mpv", "mkv", runner=lambda c: (0, "") if c == ["xdg-mime", "default", "mpv.desktop", "video/x-matroska"] else (127, "not found"))
        self.assertTrue(dm["ok"])

        dnd = set_do_not_disturb(True, base_dir=self.base)
        self.assertTrue(dnd["ok"])
        self.assertTrue(get_human_settings(self.base)["settings"]["quiet_mode"])

    def test_07_app_lifecycle_confirmation_and_execution(self) -> None:
        calls: list[list[str]] = []

        def fake_fp(cmd: list[str]) -> tuple[int, str]:
            calls.append(cmd)
            if cmd[0] == "flatpak":
                return 0, "done"
            return 127, "not found"

        set_command_runner(fake_fp)
        prop = route_chat_message("Update Inkscape", base_dir=self.base, home_dir=self.home, enable_ai_planner=False)
        self.assertTrue(prop.handled)
        self.assertEqual(prop.intent, "everyday_control_app_update_proposal")
        self.assertEqual(calls, [])

        yes = route_chat_message("yes", base_dir=self.base, home_dir=self.home, enable_ai_planner=False)
        self.assertTrue(yes.handled)
        self.assertIn(["flatpak", "update", "--user", "-y", "inkscape"], calls)

        bad = execute_app_lifecycle("install", "--bad-flag", runner=fake_fp)
        self.assertFalse(bad["ok"])

    def test_08_multilingual_followups_and_chains_fresh_examples(self) -> None:
        set_command_runner(lambda c: (0, "Volume: 0.50") if c[0] in ("wpctl", "pactl", "bluetoothctl", "nmcli", "redshift") else (127, "not found"))
        # Fresh followup: set volume then "and make it quieter"
        r1 = route_chat_message("Set volume to 65%", base_dir=self.base, home_dir=self.home, enable_ai_planner=False)
        self.assertTrue(r1.handled)
        r2 = route_chat_message("and make it quieter", base_dir=self.base, home_dir=self.home, enable_ai_planner=False)
        self.assertTrue(r2.handled)
        self.assertEqual(r2.intent, "everyday_control_volume")

        # Fresh chain in FR
        chain = route_chat_message(
            "Active le mode ne pas déranger et monte le volume",
            base_dir=self.base,
            home_dir=self.home,
            enable_ai_planner=False,
        )
        self.assertTrue(chain.handled)
        plan = (chain.data or {}).get("plan")
        self.assertIsInstance(plan, dict)
        self.assertEqual([s["action"] for s in plan["steps"]], ["chain_router_step", "chain_router_step"])

        # Guard: unrelated sentence must not match
        self.assertIsNone(parse_everyday_task("What is the volume of this cylinder?"))

    def test_09_privileged_fallbacks_read_completed_process(self) -> None:
        import subprocess
        from unittest.mock import patch
        from sios.core.everyday_controls import adjust_brightness

        ok = subprocess.CompletedProcess(args=["helper"], returncode=0, stdout="done", stderr="")
        bad = subprocess.CompletedProcess(args=["helper"], returncode=1, stdout="", stderr="denied")
        missing = lambda c: (127, f"{c[0]}: not found")

        with patch("sios.security.priv_helper.has_priv_helper", return_value=True):
            with patch("sios.security.priv_helper.run_priv_helper", return_value=ok) as helper:
                res = execute_app_lifecycle("install", "Inkscape", runner=missing)
                self.assertTrue(res["ok"])
                self.assertEqual(res["tool"], "priv_helper_apt")
                self.assertEqual(helper.call_args.args[:2], ("apt-install", "inkscape"))
            with patch("sios.security.priv_helper.run_priv_helper", return_value=bad):
                res = execute_app_lifecycle("uninstall", "Inkscape", runner=missing)
                self.assertFalse(res["ok"])
                self.assertEqual(res["error"], "denied")
            real_is_dir = Path.is_dir

            def fake_is_dir(p: Path) -> bool:
                return True if str(p) == "/sys/class/backlight" else real_is_dir(p)

            with patch.object(Path, "is_dir", fake_is_dir):
                with patch("sios.security.priv_helper.run_priv_helper", return_value=ok) as helper:
                    res = adjust_brightness(action="set", pct=45, base_dir=self.base, runner=missing)
                    self.assertTrue(res["ok"])
                    self.assertEqual(res["tool"], "priv_helper_backlight")
                    self.assertEqual(helper.call_args.args[:2], ("backlight-set", "45"))
                with patch("sios.security.priv_helper.run_priv_helper", side_effect=subprocess.TimeoutExpired("helper", 5)):
                    res = adjust_brightness(action="set", pct=50, base_dir=self.base, runner=missing)
                    self.assertFalse(res["ok"])


if __name__ == "__main__":
    unittest.main()
