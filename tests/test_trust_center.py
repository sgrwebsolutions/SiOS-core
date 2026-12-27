"""Tests for Upgrade 54: Plain-English Trust & Privacy Proof Center + Reversible Offline Lockdown (ADR 0128)."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from sios.core.chat_router import route_chat_message
from sios.core.command_palette import search_palette
from sios.core.human_orchestrator import list_capabilities, run_orchestrated_request
from sios.core.rewind_hub import (
    VALID_REWIND_SOURCES,
    apply_rewind_undo,
    list_rewind_timeline,
    request_rewind_undo,
)
from sios.core.trust_center import (
    apply_lockdown,
    build_trust_proof,
    export_trust_receipt_text,
    preview_lockdown,
    undo_lockdown,
)
from sios.ui.perf_recovery_api import verify_protected_core
from sios.ui.web_shell import BreathShellServer


def _http_json(
    url: str,
    *,
    method: str = "GET",
    token: str | None = None,
    body: dict | None = None,
) -> tuple[int, dict]:
    headers: dict[str, str] = {}
    if token is not None:
        headers["X-SiOS-Token"] = token
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            payload = json.loads(raw)
        except Exception:
            payload = {"raw": raw}
        return exc.code, payload


def _wait_js(predicate_expr: str, value_expr: str = "true", timeout_ms: int = 8000) -> str:
    return f"""new Promise((resolve, reject) => {{
      const start = Date.now();
      const tick = () => {{
        try {{
          if ({predicate_expr}) {{ resolve({value_expr}); return; }}
        }} catch (e) {{}}
        if (Date.now() - start > {timeout_ms}) {{ reject(new Error({json.dumps("timeout waiting for " + predicate_expr[:40])})); return; }}
        setTimeout(tick, 50);
      }};
      tick();
    }})"""


class TestTrustCenterCore(unittest.TestCase):
    def test_build_trust_proof_deterministic_and_five_checks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            cfg = base / "config.json"
            cfg.write_text(json.dumps({"mode": "local"}) + "\n", encoding="utf-8")
            os.chmod(cfg, 0o600)

            p1 = build_trust_proof(sios_home=base)
            p2 = build_trust_proof(sios_home=base)

            self.assertTrue(p1["ok"])
            self.assertEqual(len(p1["checks"]), 5)
            self.assertEqual(
                [c["id"] for c in p1["checks"]],
                [
                    "core_integrity",
                    "store_permissions",
                    "network_posture",
                    "secret_hygiene",
                    "rewind_readiness",
                ],
            )
            self.assertEqual(p1["proof_sha256"], p2["proof_sha256"])
            self.assertEqual(len(p1["proof_sha256"]), 64)
            self.assertFalse(p1["lockdown_active"])

    def test_detects_permission_drift_and_secret_without_echo(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            loose = base / "notes_loose.json"
            fake_secret = "ghp_" + "AbCdEf1234567890XyZ"
            loose.write_text(json.dumps({"note": f"token {fake_secret}"}) + "\n", encoding="utf-8")
            os.chmod(loose, 0o644)

            proof = build_trust_proof(sios_home=base)
            self.assertEqual(proof["overall_status"], "attention")
            by_id = {c["id"]: c for c in proof["checks"]}

            perm = by_id["store_permissions"]
            self.assertEqual(perm["status"], "attention")
            self.assertIn("notes_loose.json", perm["metrics"]["drift_files"])

            sec = by_id["secret_hygiene"]
            self.assertEqual(sec["status"], "attention")
            self.assertIn("notes_loose.json", sec["metrics"]["flagged_files"])
            # Must NEVER echo the matched secret anywhere in the proof or receipt
            serialized = json.dumps(proof)
            self.assertNotIn(fake_secret, serialized)
            receipt = export_trust_receipt_text(sios_home=base)
            self.assertNotIn(fake_secret, receipt)
            self.assertIn(proof["proof_sha256"], receipt)
            self.assertIn("SiOS Verifiable Trust & Privacy Proof Receipt", receipt)

    def test_lockdown_preview_apply_token_gating_undo_and_0600_perms(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            cfg = base / "config.json"
            cfg.write_text(json.dumps({"mode": "connected"}) + "\n", encoding="utf-8")
            os.chmod(cfg, 0o600)
            ants = base / "ants_settings.json"
            ants.write_text(
                json.dumps({"level": "full", "borrow_enabled": True, "lend_enabled": False}) + "\n",
                encoding="utf-8",
            )
            os.chmod(ants, 0o600)

            # Preview does not mutate
            prev = preview_lockdown(enable=True, sios_home=base)
            self.assertTrue(prev["ok"])
            self.assertTrue(prev["needs_confirm"])
            token = prev["confirm_token"]
            self.assertTrue(token.startswith("lck_"))
            self.assertEqual(json.loads(cfg.read_text(encoding="utf-8"))["mode"], "connected")

            # Missing & wrong token rejected
            bad_missing = apply_lockdown(enable=True, confirm_token="", sios_home=base)
            self.assertFalse(bad_missing["ok"])
            bad_wrong = apply_lockdown(enable=True, confirm_token="lck_wrong", sios_home=base)
            self.assertFalse(bad_wrong["ok"])

            # Valid token applies lockdown
            applied = apply_lockdown(enable=True, confirm_token=token, sios_home=base)
            self.assertTrue(applied["ok"])
            self.assertTrue(applied["lockdown_active"])
            self.assertEqual(json.loads(cfg.read_text(encoding="utf-8"))["mode"], "local")
            ants_after = json.loads(ants.read_text(encoding="utf-8"))
            self.assertEqual(ants_after["level"], "off")
            self.assertFalse(ants_after["borrow_enabled"])

            # Reused token rejected
            reused = apply_lockdown(enable=True, confirm_token=token, sios_home=base)
            self.assertFalse(reused["ok"])

            # File permissions strictly 0o600
            store_mode = stat.S_IMODE(os.lstat(base / "trust_center.json").st_mode)
            self.assertEqual(store_mode, 0o600)

            # Undo restores prior posture cleanly
            undone = undo_lockdown(undo_id=applied["undo_id"], sios_home=base)
            self.assertTrue(undone["ok"])
            self.assertFalse(undone["lockdown_active"])
            self.assertEqual(json.loads(cfg.read_text(encoding="utf-8"))["mode"], "connected")
            ants_restored = json.loads(ants.read_text(encoding="utf-8"))
            self.assertEqual(ants_restored["level"], "full")
            self.assertTrue(ants_restored["borrow_enabled"])

    def test_rewind_hub_16th_subsystem_integration(self) -> None:
        self.assertIn("trust_center", VALID_REWIND_SOURCES)
        self.assertGreaterEqual(len(VALID_REWIND_SOURCES), 16)

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            cfg = base / "config.json"
            cfg.write_text(json.dumps({"mode": "connected"}) + "\n", encoding="utf-8")
            os.chmod(cfg, 0o600)

            prev = preview_lockdown(enable=True, sios_home=base)
            applied = apply_lockdown(enable=True, confirm_token=prev["confirm_token"], sios_home=base)
            self.assertTrue(applied["ok"])

            tl = list_rewind_timeline(limit=50, base_dir=base)
            trust_entries = [e for e in tl["entries"] if e["source"] == "trust_center"]
            self.assertEqual(len(trust_entries), 1)
            self.assertTrue(trust_entries[0]["reversible"])

            req = request_rewind_undo(source="trust_center", base_dir=base)
            self.assertTrue(req["ok"])
            res = apply_rewind_undo(req["confirm_token"], base_dir=base)
            self.assertTrue(res["ok"])
            self.assertEqual(json.loads(cfg.read_text(encoding="utf-8"))["mode"], "connected")

    def test_authenticated_api_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            base.mkdir()
            home.mkdir()
            srv = BreathShellServer(base_dir=base, user_root=home)
            host, port = srv.start()
            try:
                base_url = f"http://{host}:{port}"
                # Unauthenticated rejected
                st_u, _ = _http_json(f"{base_url}/api/trust/proof")
                self.assertEqual(st_u, 403)
                st_up, _ = _http_json(
                    f"{base_url}/api/trust/lockdown/preview",
                    method="POST",
                    body={"enable": True},
                )
                self.assertEqual(st_up, 403)

                # Authenticated proof + lockdown preview/apply/undo
                tok = srv.session_token
                st, proof = _http_json(f"{base_url}/api/trust/proof", token=tok)
                self.assertEqual(st, 200)
                self.assertTrue(proof["ok"])
                self.assertEqual(len(proof["checks"]), 5)
                self.assertIn("receipt_text", proof)

                st_p, prev = _http_json(
                    f"{base_url}/api/trust/lockdown/preview",
                    method="POST",
                    token=tok,
                    body={"enable": True},
                )
                self.assertEqual(st_p, 200)
                self.assertTrue(prev["confirm_token"])

                st_a, app = _http_json(
                    f"{base_url}/api/trust/lockdown/apply",
                    method="POST",
                    token=tok,
                    body={"enable": True, "confirm_token": prev["confirm_token"]},
                )
                self.assertEqual(st_a, 200)
                self.assertTrue(app["lockdown_active"])

                st_un, un = _http_json(
                    f"{base_url}/api/trust/lockdown/undo",
                    method="POST",
                    token=tok,
                    body={},
                )
                self.assertEqual(st_un, 200)
                self.assertFalse(un["lockdown_active"])
            finally:
                srv.stop()

    def test_cli_trust_proof_and_lockdown_preview(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env = os.environ.copy()
            env["SIOS_HOME"] = td
            env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")

            p1 = subprocess.run(
                [sys.executable, "-m", "sios.cli", "trust-proof", "--json"],
                capture_output=True,
                text=True,
                env=env,
                timeout=30,
                check=False,
            )
            self.assertEqual(p1.returncode, 0, p1.stderr)
            d1 = json.loads(p1.stdout)
            self.assertTrue(d1["ok"])
            self.assertEqual(len(d1["checks"]), 5)

            p2 = subprocess.run(
                [sys.executable, "-m", "sios.cli", "lockdown", "--preview", "--json"],
                capture_output=True,
                text=True,
                env=env,
                timeout=30,
                check=False,
            )
            self.assertEqual(p2.returncode, 0, p2.stderr)
            d2 = json.loads(p2.stdout)
            self.assertTrue(d2["ok"])
            self.assertTrue(d2["needs_confirm"])
            self.assertTrue(d2["confirm_token"].startswith("lck_"))

    def test_chat_router_orchestrator_and_command_palette(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            r1 = route_chat_message("prove my privacy", base_dir=base)
            self.assertIsNotNone(r1)
            self.assertEqual(r1.suggested_tab, "privacy")
            self.assertIn("trust_proof", r1.data)
            self.assertTrue(r1.data["trust_proof"]["ok"])

            r2 = route_chat_message("show trust proof", base_dir=base)
            self.assertIsNotNone(r2)
            self.assertEqual(r2.intent, "trust_proof")

            r3 = route_chat_message("offline lockdown", base_dir=base)
            self.assertIsNotNone(r3)
            self.assertEqual(r3.intent, "offline_lockdown_preview")
            self.assertFalse(r3.data.get("mutated"))

            caps = list_capabilities()
            cap_ids = {c["id"] for c in caps["capabilities"]}
            self.assertIn("trust_center", cap_ids)
            self.assertGreaterEqual(len(cap_ids), 25)

            orch = run_orchestrated_request("show trust proof and check startup speed", sios_home=base)
            self.assertTrue(orch["ok"])
            step_caps = [s["capability"] for s in orch["steps"]]
            self.assertIn("trust_center", step_caps)
            self.assertIn("power_startup", step_caps)

            for q in ("trust proof", "privacy proof", "offline lockdown"):
                pal = search_palette(query=q, limit=10, sios_home=base)
                ids = [it["id"] for it in pal["items"]]
                self.assertTrue(any("trust_center" in i for i in ids), (q, ids))

    def test_protected_core_manifest_healthy(self) -> None:
        status = verify_protected_core()
        self.assertTrue(status.get("healthy"), f"Manifest unhealthy: {status}")

    def test_headless_chrome_trust_center_ui(self) -> None:
        from tests.test_breath_live_panels import _stop_chrome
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
                cdp.eval_js(
                    _wait_js(
                        'document.readyState === "complete" && Boolean(window.__siosControlCenter) && Boolean(document.getElementById("cc-trust-center-card"))'
                    )
                )

                # 12 tabs unchanged, 0 eager /api/trust/* fetches on initial load
                init_state = cdp.eval_js(
                    """(() => ({
                      tabCount: document.querySelectorAll(".cc-tab").length,
                      eagerTrust: (window.__ccFetchLog || []).filter(u => u.includes("/api/trust")),
                    }))()"""
                )
                self.assertEqual(init_state["tabCount"], 12)
                self.assertEqual(init_state["eagerTrust"], [])

                # Open Control Center on Privacy tab -> lazy loads /api/trust/proof and renders 5 checks
                cdp.eval_js('window.__siosControlCenter.openTab("privacy")')
                titles = cdp.eval_js(
                    _wait_js(
                        'document.querySelectorAll("#cc-trust-center-checks .cc-row").length === 5',
                        'Array.from(document.querySelectorAll("#cc-trust-center-checks strong")).map(el => el.textContent)',
                    )
                )
                self.assertEqual(len(titles), 5)
                self.assertIn("Core Integrity", titles)
                self.assertIn("Rewind & Rollback Readiness", titles)

                page_errs = cdp.eval_js("(window.__pageErrs || []).slice()")
                self.assertEqual(page_errs, [])
                self.assertEqual(cdp.console_errors, [])
                self.assertEqual(cdp.page_errors, [])
            finally:
                _stop_chrome(proc)
                srv.stop()


if __name__ == "__main__":
    unittest.main()
