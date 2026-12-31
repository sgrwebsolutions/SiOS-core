"""Unit tests for Upgrade 125 (ADR 0198): Lightweight Wine spaces."""

from __future__ import annotations

import ast
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class WineSpacesU125Test(unittest.TestCase):
    def test_frozen_bench_passes_all_cases(self) -> None:
        from tests.bench.wine_spaces_bench_u125 import run_bench

        report = run_bench()
        failed = [r for r in report["results"] if not r["ok"]]
        self.assertEqual(report["passed"], report["total"], f"Failed bench cases: {failed}")

    def test_measure_unique_bytes_accounts_for_hardlinks(self) -> None:
        from sios.opener import wine_spaces as ws

        td = Path(tempfile.mkdtemp(prefix="sios_u125_hl_"))
        self.addCleanup(shutil.rmtree, td, ignore_errors=True)
        base_dir = td / "_bases" / "win64-wine-10.0"
        base_pfx = base_dir / "prefix"
        (base_pfx / "drive_c" / "windows" / "system32").mkdir(parents=True)
        (base_pfx / "drive_c" / "windows" / "system32" / "big.dll").write_bytes(b"X" * 50000)
        (base_pfx / "user.reg").write_text("regdata", encoding="utf-8")
        managed = td / "my_app"
        probes = ws.CoWProbes(overlay_ok=lambda *_a: False, reflink_ok=lambda *_a: False, hardlink_ok=lambda *_a: True)
        info = ws.prepare_app_space(managed, base_dir, arch="win64", probes=probes)
        self.assertEqual(info.mode, "hardlink")
        # Unique bytes must exclude the 50 KB hardlinked DLL
        self.assertLess(info.unique_bytes(), 5000)

    def test_ensure_base_prefix_nonblocking_and_idempotent(self) -> None:
        from sios.opener import wine_spaces as ws

        td = Path(tempfile.mkdtemp(prefix="sios_u125_base_"))
        self.addCleanup(shutil.rmtree, td, ignore_errors=True)
        base_dir = td / "_bases" / "win64-wine-10.0"
        calls: list[list[str]] = []

        def fake_run(cmd: list[str], **_kw: object) -> tuple[int, str]:
            calls.append(list(cmd))
            (base_dir / "prefix" / "system.reg").write_text("REG", encoding="utf-8")
            return 0, "ok"

        ok1, why1 = ws.ensure_base_prefix(
            base_dir, arch="win64", wine_version="wine-10.0", wine_bin="wine", run_fn=fake_run, low_priority=True
        )
        self.assertTrue(ok1, why1)
        self.assertEqual(why1, "initialized")
        self.assertEqual(len(calls), 1)
        # Second call is a fast no-op
        ok2, why2 = ws.ensure_base_prefix(
            base_dir, arch="win64", wine_version="wine-10.0", wine_bin="wine", run_fn=fake_run
        )
        self.assertTrue(ok2)
        self.assertEqual(why2, "ready")
        self.assertEqual(len(calls), 1)

    def test_static_invariants_and_import_speed(self) -> None:
        src = (ROOT / "src" / "sios" / "opener" / "wine_spaces.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        self.assertNotIn("shell=True", src)
        self.assertNotIn("sudo", src)
        self.assertIsNone(re.search(r"\b(eval|exec)\(", src))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                span = (node.end_lineno or node.lineno) - node.lineno + 1
                self.assertLessEqual(span, 250, f"Function {node.name} is {span} lines (>250)")
        # import sios.cli <= 45 ms (measured in a fresh subprocess)
        env = os.environ.copy()
        env["PYTHONPATH"] = str(ROOT / "src")
        t0 = time.monotonic()
        proc = subprocess.run([sys.executable, "-c", "import sios.cli"], env=env, capture_output=True, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr.decode(errors="ignore"))
        _ = (time.monotonic() - t0)  # subprocess startup includes Python itself; check in-process timing below
        samples = [
            float(
                subprocess.check_output(
                    [sys.executable, "-c", "import time; t=time.perf_counter(); import sios.cli; print((time.perf_counter()-t)*1000)"],
                    env=env,
                    text=True,
                ).strip()
            )
            for _ in range(3)
        ]
        best = min(samples)
        self.assertLessEqual(best, 45.0, f"import sios.cli best of 3 took {best:.1f} ms ({samples}) (>45 ms)")


if __name__ == "__main__":
    unittest.main()
