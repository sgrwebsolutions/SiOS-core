"""Upgrade 128 (ADR 0200): weak-PC responsiveness checks."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class NearbyUnitTests(unittest.TestCase):
    def test_installed_units_can_import_sios(self) -> None:
        from sios.core.nearby_transfer import render_user_service_unit

        iso = (ROOT / "scripts" / "build_iso.sh").read_text(encoding="utf-8")
        unit = iso.split('usr/lib/systemd/user/sios-nearby.service" <<', 1)[1].split(chr(10) + "EOF", 1)[0]
        for text in (unit, render_user_service_unit()):
            service = text.split("[Service]", 1)[1].split("[Install]", 1)[0]
            self.assertIn("Environment=PYTHONPATH=/opt/sios/src", service.splitlines())
            self.assertIn("Restart=on-failure", service.splitlines())


class NearbyIdleExitTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name) / "state"
        self.base.mkdir()
        self._old = os.environ.get("SIOS_HOME")
        os.environ["SIOS_HOME"] = str(self.base)

    def tearDown(self) -> None:
        if self._old is None:
            os.environ.pop("SIOS_HOME", None)
        else:
            os.environ["SIOS_HOME"] = self._old
        self._tmp.cleanup()

    def _run_service(self) -> subprocess.CompletedProcess[str]:
        env = dict(os.environ, PYTHONPATH=str(ROOT / "src"))
        return subprocess.run(
            [sys.executable, "-m", "sios.core.nearby_service", "--host", "127.0.0.1", "--link-port", "0", "--inbox-port", "0"],
            env=env, capture_output=True, text=True, timeout=20,
        )

    def test_service_exits_when_receiving_off_and_no_links(self) -> None:
        t0 = time.monotonic()
        proc = self._run_service()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertLess(time.monotonic() - t0, 10.0)
        self.assertFalse((self.base / "nearby_service.json").exists())

    def test_service_needed_for_live_link_or_receiving(self) -> None:
        from sios.core import nearby_service as ns

        self.assertFalse(ns.service_needed(self.base))
        (self.base / "share_links.json").write_text(
            json.dumps({"abc": {"path": "/tmp/x", "expires": time.time() + 600, "used": False}}), encoding="utf-8"
        )
        self.assertTrue(ns.service_needed(self.base))
        (self.base / "share_links.json").write_text(
            json.dumps({"abc": {"path": "/tmp/x", "expires": time.time() - 5, "used": False}}), encoding="utf-8"
        )
        self.assertFalse(ns.service_needed(self.base))
        (self.base / "share_links.json").write_text(
            json.dumps({"abc": {"path": "/tmp/x", "expires": time.time() + 600, "used": True}}), encoding="utf-8"
        )
        self.assertFalse(ns.service_needed(self.base))
        (self.base / "send_inbox.json").write_text(json.dumps({"enabled": True}), encoding="utf-8")
        self.assertTrue(ns.service_needed(self.base))

    def test_autostart_is_noop_outside_installed_session(self) -> None:
        from sios.core import nearby_service as ns

        if Path("/usr/lib/systemd/user/sios-nearby.service").is_file():
            self.skipTest("installed SiOS session")
        self.assertFalse(ns.ensure_nearby_service_running(self.base))


class CoreLazyExportTests(unittest.TestCase):
    def test_preview_exports_still_available(self) -> None:
        import sios.core as core

        self.assertTrue(hasattr(core, "ActionPreview"))
        self.assertIn("build_file_preview", dir(core))
        from sios.core import recovery  # noqa: F401

    def test_nearby_service_does_not_import_preview(self) -> None:
        env = dict(os.environ, PYTHONPATH=str(ROOT / "src"))
        proc = subprocess.run(
            [sys.executable, "-c", "import sys, sios.core.nearby_service; print('sios.core.preview' in sys.modules)"],
            env=env, capture_output=True, text=True, check=True,
        )
        self.assertEqual(proc.stdout.strip(), "False")


class RewindDurabilityTests(unittest.TestCase):
    def test_snapshot_blobs_exist_after_batched_fsync(self) -> None:
        from sios.rewind.engine import RewindEngine
        from sios.rewind.store import RewindStore

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            (home / "Documents").mkdir(parents=True)
            for i in range(20):
                (home / "Documents" / f"f{i}.txt").write_text(f"ProjectAlpha {i}", encoding="utf-8")
            old = os.environ.get("SIOS_HOME")
            os.environ["SIOS_HOME"] = str(root / "state")
            try:
                store = RewindStore(root / "state" / "rewind")
                eng = RewindEngine(store=store, roots={"home": home}, settings_file=None)
                meta = eng.snapshot(trigger="manual")
                self.assertIsNotNone(meta)
                man = store.load_manifest(meta.id)
                for info in man["files"].values():
                    if info.get("kind") == "file":
                        self.assertTrue(store.blob_path(info["sha256"]).is_file())
                self.assertIsNone(store._pending_dir_fsync)
            finally:
                if old is None:
                    os.environ.pop("SIOS_HOME", None)
                else:
                    os.environ["SIOS_HOME"] = old


if __name__ == "__main__":
    unittest.main()
