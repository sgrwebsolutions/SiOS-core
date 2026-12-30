"""Comprehensive tests for Unified Natural-Language Orchestrator & Complete Rewind Hub (ADR 0121)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from typing import Any

from sios.core.archive_helper import execute_extract_archive, preview_extract_archive
from sios.core.batch_renamer import execute_batch_rename, preview_batch_rename
from sios.core.chat_router import route_chat_message
from sios.core.duplicate_finder import execute_trash_duplicates, preview_trash_duplicates, scan_duplicates
from sios.core.file_converter import execute_conversion, preview_conversion
from sios.core.focus_shield import get_focus_status, start_focus_session
from sios.core.human_orchestrator import (
    MAX_STEPS,
    list_capabilities,
    run_orchestrated_request,
    split_compound_request,
)
from sios.core.pdf_toolkit import execute_merge_pdfs, preview_merge_pdfs
from sios.core.quick_notes import add_note, delete_note, list_notes
from sios.core.rewind_hub import (
    VALID_REWIND_SOURCES,
    execute_rewind_entry,
    list_rewind_timeline,
    preview_rewind_entry,
)
from sios.ui.perf_recovery_api import verify_protected_core
from sios.ui.web_shell import BreathShellServer


def _make_minimal_pdf(path: Path, text: str = "Hello SiOS") -> None:
    """Create a valid minimal 1-page PDF file without external dependencies."""
    stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode("ascii")
    objs = [
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n",
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n",
        b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R >> endobj\n",
        b"4 0 obj << /Length " + str(len(stream)).encode("ascii") + b" >> stream\n" + stream + b"\nendstream endobj\n",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = [0]
    for obj in objs:
        offsets.append(len(out))
        out.extend(obj)
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(offsets)}\n".encode("ascii"))
    out.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(
        f"trailer << /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )
    path.write_bytes(bytes(out))


def _http_json(
    host: str,
    port: int,
    method: str,
    path: str,
    *,
    token: str | None = None,
    body: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers: dict[str, str] = {"Origin": f"http://{host}:{port}"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    if token:
        headers["X-SiOS-Token"] = token
    req = urllib.request.Request(f"http://{host}:{port}{path}", data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            payload = {"raw": raw}
        return exc.code, payload


def _wait_js(cond: str, ret: str, timeout_ms: int = 15000) -> str:
    return (
        f"new Promise((resolve, reject) => {{"
        f"  const deadline = Date.now() + {timeout_ms};"
        f"  (function poll() {{"
        f"    try {{ if ({cond}) return resolve({ret}); }} catch (e) {{}}"
        f"    if (Date.now() > deadline) return reject(new Error('timeout waiting for condition'));"
        f"    setTimeout(poll, 50);"
        f"  }})();"
        f"}})"
    )


class TestHumanOrchestrator(unittest.TestCase):
    def test_list_capabilities_and_splitter_cap(self) -> None:
        caps = list_capabilities()
        self.assertTrue(caps["ok"])
        self.assertGreaterEqual(caps["count"], 18)
        self.assertEqual(caps["max_steps"], MAX_STEPS)
        ids = {c["id"] for c in caps["capabilities"]}
        for required in (
            "os_checkup",
            "power_startup",
            "privacy_receipt",
            "everyday_calc",
            "quick_notes",
            "clipboard_vault",
            "focus_status",
            "duplicate_scan",
            "rewind_timeline",
            "focus_start",
            "storage_cleanup",
            "batch_rename",
        ):
            self.assertIn(required, ids)

        # Compound splitting with safe "and" + ", then "
        clauses = split_compound_request(
            "check my pc health and battery, then tell me what time it is in Tokyo"
        )
        self.assertEqual(len(clauses), 3)

        # Hard cap at 5 steps
        many = split_compound_request(
            "check my pc health; check battery; show my notes; check clipboard; check focus status; show phrasebook; check privacy receipt"
        )
        self.assertEqual(len(many), 5)

    def test_compound_readonly_and_confirmation_gated_execution(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            base.mkdir()
            (home / "Documents").mkdir(parents=True)

            # 3 read-only steps executed
            res = run_orchestrated_request(
                "check my pc health and battery, then tell me what time it is in Tokyo",
                sios_home=base,
                home_dir=home,
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["step_count"], 3)
            self.assertEqual(res["executed_count"], 3)
            self.assertEqual(res["confirmation_needed_count"], 0)
            self.assertFalse(res["mutated"])
            self.assertEqual(
                [s["capability"] for s in res["steps"]],
                ["os_checkup", "power_startup", "everyday_calc"],
            )
            self.assertIn("Tokyo", res["combined_reply"])

            # Compound with a mutating step -> read-only runs, mutating returns needs_confirmation without mutating
            mixed = run_orchestrated_request(
                "show my notes and start focus mode for 25 minutes; also frobnicate the widget",
                sios_home=base,
                home_dir=home,
            )
            self.assertTrue(mixed["ok"])
            self.assertEqual(mixed["executed_count"], 1)
            self.assertEqual(mixed["confirmation_needed_count"], 1)
            self.assertEqual(mixed["unmatched_count"], 1)
            self.assertEqual(mixed["steps"][0]["status"], "executed")
            self.assertEqual(mixed["steps"][1]["status"], "needs_confirmation")
            self.assertEqual(mixed["steps"][2]["status"], "unmatched")
            # Confirm focus was NOT started silently
            self.assertFalse(get_focus_status(sios_home=base)["active"])


class TestCompleteRewindHub(unittest.TestCase):
    def test_expanded_subsystems_timeline_preview_and_execute(self) -> None:
        for src in (
            "file_converter",
            "quick_notes",
            "duplicate_finder",
            "archive_helper",
            "batch_renamer",
            "image_helper",
            "pdf_toolkit",
            "focus_shield",
        ):
            self.assertIn(src, VALID_REWIND_SOURCES)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            docs = home / "Documents"
            base.mkdir()
            docs.mkdir(parents=True)

            # 1. quick_notes: add + soft-delete -> rewind restores note
            n_res = add_note("Buy milk for ProjectAlpha", sios_home=base)
            nid = n_res["note"]["id"]
            delete_note(nid, sios_home=base)
            self.assertEqual(list_notes(sios_home=base)["open_count"], 0)

            # 2. file_converter: convert md -> txt
            md_path = docs / "brief.md"
            md_path.write_text("# Brief\nHello Alex\n", encoding="utf-8")
            cprev = preview_conversion(str(md_path), "txt", base_dir=base, home_dir=home)
            self.assertTrue(cprev["ok"], cprev)
            conv = execute_conversion(cprev["confirm_token"], base_dir=base, home_dir=home)
            self.assertTrue(conv["ok"], conv)
            conv_out = Path(conv["output_path"])
            self.assertTrue(conv_out.exists())

            # 3. batch_renamer: rename files in Documents/rename_dir
            rdir = docs / "rename_dir"
            rdir.mkdir()
            (rdir / "Photo 1.txt").write_text("a", encoding="utf-8")
            (rdir / "Photo 2.txt").write_text("b", encoding="utf-8")
            rprev = preview_batch_rename(str(rdir), rule="prefix", prefix="trip_", sios_home=base, home_dir=home)
            self.assertTrue(rprev["ok"], rprev)
            rrun = execute_batch_rename(rprev["confirm_token"], sios_home=base, home_dir=home)
            self.assertTrue(rrun["ok"], rrun)
            self.assertTrue((rdir / "trip_Photo 1.txt").exists())

            # 4. duplicate_finder: scan + trash duplicate
            ddir = docs / "dupes_dir"
            ddir.mkdir()
            (ddir / "orig.txt").write_text("same-payload-12345", encoding="utf-8")
            (ddir / "copy.txt").write_text("same-payload-12345", encoding="utf-8")
            dscan = scan_duplicates(str(ddir), sios_home=base, home_dir=home)
            self.assertEqual(dscan["duplicate_file_count"], 1)
            dup_path = dscan["groups"][0]["duplicate_paths"][0]
            dprev = preview_trash_duplicates([dup_path], sios_home=base, home_dir=home)
            self.assertTrue(dprev["ok"], dprev)
            drun = execute_trash_duplicates(dprev["confirm_token"], sios_home=base, home_dir=home)
            self.assertTrue(drun["ok"], drun)
            self.assertFalse(Path(dup_path).exists())

            # 5. archive_helper: extract a zip
            zpath = docs / "pack.zip"
            with zipfile.ZipFile(zpath, "w") as zf:
                zf.writestr("hello.txt", "archive-content")
            aprev = preview_extract_archive(str(zpath), sios_home=base, home_dir=home)
            self.assertTrue(aprev["ok"], aprev)
            arun = execute_extract_archive(aprev["confirm_token"], sios_home=base, home_dir=home)
            self.assertTrue(arun["ok"], arun)
            extracted_dir = Path(arun["extracted_dir"])
            self.assertTrue(extracted_dir.exists())

            # 6. pdf_toolkit: merge 2 PDFs
            p1 = docs / "a.pdf"
            p2 = docs / "b.pdf"
            _make_minimal_pdf(p1, "Page One")
            _make_minimal_pdf(p2, "Page Two")
            pprev = preview_merge_pdfs([str(p1), str(p2)], sios_home=base, home_dir=home)
            self.assertTrue(pprev["ok"], pprev)
            prun = execute_merge_pdfs(pprev["confirm_token"], sios_home=base)
            self.assertTrue(prun["ok"], prun)
            merged_pdf = Path(prun["output_path"])
            self.assertTrue(merged_pdf.exists())

            # 7. focus_shield: start active session
            fstart = start_focus_session(minutes=15, label="Deep work", sios_home=base)
            self.assertTrue(fstart["ok"], fstart)
            self.assertTrue(get_focus_status(sios_home=base)["active"])

            # Verify unified timeline lists all 7 newly seeded subsystems
            tl = list_rewind_timeline(limit=50, base_dir=base)
            self.assertTrue(tl["ok"])
            found_sources = {e["source"] for e in tl["entries"] if e["reversible"]}
            expected_sources = {
                "quick_notes",
                "file_converter",
                "batch_renamer",
                "duplicate_finder",
                "archive_helper",
                "pdf_toolkit",
                "focus_shield",
            }
            self.assertTrue(expected_sources.issubset(found_sources), f"Missing: {expected_sources - found_sources}")

            # Rewind each one via two-step preview_rewind_entry + execute_rewind_entry
            for src in expected_sources:
                entry = next(e for e in tl["entries"] if e["source"] == src and e["reversible"])
                prev = preview_rewind_entry(entry["entry_id"], source=src, base_dir=base)
                self.assertTrue(prev["ok"], f"preview failed for {src}: {prev}")
                done = execute_rewind_entry(
                    prev["confirm_token"],
                    base_dir=base,
                    home_dir=home,
                    expected_source=src,
                    expected_entry_id=entry["entry_id"],
                )
                self.assertTrue(done["ok"], f"execute failed for {src}: {done}")

            # Verify real state was restored for every subsystem
            self.assertEqual(list_notes(sios_home=base)["open_count"], 1)
            self.assertFalse(conv_out.exists())
            self.assertTrue((rdir / "Photo 1.txt").exists())
            self.assertTrue(Path(dup_path).exists())
            self.assertFalse(extracted_dir.exists())
            self.assertFalse(merged_pdf.exists())
            self.assertFalse(get_focus_status(sios_home=base)["active"])


class TestOrchestratorApiCliChatAndChrome(unittest.TestCase):
    def test_api_endpoints_and_auth(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            base.mkdir()
            home.mkdir()

            srv = BreathShellServer(base_dir=base, user_root=home)
            host, port = srv.start()
            try:
                # Unauthenticated requests must be rejected (401/403)
                st_unauth, _ = _http_json(host, port, "GET", "/api/orchestrate/capabilities")
                self.assertIn(st_unauth, (401, 403))
                st_post_unauth, _ = _http_json(host, port, "POST", "/api/orchestrate", body={"text": "show my notes"})
                self.assertIn(st_post_unauth, (401, 403))

                # Authenticated GET capabilities
                st_cap, cap_body = _http_json(host, port, "GET", "/api/orchestrate/capabilities", token=srv.session_token)
                self.assertEqual(st_cap, 200)
                self.assertTrue(cap_body["ok"])
                self.assertGreaterEqual(cap_body["count"], 18)

                # Authenticated POST orchestrate
                st_run, run_body = _http_json(
                    host,
                    port,
                    "POST",
                    "/api/orchestrate",
                    token=srv.session_token,
                    body={"text": "15% of 240 and show my notes"},
                )
                self.assertEqual(st_run, 200)
                self.assertTrue(run_body["ok"])
                self.assertEqual(run_body["executed_count"], 2)
                self.assertIn("36", run_body["combined_reply"])
            finally:
                srv.stop()

    def test_cli_chain_and_chat_router(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "sios_home"
            base.mkdir()
            env = dict(os.environ)
            env["SIOS_HOME"] = str(base)
            env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")

            # CLI --capabilities --json
            p1 = subprocess.run(
                [sys.executable, "-m", "sios.cli", "chain", "--capabilities", "--json"],
                capture_output=True,
                text=True,
                env=env,
                timeout=20,
                check=False,
            )
            self.assertEqual(p1.returncode, 0, p1.stderr)
            d1 = json.loads(p1.stdout)
            self.assertTrue(d1["ok"])
            self.assertGreaterEqual(d1["count"], 18)

            # CLI compound execution --json
            p2 = subprocess.run(
                [sys.executable, "-m", "sios.cli", "chain", "15% of 240 and show my notes", "--json"],
                capture_output=True,
                text=True,
                env=env,
                timeout=20,
                check=False,
            )
            self.assertEqual(p2.returncode, 0, p2.stderr)
            d2 = json.loads(p2.stdout)
            self.assertTrue(d2["ok"])
            self.assertEqual(d2["executed_count"], 2)
            self.assertIn("36", d2["combined_reply"])

            # Chat router compound routing
            r = route_chat_message(
                "check my battery and show my notes",
                base_dir=base,
            )
            self.assertTrue(r.handled)
            self.assertEqual(r.intent, "compound_orchestrator")
            self.assertFalse(r.data["mutated"])
            self.assertEqual(r.data["orchestration"]["executed_count"], 2)

            # Protected core manifest healthy
            manifest = verify_protected_core()
            self.assertTrue(manifest["healthy"], manifest)

    def test_headless_chrome_expanded_rewind_hub_ui(self) -> None:
        from tests.test_hybrid_mode_and_live_setup import _FETCH_LOG, _find_chrome, _open_cdp_session

        chrome = _find_chrome()
        if not chrome:
            self.skipTest("Headless Chrome not installed")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            base.mkdir()
            home.mkdir()

            # Seed expanded rewind entries (Quick Notes deleted + Focus Shield active)
            n = add_note("ProjectAlpha milestone checklist", sios_home=base)
            delete_note(n["note"]["id"], sios_home=base)
            start_focus_session(minutes=20, label="Reading", sios_home=base)

            srv = BreathShellServer(base_dir=base, user_root=home)
            host, port = srv.start()
            proc, cdp = _open_cdp_session(chrome, root / "chrome_profile")
            try:
                cdp.call(
                    "Page.addScriptToEvaluateOnNewDocument",
                    {
                        "source": _FETCH_LOG
                        + ";window.__pageErrs=[];window.addEventListener('error',e=>window.__pageErrs.push(String(e.message||e)));window.addEventListener('unhandledrejection',e=>window.__pageErrs.push(String(e.reason||e)));"
                    },
                )
                cdp.call(
                    "Emulation.setDeviceMetricsOverride",
                    {"width": 1280, "height": 800, "deviceScaleFactor": 1, "mobile": False},
                )
                cdp.call("Page.navigate", {"url": srv.launch_url()})
                ready = cdp.eval_js(
                    _wait_js('document.readyState === "complete" && window.__siosControlCenter', "true")
                )
                self.assertTrue(ready)
                time.sleep(0.35)

                # 12 tabs unchanged, 0 eager fetches on initial load
                init = cdp.eval_js(
                    '(() => ({fetches: (window.__ccFetchLog || []).slice(), tabs: document.querySelectorAll(".cc-tab").length}))()'
                )
                self.assertEqual(init["tabs"], 12)
                eager = [u for u in init["fetches"] if "/api/rewind/timeline" in u or "/api/orchestrate" in u]
                self.assertEqual(eager, [], f"Eager fetches detected: {eager}")

                # Open Rewind & Focus tab -> expanded subsystem entries render cleanly
                cdp.eval_js('window.__siosControlCenter.openTab("rewind")')
                tl_txt = cdp.eval_js(
                    _wait_js(
                        'document.getElementById("cc-rh-timeline-list").textContent.includes("Quick Notes") && document.getElementById("cc-rh-timeline-list").textContent.includes("Focus Shield")',
                        'document.getElementById("cc-rh-timeline-list").textContent',
                    )
                )
                self.assertIn("Quick Notes", tl_txt)
                self.assertIn("Focus Shield", tl_txt)
                self.assertEqual(cdp.eval_js("window.__pageErrs || []"), [])
            finally:
                cdp.close()
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except Exception:
                    proc.kill()
                    proc.wait(timeout=10)
                srv.stop()


if __name__ == "__main__":
    unittest.main()
