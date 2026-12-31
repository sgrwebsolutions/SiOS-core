"""Conversation context hardening (Upgrade 119, ADR 0193)."""

from __future__ import annotations

import os
import re
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from sios.core import conversation_context as cc
from sios.core.everyday_controls import set_command_runner
from sios.ui.native_chat import handle_native_chat

ROOT = Path(__file__).resolve().parents[1]


class FakeAudio:
    def __init__(self) -> None:
        self.vol = 70

    def __call__(self, cmd: list[str]) -> tuple[int, str]:
        if cmd[0] == "pactl":
            if cmd[1] == "get-sink-volume":
                return 0, f"Volume: front-left: 0 / {self.vol}%"
            if cmd[1] == "get-sink-mute":
                return 0, "Mute: no"
            if cmd[1] == "set-sink-volume":
                arg = cmd[3]
                if arg.endswith("+"):
                    self.vol = min(100, self.vol + int(arg[:-2].strip("%")))
                elif arg.endswith("-"):
                    self.vol = max(0, self.vol - int(arg[:-2].strip("%")))
                else:
                    self.vol = int(arg.strip("%"))
                return 0, ""
            return 0, ""
        return 1, "unavailable"


class ContextHardeningTest(unittest.TestCase):
    def setUp(self) -> None:
        self.audio = FakeAudio()
        set_command_runner(self.audio)
        self.home = Path(tempfile.mkdtemp())
        self.base = Path(tempfile.mkdtemp())
        self._old = {k: os.environ.get(k) for k in ("HOME", "SIOS_HOME", "SIOS_LLM")}
        os.environ["HOME"] = str(self.home)
        os.environ["SIOS_HOME"] = str(self.base)
        os.environ["SIOS_LLM"] = "mock"
        for d in ("Documents", "Downloads", "Desktop", "Pictures", "Music", "Videos"):
            (self.home / d).mkdir()
        (self.home / "Documents" / "report_alpha.txt").write_text("a", encoding="utf-8")
        (self.home / "Documents" / "notes_alpha.txt").write_text("b", encoding="utf-8")
        (self.home / "Downloads" / "gamma_report.pdf").write_text("c", encoding="utf-8")
        cc.clear_conversation_context(self.base)

    def tearDown(self) -> None:
        set_command_runner(None)
        for k, v in self._old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        cc.clear_conversation_context(self.base)

    def say(self, text: str, style: str = "text") -> dict:
        return handle_native_chat(text, base_dir=self.base, input_style=style)

    # 1. security
    def test_module_has_no_direct_launcher(self) -> None:
        src = (ROOT / "src" / "sios" / "core" / "conversation_context.py").read_text(encoding="utf-8")
        self.assertNotIn("xdg-open", src)
        self.assertIsNone(re.search(r"^\s*(?:import|from)\s+subprocess\b", src, re.MULTILINE))
        self.assertNotIn("Popen", src)

    def test_router_refusal_is_not_bypassed(self) -> None:
        calls: list[str] = []
        launched: list[str] = []
        real = subprocess.Popen

        class Watch(real):  # type: ignore[misc,valid-type]
            def __init__(self, args, *a, **kw):
                launched.append(str(args))
                super().__init__(args, *a, **kw)

        def route(cmd: str) -> dict:
            calls.append(cmd)
            return {"ok": False, "intent": "blocked", "reply": "Blocked for your privacy.", "data": {}}

        target = str(self.home / "Downloads" / "gamma_report.pdf")
        subprocess.Popen = Watch  # type: ignore[misc]
        try:
            res = cc._open_path(target, route)
            res2 = cc._open_path(target, None)
        finally:
            subprocess.Popen = real  # type: ignore[misc]
        self.assertEqual(calls, [f"open {target}"])
        self.assertEqual(launched, [])
        self.assertNotIn("resolved_reference", res["data"])
        self.assertIn("Blocked", res["reply"])
        self.assertEqual(launched, [])
        self.assertNotEqual(res2.get("intent"), "conversation_reference_open")

    # 2. pending actions
    def test_send_yes_confirms_once_and_is_honest(self) -> None:
        self.say("find gamma")
        q = self.say("send that to Alex")
        self.assertIn("Alex", q["reply"])
        r = self.say("yes")
        self.assertEqual(r.get("intent"), "conversation_share_confirmed")
        # Upgrade 121 (ADR 0194): a confirmed send now uses a real channel; here a one-time link is prepared.
        self.assertIn("nothing has been sent to them yet", r["reply"])
        self.assertIn("one-time share link", r["reply"])
        self.assertFalse(r["data"].get("sent"))
        again = self.say("yes")
        self.assertNotEqual(again.get("intent"), "conversation_share_confirmed")

    def test_send_voice_do_it_and_cancel(self) -> None:
        self.say("find gamma")
        self.say("send that to Alex", "voice")
        r = self.say("do it", "voice")
        self.assertEqual(r.get("intent"), "conversation_share_confirmed")
        self.say("send that to Alex")
        r = self.say("cancel")
        self.assertEqual(r.get("intent"), "conversation_share_cancelled")
        self.assertNotEqual(self.say("yes").get("intent"), "conversation_share_confirmed")

    def test_pending_expires(self) -> None:
        self.say("find gamma")
        self.say("send that to Alex")
        real = time.time
        try:
            time.time = lambda: real() + cc.PENDING_TTL_S + 5  # type: ignore[assignment]
            r = self.say("yes")
        finally:
            time.time = real  # type: ignore[assignment]
        self.assertEqual(r.get("intent"), "conversation_pending_expired")

    def test_duplicate_question_keeps_single_pending(self) -> None:
        self.say("find gamma")
        self.say("send that to Alex")
        self.say("send that to Alex")
        self.assertEqual(self.say("yes").get("intent"), "conversation_share_confirmed")
        self.assertNotEqual(self.say("yes").get("intent"), "conversation_share_confirmed")

    def test_unrelated_request_drops_pending(self) -> None:
        self.say("find gamma")
        self.say("send that to Alex")
        self.say("set volume to 40")
        self.assertNotEqual(self.say("yes").get("intent"), "conversation_share_confirmed")

    def test_risky_pending_keeps_priority(self) -> None:
        self.say("find gamma")
        self.say("send that to Alex")
        self.say("shut down")
        r = self.say("no")
        self.assertNotEqual(r.get("intent"), "conversation_share_cancelled")

    # 3. alternatives from listings
    def test_listing_feeds_ordinals_and_other_one(self) -> None:
        listing = self.say("list files in documents")["reply"]
        names = [ln.strip() for ln in listing.splitlines()[1:] if ln.strip()]
        self.assertEqual(len(names), 2)
        r = self.say("the second one")
        self.assertEqual(Path(r["data"]["resolved_reference"]).name, names[1])
        self.say("open " + names[1])
        r = self.say("no, the other one")
        self.assertEqual(Path(r["data"]["resolved_reference"]).name, names[0])

    def test_other_one_after_folder_uses_recorded_siblings(self) -> None:
        self.say("open downloads")
        r = self.say("no, the other one")
        # Several sibling folders exist, so SiOS asks instead of assuming Documents.
        self.assertEqual(r.get("intent"), "conversation_clarify")
        self.assertIn("Documents", r["reply"])

    # 4. sharing and scoped clearing
    def test_context_shared_between_processes_and_private(self) -> None:
        code = (
            "import os,sys\n"
            "from sios.core.everyday_controls import set_command_runner\n"
            "def run(c):\n"
            "    if c and c[0]=='pactl':\n"
            "        return (0, 'Volume: front-left: 0 / 50%') if c[1]=='get-sink-volume' else (0, 'Mute: no')\n"
            "    return 1, ''\n"
            "set_command_runner(run)\n"
            "from sios.ui.native_chat import handle_native_chat\n"
            "handle_native_chat('set volume to 50', base_dir=os.environ['SIOS_HOME'])\n"
        )
        env = dict(os.environ, PYTHONPATH=str(ROOT / "src"))
        subprocess.run([sys.executable, "-c", code], env=env, check=True, timeout=120)
        self.audio.vol = 50
        self.say("actually make it 30%")
        self.assertEqual(self.audio.vol, 30)
        store = self.base / "dialogue_recent.json"
        self.assertTrue(store.is_file())
        self.assertEqual(stat.S_IMODE(store.stat().st_mode), 0o600)

    def test_clear_is_scoped_to_one_home(self) -> None:
        other = Path(tempfile.mkdtemp())
        vol = {"intent": "everyday_control_volume", "reply": "Volume is now 40%.",
               "data": {"control": {"volume_pct": 40, "previous": {"volume_pct": 70}, "mutated": True}}}
        cc.remember_turn("set volume to 50", vol, base_dir=self.base)
        cc.remember_turn("set volume to 40", vol, base_dir=other)
        cc.clear_conversation_context()
        self.assertEqual(cc.context_size(self.base), 0)
        self.assertEqual(cc.context_size(other), 1)
        self.assertFalse((self.base / "dialogue_recent.json").exists())
        cc.clear_conversation_context(other)

    def test_bye_removes_shared_file(self) -> None:
        self.say("set volume to 50")
        self.assertTrue((self.base / "dialogue_recent.json").exists())
        self.say("bye")
        self.assertFalse((self.base / "dialogue_recent.json").exists())

    # 5. French and Russian
    def test_french_and_russian_corrections(self) -> None:
        for phrase in ("en fait mets 30%", "non, mets-le à 30"):
            self.audio.vol = 70
            self.say("set volume to 50")
            self.say(phrase)
            self.assertEqual(self.audio.vol, 30, phrase)
        self.audio.vol = 70
        self.say("set volume to 50")
        self.say("вообще-то сделай 30%")
        self.assertEqual(self.audio.vol, 30)

    def test_french_and_russian_undo(self) -> None:
        for phrase in ("annule ça", "отмени это"):
            self.audio.vol = 70
            self.say("set volume to 50")
            self.say(phrase)
            self.assertEqual(self.audio.vol, 70, phrase)

    def test_french_and_russian_open_it(self) -> None:
        for phrase in ("ouvre-le", "открой его"):
            cc.clear_conversation_context(self.base)
            self.say("find gamma")
            r = self.say(phrase)
            self.assertEqual(Path(r["data"]["resolved_reference"]).name, "gamma_report.pdf", phrase)

    def test_french_send_and_cancel(self) -> None:
        self.say("find gamma")
        q = self.say("envoie ça à Alex")
        self.assertEqual(q.get("intent"), "conversation_share_confirm")
        r = self.say("non")
        self.assertEqual(r.get("intent"), "conversation_share_cancelled")


if __name__ == "__main__":
    unittest.main()
