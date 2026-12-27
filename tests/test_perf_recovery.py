"""Weak-PC Performance Diet & Safe Recovery / Protected Core in Breath Evolved (ADR 0097)."""

from __future__ import annotations

import ast
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from sios.core.chat_router import route_chat_message
from sios.ui.approval_dialog import StaticApprovalVerifier
from sios.ui.web_shell import BreathShellServer
from tests.test_breath_live_panels import _find_chrome, _open_cdp_session
from tests.test_helper_recipes import _request, _token

VIEWPORTS = (("desktop", 1280, 800), ("tablet", 900, 700), ("mobile", 390, 844))
ROOT = Path(__file__).resolve().parents[1]

FAKE_TOKEN = "ghp_FAKEFAKEFAKEFAKEFAKEFAKE1234"
FAKE_HOME = "/home/alexfake/private/notes.txt"
FAKE_IP = "10.23.45.67"
FAKE_SECRET = "password=Sup3rSecretValue"

_FETCH_LOG = """
(() => {
  window.__ccFetchLog = [];
  const orig = window.fetch;
  window.fetch = function (input) {
    try { window.__ccFetchLog.push(typeof input === "string" ? input : (input && input.url) || String(input)); } catch (_e) {}
    return orig.apply(this, arguments);
  };
})();
"""

_OVERFLOW = "overflow: document.documentElement.scrollWidth - window.innerWidth"


def _wait_js(cond: str, extra: str, timeout_ms: int = 20000) -> str:
    return f"""
new Promise((resolve) => {{
  const start = Date.now();
  const tick = () => {{
    let ok = false;
    try {{ ok = Boolean({cond}); }} catch (_e) {{ ok = false; }}
    if (ok || Date.now() - start > {timeout_ms}) {{
      setTimeout(() => resolve({extra}), 250);
      return;
    }}
    setTimeout(tick, 80);
  }};
  tick();
}})
"""


def _seed_checkpoint(base: Path, snap_id: str = "20260101T000000Z") -> Path:
    snap = base / "snapshots" / snap_id
    snap.mkdir(parents=True, exist_ok=True)
    (snap / "manifest.json").write_text(json.dumps({"id": snap_id, "files": []}), encoding="utf-8")
    (base / "snapshots" / "LATEST").write_text(snap_id + "\n", encoding="utf-8")
    return snap


class _ServerCase(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp = Path(self._td.name)
        self.base = self.tmp / "sios_home"
        self.base.mkdir()
        self._prev_home = os.environ.get("SIOS_HOME")
        self.srv = BreathShellServer(base_dir=self.base, approval_verifier=StaticApprovalVerifier(approved=True))
        self.host, self.port = self.srv.start()

    def tearDown(self) -> None:
        self.srv.stop()
        self._td.cleanup()

    def req(self, method: str, path: str, body: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
        return _request(self.host, self.port, method, path, body)


class TestPerfLiveAndDiagnostics(_ServerCase):
    def test_perf_live_tier_and_budgets(self) -> None:
        st, d = self.req("GET", "/api/perf/live")
        self.assertEqual(st, 200, d)
        self.assertTrue(d["read_only"])
        self.assertIn(d["tier"], ("floor", "mid", "strong"))
        self.assertIn(d["tier_label"], ("Floor", "Mid", "Strong"))
        for key in ("max_cli_import_ms", "max_first_reply_ms", "max_idle_sios_pss_mb"):
            self.assertIn(key, d["budgets"])
        for key in ("animations", "worker_concurrency", "ram_ceiling_mb", "model_tier_guidance"):
            self.assertIn(key, d["diet"])
        self.assertGreaterEqual(d["diet"]["worker_concurrency"], 1)
        self.assertIsInstance(d["rss_mb"], (int, float))
        self.assertTrue(d["process"]["python_version"])
        self.assertTrue(d["process"]["os"])
        self.assertEqual(os.environ.get("SIOS_HOME"), self._prev_home)

    def test_tier_mapping_floor_mid_strong(self) -> None:
        from sios.ui import perf_recovery_api as api

        cases = ((2.0, 2, "floor", "Floor"), (4.0, 4, "mid", "Mid"), (16.0, 8, "strong", "Strong"))
        for ram, cores, tier, label in cases:
            hw = {"ram_gb": ram, "ram_available_gb": 1.0, "cores": cores, "is_hdd": False,
                  "has_gpu": False, "ram_detected": True}
            with mock.patch.object(api, "detect_live_hardware", return_value=hw):
                snap = api.perf_live_snapshot()
            self.assertEqual(snap["tier"], tier)
            self.assertEqual(snap["tier_label"], label)

    def test_diagnostics_scrub_injected_secrets(self) -> None:
        from sios.ui import perf_recovery_api as api

        injected = f"{FAKE_TOKEN} {FAKE_HOME} {FAKE_IP} {FAKE_SECRET}"
        with mock.patch("platform.node", return_value="host-" + FAKE_TOKEN), \
                mock.patch("platform.platform", return_value="Linux " + injected), \
                mock.patch.object(Path, "home", return_value=Path("/home/alexfake")):
            st, d = self.req("POST", "/api/perf/diagnostics", {"context": injected})
        self.assertEqual(st, 200, d)
        blob = json.dumps(d)
        for leak in (FAKE_TOKEN, "alexfake", FAKE_IP, "Sup3rSecretValue", "/home/"):
            self.assertNotIn(leak, blob, leak)
        self.assertTrue(d["privacy_scrubbed"])
        self.assertTrue(d["read_only"])
        for key in ("tier", "budgets", "rss_mb", "protected_core_ok", "snapshots_count", "watchdog_status"):
            self.assertIn(key, d)
        self.assertIn(d["tier"], ("floor", "mid", "strong"))
        self.assertIsInstance(d["protected_core_ok"], bool)
        direct = api.diagnostics_bundle(self.base, {"leak": injected})
        blob2 = json.dumps(direct)
        for leak in (FAKE_TOKEN, "alexfake", FAKE_IP, "Sup3rSecretValue"):
            self.assertNotIn(leak, blob2, leak)


class TestRecoveryLiveAndVerify(_ServerCase):
    def test_recovery_live_lists_core_and_checkpoints(self) -> None:
        st, d = self.req("GET", "/api/recovery/live")
        self.assertEqual(st, 200, d)
        self.assertTrue(d["read_only"])
        self.assertTrue(d["protected_core_healthy"])
        self.assertEqual(d["paths_ok"], d["paths_total"])
        self.assertGreaterEqual(d["paths_total"], 5)
        self.assertIn("src/sios/core", [p["path"] for p in d["paths"]])
        self.assertEqual(d["snapshots_count"], 0)
        self.assertFalse(d["rollback_ready"])
        self.assertTrue(d["recovery_ready"])
        self.assertEqual(d["rollback_confirmation"]["action"], "recovery.rollback")
        _seed_checkpoint(self.base)
        st, d = self.req("GET", "/api/recovery/live")
        self.assertEqual(d["snapshots_count"], 1)
        self.assertTrue(d["rollback_ready"])
        self.assertEqual(d["latest_snapshot"], "20260101T000000Z")

    def test_verify_reports_ok_missing_and_unreadable(self) -> None:
        from sios.ui import perf_recovery_api as api

        st, d = self.req("POST", "/api/recovery/verify", {})
        self.assertEqual(st, 200, d)
        self.assertTrue(d["healthy"])
        self.assertTrue(all(p["status"] == "ok" for p in d["paths"]))
        self.assertTrue(all(e["status"] == "ok" for e in d["entrypoints"]))

        fake_root = self.tmp / "fake_root"
        (fake_root / "src" / "sios").mkdir(parents=True)
        with mock.patch("sios.paths.project_root", return_value=fake_root):
            missing = api.verify_protected_core()
        self.assertFalse(missing["healthy"])
        self.assertEqual(missing["paths_missing"], missing["paths_total"])
        self.assertTrue(all(p["status"] == "missing" for p in missing["paths"]))

        target = self.tmp / "locked.txt"
        target.write_text("x", encoding="utf-8")
        target.chmod(0)
        try:
            if os.access(target, os.R_OK) and os.geteuid() == 0:
                self.assertEqual(api._path_status(self.tmp / "does-not-exist"), "missing")
            else:
                self.assertEqual(api._path_status(target), "unreadable")
        finally:
            target.chmod(0o644)
        self.assertEqual(api._path_status(target), "ok")


class TestRecoveryRollbackConfirmation(_ServerCase):
    def test_rollback_two_step_fail_closed(self) -> None:
        st, d = self.req("POST", "/api/recovery/rollback", {})
        self.assertEqual(st, 409, d)
        self.assertTrue(d["requires_confirm"])
        self.assertEqual(d["challenge"]["action"], "recovery.rollback")
        self.assertEqual(d["challenge"]["target"], "last_change")
        self.assertTrue(d["challenge"]["challenge_id"])

        calls: list[str] = []

        def fake_recover() -> str:
            calls.append("recover")
            return "SiOS recovered the previous version. You can keep talking to me."

        with mock.patch("sios.core.recovery.recover", side_effect=fake_recover):
            for tok in ("bogus", _token(self.host, self.port, "recipe.remove", "last_change"),
                        _token(self.host, self.port, "recovery.rollback", "other_target")):
                st, d = self.req("POST", "/api/recovery/rollback", {"confirm_token": tok})
                self.assertEqual(st, 403, d)
            self.assertEqual(calls, [])
            tok = _token(self.host, self.port, "recovery.rollback", "last_change")
            st, d = self.req("POST", "/api/recovery/rollback", {"confirm_token": tok})
            self.assertEqual(st, 200, d)
            self.assertTrue(d["restored"])
            self.assertIn("recovered", d["message"])
            self.assertEqual(calls, ["recover"])
            st, d = self.req("POST", "/api/recovery/rollback", {"confirm_token": tok})
            self.assertEqual(st, 403, d)
            self.assertEqual(calls, ["recover"])
        journal = (self.base / "journal.jsonl").read_text(encoding="utf-8")
        self.assertIn("recovery_rollback", journal)

    def test_rollback_nothing_to_roll_back_is_graceful(self) -> None:
        tok = _token(self.host, self.port, "recovery.rollback", "last_change")
        st, d = self.req("POST", "/api/recovery/rollback", {"confirm_token": tok})
        self.assertEqual(st, 200, d)
        self.assertFalse(d["restored"])
        self.assertTrue(d["nothing_to_roll_back"])
        self.assertIn("Nothing to roll back", d["message"])

    def test_rollback_failure_does_not_crash(self) -> None:
        tok = _token(self.host, self.port, "recovery.rollback", "last_change")
        with mock.patch("sios.core.recovery.recover", side_effect=RuntimeError("boom")):
            st, d = self.req("POST", "/api/recovery/rollback", {"confirm_token": tok})
        self.assertEqual(st, 500, d)
        self.assertEqual(d["error"], "rollback_failed")
        st, _d = self.req("GET", "/api/recovery/live")
        self.assertEqual(st, 200)


class TestPerfRecoveryChat(unittest.TestCase):
    def test_read_only_intents_and_manual_mode_passthrough(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            for q in ("performance tier", "hardware diet", "weak pc diet", "diagnostic report", "system diagnostics"):
                r = route_chat_message(q, base_dir=base)
                self.assertTrue(r.handled, q)
                self.assertEqual(r.intent, "performance_diet_status", q)
                self.assertEqual(r.suggested_tab, "health", q)
                self.assertTrue(r.data["read_only"])
                self.assertFalse(r.data["mutated"])
            for q in ("recovery status", "safe mode", "protected files", "protected core", "can sios recover"):
                r = route_chat_message(q, base_dir=base)
                self.assertTrue(r.handled, q)
                self.assertEqual(r.intent, "safe_recovery_status", q)
                self.assertEqual(r.suggested_tab, "health", q)
                self.assertIn("Nothing was rolled back", r.reply)
            self.assertFalse(route_chat_message("I wanna use the pc manually", base_dir=base).handled)
            self.assertEqual(route_chat_message("rollback", base_dir=base).intent, "self_improve_rollback_preview")

            srv = BreathShellServer(base_dir=base, approval_verifier=StaticApprovalVerifier(approved=True))
            host, port = srv.start()
            try:
                _st, d = _request(host, port, "POST", "/api/chat", {"text": "I wanna use the pc manually"})
                self.assertEqual(d["action"], "switch_manual", d)
                _st, d = _request(host, port, "POST", "/api/chat", {"text": "performance tier"})
                self.assertEqual(d.get("suggested_tab"), "health", d)
                _st, d = _request(host, port, "POST", "/api/chat", {"text": "protected core"})
                self.assertEqual(d.get("suggested_tab"), "health", d)
            finally:
                srv.stop()
        html = (ROOT / "src/sios/ui/web/index.html").read_text(encoding="utf-8")
        self.assertIn('"health": ["health", "Health & Activity"]', html)


class TestPerfRecoveryHygiene(unittest.TestCase):
    def test_python310_lengths_and_privacy(self) -> None:
        files = ("src/sios/ui/perf_recovery_api.py", "src/sios/ui/web_shell.py", "src/sios/core/chat_router.py",
                 "tests/test_perf_recovery.py")
        for rel in files:
            tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"), feature_version=(3, 10))
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    self.assertLessEqual(node.end_lineno - node.lineno + 1, 250, f"{rel}:{node.name}")
        js = (ROOT / "src/sios/ui/web/control_center.js").read_text(encoding="utf-8")
        self.assertNotIn("innerHTML", js)
        html = (ROOT / "src/sios/ui/web/index.html").read_text(encoding="utf-8")
        self.assertEqual(html.count('class="cc-tab'), 13)
        self.assertIn('id="cc-perf-diet-card"', html)
        self.assertIn('id="cc-safe-recovery-card"', html)


class TestPerfRecoveryChrome(unittest.TestCase):
    def test_health_cards_across_viewports(self) -> None:
        chrome = _find_chrome()
        if not chrome:
            self.skipTest("Headless Chrome not installed")
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            base = Path(td) / "sios_home"
            base.mkdir()
            srv = BreathShellServer(base_dir=base, approval_verifier=StaticApprovalVerifier(approved=True))
            host, port = srv.start()
            proc, cdp = _open_cdp_session(chrome, Path(td) / "chrome_profile")
            checked = 0
            calls: list[str] = []

            def fake_recover() -> str:
                calls.append("recover")
                return "SiOS recovered the previous version. You can keep talking to me."

            try:
                cdp.call("Page.addScriptToEvaluateOnNewDocument", {"source": _FETCH_LOG})
                for label, width, height in VIEWPORTS:
                    cdp.console_errors.clear()
                    cdp.page_errors.clear()
                    cdp.call("Emulation.setDeviceMetricsOverride",
                             {"width": width, "height": height, "deviceScaleFactor": 1, "mobile": width < 600})
                    cdp.call("Page.navigate", {"url": srv.launch_url()})
                    ready = cdp.eval_js(_wait_js('document.readyState === "complete" && window.__siosControlCenter', "true"))
                    self.assertTrue(ready, f"{label}: shell did not load")
                    time.sleep(0.5)
                    initial = cdp.eval_js(
                        '(() => ({hidden: Boolean(document.getElementById("control-center-drawer").hidden),'
                        ' fetches: (window.__ccFetchLog || []).slice(), ' + _OVERFLOW + '}))()'
                    )
                    self.assertTrue(initial["hidden"], f"{label}: drawer must be closed on load")
                    eager = [u for u in initial["fetches"] if "/api/" in u and "/api/status" not in u]
                    eager = [u for u in eager if any(k in u for k in (
                        "/api/perf/", "/api/recovery/", "/api/watchdog", "/api/comfort", "/api/activity",
                        "/api/helper/", "/api/recipes/", "/api/journal/", "/api/apps"))]
                    self.assertEqual(eager, [], f"{label}: eager Control Center fetches {eager}")
                    self.assertFalse(any("/api/perf/" in u or "/api/recovery/" in u for u in initial["fetches"]),
                                     f"{label}: {initial}")
                    self.assertLessEqual(initial["overflow"], 1, f"{label}: overflow on load")

                    cdp.eval_js("window.__siosControlCenter.openTab('health')")
                    hv = cdp.eval_js(_wait_js(
                        '["Floor","Mid","Strong"].indexOf((document.getElementById("cc-perf-tier-badge") || {}).textContent) >= 0'
                        ' && (document.getElementById("cc-recovery-health-badge") || {}).textContent.indexOf("Protected core") === 0',
                        '(() => ({perf: Boolean(document.getElementById("cc-perf-diet-card")),'
                        ' rec: Boolean(document.getElementById("cc-safe-recovery-card")),'
                        ' tier: document.getElementById("cc-perf-tier-badge").textContent,'
                        ' workers: document.getElementById("cc-perf-workers-pill").textContent,'
                        ' content: document.getElementById("cc-perf-diet-content").textContent,'
                        ' health: document.getElementById("cc-recovery-health-badge").textContent,'
                        ' paths: document.getElementById("cc-recovery-paths-pill").textContent,'
                        ' fetches: (window.__ccFetchLog || []).slice(), ' + _OVERFLOW + '}))()'
                    ))
                    self.assertTrue(hv["perf"] and hv["rec"], f"{label}: cards missing {hv}")
                    self.assertIn(hv["tier"], ("Floor", "Mid", "Strong"), f"{label}: {hv}")
                    self.assertIn("Workers:", hv["workers"])
                    self.assertIn("Live process RSS", hv["content"], f"{label}: {hv}")
                    self.assertEqual(hv["health"], "Protected core healthy", f"{label}: {hv}")
                    self.assertIn("Protected paths: 11/11", hv["paths"], f"{label}: {hv}")
                    self.assertTrue(any("/api/perf/live" in u for u in hv["fetches"]), f"{label}: {hv}")
                    self.assertTrue(any("/api/recovery/live" in u for u in hv["fetches"]), f"{label}: {hv}")
                    self.assertLessEqual(hv["overflow"], 1, f"{label}: overflow in health {hv}")

                    cdp.eval_js('document.getElementById("cc-perf-diagnostics-btn").click()')
                    dg = cdp.eval_js(_wait_js(
                        '!document.getElementById("cc-perf-diagnostics-output").hidden',
                        '(() => ({text: document.getElementById("cc-perf-diagnostics-output").textContent,'
                        ' status: document.getElementById("cc-perf-diagnostics-status").textContent}))()'
                    ))
                    self.assertIn('"privacy_scrubbed": true', dg["text"], f"{label}: {dg}")
                    self.assertIn("Scrubbed diagnostics ready", dg["status"], f"{label}: {dg}")

                    cdp.eval_js('document.getElementById("cc-recovery-verify-btn").click()')
                    vf = cdp.eval_js(_wait_js(
                        'document.querySelector("#cc-recovery-verify-result .cc-recovery-verify")',
                        '(() => ({text: document.getElementById("cc-recovery-verify-result").textContent,'
                        ' items: document.querySelectorAll("#cc-recovery-verify-result li").length,'
                        ' status: document.getElementById("cc-recovery-status").textContent}))()'
                    ))
                    self.assertIn("Integrity check: healthy", vf["text"], f"{label}: {vf}")
                    self.assertEqual(vf["items"], 11, f"{label}: {vf}")
                    self.assertIn("verified", vf["status"], f"{label}: {vf}")

                    # Rollback: cancel first, then approve. recover() is mocked so nothing is restored.
                    with mock.patch("sios.core.recovery.recover", side_effect=fake_recover):
                        cdp.eval_js('document.getElementById("cc-recovery-rollback-btn").click()')
                        cdp.eval_js(_wait_js(
                            'document.getElementById("cc-confirm-modal") && !document.getElementById("cc-confirm-modal").hidden',
                            "true",
                        ))
                        modal = cdp.eval_js(
                            '(() => ({open: !document.getElementById("cc-confirm-modal").hidden,'
                            ' badge: document.getElementById("cc-confirm-action-badge").textContent,'
                            ' target: document.getElementById("cc-confirm-target").textContent}))()'
                        )
                        self.assertTrue(modal["open"], f"{label}: modal {modal}")
                        self.assertIn("recovery.rollback", modal["badge"] + modal["target"], f"{label}: {modal}")
                        cdp.eval_js('document.getElementById("cc-confirm-cancel-btn").click()')
                        cc = cdp.eval_js(_wait_js(
                            'document.getElementById("cc-recovery-status").textContent.indexOf("cancelled") >= 0',
                            '(() => ({status: document.getElementById("cc-recovery-status").textContent}))()'
                        ))
                        self.assertIn("cancelled", cc["status"], f"{label}: {cc}")
                        self.assertEqual(len(calls), checked, f"{label}: cancel must not roll back")

                        cdp.eval_js('document.getElementById("cc-recovery-rollback-btn").click()')
                        cdp.eval_js(_wait_js(
                            'document.getElementById("cc-confirm-modal") && !document.getElementById("cc-confirm-modal").hidden',
                            "true",
                        ))
                        cdp.eval_js('document.getElementById("cc-confirm-approve-btn").click()')
                        rb = cdp.eval_js(_wait_js(
                            'document.getElementById("cc-recovery-status").textContent.indexOf("recovered") >= 0',
                            '(() => ({status: document.getElementById("cc-recovery-status").textContent}))()'
                        ))
                        self.assertIn("recovered", rb["status"], f"{label}: {rb}")
                    self.assertEqual(len(calls), checked + 1, f"{label}: rollback calls {calls}")

                    self.assertEqual(cdp.console_errors, [], f"{label}: console errors {cdp.console_errors}")
                    self.assertEqual(cdp.page_errors, [], f"{label}: page errors {cdp.page_errors}")
                    checked += 1
            finally:
                cdp.close()
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except (OSError, TimeoutError):
                    proc.kill()
                srv.stop()
            self.assertEqual(checked, 3)


if __name__ == "__main__":
    unittest.main()
