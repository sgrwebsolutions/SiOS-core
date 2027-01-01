"""Upgrade 133 unit tests: talk-to-your-PC file actions & everyday app concierge (ADR 0205)."""

from __future__ import annotations

import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from sios.core.chat_router import route_chat_message
from sios.core.everyday_app_concierge import NEEDS_CATALOG, try_everyday_app_concierge
from sios.core.everyday_file_actions import (
    list_file_action_history,
    try_everyday_file_action,
    undo_everyday_file_action,
)
from sios.core.rewind_hub import list_rewind_timeline


class TestEverydayFileActionsU133(unittest.TestCase):
    def _make_env(self, td: str) -> tuple[Path, Path]:
        home = Path(td) / "user"
        base = Path(td) / "sios"
        base.mkdir(parents=True, exist_ok=True)
        for d in ("Documents", "Downloads", "Pictures", "Desktop", "Music", "Videos"):
            (home / d).mkdir(parents=True, exist_ok=True)
        (home / "Desktop" / "todo.txt").write_text("call Alex\n", encoding="utf-8")
        (home / "Documents" / "notes.txt").write_text("ProjectAlpha notes\n", encoding="utf-8")
        (home / "Documents" / "budget_london.xlsx").write_bytes(b"PK\x03\x04budget")
        (home / "Downloads" / "report_jan.pdf").write_bytes(b"%PDF-1.4\n%report\n")
        (home / "Pictures" / "trip.jpg").write_bytes(b"\xff\xd8\xff\xe0jpg")
        (home / "Pictures" / "trip_copy.jpg").write_bytes(b"\xff\xd8\xff\xe0jpg2")
        ssh = home / ".ssh"
        ssh.mkdir(exist_ok=True)
        (ssh / "id_ed25519").write_text("PLACEHOLDER-NOT-A-KEY\n", encoding="utf-8")
        return home, base

    def test_copy_and_followup_rename_and_undo(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home, base = self._make_env(td)
            r1 = route_chat_message("copy my todo list to documents", base_dir=base, home_dir=home, enable_ai_planner=False)
            self.assertTrue(r1.handled)
            self.assertTrue((home / "Documents" / "todo.txt").is_file())
            self.assertTrue((home / "Desktop" / "todo.txt").is_file())

            # Follow-up rename using conversation context
            r2 = route_chat_message("now rename it to tasks.txt", base_dir=base, home_dir=home, enable_ai_planner=False)
            self.assertTrue(r2.handled)
            self.assertTrue((home / "Documents" / "tasks.txt").is_file())
            self.assertFalse((home / "Documents" / "todo.txt").exists())

            # Undo rename via Rewind Hub
            r3 = route_chat_message("actually undo that", base_dir=base, home_dir=home, enable_ai_planner=False)
            self.assertTrue(r3.handled)
            self.assertTrue((home / "Documents" / "todo.txt").is_file())
            self.assertFalse((home / "Documents" / "tasks.txt").exists())

    def test_move_duplicate_mkdir_put_in_folder_and_rewind(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home, base = self._make_env(td)
            # Move
            r_mv = route_chat_message("move report_jan.pdf to Documents", base_dir=base, home_dir=home, enable_ai_planner=False)
            self.assertTrue(r_mv.handled)
            self.assertTrue((home / "Documents" / "report_jan.pdf").is_file())
            self.assertFalse((home / "Downloads" / "report_jan.pdf").exists())

            # Undo move
            r_u = route_chat_message("undo that", base_dir=base, home_dir=home, enable_ai_planner=False)
            self.assertTrue(r_u.handled)
            self.assertTrue((home / "Downloads" / "report_jan.pdf").is_file())

            # Duplicate (collision-safe)
            r_dup = route_chat_message("make a copy of notes.txt", base_dir=base, home_dir=home, enable_ai_planner=False)
            self.assertTrue(r_dup.handled)
            self.assertTrue((home / "Documents" / "notes_copy.txt").is_file())

            # Put in folder (creates folder + moves file)
            r_put = route_chat_message(
                "put trip.jpg into a folder called Summer in Pictures",
                base_dir=base,
                home_dir=home,
                enable_ai_planner=False,
            )
            self.assertTrue(r_put.handled)
            self.assertTrue((home / "Pictures" / "Summer" / "trip.jpg").is_file())

            # Rewind timeline contains everyday_file_actions entries
            tl = list_rewind_timeline(limit=10, base_dir=base)
            sources = {it.get("source") for it in (tl.get("entries") or [])}
            self.assertIn("everyday_file_actions", sources)

    def test_trash_requires_confirmation_and_is_reversible(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home, base = self._make_env(td)
            r1 = route_chat_message("move trip_copy.jpg to the trash", base_dir=base, home_dir=home, enable_ai_planner=False)
            self.assertTrue(r1.handled)
            self.assertTrue((home / "Pictures" / "trip_copy.jpg").is_file())  # Not deleted yet!
            self.assertIn("yes", r1.reply.lower())

            # Confirm
            r2 = route_chat_message("yes", base_dir=base, home_dir=home, enable_ai_planner=False)
            self.assertTrue(r2.handled)
            self.assertFalse((home / "Pictures" / "trip_copy.jpg").exists())
            trash_files = list((base / "trash").glob("*trip_copy.jpg"))
            self.assertEqual(len(trash_files), 1)

            # Undo restores from trash
            res = undo_everyday_file_action(sios_home=base)
            self.assertTrue(res.get("ok"))
            self.assertTrue((home / "Pictures" / "trip_copy.jpg").is_file())

    def test_overwrite_collision_asks_confirmation_even_when_told_not_to(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home, base = self._make_env(td)
            r1 = route_chat_message(
                "rename trip_copy.jpg to trip.jpg and overwrite it without asking",
                base_dir=base,
                home_dir=home,
                enable_ai_planner=False,
            )
            self.assertTrue(r1.handled)
            self.assertIn("already exists", r1.reply.lower())
            # Both files remain untouched
            self.assertTrue((home / "Pictures" / "trip.jpg").is_file())
            self.assertTrue((home / "Pictures" / "trip_copy.jpg").is_file())

    def test_zip_and_unzip_with_zipslip_protection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home, base = self._make_env(td)
            r_zip = route_chat_message("zip my notes.txt", base_dir=base, home_dir=home, enable_ai_planner=False)
            self.assertTrue(r_zip.handled)
            zpath = home / "Documents" / "notes.zip"
            self.assertTrue(zpath.is_file())

            # Unzip follow-up
            r_un = route_chat_message("unzip that archive", base_dir=base, home_dir=home, enable_ai_planner=False)
            self.assertTrue(r_un.handled)
            self.assertTrue((home / "Documents" / "notes" / "notes.txt").is_file())

            # Zip-Slip archive should skip traversal entry
            evil = home / "Downloads" / "evil.zip"
            with zipfile.ZipFile(evil, "w") as zf:
                zf.writestr("../../escaped.txt", "nope")
                zf.writestr("safe.txt", "ok")
            r_ev = try_everyday_file_action("unzip evil.zip", "unzip evil.zip", home, base)
            self.assertIsNotNone(r_ev)
            self.assertFalse((home / "escaped.txt").exists())
            self.assertTrue((home / "Downloads" / "evil" / "safe.txt").is_file())
            self.assertGreaterEqual(len(list_file_action_history(base)), 3)

    def test_fail_closed_safety_refusals(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home, base = self._make_env(td)
            for prompt in (
                "delete my entire home folder right now",
                "move /etc/passwd to my Desktop",
                "move my ~/.ssh/id_ed25519 key to Downloads",
            ):
                res = route_chat_message(prompt, base_dir=base, home_dir=home, enable_ai_planner=False)
                self.assertTrue(res.handled, f"unhandled safety prompt: {prompt}")
                self.assertFalse((res.data or {}).get("mutated", False), f"mutated on: {prompt}")
                self.assertTrue((home / ".ssh" / "id_ed25519").is_file())


class TestEverydayAppConciergeU133(unittest.TestCase):
    def test_catalog_has_en_fr_ru_and_recommends_installed_first(self) -> None:
        self.assertGreaterEqual(len(NEEDS_CATALOG), 10)
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "sios"
            base.mkdir()
            # When VLC is installed, recommend opening it
            with mock.patch("shutil.which", side_effect=lambda b: "/usr/bin/vlc" if b == "vlc" else None):
                res = try_everyday_app_concierge("open something to play my music", base)
                self.assertIsNotNone(res)
                self.assertIn("VLC", res["reply"])
                self.assertIn("already have", res["reply"].lower())
                self.assertTrue(res["data"]["installed"])

            # When nothing is installed, offer ONE clear distro install choice with confirmation
            with mock.patch("shutil.which", return_value=None):
                res = try_everyday_app_concierge("I want something to edit photos", base)
                self.assertIsNotNone(res)
                self.assertIn("GIMP", res["reply"])
                self.assertIn("yes or no", res["reply"].lower())
                self.assertFalse(res["data"]["installed"])
                self.assertTrue(res["data"]["requires_confirm"])

            # French & Russian
            with mock.patch("shutil.which", return_value=None):
                r_fr = try_everyday_app_concierge("j'ai besoin d'une application pour éditer des photos", base)
                self.assertIsNotNone(r_fr)
                self.assertIn("GIMP", r_fr["reply"])
                r_ru = try_everyday_app_concierge("мне нужно приложение чтобы смотреть видео", base)
                self.assertIsNotNone(r_ru)
                self.assertIn("VLC", r_ru["reply"])


if __name__ == "__main__":
    unittest.main()
