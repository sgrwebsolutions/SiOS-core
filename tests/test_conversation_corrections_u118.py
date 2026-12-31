"""Conversational corrections and short-term context (Upgrade 118, ADR 0192)."""

from __future__ import annotations

import os
import re
import tempfile
import unittest
from pathlib import Path

from sios.core import conversation_context as cc
from sios.core.everyday_controls import set_command_runner
from sios.ui.native_chat import handle_native_chat


class FakeAudio:
    def __init__(self) -> None:
        self.vol = 70
        self.sets: list[int] = []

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
                self.sets.append(self.vol)
                return 0, ""
            return 0, ""
        return 1, "unavailable"


class ConversationCorrectionsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.audio = FakeAudio()
        set_command_runner(self.audio)
        self.home = Path(tempfile.mkdtemp())
        self.base = Path(tempfile.mkdtemp())
        self._old = {k: os.environ.get(k) for k in ("HOME", "SIOS_HOME", "SIOS_LLM")}
        os.environ["HOME"] = str(self.home)
        os.environ["SIOS_HOME"] = str(self.base)
        os.environ["SIOS_LLM"] = "mock"
        for d in ("Documents", "Downloads"):
            (self.home / d).mkdir()
        (self.home / "Documents" / "report_alpha.txt").write_text("a", encoding="utf-8")
        (self.home / "Documents" / "notes_alpha.txt").write_text("b", encoding="utf-8")
        cc.clear_conversation_context()

    def tearDown(self) -> None:
        set_command_runner(None)
        for k, v in self._old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        cc.clear_conversation_context()

    def say(self, text: str, style: str = "text") -> dict:
        return handle_native_chat(text, base_dir=self.base, input_style=style)

    def test_correction_changes_value_once(self) -> None:
        self.say("set volume to 50")
        res = self.say("actually make it 30%")
        self.assertEqual(self.audio.vol, 30)
        self.assertEqual(self.audio.sets, [50, 30])
        self.assertIn("30", res["reply"])

    def test_voice_correction(self) -> None:
        self.say("set volume to 50", "voice")
        self.say("no, make it 20", "voice")
        self.assertEqual(self.audio.vol, 20)

    def test_relative_more_and_less(self) -> None:
        self.say("set volume to 40")
        self.say("a bit more")
        self.assertGreater(self.audio.vol, 40)
        louder = self.audio.vol
        self.say("a bit less")
        self.assertLess(self.audio.vol, louder)

    def test_undo_that_and_never_mind_restore_previous(self) -> None:
        self.say("set volume to 50")
        res = self.say("undo that")
        self.assertEqual(self.audio.vol, 70)
        self.assertIn("70", res["reply"])
        self.say("set volume to 55")
        self.say("never mind")
        self.assertEqual(self.audio.vol, 70)

    def test_correction_without_context_changes_nothing(self) -> None:
        res = self.say("actually make it 30%")
        self.assertEqual(self.audio.vol, 70)
        self.assertEqual(self.audio.sets, [])
        self.assertNotEqual(res.get("handled_by"), "conversation_context")

    def test_pending_risky_question_keeps_priority(self) -> None:
        self.say("set volume to 50")
        self.say("shut down")
        res = self.say("never mind")
        # "never mind" is not a yes; the pending shutdown must not be turned into a volume undo silently
        self.assertEqual(self.audio.vol, 50)
        self.assertNotEqual(res.get("intent"), "conversation_undo")

    def test_references_second_one_and_ambiguity(self) -> None:
        # Directory listing order differs between machines; use the order the user was shown.
        found = re.findall(r"- (\S+alpha\.txt)", self.say("find alpha")["reply"])
        self.assertEqual(len(found), 2)
        res = self.say("open it")
        self.assertEqual(res.get("intent"), "conversation_clarify")
        res = self.say("the second one")
        self.assertEqual(res["data"].get("resolved_reference"), found[1])
        self.assertIn(Path(found[1]).name, res["reply"])
        res = self.say("do the same for the other file")
        self.assertEqual(res["data"].get("resolved_reference"), found[0])

    def test_headless_open_reply_is_remembered(self) -> None:
        found = re.findall(r"- (\S+alpha\.txt)", self.say("find alpha")["reply"])
        self.say("open report_alpha.txt")
        cc.remember_turn(
            "open notes_alpha.txt",
            {"intent": "open_anything", "reply": "Checked notes_alpha.txt: it opens fine. There is no screen here to show it.", "data": {}},
            base_dir=self.base,
        )
        res = self.say("do the same for the other file")
        self.assertEqual(Path(res["data"]["resolved_reference"]).name, "report_alpha.txt")
        self.assertIn(res["data"]["resolved_reference"], found)

    def test_send_that_asks_and_sends_nothing(self) -> None:
        (self.home / "Downloads" / "gamma_report.pdf").write_text("c", encoding="utf-8")
        self.say("find gamma")
        res = self.say("send that to Alex")
        self.assertIn("Alex", res["reply"])
        self.assertIn("yes", res["reply"].lower())
        self.assertFalse(res["data"].get("mutated"))

    def test_context_bounded_and_memory_only(self) -> None:
        for i in range(20):
            self.say(f"set volume to {30 + i}")
        self.assertLessEqual(cc.context_size(self.base), cc.MAX_TURNS)
        names = [p.name for p in self.base.rglob("*")]
        self.assertFalse([n for n in names if "conversation_context" in n])

    def test_clear_forgets_context(self) -> None:
        self.say("set volume to 50")
        cc.clear_conversation_context()
        self.say("actually make it 30%")
        self.assertEqual(self.audio.vol, 50)

    def test_bye_clears_context(self) -> None:
        self.say("set volume to 50")
        self.say("bye")
        self.say("actually make it 30%")
        self.assertEqual(self.audio.vol, 50)

    def test_secret_paths_not_remembered(self) -> None:
        cc.remember_turn("open ~/.ssh/id_rsa", {"reply": "x", "intent": "open_anything"}, base_dir=self.base)
        self.assertEqual(cc.context_size(self.base), 0)


if __name__ == "__main__":
    unittest.main()
