"""Everyday peripherals autopilot (ADR 0060)."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from sios.hw_autopilot.peripherals import (
    apply_display_layout,
    battery_status,
    bluetooth_disconnected,
    connect_bluetooth,
    copy_phone_photos,
    handle_peripheral_text,
    low_battery_guard,
    parse_peripheral_intent,
    print_preview,
    refuse_autorun,
    remembered_layout,
    set_brightness,
    set_lid_behavior,
    set_power_profile,
)


class PeripheralCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.old = os.environ.get("SIOS_HOME")
        os.environ["SIOS_HOME"] = str(self.home)

    def tearDown(self) -> None:
        for key in ("SIOS_BT_MOCK", "SIOS_DISPLAY_MOCK", "SIOS_UPOWER_MOCK", "SIOS_MTP_MOCK"):
            os.environ.pop(key, None)
        if self.old is None:
            os.environ.pop("SIOS_HOME", None)
        else:
            os.environ["SIOS_HOME"] = self.old
        self.tmp.cleanup()


class TestBluetooth(PeripheralCase):
    def _mock(self, devices):
        path = self.home / "bt.json"
        path.write_text(json.dumps({"adapter": True, "devices": devices, "connected": [], "sink": "speakers"}))
        os.environ["SIOS_BT_MOCK"] = str(path)
        return path

    def test_connect_headphones_sets_a2dp_and_restores_on_disconnect(self) -> None:
        path = self._mock([{"address": "AA:BB:CC:DD:EE:01", "name": "Sony Headphones"}])
        res = connect_bluetooth("headphones")
        self.assertTrue(res.ok, res.message)
        self.assertTrue(res.verified)
        self.assertEqual(res.details["profile"], "a2dp-sink")
        data = json.loads(path.read_text())
        self.assertEqual(data["sink"], "bluez_headphones")
        back = bluetooth_disconnected()
        self.assertTrue(back.verified, back.message)
        self.assertEqual(json.loads(path.read_text())["sink"], "speakers")

    def test_mic_needed_uses_hfp(self) -> None:
        self._mock([{"address": "AA:BB:CC:DD:EE:01", "name": "Headset"}])
        res = connect_bluetooth("headphones", mic_needed=True)
        self.assertEqual(res.details["profile"], "headset-head-unit")

    def test_two_headphones_asks(self) -> None:
        self._mock([
            {"address": "1", "name": "Headphones A"},
            {"address": "2", "name": "Headphones B"},
        ])
        res = connect_bluetooth("headphones")
        self.assertTrue(res.asked)

    def test_mouse(self) -> None:
        self._mock([{"address": "M", "name": "Logitech Mouse"}])
        res = connect_bluetooth("mouse")
        self.assertTrue(res.ok, res.message)


class TestDisplays(PeripheralCase):
    def test_extend_and_remember(self) -> None:
        path = self.home / "displays.json"
        path.write_text(json.dumps([
            {"name": "eDP-1", "connected": True, "primary": True},
            {"name": "HDMI-1", "connected": True, "primary": False},
        ]))
        os.environ["SIOS_DISPLAY_MOCK"] = str(path)
        res = apply_display_layout("extend")
        self.assertTrue(res.ok, res.message)
        saved = remembered_layout()
        self.assertEqual(saved["mode"], "extend")

    def test_single_display_explains(self) -> None:
        path = self.home / "displays.json"
        path.write_text(json.dumps([{"name": "screen", "connected": True, "primary": True}]))
        os.environ["SIOS_DISPLAY_MOCK"] = str(path)
        res = apply_display_layout("mirror")
        self.assertFalse(res.ok)
        self.assertIn("second monitor", res.message)


class TestPower(PeripheralCase):
    def test_battery_mock_and_low_guard(self) -> None:
        path = self.home / "bat.json"
        path.write_text(json.dumps({"percentage": 12, "state": "discharging", "time_to_empty_min": 18}))
        os.environ["SIOS_UPOWER_MOCK"] = str(path)
        res = battery_status()
        self.assertIn("12%", res.message)
        self.assertIn("18 minutes", res.message)
        low = low_battery_guard()
        self.assertIn("low", low.message.lower())
        self.assertTrue((self.home / "peripherals" / "low_battery.json").is_file())

    def test_profile_lid_brightness(self) -> None:
        self.assertIn("power-saver", set_power_profile("weak").message)
        self.assertTrue(set_lid_behavior("suspend").ok)
        self.assertTrue(set_brightness(40).ok)


class TestUsbAndPhone(PeripheralCase):
    def test_autorun_refused(self) -> None:
        drive = self.home / "usb"
        drive.mkdir()
        (drive / "autorun.inf").write_text("[autorun]\nopen=evil.exe\n")
        (drive / "photo.jpg").write_bytes(b"jpg")
        refused = refuse_autorun(drive)
        self.assertEqual(refused, ["autorun.inf"])
        saved = json.loads((self.home / "peripherals" / "autorun.json").read_text())
        self.assertFalse(saved["executed"])

    def test_copy_phone_photos(self) -> None:
        phone = self.home / "phone"
        phone.mkdir()
        (phone / "IMG_1.jpg").write_bytes(b"one")
        (phone / "notes.txt").write_text("no")
        os.environ["SIOS_MTP_MOCK"] = str(phone)
        dest = self.home / "pics"
        res = copy_phone_photos(str(dest))
        self.assertTrue(res.ok, res.message)
        self.assertTrue((dest / "IMG_1.jpg").is_file())
        self.assertFalse((dest / "notes.txt").exists())


class TestIntents(PeripheralCase):
    def test_languages(self) -> None:
        cases = {
            "connect my headphones": "bt_headphones",
            "connecte mon casque": "bt_headphones",
            "подключи мои наушники": "bt_headphones",
            "print preview notes.txt": "print_preview",
            "aperçu avant impression notes.txt": "print_preview",
            "предпросмотр печати notes.txt": "print_preview",
            "mirror the displays": "display_mirror",
            "dupliquer l'écran": "display_mirror",
            "battery status": "battery",
            "niveau de batterie": "battery",
            "сколько заряда": "battery",
            "copy my photos from the phone": "phone_photos",
            "copier mes photos": "phone_photos",
            "скопируй мои фото": "phone_photos",
            "test my mic": "mic_test",
            "eject the usb": "usb_eject",
        }
        for text, intent in cases.items():
            parsed = parse_peripheral_intent(text)
            self.assertIsNotNone(parsed, text)
            self.assertEqual(parsed[0], intent, text)

    def test_preview_text(self) -> None:
        doc = self.home / "notes.txt"
        doc.write_text("hello printer\nsecond line\n")
        res = print_preview(str(doc))
        self.assertTrue(res.ok)
        self.assertIn("hello printer", res.message)

    def test_handle_battery_phrase(self) -> None:
        path = self.home / "bat.json"
        path.write_text(json.dumps({"percentage": 80, "state": "charging", "time_to_empty_min": None}))
        os.environ["SIOS_UPOWER_MOCK"] = str(path)
        res = handle_peripheral_text("battery status")
        self.assertIsNotNone(res)
        self.assertIn("80%", res.message)


if __name__ == "__main__":
    unittest.main()
