"""Unit tests for Stage 7 Milestone 1: RealGoalSystem executor and real undo logic."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from sios.goals.system import RealGoalSystem, undo_goal_step


class RealGoalSystemTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._old_home = os.environ.get("SIOS_HOME")
        os.environ["SIOS_HOME"] = self._tmp.name

    def tearDown(self) -> None:
        if self._old_home is None:
            os.environ.pop("SIOS_HOME", None)
        else:
            os.environ["SIOS_HOME"] = self._old_home
        self._tmp.cleanup()

    def test_set_setting_and_real_undo(self) -> None:
        real = RealGoalSystem()
        ok, msg, undo = real.execute_action("set_setting", {"key": "theme", "value": "breath"})
        self.assertTrue(ok)
        self.assertIsNotNone(undo)
        self.assertFalse(undo["sim"])
        sf = Path(self._tmp.name) / "real_settings.json"
        self.assertEqual(json.loads(sf.read_text())["theme"], "breath")

        res_msg = undo_goal_step(undo)
        self.assertIn("Restored", res_msg)
        self.assertNotIn("theme", json.loads(sf.read_text()))

    def test_script_recipe_runs_sandbox_then_real_and_undo_removes_files(self) -> None:
        real = RealGoalSystem()
        work = Path(self._tmp.name) / "work"
        work.mkdir()
        script = "import pathlib\npathlib.Path('hello.txt').write_text('ok')\n"
        ok, msg, undo = real.execute_action(
            "script_recipe",
            {"script": script, "interpreter": "python3", "allow_network": False, "workdir": str(work)},
        )
        self.assertTrue(ok, msg)
        self.assertTrue((work / "hello.txt").is_file())
        self.assertIsNotNone(undo)
        self.assertEqual(undo["op"], "remove_files")

        undo_msg = undo_goal_step(undo)
        self.assertIn("Removed 1", undo_msg)
        self.assertFalse((work / "hello.txt").exists())

    def test_script_recipe_blocks_unsafe_script(self) -> None:
        real = RealGoalSystem()
        ok, msg, undo = real.execute_action(
            "script_recipe",
            {"script": "rm -rf /", "interpreter": "bash", "allow_network": False},
        )
        self.assertFalse(ok)
        self.assertIn("Blocked unsafe script", msg)
        self.assertIsNone(undo)

    def test_apt_install_returns_real_undo_payload(self) -> None:
        real = RealGoalSystem()
        with mock.patch.object(real, "has_package", return_value=False), \
             mock.patch.object(real, "_ensure_apt_updated", return_value=(0, "")), \
             mock.patch.object(real, "_installed_packages_set", side_effect=[{"base"}, {"base", "sox"}]), \
             mock.patch.object(real, "_run_priv", return_value=(0, "ok")):
            ok, msg, undo = real.execute_action("apt_install", {"packages": ["sox"]})
        self.assertTrue(ok)
        self.assertEqual(undo["op"], "apt_remove")
        self.assertEqual(undo["packages"], ["sox"])
        self.assertEqual(undo["newly_installed"], ["sox"])

    def test_apt_multiarch_returns_real_undo(self) -> None:
        real = RealGoalSystem()
        with mock.patch.object(real, "has_multiarch", return_value=False), \
             mock.patch.object(real, "_run_priv", return_value=(0, "")), \
             mock.patch.object(real, "_ensure_apt_updated", return_value=(0, "")):
            ok, msg, undo = real.execute_action("apt_multiarch", {"arch": "i386"})
        self.assertTrue(ok)
        self.assertEqual(undo, {"type": "goal_step", "sim": False, "op": "remove_multiarch", "arch": "i386"})


if __name__ == "__main__":
    unittest.main()
