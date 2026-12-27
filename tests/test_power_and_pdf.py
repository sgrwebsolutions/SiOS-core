"""Unit, API, CLI, chat-router, and headless Chrome tests for ADR 0120.

Covers:
- Plain-English Battery, Thermal & Startup Speed Advisor (src/sios/core/power_startup.py)
- Offline Everyday PDF Combiner & Splitter (src/sios/core/pdf_toolkit.py)
- Authenticated API endpoints (/api/power-startup, /api/pdf/*)
- Lazy CLI subcommands (sios power-check, sios pdf)
- Chat router intents
- Headless Chrome UI lazy loading, 12-tab invariant, DOM safety, 0 console errors
- Python 3.10 AST compatibility, function length <= 250 lines, protected manifest health
"""

from __future__ import annotations

import ast
import http.client
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

from sios.core.chat_router import route_chat_message
from sios.core.pdf_toolkit import (
    execute_merge_pdfs,
    execute_split_pdf,
    inspect_pdf,
    parse_page_range,
    preview_merge_pdfs,
    preview_split_pdf,
    undo_pdf_action,
)
from sios.core.power_startup import get_power_startup_report
from sios.ui.perf_recovery_api import verify_protected_core
from sios.ui.web_shell import BreathShellServer


def _make_minimal_pdf(dest: Path, num_pages: int = 3, title: str = "ProjectAlpha Notes") -> Path:
    """Create a valid minimal multi-page PDF using pure Python (no external deps)."""
    objects: list[bytes] = []
    # 1: Catalog
    objects.append(b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n")
    # 2: Pages
    page_ids = [3 + i for i in range(num_pages)]
    kids = " ".join(f"{pid} 0 R" for pid in page_ids)
    objects.append(f"2 0 obj\n<< /Type /Pages /Kids [{kids}] /Count {num_pages} >>\nendobj\n".encode("ascii"))
    # 3..3+n-1: Page objects
    for pid in page_ids:
        objects.append(
            f"{pid} 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] >>\nendobj\n".encode("ascii")
        )
    # Info object
    info_id = 3 + num_pages
    objects.append(f"{info_id} 0 obj\n<< /Title ({title}) /Author (Alex) >>\nendobj\n".encode("ascii"))

    buf = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = [0]
    for obj in objects:
        offsets.append(len(buf))
        buf.extend(obj)

    xref_pos = len(buf)
    buf.extend(f"xref\n0 {len(offsets)}\n".encode("ascii"))
    buf.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        buf.extend(f"{off:010d} 00000 n \n".encode("ascii"))

    buf.extend(
        (
            f"trailer\n<< /Size {len(offsets)} /Root 1 0 R /Info {info_id} 0 R >>\n"
            f"startxref\n{xref_pos}\n%%EOF\n"
        ).encode("ascii")
    )
    dest.write_bytes(bytes(buf))
    return dest


def _http_req(
    host: str,
    port: int,
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    token: str | None = None,
) -> tuple[int, dict[str, Any]]:
    conn = http.client.HTTPConnection(host, port, timeout=10)
    headers: dict[str, str] = {"Origin": f"http://{host}:{port}"}
    payload = None
    if body is not None:
        payload = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if token:
        headers["X-SiOS-Token"] = token
    conn.request(method, path, body=payload, headers=headers)
    resp = conn.getresponse()
    raw = resp.read().decode("utf-8", errors="replace")
    conn.close()
    try:
        parsed = json.loads(raw)
    except Exception:
        parsed = {"raw": raw}
    return resp.status, parsed


class TestPowerAndPdf(unittest.TestCase):
    def test_power_startup_synthetic_sysfs_and_autostart(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sys_root = root / "sys"
            proc_root = root / "proc"
            home = root / "home"

            # Synthetic battery (75% health -> Aging, 62% charge, 14.5 W draw, 410 cycles)
            bat = sys_root / "class" / "power_supply" / "BAT0"
            bat.mkdir(parents=True)
            (bat / "type").write_text("Battery\n", encoding="utf-8")
            (bat / "status").write_text("Discharging\n", encoding="utf-8")
            (bat / "capacity").write_text("62\n", encoding="utf-8")
            (bat / "energy_full").write_text("37500000\n", encoding="utf-8")
            (bat / "energy_full_design").write_text("50000000\n", encoding="utf-8")
            (bat / "power_now").write_text("14500000\n", encoding="utf-8")
            (bat / "cycle_count").write_text("410\n", encoding="utf-8")

            ac = sys_root / "class" / "power_supply" / "AC0"
            ac.mkdir(parents=True)
            (ac / "type").write_text("Mains\n", encoding="utf-8")
            (ac / "online").write_text("0\n", encoding="utf-8")

            # Synthetic thermals: bogus negative + warm 74.2 C + hot 86.5 C
            tz0 = sys_root / "class" / "thermal" / "thermal_zone0"
            tz0.mkdir(parents=True)
            (tz0 / "type").write_text("acpitz\n", encoding="utf-8")
            (tz0 / "temp").write_text("-5000\n", encoding="utf-8")

            tz1 = sys_root / "class" / "thermal" / "thermal_zone1"
            tz1.mkdir(parents=True)
            (tz1 / "type").write_text("x86_pkg_temp\n", encoding="utf-8")
            (tz1 / "temp").write_text("86500\n", encoding="utf-8")

            hw0 = sys_root / "class" / "hwmon" / "hwmon0"
            hw0.mkdir(parents=True)
            (hw0 / "name").write_text("nvme\n", encoding="utf-8")
            (hw0 / "temp1_input").write_text("74200\n", encoding="utf-8")
            (hw0 / "temp1_label").write_text("Composite\n", encoding="utf-8")

            # Synthetic /proc
            proc_root.mkdir(parents=True)
            (proc_root / "uptime").write_text("7520.5 14000.0\n", encoding="utf-8")
            (proc_root / "loadavg").write_text("0.42 0.31 0.25 1/200 1234\n", encoding="utf-8")

            # Synthetic autostart: 2 enabled, 2 disabled
            auto = home / ".config" / "autostart"
            auto.mkdir(parents=True)
            (auto / "alpha.desktop").write_text(
                "[Desktop Entry]\nName=Alpha Sync\nExec=/usr/bin/alpha-sync\n",
                encoding="utf-8",
            )
            (auto / "beta.desktop").write_text(
                "[Desktop Entry]\nName=Beta Tray\nExec=/usr/bin/beta\nX-GNOME-Autostart-enabled=true\n",
                encoding="utf-8",
            )
            (auto / "hidden.desktop").write_text(
                "[Desktop Entry]\nName=Hidden App\nHidden=true\n",
                encoding="utf-8",
            )
            (auto / "disabled.desktop").write_text(
                "[Desktop Entry]\nName=Disabled App\nX-GNOME-Autostart-enabled=false\n",
                encoding="utf-8",
            )

            rep = get_power_startup_report(sys_root=sys_root, home_dir=home, proc_root=proc_root)
            self.assertTrue(rep["ok"])
            self.assertEqual(rep["battery"]["verdict"], "Aging")
            self.assertEqual(rep["battery"]["health_pct"], 75.0)
            self.assertEqual(rep["battery"]["charge_pct"], 62.0)
            self.assertEqual(rep["battery"]["power_watts"], 14.5)
            self.assertEqual(rep["battery"]["cycle_count"], 410)

            self.assertEqual(rep["thermals"]["verdict"], "Hot")
            self.assertEqual(rep["thermals"]["hottest_c"], 86.5)
            self.assertEqual(rep["thermals"]["sensor_count"], 2)

            self.assertEqual(rep["startup"]["autostart_enabled_count"], 2)
            self.assertEqual(rep["startup"]["autostart_disabled_count"], 2)
            self.assertEqual(rep["startup"]["uptime_human"], "2h 5m")
            self.assertGreaterEqual(len(rep["recommendations"]), 2)

    def test_power_startup_desktop_or_vm_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            empty = Path(td) / "empty"
            empty.mkdir()
            rep = get_power_startup_report(sys_root=empty, home_dir=empty, proc_root=empty)
            self.assertTrue(rep["ok"])
            self.assertEqual(rep["battery"]["verdict"], "Desktop / AC only")
            self.assertEqual(rep["thermals"]["verdict"], "No sensors reported")
            self.assertEqual(rep["startup"]["autostart_enabled_count"], 0)

        # Also run on the real host without crashing
        real_rep = get_power_startup_report()
        self.assertTrue(real_rep["ok"])
        self.assertIn("headline", real_rep)

    def test_parse_page_range(self) -> None:
        self.assertEqual(parse_page_range("1-3", 5), [1, 2, 3])
        self.assertEqual(parse_page_range("2", 5), [2])
        self.assertEqual(parse_page_range("1, 3, 5-6", 6), [1, 3, 5, 6])
        self.assertEqual(parse_page_range("3,1,2-3", 5), [1, 2, 3])
        for bad in ("", "0", "1-7", "4-2", "abc", "1,,2", "1-2-3"):
            with self.assertRaises(ValueError):
                parse_page_range(bad, 6)

    def test_pdf_allowlist_inspect_merge_split_and_undo(self) -> None:
        if not (shutil.which("pdfinfo") and shutil.which("pdfunite") and shutil.which("pdfseparate")):
            self.skipTest("poppler-utils not installed")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sios_home = root / "sios_home"
            user_home = root / "user_home"
            docs = user_home / "Documents"
            sios_home.mkdir()
            docs.mkdir(parents=True)

            pdf_a = _make_minimal_pdf(docs / "alpha.pdf", num_pages=3, title="Alpha Doc")
            pdf_b = _make_minimal_pdf(docs / "beta.pdf", num_pages=3, title="Beta Doc")
            txt_file = docs / "notes.txt"
            txt_file.write_text("not a pdf", encoding="utf-8")
            sym = docs / "link.pdf"
            sym.symlink_to(pdf_a)

            # Allowlist & safety checks
            self.assertFalse(inspect_pdf("/etc/passwd", sios_home=sios_home, home_dir=user_home)["ok"])
            self.assertFalse(inspect_pdf(str(docs / ".." / "etc" / "passwd"), sios_home=sios_home, home_dir=user_home)["ok"])
            self.assertFalse(inspect_pdf(sym, sios_home=sios_home, home_dir=user_home)["ok"])
            self.assertFalse(inspect_pdf(txt_file, sios_home=sios_home, home_dir=user_home)["ok"])

            # Inspect valid PDF
            info = inspect_pdf(pdf_a, sios_home=sios_home, home_dir=user_home)
            self.assertTrue(info["ok"], info)
            self.assertEqual(info["page_count"], 3)
            self.assertEqual(info["title"], "Alpha Doc")

            # Merge 2x3-page PDFs -> 6 pages, single-use token, originals untouched
            orig_a_bytes = pdf_a.read_bytes()
            orig_b_bytes = pdf_b.read_bytes()
            m_prev = preview_merge_pdfs(
                [pdf_a, pdf_b], output_name="alpha.pdf", sios_home=sios_home, home_dir=user_home
            )
            self.assertTrue(m_prev["ok"], m_prev)
            self.assertEqual(m_prev["total_pages"], 6)
            # Must never overwrite alpha.pdf (collision-safe rename!)
            self.assertNotEqual(Path(m_prev["output_path"]).resolve(), pdf_a.resolve())

            tok = m_prev["confirm_token"]
            m_run = execute_merge_pdfs(tok, sios_home=sios_home)
            self.assertTrue(m_run["ok"], m_run)
            self.assertEqual(m_run["page_count"], 6)
            merged_path = Path(m_run["output_path"])
            self.assertTrue(merged_path.is_file())
            self.assertEqual(pdf_a.read_bytes(), orig_a_bytes)
            self.assertEqual(pdf_b.read_bytes(), orig_b_bytes)

            # Single-use token cannot be replayed
            replay = execute_merge_pdfs(tok, sios_home=sios_home)
            self.assertFalse(replay["ok"])

            # Undo moves merged file to SIOS_HOME/trash/pdf-<id>/
            u_res = undo_pdf_action(m_run["undo_id"], sios_home=sios_home)
            self.assertTrue(u_res["ok"], u_res)
            self.assertFalse(merged_path.exists())
            self.assertTrue(Path(u_res["trash_path"]).is_file())
            self.assertTrue(pdf_a.is_file())

            # Split '1,3' -> 2 pages + undo
            s_prev = preview_split_pdf(pdf_a, "1,3", sios_home=sios_home, home_dir=user_home)
            self.assertTrue(s_prev["ok"], s_prev)
            self.assertEqual(s_prev["pages"], [1, 3])
            s_run = execute_split_pdf(s_prev["confirm_token"], sios_home=sios_home)
            self.assertTrue(s_run["ok"], s_run)
            self.assertEqual(s_run["page_count"], 2)
            split_path = Path(s_run["output_path"])
            self.assertTrue(split_path.is_file())

            u2 = undo_pdf_action(s_run["undo_id"], sios_home=sios_home)
            self.assertTrue(u2["ok"], u2)
            self.assertFalse(split_path.exists())
            self.assertTrue(Path(u2["trash_path"]).is_file())

    def test_authenticated_api_endpoints(self) -> None:
        if not (shutil.which("pdfinfo") and shutil.which("pdfunite") and shutil.which("pdfseparate")):
            self.skipTest("poppler-utils not installed")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            base.mkdir()
            pdf1 = _make_minimal_pdf(base / "one.pdf", num_pages=2)
            pdf2 = _make_minimal_pdf(base / "two.pdf", num_pages=2)

            srv = BreathShellServer(base_dir=base, user_root=base)
            host, port = srv.start()
            token = srv.session_token
            try:
                # Unauthenticated rejected
                st_unauth, _ = _http_req(host, port, "GET", "/api/power-startup")
                self.assertIn(st_unauth, (401, 403))
                st_unauth2, _ = _http_req(host, port, "POST", "/api/pdf/inspect", {"pdf_path": str(pdf1)})
                self.assertIn(st_unauth2, (401, 403))

                # Authenticated GET /api/power-startup
                st_p, dp = _http_req(host, port, "GET", "/api/power-startup", token=token)
                self.assertEqual(st_p, 200, dp)
                self.assertTrue(dp["ok"])
                self.assertIn("battery", dp)
                self.assertIn("thermals", dp)
                self.assertIn("startup", dp)

                # Authenticated PDF inspect -> merge -> undo -> split -> undo
                st_i, di = _http_req(host, port, "POST", "/api/pdf/inspect", {"pdf_path": str(pdf1)}, token=token)
                self.assertEqual(st_i, 200, di)
                self.assertEqual(di["page_count"], 2)

                st_mp, dmp = _http_req(
                    host, port, "POST", "/api/pdf/merge/preview", {"source_paths": [str(pdf1), str(pdf2)]}, token=token
                )
                self.assertEqual(st_mp, 200, dmp)
                st_mr, dmr = _http_req(
                    host, port, "POST", "/api/pdf/merge/run", {"confirm_token": dmp["confirm_token"]}, token=token
                )
                self.assertEqual(st_mr, 200, dmr)
                self.assertEqual(dmr["page_count"], 4)

                st_u1, du1 = _http_req(host, port, "POST", "/api/pdf/undo", {}, token=token)
                self.assertEqual(st_u1, 200, du1)

                st_sp, dsp = _http_req(
                    host,
                    port,
                    "POST",
                    "/api/pdf/split/preview",
                    {"source_path": str(pdf1), "page_range": "2"},
                    token=token,
                )
                self.assertEqual(st_sp, 200, dsp)
                st_sr, dsr = _http_req(
                    host, port, "POST", "/api/pdf/split/run", {"confirm_token": dsp["confirm_token"]}, token=token
                )
                self.assertEqual(st_sr, 200, dsr)
                self.assertEqual(dsr["page_count"], 1)

                st_u2, du2 = _http_req(host, port, "POST", "/api/pdf/undo", {}, token=token)
                self.assertEqual(st_u2, 200, du2)
            finally:
                srv.stop()

    def test_cli_power_check_and_pdf_inspect(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            docs = home / "Documents"
            base.mkdir()
            docs.mkdir(parents=True)
            pdf = _make_minimal_pdf(docs / "sample.pdf", num_pages=3)

            env = dict(os.environ)
            env["SIOS_HOME"] = str(base)
            env["HOME"] = str(home)
            env["PYTHONPATH"] = str(REPO_ROOT / "src")

            p1 = subprocess.run(
                [sys.executable, "-m", "sios.cli", "power-check", "--json"],
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(p1.returncode, 0, p1.stderr)
            d1 = json.loads(p1.stdout)
            self.assertTrue(d1["ok"])
            self.assertIn("headline", d1)

            if shutil.which("pdfinfo"):
                p2 = subprocess.run(
                    [sys.executable, "-m", "sios.cli", "pdf", "inspect", str(pdf), "--json"],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                self.assertEqual(p2.returncode, 0, p2.stderr)
                d2 = json.loads(p2.stdout)
                self.assertTrue(d2["ok"])
                self.assertEqual(d2["page_count"], 3)

    def test_chat_router_intents(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "sios_home"
            base.mkdir()

            for q in ("check my battery health", "is my pc overheating", "why does my pc boot slow"):
                r = route_chat_message(q, base_dir=base)
                self.assertIsNotNone(r, f"Unrouted: {q}")
                self.assertEqual(r.intent, "power_startup_check")
                self.assertEqual(r.suggested_tab, "health")
                self.assertFalse(r.data.get("mutated"))

            rm = route_chat_message("merge pdf", base_dir=base)
            self.assertIsNotNone(rm)
            self.assertEqual(rm.intent, "pdf_merge_preview")
            self.assertEqual(rm.suggested_tab, "files")
            self.assertFalse(rm.data.get("mutated"))

            rs = route_chat_message("split pdf", base_dir=base)
            self.assertIsNotNone(rs)
            self.assertEqual(rs.intent, "pdf_split_preview")
            self.assertEqual(rs.suggested_tab, "files")
            self.assertFalse(rs.data.get("mutated"))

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

                tab_count = cdp.eval_js("document.querySelectorAll('.cc-tab[data-cc-tab]').length")
                self.assertEqual(tab_count, 12)

                fetches = cdp.eval_js("window.__fetchLog || []")
                eager = [u for u in fetches if "/api/power-startup" in str(u) or "/api/pdf/" in str(u)]
                self.assertEqual(eager, [], f"Unexpected eager fetches on load: {eager}")

                cdp.eval_js("window.__siosControlCenter.openTab('health')")
                time.sleep(0.8)
                health_ok = cdp.eval_js(
                    "Boolean(document.getElementById('cc-power-startup-card') && document.getElementById('cc-power-startup-refresh-btn'))"
                )
                self.assertTrue(health_ok)

                cdp.eval_js("window.__siosControlCenter.openTab('files')")
                time.sleep(0.6)
                files_ok = cdp.eval_js(
                    "Boolean(document.getElementById('cc-pdf-toolkit-card') && document.getElementById('cc-pdf-inspect-btn'))"
                )
                self.assertTrue(files_ok)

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
            REPO_ROOT / "src/sios/core/power_startup.py",
            REPO_ROOT / "src/sios/core/pdf_toolkit.py",
            REPO_ROOT / "src/sios/ui/power_pdf_api.py",
            REPO_ROOT / "src/sios/cli.py",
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
        marker = js_src.index("Upgrade 46: Battery, Thermal & Startup Advisor")
        self.assertNotIn("innerHTML", js_src[marker:])

        report = verify_protected_core(root=REPO_ROOT)
        self.assertTrue(report["healthy"], f"Manifest unhealthy: {report}")
        self.assertEqual(report.get("mismatches", []), [])
        self.assertEqual(report.get("extras", []), [])
        self.assertEqual(report.get("missing_from_disk", []), [])


if __name__ == "__main__":
    unittest.main()
