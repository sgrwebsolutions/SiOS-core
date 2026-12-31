"""Upgrade 126 (ADR 0199): fast first Windows app."""

from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _reading(**kw: object) -> object:
    from sios.comfort.sensors import Reading

    base = dict(cores=8, mem_total_mb=16384, mem_available_mb=12000, user_active=False,
                idle_seconds=300.0, on_battery=False)
    base.update(kw)
    return Reading(**base)  # type: ignore[arg-type]


class FirstWindowsAppU126(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="u126-")
        self.td = Path(self._td.name)

    def tearDown(self) -> None:
        self._td.cleanup()

    def _shipped(self) -> Path:
        root = self.td / "shipped"
        p = root / "win64" / "prefix"
        (p / "drive_c" / "windows" / "system32").mkdir(parents=True)
        (p / "drive_c" / "users" / "alex").mkdir(parents=True)
        (p / "drive_c" / "windows" / "system32" / "kernel32.dll").write_bytes(b"K" * 100)
        (p / "drive_c" / "users" / "alex" / "Documents").symlink_to("/home/alex/Documents")
        (p / "system.reg").write_text("WINE REGISTRY Version 2\n", encoding="utf-8")
        (root / "win64" / "meta.json").write_text(json.dumps({"arch": "win64", "wine_version": "wine-10.0", "ready": True}))
        return root

    def test_seed_hardlinks_and_relocates_user_links(self) -> None:
        from sios.opener import wine_ready as wr
        from sios.opener import wine_spaces as ws

        shipped = self._shipped()
        home = self.td / "home"
        self.assertTrue(wr.seed_base_from_shipped(home, arch="win64", wine_version="wine-10.0", shipped_root=shipped))
        bdir = ws.base_prefix_dir(home, arch="win64", wine_version="wine-10.0")
        dll = bdir / "prefix" / "drive_c" / "windows" / "system32" / "kernel32.dll"
        self.assertEqual(dll.stat().st_ino, (shipped / "win64" / "prefix" / "drive_c" / "windows" / "system32" / "kernel32.dll").stat().st_ino)
        link = bdir / "prefix" / "drive_c" / "users" / "alex" / "Documents"
        target = os.readlink(link)
        self.assertTrue(target.endswith("/Documents"))
        if Path.home().name != "alex":
            self.assertFalse(target.startswith("/home/alex/"))

    def test_seed_version_mismatch_skipped(self) -> None:
        from sios.opener import wine_ready as wr

        shipped = self._shipped()
        self.assertFalse(wr.seed_base_from_shipped(self.td / "h2", arch="win64", wine_version="wine-9.0", shipped_root=shipped))

    def test_permission_off_never_installs(self) -> None:
        from sios.opener import wine_ready as wr

        calls: list[str] = []
        res = wr.prepare_windows_support(
            self.td, background=False, wine_present=lambda: False,
            installer=lambda p: (calls.append(p), (True, "ok"))[1],
            permission=lambda: False, online=lambda: True, reading=_reading(), mode="balanced",
            base_init=lambda: True,
        )
        self.assertEqual(calls, [])
        self.assertEqual(res.get("reason"), "permission off")

    def test_status_does_not_claim_ready_without_wine(self) -> None:
        from sios.opener import wine_ready as wr

        wr.write_windows_support_state(self.td, phase="ready", percent=100)
        st = wr.windows_support_status(self.td, wine_present=lambda: False, permission=lambda: True)
        self.assertFalse(st["ready"])

    def test_progress_is_honest_range(self) -> None:
        from sios.opener import wine_ready as wr

        wr.write_windows_support_state(self.td, phase="preparing_base", percent=70)
        st = wr.windows_support_status(self.td, wine_present=lambda: True, permission=lambda: True)
        self.assertIn("70%", st["message"])

    def test_chat_status_phrase(self) -> None:
        from sios.core.chat_router import route_chat_message

        res = route_chat_message("Is Windows app support ready?", base_dir=self.td)
        self.assertTrue(res.handled)
        self.assertEqual(res.intent, "windows_support_status")

    def test_iso_does_not_ship_wine_or_base(self) -> None:
        # Owner decision: the ISO carries only necessities. Wine arrives as add-on packs.
        txt = (ROOT / "scripts" / "build_iso.sh").read_text(encoding="utf-8")
        self.assertNotIn("/usr/lib/sios/wine-base/$arch", txt)
        self.assertTrue((ROOT / "scripts" / "build_addon_packs.sh").is_file())

    def test_control_center_uses_text_content(self) -> None:
        js = (ROOT / "src" / "sios" / "ui" / "web" / "control_center.js").read_text(encoding="utf-8")
        self.assertIn("cc-windows-support-status", js)
        self.assertNotIn("innerHTML", js)

    def test_frozen_bench_passes(self) -> None:
        import subprocess
        import sys

        proc = subprocess.run(
            [sys.executable, str(ROOT / "tests" / "bench" / "first_windows_app_bench_u126.py")],
            capture_output=True, text=True, timeout=120, check=False,
            env={**os.environ, "SIOS_HOME": str(self.td / "bench")},
        )
        data = json.loads(proc.stdout)
        failed = [r["case"] for r in data["results"] if not r["ok"]]
        # The original bench was frozen before the add-on decision, so the two
        # cases that require Wine and a prepared base inside the ISO are expected
        # to fail. Every other original case must still pass.
        self.assertEqual(failed, ["iso_ships_wine64", "iso_ships_prepared_base"])

    def test_import_cli_budget(self) -> None:
        import subprocess
        import sys

        best = 999.0
        for _ in range(3):
            t = time.perf_counter()
            subprocess.run([sys.executable, "-c", "import sios.cli"], check=True, capture_output=True,
                           env={**os.environ, "PYTHONPATH": str(ROOT / "src")})
            best = min(best, (time.perf_counter() - t) * 1000)
        self.assertLess(best, 250.0)  # process startup included; in-process budget checked by pipeline


if __name__ == "__main__":
    unittest.main()
