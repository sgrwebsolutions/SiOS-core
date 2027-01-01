"""Undo removes a Wine space only after stopping the processes using that space."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from sios import journal


class WineSpaceUndoTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "home"
        self.home.mkdir()
        env = mock.patch.dict(os.environ, {"SIOS_HOME": str(self.home)})
        env.start()
        self.addCleanup(env.stop)
        self.wine = self.home / "opener" / "wine"
        self.app = self.wine / "project-alpha"
        self.other = self.wine / "project-alpha-other"
        self.base = self.wine / "_bases" / "base"
        for p in (self.app / "prefix", self.other / "prefix", self.base):
            p.mkdir(parents=True)

    def _start(self, space: Path, code: str) -> subprocess.Popen[str]:
        env = dict(os.environ, WINEPREFIX=str(space / "prefix"))
        p = subprocess.Popen(
            [sys.executable, "-c", code, str(space)],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

        def cleanup() -> None:
            if p.poll() is None:
                p.kill()
            p.communicate()

        self.addCleanup(cleanup)
        assert p.stdout is not None
        self.assertEqual(p.stdout.readline().strip(), "ready")
        return p

    def _record(self) -> None:
        journal.record(
            "wine_prefix",
            "Created a Windows compatibility space for project-alpha",
            {"type": "opener_folder", "path": str(self.app), "message": "Removed the Windows compatibility space."},
        )

    @unittest.skipUnless(Path("/proc/self/environ").exists(), "requires Linux /proc")
    def test_undo_stops_only_processes_of_removed_space(self) -> None:
        writer = (
            "import os, signal, sys, time\n"
            "from pathlib import Path\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "p = Path(sys.argv[1])\n"
            "print('ready', flush=True)\n"
            "while True:\n"
            "    try:\n"
            "        p.mkdir(parents=True, exist_ok=True)\n"
            "        (p / 'state').write_text('x')\n"
            "    except OSError:\n"
            "        pass\n"
            "    time.sleep(0.01)\n"
        )
        active = self._start(self.app, writer)
        other = self._start(self.other, "import time\nprint('ready', flush=True)\ntime.sleep(60)\n")
        self._record()
        msg = journal.undo_last()
        self.assertIn("Removed the Windows compatibility space.", msg)
        active.wait(timeout=5)
        self.assertFalse(self.app.exists())
        self.assertIsNone(other.poll())
        self.assertTrue(self.other.is_dir())
        self.assertTrue(self.base.is_dir())

    def test_undo_retries_transient_removal_failure(self) -> None:
        real = shutil.rmtree
        calls = []

        def flaky(path, *args, **kwargs):
            calls.append(str(path))
            if len(calls) == 1:
                return None
            return real(path, *args, **kwargs)

        self._record()
        with mock.patch.object(journal.shutil, "rmtree", side_effect=flaky):
            msg = journal.undo_last()
        self.assertIn("Removed the Windows compatibility space.", msg)
        self.assertFalse(self.app.exists())
        self.assertEqual(len(calls), 2)

    def test_failed_removal_is_reported_and_undo_remains_available(self) -> None:
        self._record()
        with mock.patch.object(journal.shutil, "rmtree", return_value=None), mock.patch.object(journal.time, "sleep", return_value=None):
            msg = journal.undo_last()
        self.assertIn("I could not undo", msg)
        self.assertTrue(self.app.exists())
        entry = next(e for e in journal.read_entries() if e.get("action") == "wine_prefix")
        self.assertFalse(entry["undone"])
        self.assertIn("Removed", journal.undo_last())
        self.assertFalse(self.app.exists())

    def test_symlink_target_is_not_removed(self) -> None:
        shutil.rmtree(self.app)
        self.app.symlink_to(self.other, target_is_directory=True)
        self._record()
        msg = journal.undo_last()
        self.assertIn("I could not undo", msg)
        self.assertTrue(self.other.is_dir())
        self.assertTrue(self.app.is_symlink())


if __name__ == "__main__":
    unittest.main()
