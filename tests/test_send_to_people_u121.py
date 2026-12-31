"""Tests for sending files to people (Upgrade 121, ADR 0194).

Mail apps and nearby devices are fakes injected through the module hooks; share links
and the inbox are exercised over loopback only. No real mail client, external network
or speech engine is needed.
"""

from __future__ import annotations

import http.client
import json
import os
import re
import shutil
import stat
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class FakeMail:
    def __init__(self, available: bool = True) -> None:
        self.available = available
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str]) -> tuple[int, str]:
        self.calls.append(list(argv))
        return (0, "") if self.available else (127, "not found")

    def mail_available(self) -> bool:
        return self.available


class SendToPeopleTest(unittest.TestCase):
    def setUp(self) -> None:
        from sios.core import conversation_context as cc
        from sios.core import send_to_people as sp

        self.sp = sp
        self.cc = cc
        self.home = Path(tempfile.mkdtemp())
        self.base = Path(tempfile.mkdtemp())
        self._old = {k: os.environ.get(k) for k in ("HOME", "SIOS_HOME", "SIOS_LLM")}
        os.environ["HOME"] = str(self.home)
        os.environ["SIOS_HOME"] = str(self.base)
        os.environ["SIOS_LLM"] = "mock"
        for d in ("Documents", "Downloads", "Desktop", "Pictures", "Music", "Videos", ".ssh"):
            (self.home / d).mkdir()
        (self.home / "Downloads" / "gamma_report.pdf").write_text("gamma", encoding="utf-8")
        (self.home / ".ssh" / "id_ed25519").write_text("secret", encoding="utf-8")
        cc.clear_conversation_context(self.base)
        self.mail = FakeMail()
        self.delivered: list[str] = []
        sp.set_mail_launcher(self.mail)
        sp.set_device_sender(lambda dev, path: (self.delivered.append(Path(path).name) or True, "ok"))

    def tearDown(self) -> None:
        self.sp.set_mail_launcher(None)
        self.sp.set_device_sender(None)
        self.sp.stop_inbox_server()
        self.cc.clear_conversation_context(self.base)
        for k, v in self._old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def say(self, text: str, style: str = "text") -> dict:
        from sios.ui.native_chat import handle_native_chat

        return handle_native_chat(text, base_dir=self.base, input_style=style)

    def add_alex(self) -> None:
        self.say("add Alex as a contact, email alex@example.com")

    def contacts(self) -> list[dict]:
        return self.sp.load_contacts(self.base)

    # contacts
    def test_contacts_private_local_and_editable(self) -> None:
        self.add_alex()
        p = self.base / "contacts.json"
        self.assertTrue(p.is_file())
        self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600)
        self.assertFalse(json.loads(p.read_text())["cloud_sync"])
        self.assertIn("Alex", self.say("list my contacts")["reply"])
        self.say("change Alex's email to alex2@example.com")
        self.assertEqual(self.contacts()[0]["email"], "alex2@example.com")
        self.say("remove Alex from contacts", "voice")
        self.assertEqual(self.contacts(), [])

    def test_contacts_api_save_list_remove(self) -> None:
        st, res = self.sp.contacts_api(self.base, {"action": "save", "name": "Alex", "email": "alex@example.com"})
        self.assertEqual(st, 200)
        st, res = self.sp.contacts_api(self.base, {"action": "list"})
        self.assertEqual([c["name"] for c in res["contacts"]], ["Alex"])
        st, res = self.sp.contacts_api(self.base, {"action": "save", "name": "Alex", "email": "not-an-email"})
        self.assertEqual(st, 400)
        st, res = self.sp.contacts_api(self.base, {"action": "remove", "name": "Alex"})
        self.assertEqual(res["contacts"], [])

    def test_french_and_russian_contacts(self) -> None:
        self.say("ajoute Alex comme contact, email alex@example.com")
        self.assertEqual(len(self.contacts()), 1)
        self.say("удали Alex из контактов")
        self.assertEqual(self.contacts(), [])
        self.say("добавь Alex в контакты, email alex@example.com")
        self.assertEqual(len(self.contacts()), 1)
        self.say("supprime Alex des contacts")
        self.assertEqual(self.contacts(), [])

    # channels
    def test_email_channel_asks_then_opens_mail_app(self) -> None:
        self.add_alex()
        self.say("find gamma")
        q = self.say("send that to Alex")
        self.assertIn("Send gamma_report.pdf to Alex by email", q["reply"])
        self.assertEqual(q["data"]["channel"], "email")
        self.assertEqual(self.mail.calls, [])
        r = self.say("yes")
        self.assertEqual(len(self.mail.calls), 1)
        argv = self.mail.calls[0]
        self.assertEqual(argv[0], "xdg-email")
        self.assertIn("--attach", argv)
        self.assertIn("alex@example.com", argv)
        self.assertIn("press Send", r["reply"])
        self.assertNotEqual(self.say("yes").get("intent"), "conversation_share_confirmed")

    def test_device_channel_preferred_and_delivers(self) -> None:
        self.add_alex()
        self.say("pair Alex with nearby device 127.0.0.1 port 9")
        self.say("find gamma")
        q = self.say("send that to Alex")
        self.assertEqual(q["data"]["channel"], "device")
        self.assertIn("nearby SiOS device", q["reply"])
        r = self.say("yes")
        self.assertEqual(self.delivered, ["gamma_report.pdf"])
        self.assertTrue(r["data"]["sent"])
        self.assertEqual(self.mail.calls, [])

    def test_device_unreachable_is_honest(self) -> None:
        self.add_alex()
        self.say("pair Alex with nearby device 127.0.0.1 port 9")
        self.sp.set_device_sender(lambda dev, path: (False, "connection refused"))
        self.say("find gamma")
        self.say("send that to Alex")
        r = self.say("yes")
        self.assertIn("Nothing was sent", r["reply"])
        self.assertFalse(r["data"]["sent"])

    def _link_flow(self) -> str:
        self.add_alex()
        self.mail.available = False
        self.say("find gamma")
        q = self.say("send that to Alex")
        self.assertEqual(q["data"]["channel"], "link")
        r = self.say("yes")
        m = re.search(r"http://\S+/s/[A-Za-z0-9_-]+", r["reply"])
        self.assertIsNotNone(m, r["reply"])
        self.assertTrue(r["data"].get("share_link"))
        return m.group(0)

    @staticmethod
    def _get(url: str) -> tuple[int, bytes]:
        try:
            with urllib.request.urlopen(url, timeout=5) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, b""

    def test_link_channel_single_use(self) -> None:
        url = self._link_flow()
        self.assertEqual(self._get(url), (200, b"gamma"))
        self.assertEqual(self._get(url)[0], 410)
        self.assertEqual(self._get(url.rsplit("/", 1)[0] + "/nope")[0], 404)
        links = json.loads((self.base / "share_links.json").read_text())
        self.assertNotIn(url.rsplit("/", 1)[1], json.dumps(links))
        self.assertEqual(stat.S_IMODE((self.base / "share_links.json").stat().st_mode), 0o600)

    def test_link_expires(self) -> None:
        url = self._link_flow()
        real = time.time
        try:
            time.time = lambda: real() + self.sp.LINK_TTL_S + 5  # type: ignore[assignment]
            self.assertEqual(self._get(url)[0], 410)
        finally:
            time.time = real  # type: ignore[assignment]

    def test_unknown_contact_uses_link_and_says_why(self) -> None:
        self.say("find gamma")
        q = self.say("send that to Sam")
        self.assertEqual(q["data"]["channel"], "link")
        self.assertIn("not in your contacts", q["reply"])

    def test_direct_named_file(self) -> None:
        self.add_alex()
        q = self.say("send gamma_report.pdf to Alex")
        self.assertEqual(q.get("intent"), "conversation_share_confirm")
        self.say("yes")
        self.assertEqual(len(self.mail.calls), 1)

    # safety
    def test_secret_paths_refused(self) -> None:
        self.add_alex()
        secret = str(self.home / ".ssh" / "id_ed25519")
        q = self.say(f"send {secret} to Alex")
        self.assertNotEqual(q.get("intent"), "conversation_share_confirm")
        self.assertTrue(any(w in q["reply"].lower() for w in ("refus", "won't send", "blocked")), q["reply"])
        self.say("yes")
        self.assertEqual(self.mail.calls, [])
        self.cc.remember_turn("open key", {"intent": "open_anything", "reply": "Opened x", "data": {"opened_file": secret}}, base_dir=self.base)
        store = (self.base / "dialogue_recent.json").read_text()
        self.assertNotIn("id_ed25519", store)
        q = self.say("send that to Alex")
        self.assertEqual(q.get("intent"), "conversation_share_refused")

    def test_file_changed_to_secret_before_yes_refused(self) -> None:
        self.add_alex()
        self.say("find gamma")
        self.say("send that to Alex")
        target = self.home / "Downloads" / "gamma_report.pdf"
        target.unlink()
        target.symlink_to(self.home / ".ssh" / "id_ed25519")
        r = self.say("yes")
        self.assertIn("Nothing was sent", r["reply"])
        self.assertEqual(self.mail.calls, [])

    def test_no_and_cancel_send_nothing(self) -> None:
        self.add_alex()
        for word in ("no", "cancel"):
            self.say("find gamma")
            self.say("send that to Alex")
            r = self.say(word)
            self.assertEqual(r.get("intent"), "conversation_share_cancelled")
        self.assertEqual(self.mail.calls, [])

    def test_receipt_logs_send(self) -> None:
        from sios.privacy.receipt import build_weekly_receipt

        self.add_alex()
        self.say("find gamma")
        self.say("send that to Alex")
        self.say("yes")
        rec = build_weekly_receipt(self.base)
        sec = rec["payload"]["send_to_people"]
        self.assertEqual(sec["sends_by_channel"].get("email"), 1)
        self.assertEqual(sec["sends"][-1]["recipient"], "Alex")
        self.assertTrue(sec["contacts_local_only"])

    # surfaces and languages
    def test_web_chat_and_voice(self) -> None:
        from sios.ui.web_conversation import default_chat
        from sios.ui.web_shell import BreathShellBridge

        self.add_alex()
        bridge = BreathShellBridge(base_dir=self.base)
        bridge.handle_chat("find gamma")
        q = bridge.handle_chat("send that to Alex")
        self.assertEqual(q["data"]["channel"], "email")
        bridge.handle_chat("yes")
        self.assertEqual(len(self.mail.calls), 1)
        default_chat("find gamma", "en")
        q = default_chat("send that to Alex", "en")
        self.assertEqual(q["data"]["channel"], "email")
        default_chat("oui", "fr")
        self.assertEqual(len(self.mail.calls), 2)

    def test_french_russian_yes(self) -> None:
        self.add_alex()
        self.say("find gamma")
        self.say("envoie ça à Alex")
        self.say("oui")
        self.say("find gamma")
        self.say("отправь это Alex")
        self.say("да")
        self.assertEqual(len(self.mail.calls), 2)

    # inbox (Upgrade 122: mutual TLS with pinned keys; plain HTTP & unpinned sends rejected)
    def test_inbox_off_by_default_and_receives_when_enabled(self) -> None:
        from sios.core import nearby_transfer as nt

        self.assertFalse(self.sp.inbox_enabled(self.base))
        (self.base / "send_inbox.json").write_text(json.dumps({"enabled": True, "port": 0}))
        ok, _msg = self.sp.start_inbox_server(self.base, self.home)
        self.assertTrue(ok)
        port = self.sp.get_inbox_server_port()
        self.assertIsNotNone(port)
        assert port is not None
        # Plain HTTP is rejected by the TLS inbox
        with self.assertRaises(Exception):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
            conn.request("POST", "/sios-inbox", body=b"hello", headers={"X-SiOS-Filename": "..%2F..%2Fevil.txt"})
            conn.getresponse()
        # Paired TLS peer delivers safely with path traversal blocked
        sender_base = Path(tempfile.mkdtemp(prefix="sios_sender_a_"))
        self.addCleanup(shutil.rmtree, sender_base, ignore_errors=True)
        sess = nt.start_pairing("Sam", base_dir=self.base, host="127.0.0.1", port=port)
        req = nt.request_pairing("Alex", "127.0.0.1", port, sess["code"], base_dir=sender_base)
        self.assertTrue(req.get("ok"), req)
        self.assertTrue(nt.confirm_pairing(sess["session_id"], sess["code"], base_dir=self.base).get("ok"))
        self.assertTrue(nt.complete_pairing(req["session_id"], sess["code"], base_dir=sender_base).get("ok"))
        id_b = nt.ensure_device_identity(self.base)
        ok_tls, why = nt.send_file_encrypted(
            {"host": "127.0.0.1", "port": port, "fingerprint": id_b["fingerprint"]},
            str(self.home / "Downloads" / "gamma_report.pdf"),
            base_dir=sender_base,
            filename_override="../../evil.txt",
        )
        self.assertTrue(ok_tls, why)
        got = self.home / "Downloads" / "SiOS Received" / "evil.txt"
        self.assertTrue(got.is_file())
        self.assertEqual(got.read_bytes(), b"gamma")
        self.assertFalse((self.home / "evil.txt").exists())

    def test_real_device_sender_roundtrip(self) -> None:
        from sios.core import nearby_transfer as nt

        (self.base / "send_inbox.json").write_text(json.dumps({"enabled": True, "port": 0}))
        self.assertTrue(self.sp.start_inbox_server(self.base, self.home)[0])
        port = self.sp.get_inbox_server_port()
        self.assertIsNotNone(port)
        assert port is not None
        # Unpinned device is refused fail-closed
        ok_unpinned, _ = self.sp._default_device_sender(
            {"host": "127.0.0.1", "port": port},
            str(self.home / "Downloads" / "gamma_report.pdf"),
        )
        self.assertFalse(ok_unpinned)
        # Paired peer succeeds over mutual TLS
        sender_base = Path(tempfile.mkdtemp(prefix="sios_sender_b_"))
        self.addCleanup(shutil.rmtree, sender_base, ignore_errors=True)
        sess = nt.start_pairing("Sam", base_dir=self.base, host="127.0.0.1", port=port)
        req = nt.request_pairing("Alex", "127.0.0.1", port, sess["code"], base_dir=sender_base)
        self.assertTrue(req.get("ok"), req)
        self.assertTrue(nt.confirm_pairing(sess["session_id"], sess["code"], base_dir=self.base).get("ok"))
        self.assertTrue(nt.complete_pairing(req["session_id"], sess["code"], base_dir=sender_base).get("ok"))
        dev = (self.sp.find_contact("Alex", sender_base) or {}).get("device") or {}
        ok, why = self.sp._default_device_sender(dev, str(self.home / "Downloads" / "gamma_report.pdf"), base_dir=sender_base)
        self.assertTrue(ok, why)
        self.assertTrue((self.home / "Downloads" / "SiOS Received" / "gamma_report.pdf").is_file())
        ok, _why = self.sp._default_device_sender(
            {"host": "8.8.8.8", "port": port, "fingerprint": dev.get("fingerprint")},
            str(self.home / "Downloads" / "gamma_report.pdf"),
            base_dir=sender_base,
        )
        self.assertFalse(ok)

    # static invariants
    def test_static_invariants(self) -> None:
        src = (ROOT / "src" / "sios" / "core" / "send_to_people.py").read_text(encoding="utf-8")
        self.assertNotIn("shell=True", src)
        self.assertNotIn("sudo", src)
        self.assertIsNone(re.search(r"\b(eval|exec)\(", src))
        js = (ROOT / "src" / "sios" / "ui" / "web" / "control_center.js").read_text(encoding="utf-8")
        self.assertIn("cc-contacts-load-btn", js)
        html = (ROOT / "src" / "sios" / "ui" / "web" / "index.html").read_text(encoding="utf-8")
        self.assertEqual(len(re.findall(r'class="cc-tab(?: active)?"', html)), 12)
        self.assertIn('id="cc-contacts-card"', html)


if __name__ == "__main__":
    unittest.main()
