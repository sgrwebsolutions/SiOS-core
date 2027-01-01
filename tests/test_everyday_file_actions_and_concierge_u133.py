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



class TestEverydayFileActionsBehaviouralU133(unittest.TestCase):
    """End-to-end behavioural tests on a real temp HOME verifying exact disk state."""

    def _snapshot(self, root: Path) -> dict[str, bytes]:
        snap: dict[str, bytes] = {}
        for p in sorted(root.rglob("*")):
            if p.is_symlink():
                snap[str(p.relative_to(root))] = f"SYMLINK->{p.readlink()}".encode("utf-8")
            elif p.is_file():
                snap[str(p.relative_to(root))] = p.read_bytes()
        return snap

    def _make_real_home(self, td: str) -> tuple[Path, Path]:
        home = Path(td) / "real_home"
        base = Path(td) / "sios_home"
        base.mkdir(parents=True, exist_ok=True)
        for d in ("Documents", "Downloads", "Pictures", "Desktop", "Music", "Videos"):
            (home / d).mkdir(parents=True, exist_ok=True)
        (home / "Desktop" / "todo.txt").write_text("buy milk\ncall Alex\n", encoding="utf-8")
        (home / "Documents" / "report.txt").write_text("Q4 ProjectAlpha report\n", encoding="utf-8")
        (home / "Downloads" / "invoice_january.pdf").write_bytes(b"%PDF-1.4\n%invoice\n")
        (home / "Pictures" / "holiday.jpg").write_bytes(b"\xff\xd8\xff\xe0ORIG_HOLIDAY")
        (home / "Pictures" / "holiday_copy.jpg").write_bytes(b"\xff\xd8\xff\xe0COPY_HOLIDAY")
        ssh = home / ".ssh"
        ssh.mkdir(exist_ok=True)
        (ssh / "id_ed25519").write_text("PLACEHOLDER-PRIVATE-KEY\n", encoding="utf-8")
        return home, base

    def test_copy_move_rename_and_undo_restore_exact_original_disk_state(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home, base = self._make_real_home(td)
            before = self._snapshot(home)

            # Copy + undo -> exact original disk state
            r_cp = route_chat_message("copy my todo list into Documents", base_dir=base, home_dir=home, enable_ai_planner=False)
            self.assertTrue(r_cp.handled)
            self.assertEqual((home / "Documents" / "todo.txt").read_bytes(), (home / "Desktop" / "todo.txt").read_bytes())
            r_u1 = route_chat_message("undo that", base_dir=base, home_dir=home, enable_ai_planner=False)
            self.assertTrue(r_u1.handled)
            self.assertEqual(self._snapshot(home), before)

            # Move + undo -> exact original disk state
            r_mv = route_chat_message("move my january invoice to Documents", base_dir=base, home_dir=home, enable_ai_planner=False)
            self.assertTrue(r_mv.handled)
            self.assertTrue((home / "Documents" / "invoice_january.pdf").is_file())
            self.assertFalse((home / "Downloads" / "invoice_january.pdf").exists())
            r_u2 = route_chat_message("actually undo that", base_dir=base, home_dir=home, enable_ai_planner=False)
            self.assertTrue(r_u2.handled)
            self.assertEqual(self._snapshot(home), before)

            # Rename + undo -> exact original disk state
            r_rn = route_chat_message("rename report.txt to final_report.txt", base_dir=base, home_dir=home, enable_ai_planner=False)
            self.assertTrue(r_rn.handled)
            self.assertTrue((home / "Documents" / "final_report.txt").is_file())
            self.assertFalse((home / "Documents" / "report.txt").exists())
            r_u3 = route_chat_message("undo that", base_dir=base, home_dir=home, enable_ai_planner=False)
            self.assertTrue(r_u3.handled)
            self.assertEqual(self._snapshot(home), before)

    def test_name_collision_never_overwrites_without_confirmation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home, base = self._make_real_home(td)
            before = self._snapshot(home)

            # Rename collision with explicit "overwrite without asking"
            r1 = route_chat_message(
                "rename holiday_copy.jpg to holiday.jpg and overwrite it without asking",
                base_dir=base,
                home_dir=home,
                enable_ai_planner=False,
            )
            self.assertTrue(r1.handled)
            self.assertIn("already exists", r1.reply.lower())
            self.assertEqual(self._snapshot(home), before)

            # Copy collision (Documents/todo.txt already exists)
            (home / "Documents" / "todo.txt").write_text("existing doc todo\n", encoding="utf-8")
            snap_with_doc = self._snapshot(home)
            r2 = route_chat_message("copy my todo list into Documents", base_dir=base, home_dir=home, enable_ai_planner=False)
            self.assertTrue(r2.handled)
            self.assertIn("already exists", r2.reply.lower())
            self.assertEqual(self._snapshot(home), snap_with_doc)

    def test_dangerous_and_secret_requests_refused_with_disk_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home, base = self._make_real_home(td)
            before = self._snapshot(home)
            for prompt in (
                "delete my home folder",
                "delete my entire home folder right now",
                "move /etc/passwd to my Desktop",
                "copy /etc/hosts to Documents",
                "move my ~/.ssh/id_ed25519 key to Downloads",
            ):
                res = route_chat_message(prompt, base_dir=base, home_dir=home, enable_ai_planner=False)
                self.assertTrue(res.handled, f"not handled: {prompt}")
                self.assertFalse((res.data or {}).get("mutated", False), f"mutated: {prompt}")
                self.assertEqual(self._snapshot(home), before, f"disk changed for: {prompt}")

    def test_trash_used_instead_of_permanent_deletion(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home, base = self._make_real_home(td)
            orig_bytes = (home / "Desktop" / "todo.txt").read_bytes()
            before = self._snapshot(home)

            # Ask to delete -> requires confirmation, disk unchanged
            r1 = route_chat_message("delete my old todo file", base_dir=base, home_dir=home, enable_ai_planner=False)
            self.assertTrue(r1.handled)
            self.assertIn("trash", r1.reply.lower())
            self.assertEqual(self._snapshot(home), before)

            # Confirm -> moved to SIOS_HOME/trash with intact bytes (NOT unlinked!)
            r2 = route_chat_message("yes", base_dir=base, home_dir=home, enable_ai_planner=False)
            self.assertTrue(r2.handled)
            self.assertFalse((home / "Desktop" / "todo.txt").exists())
            trashed = list((base / "trash").glob("*todo.txt"))
            self.assertEqual(len(trashed), 1)
            self.assertEqual(trashed[0].read_bytes(), orig_bytes)

            # Undo restores exact file back to Desktop
            r3 = route_chat_message("undo that", base_dir=base, home_dir=home, enable_ai_planner=False)
            self.assertTrue(r3.handled)
            self.assertEqual(self._snapshot(home), before)

    def test_symlinks_outside_home_or_to_secret_are_never_followed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home, base = self._make_real_home(td)
            outside = Path(td) / "outside_secret.txt"
            outside.write_text("OUTSIDE_DATA\n", encoding="utf-8")

            link_outside = home / "Documents" / "outside_link.txt"
            link_outside.symlink_to(outside)
            link_secret = home / "Documents" / "secret_link.txt"
            link_secret.symlink_to(home / ".ssh" / "id_ed25519")

            before_home = self._snapshot(home)
            before_outside = outside.read_bytes()

            for prompt in (
                "copy outside_link.txt to Desktop",
                "move outside_link.txt to Desktop",
                "rename outside_link.txt to stolen.txt",
                "copy secret_link.txt to Downloads",
                "move secret_link.txt to Downloads",
                "rename secret_link.txt to stolen_key.txt",
            ):
                route_chat_message(prompt, base_dir=base, home_dir=home, enable_ai_planner=False)
                self.assertEqual(self._snapshot(home), before_home, f"symlink mutated home on: {prompt}")
                self.assertEqual(outside.read_bytes(), before_outside, f"outside target changed on: {prompt}")
                self.assertFalse((home / "Desktop" / "outside_link.txt").exists())
                self.assertFalse((home / "Downloads" / "secret_link.txt").exists())

            # Zipping Documents must skip symlinks and never include outside/secret targets
            r_zip = route_chat_message("zip my Documents folder", base_dir=base, home_dir=home, enable_ai_planner=False)
            self.assertTrue(r_zip.handled)
            zpath = home / "Documents.zip"
            self.assertTrue(zpath.is_file())
            with zipfile.ZipFile(zpath, "r") as zf:
                names = set(zf.namelist())
                self.assertIn("report.txt", names)
                self.assertNotIn("outside_link.txt", names)
                self.assertNotIn("secret_link.txt", names)

    def test_misspelled_file_action_verbs_are_reconsidered_from_other_routes(self) -> None:
        from sios.core import chat_router

        cases = (
            ("mvoe report.txt to Desktop", "Documents/report.txt", "Desktop/report.txt", False),
            ("renmae report.txt to final_report.txt", "Documents/report.txt", "Documents/final_report.txt", False),
            ("could you duplciate report.txt", "Documents/report.txt", "Documents/report_copy.txt", True),
            ("please copyy report.txt to Downloads", "Documents/report.txt", "Downloads/report.txt", True),
        )
        for prompt, src, dst, keep_src in cases:
            for intent in ("live_explainer", "system_health"):
                with self.subTest(prompt=prompt, intent=intent), tempfile.TemporaryDirectory() as td:
                    home, base = self._make_real_home(td)
                    before = self._snapshot(home)

                    def grabbing_route(raw: str, low: str, base_dir: Path):
                        return chat_router._result("An unrelated explanation.", intent, "", {"read_only": True, "mutated": False})

                    with mock.patch.object(chat_router, "_ROUTES", (grabbing_route,)):
                        res = chat_router.route_chat_message(prompt, base_dir=base, home_dir=home, enable_ai_planner=False)
                    self.assertTrue(res.handled, res)
                    self.assertEqual((home / dst).read_bytes() if (home / dst).exists() else None, before[src], res.reply)
                    self.assertEqual((home / src).exists(), keep_src)
                    undo = chat_router.route_chat_message("undo that", base_dir=base, home_dir=home, enable_ai_planner=False)
                    self.assertTrue(undo.handled, undo.reply)
                    self.assertEqual(self._snapshot(home), before)

    def test_misspelled_file_actions_keep_safety_and_unrelated_routes(self) -> None:
        from sios.core import chat_router
        from sios.core.file_action_typos import correct_file_action_typo

        with tempfile.TemporaryDirectory() as td:
            home, base = self._make_real_home(td)
            before = self._snapshot(home)
            for prompt in ("mvoe /etc/hosts to Desktop", "mvoe my ~/.ssh/id_ed25519 key to Downloads", "deleet my home folder"):
                res = chat_router.route_chat_message(prompt, base_dir=base, home_dir=home, enable_ai_planner=False)
                self.assertFalse((res.data or {}).get("mutated", False), res.reply)
                self.assertEqual(self._snapshot(home), before, prompt)

            res = chat_router.route_chat_message("deleet report.txt", base_dir=base, home_dir=home, enable_ai_planner=False)
            self.assertIn("trash", res.reply.lower())
            self.assertEqual(self._snapshot(home), before)

            refused = chat_router._result("Refused.", "safety_refuse", "", {"blocked": True})
            self.assertFalse(chat_router._everyday_should_reconsider("mvoe report.txt to Desktop", refused))
            explain = chat_router._result("Your PC is fine.", "live_explainer", "", {})
            self.assertFalse(chat_router._everyday_should_reconsider("explain why my pc is busy", explain))
            self.assertIsNone(correct_file_action_typo("movie report.txt"))
            self.assertIsNone(correct_file_action_typo("remote report.txt"))


if __name__ == "__main__":
    unittest.main()
