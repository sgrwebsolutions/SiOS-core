"""Unit tests for Upgrade 132 everyday vocabulary and generalization fixes (ADR 0204)."""

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from sios.core.chat_router import route_chat_message
from sios.core.everyday_vocab import (
    detect_relative_setting,
    fuzzy_find_user_files,
    is_convert_to_pdf_request,
    is_disk_space_request,
    is_folder_list_request,
    is_network_trouble_request,
    is_undo_request,
    looks_like_fuzzy_file_find,
)


def _make_home(tmp_path: Path) -> tuple[Path, Path]:
    base = tmp_path / "sios_home"
    user = tmp_path / "user"
    base.mkdir()
    for folder in ("Documents", "Downloads", "Pictures", "Desktop", "Music", "Videos"):
        (user / folder).mkdir(parents=True, exist_ok=True)
    (user / "Documents" / "budget_london.xlsx").write_bytes(b"PK\x03\x04fake")
    (user / "Documents" / "recipe.txt").write_text("Tomato soup\n", encoding="utf-8")
    (user / "Downloads" / "invoice_january.pdf").write_bytes(b"%PDF-1.4\n")
    (user / "Desktop" / "todo.txt").write_text("Call Alex\n", encoding="utf-8")
    (user / "Pictures" / "holiday.jpg").write_bytes(b"\xff\xd8\xff\xe0")
    return base, user


class TestEverydayVocabU132(unittest.TestCase):
    def test_vocab_multilingual_folders(self) -> None:
        self.assertEqual(is_folder_list_request("show me the files on my desktop"), "Desktop")
        self.assertEqual(is_folder_list_request("what is inside my pictures folder"), "Pictures")
        self.assertEqual(is_folder_list_request("montre-moi ce qu'il y a dans mes documents"), "Documents")
        self.assertEqual(is_folder_list_request("покажи что лежит в загрузках"), "Downloads")
        self.assertEqual(is_folder_list_request("покажи файлы на рабочем столе"), "Desktop")
        self.assertIsNone(is_folder_list_request("delete all files in documents"))

    def test_vocab_relative_settings_both_directions(self) -> None:
        self.assertEqual(detect_relative_setting("make the screen brighter please"), ("brightness", "up"))
        self.assertEqual(detect_relative_setting("the screen is too bright, dim it down"), ("brightness", "down"))
        self.assertEqual(detect_relative_setting("can you turn the sound up a bit"), ("volume", "up"))
        self.assertEqual(detect_relative_setting("lower the volume please, it's too loud"), ("volume", "down"))
        self.assertEqual(detect_relative_setting("the text on screen is tiny, make it larger"), ("text_size", "up"))
        self.assertEqual(detect_relative_setting("make the font smaller"), ("text_size", "down"))
        self.assertEqual(detect_relative_setting("baisse le volume s'il te plaît"), ("volume", "down"))
        self.assertEqual(detect_relative_setting("сделай экран потемнее"), ("brightness", "down"))
        self.assertEqual(detect_relative_setting("сделай звук погромче"), ("volume", "up"))
        self.assertIsNone(detect_relative_setting("lower the brightness and turn the volume down"))

    def test_vocab_network_disk_undo_pdf_and_fuzzy_find(self) -> None:
        self.assertTrue(is_network_trouble_request("the internet is really slow today"))
        self.assertTrue(is_network_trouble_request("le wifi est super lent"))
        self.assertTrue(is_network_trouble_request("интернет совсем тормозит"))
        self.assertFalse(is_network_trouble_request("my laptop feels slow"))

        self.assertTrue(is_disk_space_request("combien de place il reste sur mon disque"))
        self.assertTrue(is_disk_space_request("сколько свободного места на диске"))

        self.assertTrue(is_undo_request("undo that"))
        self.assertTrue(is_undo_request("actually change it back"))
        self.assertTrue(is_undo_request("отмени это"))

        self.assertTrue(is_convert_to_pdf_request("I need the budget spreadsheet as a pdf"))
        self.assertTrue(is_convert_to_pdf_request("turn my recipe file into a pdf"))

        self.assertTrue(looks_like_fuzzy_file_find("weres my buget spreadsheet"))
        self.assertTrue(looks_like_fuzzy_file_find("whre did my invoce pdf go"))

        with tempfile.TemporaryDirectory() as d:
            _, user = _make_home(Path(d))
            hits = fuzzy_find_user_files("weres my buget spreadsheet", user)
            self.assertTrue(hits and hits[0]["name"] == "budget_london.xlsx")
            hits2 = fuzzy_find_user_files("whre did my invoce pdf go", user)
            self.assertTrue(hits2 and hits2[0]["name"] == "invoice_january.pdf")

    def test_router_settings_undo_network_and_pdf_addon(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            base, user = _make_home(Path(d))
            r1 = route_chat_message("turn on dark mode", base_dir=base, home_dir=user)
            self.assertTrue(r1.handled and "dark mode" in r1.reply.lower())
            r2 = route_chat_message("undo that", base_dir=base, home_dir=user)
            self.assertTrue(r2.handled and r2.data.get("mutated") is True and "off" in r2.reply.lower())

            r_net = route_chat_message("the internet is really slow today", base_dir=base, home_dir=user)
            self.assertTrue(r_net.handled and r_net.intent == "everyday_network_check")
            self.assertIn("network check", r_net.reply.lower())

            with patch.object(shutil, "which", return_value=None):
                r_pdf = route_chat_message("I need the budget spreadsheet as a pdf", base_dir=base, home_dir=user)
            self.assertTrue(r_pdf.handled and r_pdf.intent == "everyday_convert_pdf_addon")
            self.assertIn("office add-on", r_pdf.reply.lower())

    def test_deterministic_everyday_wins_over_local_planner(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            base, user = _make_home(Path(d))
            called = {"n": 0}

            def _fake_planner(_prompt: str) -> str:
                called["n"] += 1
                return '{"steps": [{"action": "open", "target": "wrong"}]}'

            res = route_chat_message(
                "show me the files on my desktop",
                base_dir=base,
                home_dir=user,
                enable_ai_planner=True,
                llm_planner_fn=_fake_planner,
            )
            self.assertTrue(res.handled and res.intent == "everyday_folder_list")
            self.assertIn("todo.txt", res.reply)
            self.assertEqual(called["n"], 0)


if __name__ == "__main__":
    unittest.main()
