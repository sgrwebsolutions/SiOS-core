import os
import tempfile
import unittest
from pathlib import Path

from sios import journal, memory
from sios.agent import build_agent
from sios.toolkit import (
    normalize_package,
    resolve_path,
    tool_delete_file,
    tool_install_software,
    tool_move_file,
    tool_organize_folder,
    tool_system_info,
)
from tests.helpers import isolate_home


class ToolkitTests(unittest.TestCase):
    def setUp(self) -> None:
        isolate_home()
        self.home = Path(tempfile.mkdtemp(prefix="sios-user-"))
        os.environ["SIOS_USER_HOME"] = str(self.home)
        os.environ["SIOS_PACKAGES"] = "simulate"
        self.dl = self.home / "Downloads"
        self.dl.mkdir()
        for name in ("a.jpg", "b.pdf", "c.mp3", "d.zip"):
            (self.dl / name).write_text(name, encoding="utf-8")

    def tearDown(self) -> None:
        os.environ.pop("SIOS_USER_HOME", None)
        os.environ.pop("SIOS_PACKAGES", None)

    def test_friendly_folder_names(self) -> None:
        self.assertEqual(resolve_path("Downloads"), self.dl.resolve())
        self.assertEqual(resolve_path("~/Downloads"), self.dl.resolve())

    def test_organize_and_undo(self) -> None:
        msg = tool_organize_folder({"path": "Downloads"})
        self.assertIn("sorted 4 files", msg)
        self.assertTrue((self.dl / "Images" / "a.jpg").is_file())
        self.assertTrue((self.dl / "Documents" / "b.pdf").is_file())
        self.assertFalse((self.dl / "a.jpg").exists())
        self.assertIn("Undone", journal.undo_last())
        for name in ("a.jpg", "b.pdf", "c.mp3", "d.zip"):
            self.assertTrue((self.dl / name).is_file(), name)
        self.assertFalse((self.dl / "Images").exists())

    def test_delete_goes_to_trash_and_undo_restores(self) -> None:
        tool_delete_file({"path": str(self.dl / "a.jpg")})
        self.assertFalse((self.dl / "a.jpg").exists())
        journal.undo_last()
        self.assertEqual((self.dl / "a.jpg").read_text(encoding="utf-8"), "a.jpg")

    def test_move_and_undo(self) -> None:
        tool_move_file({"source": str(self.dl / "b.pdf"), "destination": str(self.home / "b.pdf")})
        self.assertTrue((self.home / "b.pdf").is_file())
        journal.undo_last()
        self.assertTrue((self.dl / "b.pdf").is_file())

    def test_protected_delete_refused(self) -> None:
        msg = tool_delete_file({"path": "/etc/hostname"})
        self.assertIn("will not", msg)
        self.assertTrue(Path("/etc/hostname").exists())

    def test_undo_with_nothing(self) -> None:
        self.assertIn("nothing to undo", journal.undo_last())

    def test_packages_install_remove_undo(self) -> None:
        self.assertIn("Installed vlc", tool_install_software({"package": "VLC media player"}))
        self.assertEqual(normalize_package("Firefox"), "firefox-esr")
        self.assertIn("Undone", journal.undo_last())
        self.assertIn("Installed vlc", tool_install_software({"package": "vlc"}))
        self.assertIn("already installed", tool_install_software({"package": "vlc"}))

    def test_undo_phrase_in_chat_needs_no_model(self) -> None:
        tool_delete_file({"path": str(self.dl / "c.mp3")})
        agent = build_agent(mock=True)
        turn = agent.handle("undo that")
        self.assertIn("Undone", turn.reply)
        self.assertTrue((self.dl / "c.mp3").is_file())

    def test_system_info_ram(self) -> None:
        self.assertIn("RAM", tool_system_info({"topic": "memory"}))


class MemoryTests(unittest.TestCase):
    def setUp(self) -> None:
        isolate_home()

    def test_remember_and_recall(self) -> None:
        memory.remember("My name is Maksim")
        self.assertIn("Maksim", memory.recall("name"))
        self.assertIn("name = Maksim", memory.memory_context())

    def test_forget(self) -> None:
        memory.remember("I prefer dark mode")
        memory.forget("dark mode")
        self.assertNotIn("dark mode", memory.recall().lower())

    def test_history_logged_by_agent(self) -> None:
        agent = build_agent(mock=True, auto_confirm=True)
        agent.handle("How much RAM do I have?")
        hist = memory.read_history()
        self.assertEqual(hist[-1]["user"], "How much RAM do I have?")
        self.assertIn("system_info", hist[-1]["tools"])

    def test_memory_used_in_chat(self) -> None:
        agent = build_agent(mock=True, auto_confirm=True)
        agent.handle("Remember that my name is Maksim")
        turn = agent.handle("What is my name?")
        self.assertIn("Maksim", turn.reply)


if __name__ == "__main__":
    unittest.main()
