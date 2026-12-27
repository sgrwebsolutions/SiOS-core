"""Comprehensive tests for Upgrade 40: Unified Plain-English OS Checkup (ADR 0114)."""

from __future__ import annotations

import ast
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path

from sios.core.chat_router import route_chat_message
from sios.core.offline_catchup import queue_catchup_item
from sios.core.os_checkup import run_os_checkup
from sios.ui.perf_recovery_api import verify_protected_core
from sios.ui.web_shell import BreathShellServer

REPO_ROOT = Path(__file__).resolve().parents[1]


def _http_get_json(url: str, headers: dict[str, str] | None = None) -> tuple[int, dict]:
    req = urllib.request.Request(url, headers=headers or {}, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        try:
            payload = json.loads(body)
        except Exception:
            payload = {"raw": body}
        return exc.code, payload


def _wait_js(cond: str, expr: str, timeout_ms: int = 8000) -> str:
    return (
        f"new Promise((resolve, reject) => {{"
        f"  const deadline = Date.now() + {timeout_ms};"
        f"  const tick = () => {{"
        f"    try {{ if ({cond}) return resolve({expr}); }} catch (e) {{}}"
        f"    if (Date.now() > deadline) return reject(new Error('timeout waiting for ' + {json.dumps(cond)}));"
        f"    setTimeout(tick, 40);"
        f"  }};"
        f"  tick();"
        f"}})"
    )


class TestUnifiedOsCheckup(unittest.TestCase):
    def test_run_os_checkup_pillars_and_schema(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            base.mkdir()
            home.mkdir()

            res = run_os_checkup(base_dir=base, home_dir=home, repo_root=REPO_ROOT)
            self.assertTrue(res["ok"])
            self.assertTrue(res["read_only"])
            self.assertIn(res["grade"], ("all_good", "needs_attention"))
            self.assertTrue(res["grade_label"])
            self.assertTrue(res["headline"])
            self.assertEqual(len(res["pillars"]), 4)
            ids = [p["id"] for p in res["pillars"]]
            self.assertEqual(
                ids,
                ["core_integrity", "privacy_posture", "speed_hardware", "everyday_readiness"],
            )
            for p in res["pillars"]:
                self.assertIn(p["status"], ("PASS", "WARN"))
                self.assertTrue(p["label"])
                self.assertTrue(p["summary"])
                self.assertIsInstance(p["details"], dict)
            self.assertIsInstance(res["recommendations"], list)
            self.assertGreaterEqual(len(res["recommendations"]), 1)
            self.assertLessEqual(len(res["recommendations"]), 3)
            # Core integrity must pass on repo root
            core_p = res["pillars"][0]
            self.assertEqual(core_p["status"], "PASS")
            self.assertTrue(core_p["details"]["healthy"])
            self.assertEqual(core_p["details"]["mismatches_count"], 0)
            # Privacy posture must report 0 telemetry and loopback bind
            priv_p = res["pillars"][1]
            self.assertEqual(priv_p["details"]["telemetry_bytes_sent"], 0)
            self.assertTrue(priv_p["details"]["loopback_only"])

    def test_run_os_checkup_flags_pending_catchup_as_needs_attention(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            base.mkdir()
            home.mkdir()

            queue_catchup_item(
                "Review ProjectAlpha notes",
                kind="saved_reminder",
                base_dir=base,
            )
            res = run_os_checkup(base_dir=base, home_dir=home, repo_root=REPO_ROOT)
            self.assertEqual(res["grade"], "needs_attention")
            self.assertEqual(res["grade_label"], "Needs Attention")
            ready_p = next(p for p in res["pillars"] if p["id"] == "everyday_readiness")
            self.assertEqual(ready_p["status"], "WARN")
            self.assertGreaterEqual(ready_p["details"]["pending_catchup_count"], 1)
            self.assertTrue(any("catch-up" in r.lower() for r in res["recommendations"]))

    def test_api_checkup_auth_and_payload(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            base.mkdir()
            home.mkdir()

            srv = BreathShellServer(base_dir=base, user_root=home)
            host, port = srv.start()
            url = f"http://{host}:{port}/api/checkup"
            try:
                # Missing token -> 403
                st_no, body_no = _http_get_json(url)
                self.assertEqual(st_no, 403)
                self.assertFalse(body_no.get("ok"))

                # Wrong token -> 403
                st_bad, body_bad = _http_get_json(url, {"X-SiOS-Token": "wrong-token"})
                self.assertEqual(st_bad, 403)
                self.assertFalse(body_bad.get("ok"))

                # Valid token -> 200
                st_ok, body_ok = _http_get_json(url, {"X-SiOS-Token": srv.session_token})
                self.assertEqual(st_ok, 200)
                self.assertTrue(body_ok["ok"])
                self.assertTrue(body_ok["read_only"])
                self.assertEqual(len(body_ok["pillars"]), 4)
                self.assertIn("headline", body_ok)
                self.assertIn("recommendations", body_ok)
            finally:
                srv.stop()

    def test_cli_checkup_human_and_json_and_lazy_import(self) -> None:
        from sios.cli import main as cli_main

        with tempfile.TemporaryDirectory() as td:
            old_home = os.environ.get("SIOS_HOME")
            os.environ["SIOS_HOME"] = td
            try:
                buf_txt = io.StringIO()
                with redirect_stdout(buf_txt):
                    rc_txt = cli_main(["checkup"])
                self.assertEqual(rc_txt, 0)
                out_txt = buf_txt.getvalue()
                self.assertIn("SiOS OS Checkup:", out_txt)
                self.assertIn("Core Integrity", out_txt)
                self.assertIn("Privacy Posture", out_txt)

                buf_json = io.StringIO()
                with redirect_stdout(buf_json):
                    rc_json = cli_main(["checkup", "--json"])
                self.assertEqual(rc_json, 0)
                parsed = json.loads(buf_json.getvalue())
                self.assertTrue(parsed["ok"])
                self.assertTrue(parsed["read_only"])
                self.assertEqual(len(parsed["pillars"]), 4)
            finally:
                if old_home is None:
                    os.environ.pop("SIOS_HOME", None)
                else:
                    os.environ["SIOS_HOME"] = old_home

        # Verify os_checkup is not eagerly imported when importing sios.cli
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys, sios.cli; print('sios.core.os_checkup' in sys.modules)",
            ],
            capture_output=True,
            text=True,
            check=True,
            cwd=str(REPO_ROOT),
        )
        self.assertEqual(proc.stdout.strip(), "False")

    def test_chat_router_checkup_intents(self) -> None:
        phrases = (
            "run an os checkup",
            "how is my pc doing",
            "system checkup",
            "check my pc health",
        )
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            for phrase in phrases:
                res = route_chat_message(phrase, base_dir=base)
                self.assertIsNotNone(res, f"Expected route for {phrase!r}")
                assert res is not None
                self.assertEqual(res.intent, "os_checkup", f"Wrong intent for {phrase!r}")
                self.assertEqual(res.suggested_tab, "health")
                self.assertTrue(res.data["read_only"])
                self.assertFalse(res.data["mutated"])
                self.assertIn("OS Checkup", res.reply)
                self.assertEqual(len(res.data["checkup"]["pillars"]), 4)

    def test_headless_chrome_lazy_checkup_card_and_dom_safety(self) -> None:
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
                        + ";window.__pageErrs=[];window.addEventListener('error',e=>window.__pageErrs.push(String(e.message||e)));window.addEventListener('unhandledrejection',e=>window.__pageErrs.push(String(e.reason||e)));"
                    },
                )
                cdp.call(
                    "Emulation.setDeviceMetricsOverride",
                    {"width": 1280, "height": 800, "deviceScaleFactor": 1, "mobile": False},
                )
                cdp.call("Page.navigate", {"url": f"http://{host}:{port}/"})
                ready = cdp.eval_js(
                    _wait_js('document.readyState === "complete" && window.__siosControlCenter', "true")
                )
                self.assertTrue(ready)
                time.sleep(0.35)

                init = cdp.eval_js(
                    '(() => ({tabs: document.querySelectorAll(".cc-tab").length, fetches: (window.__ccFetchLog || []).slice()}))()'
                )
                self.assertEqual(init["tabs"], 12)
                eager_checkup = [u for u in init["fetches"] if "/api/checkup" in u]
                self.assertEqual(eager_checkup, [], f"Unexpected eager /api/checkup fetches: {eager_checkup}")

                # Open Health & Activity tab -> triggers lazy checkup load
                cdp.eval_js('window.__siosControlCenter.openTab("health")')
                rendered = cdp.eval_js(
                    _wait_js(
                        '(document.getElementById("cc-checkup-result-box").textContent || "").includes("Core Integrity")',
                        '({pill: document.getElementById("cc-checkup-grade-pill").textContent, text: document.getElementById("cc-checkup-result-box").textContent})',
                    )
                )
                self.assertIn(rendered["pill"], ("All Good", "Needs Attention"))
                self.assertIn("Core Integrity", rendered["text"])
                self.assertIn("Privacy Posture", rendered["text"])
                self.assertIn("Speed & Hardware", rendered["text"])
                self.assertIn("Everyday Readiness", rendered["text"])

                # Explicitly click Run Checkup button
                cdp.eval_js('document.getElementById("cc-checkup-run-btn").click()')
                status_txt = cdp.eval_js(
                    _wait_js(
                        '(document.getElementById("cc-checkup-status").textContent || "").includes("Checkup complete")',
                        'document.getElementById("cc-checkup-status").textContent',
                    )
                )
                self.assertIn("Checkup complete", status_txt)

                errs = cdp.eval_js('(window.__pageErrs || []).slice()')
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

    def test_ast_python310_compat_function_length_and_manifest_integrity(self) -> None:
        targets = (
            REPO_ROOT / "src/sios/core/os_checkup.py",
            REPO_ROOT / "src/sios/ui/checkup_api.py",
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

        # Ensure zero innerHTML in control_center.js checkup block
        js_src = (REPO_ROOT / "src/sios/ui/web/control_center.js").read_text(encoding="utf-8")
        marker = js_src.index("Upgrade 40: Unified Plain-English OS Checkup")
        self.assertNotIn("innerHTML", js_src[marker:])

        # Protected core manifest must be healthy with 0 mismatches and 0 extras
        report = verify_protected_core(root=REPO_ROOT)
        self.assertTrue(report["healthy"], f"Manifest unhealthy: {report}")
        self.assertEqual(report.get("mismatches", []), [])
        self.assertEqual(report.get("extras", []), [])
        self.assertEqual(report.get("missing_from_disk", []), [])


if __name__ == "__main__":
    unittest.main()
