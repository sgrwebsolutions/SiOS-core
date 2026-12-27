"""Tests for Upgrade 44 (ADR 0118): Safe Archive Helper & Everyday Calculator."""

from __future__ import annotations

import ast
import io
import json
import os
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

from sios.core import archive_helper
from sios.core.archive_helper import (
    execute_create_zip,
    execute_extract_archive,
    inspect_archive,
    preview_create_zip,
    preview_extract_archive,
    undo_archive_action,
)
from sios.core.chat_router import route_chat_message
from sios.core.everyday_calc import evaluate_query, get_calc_history
from sios.ui.perf_recovery_api import verify_protected_core
from sios.ui.web_shell import BreathShellServer


def _http_json(
    url: str,
    *,
    method: str = "GET",
    token: str | None = None,
    payload: dict | None = None,
) -> tuple[int, dict]:
    headers: dict[str, str] = {"Origin": url.split("/api/")[0]}
    if token:
        headers["X-SiOS-Token"] = token
    data = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(body)
        except Exception:
            parsed = {"raw": body}
        return exc.code, parsed


class TestArchiveHelperAndEverydayCalc(unittest.TestCase):
    def test_archive_allowlist_refuses_outside_symlinks_and_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sios_home = root / "sios_home"
            user_home = root / "user_home"
            docs = user_home / "Documents"
            sios_home.mkdir()
            docs.mkdir(parents=True)

            # Outside allowlist (/etc/passwd)
            res_etc = inspect_archive("/etc/passwd", sios_home=sios_home, home_dir=user_home)
            self.assertFalse(res_etc["ok"])
            self.assertIn("Refused", res_etc["error"])

            # Traversal
            res_trav = inspect_archive(
                str(docs / ".." / "secret.zip"), sios_home=sios_home, home_dir=user_home
            )
            self.assertFalse(res_trav["ok"])
            self.assertIn("traversal", res_trav["error"].lower())

            # Symlink refused
            real_zip = docs / "real.zip"
            with zipfile.ZipFile(real_zip, "w") as zf:
                zf.writestr("hello.txt", "hello")
            link_zip = docs / "link.zip"
            link_zip.symlink_to(real_zip)
            res_sym = inspect_archive(link_zip, sios_home=sios_home, home_dir=user_home)
            self.assertFalse(res_sym["ok"])
            self.assertIn("symlink", res_sym["error"].lower())

    def test_archive_refuses_zip_slip_tar_symlink_and_zip_bomb(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sios_home = root / "sios_home"
            user_home = root / "user_home"
            docs = user_home / "Documents"
            sios_home.mkdir()
            docs.mkdir(parents=True)

            # 1) Zip-slip ../../evil.txt
            slip_zip = docs / "slip.zip"
            with zipfile.ZipFile(slip_zip, "w") as zf:
                zf.writestr("../../evil.txt", "pwned")
            insp_slip = inspect_archive(slip_zip, sios_home=sios_home, home_dir=user_home)
            self.assertTrue(insp_slip["ok"])
            self.assertFalse(insp_slip["safe"])
            prev_slip = preview_extract_archive(slip_zip, sios_home=sios_home, home_dir=user_home)
            self.assertFalse(prev_slip["ok"])

            # 2) Tar symlink + traversal
            bad_tar = docs / "bad.tar.gz"
            with tarfile.open(bad_tar, "w:gz") as tf:
                sym = tarfile.TarInfo(name="link_out")
                sym.type = tarfile.SYMTYPE
                sym.linkname = "/etc/passwd"
                tf.addfile(sym)
                trav = tarfile.TarInfo(name="../escape.txt")
                payload = b"escape"
                trav.size = len(payload)
                tf.addfile(trav, io.BytesIO(payload))
            insp_tar = inspect_archive(bad_tar, sios_home=sios_home, home_dir=user_home)
            self.assertTrue(insp_tar["ok"])
            self.assertFalse(insp_tar["safe"])
            self.assertGreaterEqual(len(insp_tar["warnings"]), 2)
            prev_tar = preview_extract_archive(bad_tar, sios_home=sios_home, home_dir=user_home)
            self.assertFalse(prev_tar["ok"])

            # 3) Zip-bomb size-cap refusal (patched cap for fast deterministic test)
            bomb_zip = docs / "bomb.zip"
            with zipfile.ZipFile(bomb_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("big.txt", "A" * 4096)
            with mock.patch.object(archive_helper, "MAX_UNCOMPRESSED_BYTES", 1024):
                insp_bomb = inspect_archive(bomb_zip, sios_home=sios_home, home_dir=user_home)
                self.assertTrue(insp_bomb["ok"])
                self.assertFalse(insp_bomb["safe"])
                self.assertTrue(any("zip-bomb" in w.lower() for w in insp_bomb["warnings"]))
                prev_bomb = preview_extract_archive(bomb_zip, sios_home=sios_home, home_dir=user_home)
                self.assertFalse(prev_bomb["ok"])

    def test_safe_extract_collision_safe_and_undo_and_zip_create_undo(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sios_home = root / "sios_home"
            user_home = root / "user_home"
            docs = user_home / "Documents"
            sios_home.mkdir()
            docs.mkdir(parents=True)

            # Create a clean zip + pre-existing folder to verify collision-safe naming
            sample_zip = docs / "project_alpha.zip"
            with zipfile.ZipFile(sample_zip, "w") as zf:
                zf.writestr("readme.txt", "Hello Alex from ProjectAlpha")
                zf.writestr("notes/todo.txt", "Check archive helper")
            (docs / "project_alpha").mkdir()

            insp = inspect_archive(sample_zip, sios_home=sios_home, home_dir=user_home)
            self.assertTrue(insp["ok"])
            self.assertTrue(insp["safe"])
            self.assertEqual(insp["file_count"], 2)

            prev = preview_extract_archive(sample_zip, sios_home=sios_home, home_dir=user_home)
            self.assertTrue(prev["ok"])
            self.assertTrue(prev["target_dir"].endswith("project_alpha-2"))
            token = prev["confirm_token"]

            ext = execute_extract_archive(token, sios_home=sios_home, home_dir=user_home)
            self.assertTrue(ext["ok"])
            extracted_dir = Path(ext["extracted_dir"])
            self.assertTrue((extracted_dir / "readme.txt").exists())
            self.assertTrue(sample_zip.exists())  # original archive untouched

            # Token is single-use
            reuse = execute_extract_archive(token, sios_home=sios_home, home_dir=user_home)
            self.assertFalse(reuse["ok"])

            # History file is 0o600
            hist_file = sios_home / "archive_history.json"
            self.assertEqual(stat.S_IMODE(hist_file.stat().st_mode), 0o600)

            # Undo moves extracted folder to SIOS_HOME/trash/archive-<id>/
            undone = undo_archive_action(ext["undo_id"], sios_home=sios_home)
            self.assertTrue(undone["ok"])
            self.assertFalse(extracted_dir.exists())
            self.assertTrue(Path(undone["trash_path"]).exists())
            self.assertTrue(sample_zip.exists())

            # Create zip + undo
            src_file = docs / "report.txt"
            src_file.write_text("Quarterly summary for ProjectAlpha", encoding="utf-8")
            zprev = preview_create_zip(
                [src_file], zip_name="bundle", sios_home=sios_home, home_dir=user_home
            )
            self.assertTrue(zprev["ok"])
            zrun = execute_create_zip(
                zprev["confirm_token"], sios_home=sios_home, home_dir=user_home
            )
            self.assertTrue(zrun["ok"])
            created_zip = Path(zrun["zip_path"])
            self.assertTrue(created_zip.exists())
            self.assertTrue(src_file.exists())

            zundo = undo_archive_action(zrun["undo_id"], sios_home=sios_home)
            self.assertTrue(zundo["ok"])
            self.assertFalse(created_zip.exists())
            self.assertTrue(Path(zundo["trash_path"]).exists())
            self.assertTrue(src_file.exists())

    def test_everyday_calc_ast_units_timezones_and_0600_history(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sios_home = Path(td) / "sios_home"
            sios_home.mkdir()

            # Safe AST arithmetic
            r1 = evaluate_query("(12 + 8) * 3 / 2", sios_home=sios_home)
            self.assertTrue(r1["ok"])
            self.assertEqual(r1["result"], "30")

            # Refuses code injection / function calls / huge exponents
            for bad in ("__import__('os').system('id')", "abs(-5)", "2 ** 5000", "open('/etc/passwd')"):
                rb = evaluate_query(bad, sios_home=sios_home)
                self.assertFalse(rb["ok"], f"Should refuse unsafe expression: {bad}")

            # Percentages & split
            rp1 = evaluate_query("15% of 240", sios_home=sios_home)
            self.assertTrue(rp1["ok"])
            self.assertEqual(rp1["result"], "36")

            rp2 = evaluate_query("add 20% to 80", sios_home=sios_home)
            self.assertTrue(rp2["ok"])
            self.assertEqual(rp2["result"], "96")

            rp3 = evaluate_query("split 185 by 4", sios_home=sios_home)
            self.assertTrue(rp3["ok"])
            self.assertEqual(rp3["result"], "46.25")

            # Unit conversions
            u_km = evaluate_query("100 km to miles", sios_home=sios_home)
            self.assertTrue(u_km["ok"])
            self.assertAlmostEqual(u_km["value"], 62.137119224, places=4)

            u_temp = evaluate_query("32 f to c", sios_home=sios_home)
            self.assertTrue(u_temp["ok"])
            self.assertEqual(u_temp["result"], "0 c")

            u_data = evaluate_query("2.5 gb to mb", sios_home=sios_home)
            self.assertTrue(u_data["ok"])
            self.assertEqual(u_data["result"], "2500 mb")

            u_mass = evaluate_query("10 kg to lb", sios_home=sios_home)
            self.assertTrue(u_mass["ok"])
            self.assertAlmostEqual(u_mass["value"], 22.046226218, places=4)

            # World clock & timezone conversion
            tz1 = evaluate_query("what time is it in Tokyo", sios_home=sios_home)
            self.assertTrue(tz1["ok"])
            self.assertEqual(tz1["timezone"], "Asia/Tokyo")

            tz2 = evaluate_query("14:00 UTC in New York", sios_home=sios_home)
            self.assertTrue(tz2["ok"])
            self.assertEqual(tz2["timezone"], "America/New_York")

            # 0o600 history
            hist_path = sios_home / "calc_history.json"
            self.assertTrue(hist_path.exists())
            self.assertEqual(stat.S_IMODE(hist_path.stat().st_mode), 0o600)
            hist = get_calc_history(sios_home=sios_home)
            self.assertTrue(hist["ok"])
            self.assertGreaterEqual(hist["count"], 9)

    def test_authenticated_api_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            base.mkdir()
            (home / "Documents").mkdir(parents=True)
            sample = base / "demo.zip"
            with zipfile.ZipFile(sample, "w") as zf:
                zf.writestr("hello.txt", "safe archive")

            srv = BreathShellServer(base_dir=base, user_root=home)
            host, port = srv.start()
            base_url = f"http://{host}:{port}"
            tok = srv.session_token
            try:
                # Unauthenticated rejected
                code, _ = _http_json(f"{base_url}/api/calc/history")
                self.assertIn(code, (401, 403))
                code, _ = _http_json(
                    f"{base_url}/api/calc/eval", method="POST", payload={"query": "2 + 2"}
                )
                self.assertIn(code, (401, 403))
                code, _ = _http_json(
                    f"{base_url}/api/archive/inspect",
                    method="POST",
                    payload={"archive_path": str(sample)},
                )
                self.assertIn(code, (401, 403))

                # Authenticated calc eval & history
                code, ev = _http_json(
                    f"{base_url}/api/calc/eval",
                    method="POST",
                    token=tok,
                    payload={"query": "15% of 240"},
                )
                self.assertEqual(code, 200)
                self.assertEqual(ev["result"], "36")

                code, hist = _http_json(f"{base_url}/api/calc/history", token=tok)
                self.assertEqual(code, 200)
                self.assertGreaterEqual(hist["count"], 1)

                # Authenticated archive inspect -> extract preview -> run -> undo
                code, insp = _http_json(
                    f"{base_url}/api/archive/inspect",
                    method="POST",
                    token=tok,
                    payload={"archive_path": str(sample)},
                )
                self.assertEqual(code, 200)
                self.assertTrue(insp["safe"])

                code, prev = _http_json(
                    f"{base_url}/api/archive/extract/preview",
                    method="POST",
                    token=tok,
                    payload={"archive_path": str(sample)},
                )
                self.assertEqual(code, 200)
                ctok = prev["confirm_token"]

                code, run = _http_json(
                    f"{base_url}/api/archive/extract/run",
                    method="POST",
                    token=tok,
                    payload={"confirm_token": ctok},
                )
                self.assertEqual(code, 200)
                self.assertTrue(Path(run["extracted_dir"]).exists())

                code, undone = _http_json(
                    f"{base_url}/api/archive/undo",
                    method="POST",
                    token=tok,
                    payload={"undo_id": run["undo_id"]},
                )
                self.assertEqual(code, 200)
                self.assertTrue(undone["ok"])
            finally:
                srv.stop()

    def test_cli_calc_and_archive_json(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            base.mkdir()
            (home / "Documents").mkdir(parents=True)
            arc = home / "Documents" / "cli_sample.zip"
            with zipfile.ZipFile(arc, "w") as zf:
                zf.writestr("note.txt", "hello")

            env = dict(os.environ)
            env["SIOS_HOME"] = str(base)
            env["HOME"] = str(home)
            env["PYTHONPATH"] = str(REPO_ROOT / "src")

            p1 = subprocess.run(
                [sys.executable, "-m", "sios.cli", "calc", "100 km to miles", "--json"],
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(p1.returncode, 0, p1.stderr)
            d1 = json.loads(p1.stdout)
            self.assertTrue(d1["ok"])
            self.assertEqual(d1["kind"], "unit")

            p2 = subprocess.run(
                [sys.executable, "-m", "sios.cli", "archive", "inspect", str(arc), "--json"],
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(p2.returncode, 0, p2.stderr)
            d2 = json.loads(p2.stdout)
            self.assertTrue(d2["ok"])
            self.assertTrue(d2["safe"])

    def test_chat_router_intents(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "sios_home"
            base.mkdir()

            r_unit = route_chat_message("convert 100 km to miles", base_dir=base)
            self.assertIsNotNone(r_unit)
            self.assertEqual(r_unit.intent, "everyday_calc")
            self.assertIn("62.137", r_unit.reply)

            r_pct = route_chat_message("what is 15% of 240", base_dir=base)
            self.assertIsNotNone(r_pct)
            self.assertEqual(r_pct.intent, "everyday_calc")
            self.assertIn("36", r_pct.reply)

            r_tz = route_chat_message("what time is it in Tokyo", base_dir=base)
            self.assertIsNotNone(r_tz)
            self.assertEqual(r_tz.intent, "everyday_calc")
            self.assertIn("Tokyo", r_tz.reply)

            r_arc = route_chat_message("inspect archive", base_dir=base)
            self.assertIsNotNone(r_arc)
            self.assertEqual(r_arc.intent, "archive_inspect")
            self.assertEqual(r_arc.suggested_tab, "files")

    def test_headless_chrome_lazy_cards_and_dom_safety(self) -> None:
        from tests.test_hybrid_mode_and_live_setup import (
            _FETCH_LOG,
            _find_chrome,
            _open_cdp_session,
        )

        chrome = _find_chrome()
        if not chrome:
            self.skipTest("Headless Chrome not installed")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            base.mkdir()
            home.mkdir()

            srv = BreathShellServer(base_dir=base, user_root=home)
            host, port = srv.start()
            proc, cdp = _open_cdp_session(chrome, root / "chrome_profile")
            try:
                cdp.call(
                    "Page.addScriptToEvaluateOnNewDocument",
                    {
                        "source": _FETCH_LOG
                        + """
                        window.__pageErrs = [];
                        window.addEventListener("error", (e) => window.__pageErrs.push(String(e.message || e)));
                        window.addEventListener("unhandledrejection", (e) => window.__pageErrs.push(String(e.reason || e)));
                        """
                    },
                )
                cdp.call("Page.navigate", {"url": f"http://{host}:{port}/"})
                time.sleep(1.5)

                # 12 tabs unchanged
                tab_count = cdp.eval_js("document.querySelectorAll('.cc-tab[data-cc-tab]').length")
                self.assertEqual(tab_count, 12)

                # 0 eager fetches for /api/archive/* or /api/calc/* on initial page load
                fetches = cdp.eval_js("window.__fetchLog || []")
                eager = [u for u in fetches if "/api/archive" in str(u) or "/api/calc" in str(u)]
                self.assertEqual(eager, [], f"Unexpected eager fetches on load: {eager}")

                # Open Files tab -> Safe Archive & Zip Helper card renders
                cdp.eval_js("window.__siosControlCenter.openTab('files')")
                time.sleep(0.5)
                arc_ok = cdp.eval_js(
                    "Boolean(document.getElementById('cc-archive-card') && document.getElementById('cc-archive-inspect-btn'))"
                )
                self.assertTrue(arc_ok)

                # Open Rewind & Focus tab -> Everyday Calculator & World Clock card renders & loads history lazily
                cdp.eval_js("window.__siosControlCenter.openTab('rewind')")
                time.sleep(0.6)
                calc_ok = cdp.eval_js(
                    "Boolean(document.getElementById('cc-calc-card') && document.getElementById('cc-calc-eval-btn'))"
                )
                self.assertTrue(calc_ok)

                errs = cdp.eval_js("window.__pageErrs || []")
                self.assertEqual(errs, [], f"Unexpected console/page errors: {errs}")
            finally:
                try:
                    cdp.close()
                except Exception:
                    pass
                try:
                    proc.terminate()
                    proc.wait(timeout=5)
                except Exception:
                    pass
                srv.stop()

    def test_ast_python310_compat_function_length_and_manifest(self) -> None:
        targets = (
            REPO_ROOT / "src/sios/core/archive_helper.py",
            REPO_ROOT / "src/sios/core/everyday_calc.py",
            REPO_ROOT / "src/sios/ui/archive_calc_api.py",
        )
        for path in targets:
            src = path.read_text(encoding="utf-8")
            tree = ast.parse(src, filename=str(path), feature_version=(3, 10))
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    length = (node.end_lineno or node.lineno) - node.lineno + 1
                    self.assertLessEqual(
                        length,
                        250,
                        f"{path.name}:{node.name} is {length} lines (> 250)",
                    )

        js_src = (REPO_ROOT / "src/sios/ui/web/control_center.js").read_text(encoding="utf-8")
        marker = js_src.index("Upgrade 44: Safe Archive & Zip Helper")
        self.assertNotIn("innerHTML", js_src[marker:])

        report = verify_protected_core(root=REPO_ROOT)
        self.assertTrue(report["healthy"], f"Manifest unhealthy: {report}")
        self.assertEqual(report.get("mismatches", []), [])
        self.assertEqual(report.get("extras", []), [])
        self.assertEqual(report.get("missing_from_disk", []), [])


if __name__ == "__main__":
    unittest.main()
