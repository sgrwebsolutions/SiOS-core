"""Upgrade 134 (ADR 0206): spoken everyday requests."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from sios.core.spoken_normalize import (
    language_with_recent_fallback,
    normalize_spoken_transcript,
    repair_spoken_file_names,
)
from sios.ui.native_chat import handle_native_chat, prepare_speech_text, shorten_for_speech


def _home() -> Path:
    h = Path(tempfile.mkdtemp(prefix="u134-test-"))
    for d in ("Downloads", "Documents", "Pictures", "Desktop", "Music", "Videos"):
        (h / d).mkdir()
    (h / "Downloads" / "invoice_january.pdf").write_bytes(b"%PDF-1.4\n")
    (h / "Documents" / "meeting_notes.txt").write_text("notes\n")
    (h / "Documents" / "budget_london.xlsx").write_bytes(b"PK")
    (h / "Documents" / "recipe.txt").write_text("recipe\n")
    (h / "Desktop" / "todo.txt").write_text("todo\n")
    (h / "Pictures" / "holiday.jpg").write_bytes(b"\xff\xd8")
    (h / "Pictures" / "holiday_copy.jpg").write_bytes(b"\xff\xd8")
    return h


class SpokenNormalizeTests(unittest.TestCase):
    def test_fillers_and_repeats(self) -> None:
        self.assertEqual(normalize_spoken_transcript("um uh can you find the budget spreadsheet"), "can you find the budget spreadsheet")
        self.assertEqual(normalize_spoken_transcript("can you can you show me my downloads"), "can you show me my downloads")
        self.assertEqual(normalize_spoken_transcript("euh montre moi mes téléchargements"), "montre moi mes téléchargements")
        self.assertEqual(normalize_spoken_transcript("эээ покажи мои загрузки"), "покажи мои загрузки")

    def test_self_correction_keeps_corrected_command(self) -> None:
        self.assertEqual(normalize_spoken_transcript("copy the, no, move the recipe to the desktop"), "move the recipe to the desktop")
        self.assertEqual(normalize_spoken_transcript("turn the brightness up no wait turn it down"), "turn the brightness down")
        self.assertEqual(normalize_spoken_transcript("augmente le volume non baisse le volume"), "baisse le volume")
        self.assertEqual(normalize_spoken_transcript("скопируй нет перемести рецепт на рабочий стол"), "перемести рецепт на рабочий стол")

    def test_plain_no_is_not_a_correction(self) -> None:
        self.assertEqual(normalize_spoken_transcript("no"), "no")
        self.assertEqual(normalize_spoken_transcript("no thanks"), "no thanks")

    def test_homophones_in_context(self) -> None:
        self.assertEqual(normalize_spoken_transcript("copy the meeting notes too the desktop"), "copy the meeting notes to the desktop")
        self.assertEqual(normalize_spoken_transcript("turn the volume down to"), "turn the volume down")
        self.assertEqual(normalize_spoken_transcript("zip my pictures folder write now"), "zip my pictures folder right now")
        self.assertEqual(normalize_spoken_transcript("Rename the to-do file to shopping list."), "Rename the todo file to shopping list.")
        self.assertEqual(normalize_spoken_transcript("Actually and do that."), "Actually undo that.")

    def test_number_words_in_settings_and_durations(self) -> None:
        cases = {
            "set the volume to fifty percent": "set the volume to 50 percent",
            "set brightness to twenty five percent": "set brightness to 25 percent",
            "set the volume to one hundred": "set the volume to 100",
            "set a timer for ten minutes": "set a timer for 10 minutes",
            "mets le volume à cinquante pour cent": "mets le volume à 50 pour cent",
            "mets le volume à quatre-vingt-dix": "mets le volume à 90",
            "установи громкость на двадцать пять процентов": "установи громкость на 25 процентов",
            "уменьши громкость до двадцати процентов": "уменьши громкость до 20 процентов",
            "open the first one": "open the first one",
            "I want two copies": "I want two copies",
        }
        for spoken, expected in cases.items():
            with self.subTest(spoken=spoken):
                self.assertEqual(normalize_spoken_transcript(spoken), expected)

    def test_unrelated_text_unchanged(self) -> None:
        for text in ("what time is it", "switch to dark mode", "I want two copies", "send it to Alex"):
            self.assertEqual(normalize_spoken_transcript(text), text)

    def test_phonetic_file_name_repair(self) -> None:
        h = _home()
        self.assertEqual(repair_spoken_file_names("open the budge it spreadsheet", h), "open the budget spreadsheet")
        self.assertEqual(repair_spoken_file_names("move the january in voice to documents", h), "move the january invoice to documents")
        self.assertEqual(repair_spoken_file_names("the wifi keeps dropping", h), "the wifi keeps dropping")
        self.assertEqual(repair_spoken_file_names("my computer is really slow today", h), "my computer is really slow today")

    def test_recent_language_fallback_for_short_utterances(self) -> None:
        self.assertEqual(language_with_recent_fallback("ok", "fr"), "fr")
        self.assertEqual(language_with_recent_fallback("да", "en"), "ru")
        self.assertEqual(language_with_recent_fallback("show my downloads", "fr"), "en")


class SpokenRoutingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.user = _home()
        self.base = Path(tempfile.mkdtemp(prefix="u134-base-"))
        self._old = {k: os.environ.get(k) for k in ("HOME", "SIOS_HOME", "SIOS_LLM")}
        os.environ["HOME"] = str(self.user)
        os.environ["SIOS_HOME"] = str(self.base)
        os.environ["SIOS_LLM"] = "mock"

    def tearDown(self) -> None:
        for k, v in self._old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def test_voice_self_correction_moves_instead_of_copying(self) -> None:
        r = handle_native_chat("copy the, no, move the recipe to the desktop", base_dir=self.base, input_style="voice")
        self.assertEqual(r.get("intent"), "everyday_file_move")
        self.assertTrue((self.user / "Desktop" / "recipe.txt").exists())
        self.assertFalse((self.user / "Documents" / "recipe.txt").exists())

    def test_typed_text_is_not_normalized_as_speech(self) -> None:
        r = handle_native_chat("copy the, no, move the recipe to the desktop", base_dir=self.base, input_style="text")
        self.assertNotEqual(r.get("intent"), "everyday_file_move")

    def test_voice_misheard_file_name_resolves(self) -> None:
        r = handle_native_chat("move the january in voice to documents", base_dir=self.base, input_style="voice")
        self.assertEqual(r.get("intent"), "everyday_file_move")
        self.assertTrue((self.user / "Documents" / "invoice_january.pdf").exists())

    def test_trash_asks_for_the_right_file_and_voice_hint(self) -> None:
        r = handle_native_chat("move the holiday copy photo to the trash", base_dir=self.base, input_style="voice")
        self.assertIn("holiday_copy.jpg", str(r.get("reply")))
        self.assertIn("If you say nothing", str(r.get("reply")))
        self.assertTrue((self.user / "Pictures" / "holiday_copy.jpg").exists())
        yes = handle_native_chat("um yes", base_dir=self.base, input_style="voice")
        self.assertFalse((self.user / "Pictures" / "holiday_copy.jpg").exists())
        self.assertTrue(str(yes.get("reply")))

    def test_trash_silence_or_other_reply_does_not_delete(self) -> None:
        handle_native_chat("move the holiday copy photo to the trash", base_dir=self.base, input_style="voice")
        handle_native_chat("what time is it", base_dir=self.base, input_style="voice")
        self.assertTrue((self.user / "Pictures" / "holiday_copy.jpg").exists())


class SpokenReplyTests(unittest.TestCase):
    def test_paths_are_spoken_as_names(self) -> None:
        spoken = prepare_speech_text("Created /home/alex/Documents/Pictures.zip (2 file(s)).")
        self.assertNotIn("/home/alex", spoken)
        self.assertIn("Pictures.zip", spoken)

    def test_long_lists_are_summarised(self) -> None:
        spoken = shorten_for_speech("Downloads: a.pdf, b.pdf, c.txt, d.txt, e.txt, f.txt")
        self.assertIn("more", spoken)
        self.assertNotIn("f.txt", spoken)


if __name__ == "__main__":
    unittest.main()
