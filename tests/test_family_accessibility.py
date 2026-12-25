"""Family, guest and accessibility tests (ADR 0062)."""

from __future__ import annotations

import os
import socket
import struct
import tempfile
import unittest
from pathlib import Path

from sios.accessibility.settings import caption_for_reply, css_for, endpoint_window_ms, load_settings, save_settings
from sios.family.dnsfilter import SafeDnsFilter, query_name
from sios.family.guest import GuestSession
from sios.family.intents import handle_family_text
from sios.family.kid import KidControls, kid_defaults
from sios.family.profiles import FamilyStore
from sios.voice.vad import EndpointingStateMachine


def _dns_query(name: str) -> bytes:
    header = struct.pack("!HHHHHH", 0x1234, 0x0100, 1, 0, 0, 0)
    q = b"".join(bytes([len(p)]) + p.encode() for p in name.split(".")) + b"\x00"
    return header + q + struct.pack("!HH", 1, 1)


class FamilyAccessibilityTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self._old = os.environ.get("SIOS_HOME")
        os.environ["SIOS_HOME"] = str(self.root)

    def tearDown(self) -> None:
        if self._old is None:
            os.environ.pop("SIOS_HOME", None)
        else:
            os.environ["SIOS_HOME"] = self._old
        self._tmp.cleanup()

    def test_add_profile_and_pin_switch(self) -> None:
        store = FamilyStore(self.root, create_unix_users=False)
        leo = store.add_profile("Leo", "2468", role="kid", speaker_hint="leo-voice")
        self.assertEqual(leo.role, "kid")
        self.assertEqual(leo.screen_time_minutes, 60)
        paths = store.profile_paths("Leo")
        self.assertTrue(Path(paths["personal_model"]).is_dir())
        self.assertTrue(Path(paths["privacy_receipt"]).is_dir())
        self.assertTrue(Path(paths["files"]).is_dir())
        asked = store.request_switch("Leo", speaker_hint="leo-voice")
        self.assertTrue(asked["needs_pin"])
        self.assertIn("convenience", asked["message"])
        bad = store.confirm_switch("0000")
        self.assertFalse(bad["ok"])
        self.assertIsNone(store.active())
        ok = store.confirm_switch("2468")
        self.assertTrue(ok["ok"])
        self.assertEqual(store.active()["name"], "Leo")

    def test_chat_add_and_switch(self) -> None:
        added = handle_family_text("add my son Leo", pin="1357")
        self.assertTrue(added and added["ok"] and added["role"] == "kid")
        switched = handle_family_text("it's Leo")
        self.assertTrue(switched and switched["needs_pin"])
        confirmed = handle_family_text("pin 1357")
        self.assertTrue(confirmed and confirmed["ok"])

    def test_guest_wipe(self) -> None:
        guest = GuestSession(self.root, create_unix_users=False)
        info = guest.start()
        marker = Path(info["home"]) / "secret.txt"
        marker.write_text("guest-data", encoding="utf-8")
        ended = guest.end()
        self.assertTrue(ended["wiped"])
        self.assertFalse(Path(info["home"]).exists())
        self.assertFalse(marker.exists())

    def test_kid_approval_and_screen_time(self) -> None:
        store = FamilyStore(self.root, create_unix_users=False)
        store.add_profile("Leo", "2468", role="kid", age=8)
        kid = KidControls(self.root)
        req = kid.request_parent_approval("Leo", "install", "steam")
        self.assertEqual(req["status"], "pending")
        self.assertIn("I asked your dad", req["child_message"])
        self.assertFalse(req["secret_monitoring"])
        kid.set_screen_time("Leo", 30)
        kid.record_usage("Leo", 30)
        status = kid.screen_time_status("Leo")
        self.assertTrue(status["blocked"])
        self.assertTrue(kid_defaults(8)["safe_browsing_dns"])
        self.assertEqual(kid_defaults(14)["screen_time_minutes"], 120)

    def test_dns_filter_blocks_without_history(self) -> None:
        filt = SafeDnsFilter(upstream=("127.0.0.1", 9))
        host, port = filt.start()
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.settimeout(2)
            packet = _dns_query("adult.example")
            self.assertEqual(query_name(packet), "adult.example")
            sock.sendto(packet, (host, port))
            reply, _ = sock.recvfrom(4096)
            self.assertEqual(reply[3] & 0x0F, 3)
            self.assertEqual(filt.blocked_count, 1)
            sock.close()
        finally:
            filt.stop()

    def test_accessibility_settings(self) -> None:
        save_settings(
            {
                "large_text": True,
                "high_contrast": True,
                "dyslexia_font": True,
                "reduced_motion": True,
                "slow_speech": True,
                "captions": True,
            },
            self.root,
        )
        settings = load_settings(self.root)
        css = css_for(settings)
        self.assertIn("20px", css)
        self.assertIn("#000000", css)
        self.assertIn("Atkinson Hyperlegible", css)
        self.assertIn("animation: none", css)
        self.assertGreaterEqual(endpoint_window_ms(self.root), 1400)
        self.assertEqual(caption_for_reply("Hello there", self.root), "Hello there")
        ep = EndpointingStateMachine(frame_ms=30)
        self.assertGreaterEqual(ep.silence_timeout_frames * ep.frame_ms, 1400)


    def test_chat_generates_pin_and_stores_scrypt(self) -> None:
        added = handle_family_text("add my son Leo")
        self.assertTrue(added and added["ok"])
        pin = added.get("pin_shown_once")
        self.assertTrue(pin and pin != "0000" and len(pin) == 6)
        self.assertNotIn("0000", added["message"])
        store = FamilyStore(self.root, create_unix_users=False)
        profile = store.get("Leo")
        self.assertTrue(profile.pin_hash.startswith("scrypt$"))
        self.assertTrue(store.verify_pin("Leo", pin))

    def test_pin_lockout_and_owner_set_pin(self) -> None:
        store = FamilyStore(self.root, create_unix_users=False)
        store.add_profile("Leo", "2468", role="kid")
        store.request_switch("Leo")
        for _ in range(4):
            bad = store.confirm_switch("1111")
            self.assertFalse(bad["ok"])
            self.assertFalse(bad.get("locked"))
        locked = store.confirm_switch("1111")
        self.assertTrue(locked.get("locked"))
        still = store.confirm_switch("2468")
        self.assertTrue(still.get("locked"))
        changed = handle_family_text("set Leo's PIN to 8642")
        self.assertTrue(changed and changed["ok"])
        store.request_switch("Leo")
        ok = store.confirm_switch("8642")
        self.assertTrue(ok["ok"])


if __name__ == "__main__":

    unittest.main()
