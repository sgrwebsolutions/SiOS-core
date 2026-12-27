"""Tests for Upgrade 57: CLI Fast-Boot + Safe Local Self-Repair & Recovery Engine (ADR 0131)."""

from __future__ import annotations

import json
import os
import stat
import statistics
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from sios.core.chat_router import route_chat_message
from sios.core.command_palette import search_palette
from sios.core.human_orchestrator import list_capabilities, run_orchestrated_request
from sios.core.rewind_hub import VALID_REWIND_SOURCES, apply_rewind_undo, list_rewind_timeline, request_rewind_undo
from sios.core.self_repair import (
    apply_safe_repairs,
    diagnose_self_repair,
    preview_safe_repairs,
    undo_safe_repairs,
)
from sios.ui.perf_recovery_api import verify_protected_core
from sios.ui.web_shell import BreathShellServer


def _wait_js(cond: str, return_expr: str = "true", timeout_ms: int = 8000) -> str:
    return (
        f"new Promise((resolve, reject) => {{"
        f"  const deadline = Date.now() + {timeout_ms};"
        f"  const tick = () => {{"
        f"    try {{ if ({cond}) return resolve({return_expr}); }} catch (_) {{}}"
        f"    if (Date.now() > deadline) return reject(new Error('timeout waiting for ' + {json.dumps(cond)}));"
        f"    setTimeout(tick, 50);"
        f"  }};"
        f"  tick();"
        f"}})"
    )


def _http_json(
    url: str,
    *,
    method: str = "GET",
    token: str | None = None,
    body: dict | None = None,
) -> tuple[int, dict]:
    headers: dict[str, str] = {}
    if token:
        headers["X-SiOS-Token"] = token
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8", errors="replace")
        try:
            payload = json.loads(raw)
        except ValueError:
            payload = {"raw": raw}
        return err.code, payload


class SelfRepairEngineTests(unittest.TestCase):
    def test_diagnose_preview_apply_and_undo_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "sios_home"
            base.mkdir()

            # 1. Create a valid JSON store with intentionally loose 0o644 permissions
            notes = base / "quick_notes.json"
            notes.write_text(json.dumps({"notes": [{"id": "n1", "text": "ProjectAlpha"}]}), encoding="utf-8")
            os.chmod(notes, 0o644)

            # 2. Create an intentionally corrupted JSON file
            broken = base / "broken_store.json"
            broken.write_text("{not valid json!!!", encoding="utf-8")
            os.chmod(broken, 0o644)

            # 3. Diagnose should detect loose perms, corrupt JSON, and 0 backups
            diag = diagnose_self_repair(sios_home=base)
            self.assertTrue(diag["ok"])
            self.assertFalse(diag["healthy"])
            self.assertEqual(len(diag["checks"]), 5)
            actions = {i["action"] for i in diag["issues"]}
            self.assertIn("tighten_permissions", actions)
            self.assertIn("quarantine_corrupt_json", actions)
            self.assertIn("create_baseline_backup", actions)
            self.assertGreaterEqual(diag["auto_fixable_count"], 3)

            # 4. Preview issues single-use confirm_token
            prev = preview_safe_repairs(sios_home=base)
            self.assertTrue(prev["ok"])
            self.assertTrue(prev["has_repairs"])
            token = prev["confirm_token"]
            self.assertTrue(token)

            # 5. Missing / wrong token must be rejected
            bad1 = apply_safe_repairs(None, sios_home=base)
            self.assertFalse(bad1["ok"])
            self.assertEqual(bad1["error"], "missing_confirm_token")

            bad2 = apply_safe_repairs("wrong-token-123", sios_home=base)
            self.assertFalse(bad2["ok"])
            self.assertEqual(bad2["error"], "invalid_confirm_token")

            # 6. Apply with valid token succeeds
            applied = apply_safe_repairs(token, sios_home=base)
            self.assertTrue(applied["ok"], applied)
            undo_id = applied["undo_id"]
            self.assertTrue(undo_id)

            # 7. Token reuse must be rejected
            reused = apply_safe_repairs(token, sios_home=base)
            self.assertFalse(reused["ok"])
            self.assertEqual(reused["error"], "invalid_confirm_token")

            # Verify fixes actually took effect
            self.assertEqual(stat.S_IMODE(os.lstat(notes).st_mode), 0o600)
            self.assertFalse(broken.exists())
            quarantined = list((base / "quarantine").glob("broken_store.json.*.corrupt"))
            self.assertEqual(len(quarantined), 1)
            self.assertEqual(stat.S_IMODE(os.lstat(quarantined[0]).st_mode), 0o600)
            self.assertTrue(applied["diagnosis"]["healthy"], applied["diagnosis"])

            # 8. Undo restores original file and original permissions
            undone = undo_safe_repairs(undo_id=undo_id, sios_home=base)
            self.assertTrue(undone["ok"], undone)
            self.assertTrue(broken.is_file())
            self.assertEqual(broken.read_text(encoding="utf-8"), "{not valid json!!!")
            self.assertEqual(stat.S_IMODE(os.lstat(notes).st_mode), 0o644)
            self.assertEqual(stat.S_IMODE(os.lstat(broken).st_mode), 0o644)

    def test_rewind_hub_19th_subsystem_integration(self) -> None:
        self.assertIn("self_repair", VALID_REWIND_SOURCES)
        self.assertGreaterEqual(len(VALID_REWIND_SOURCES), 19)

        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "sios_home"
            base.mkdir()
            store = base / "quick_notes.json"
            store.write_text(json.dumps({"notes": []}), encoding="utf-8")
            os.chmod(store, 0o644)

            prev = preview_safe_repairs(sios_home=base)
            applied = apply_safe_repairs(prev["confirm_token"], sios_home=base)
            self.assertTrue(applied["ok"])
            self.assertEqual(stat.S_IMODE(os.lstat(store).st_mode), 0o600)

            tl = list_rewind_timeline(limit=25, base_dir=base)
            rep_items = [it for it in tl["entries"] if it["source"] == "self_repair"]
            self.assertEqual(len(rep_items), 1)

            req = request_rewind_undo(source="self_repair", entry_id=rep_items[0]["entry_id"], base_dir=base)
            self.assertTrue(req["ok"], req)
            done = apply_rewind_undo(req["confirm_token"], base_dir=base)
            self.assertTrue(done["ok"], done)
            self.assertEqual(stat.S_IMODE(os.lstat(store).st_mode), 0o644)

    def test_authenticated_http_api(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            base.mkdir()
            home.mkdir()
            store = base / "quick_notes.json"
            store.write_text(json.dumps({"notes": []}), encoding="utf-8")
            os.chmod(store, 0o644)

            srv = BreathShellServer(base_dir=base, user_root=home)
            host, port = srv.start()
            try:
                url = f"http://{host}:{port}"
                tok = srv.session_token

                # Unauthenticated requests must be rejected
                code, _ = _http_json(f"{url}/api/repair/diagnose")
                self.assertIn(code, (401, 403))
                code_p, _ = _http_json(f"{url}/api/repair/preview", method="POST", body={})
                self.assertIn(code_p, (401, 403))

                # Authenticated diagnose -> preview -> apply -> undo
                code, diag = _http_json(f"{url}/api/repair/diagnose", token=tok)
                self.assertEqual(code, 200)
                self.assertTrue(diag["ok"])
                self.assertFalse(diag["healthy"])

                code, prev = _http_json(f"{url}/api/repair/preview", method="POST", token=tok, body={})
                self.assertEqual(code, 200)
                self.assertTrue(prev["confirm_token"])

                code, app = _http_json(
                    f"{url}/api/repair/apply",
                    method="POST",
                    token=tok,
                    body={"confirm_token": prev["confirm_token"]},
                )
                self.assertEqual(code, 200)
                self.assertTrue(app["ok"])
                self.assertEqual(stat.S_IMODE(os.lstat(store).st_mode), 0o600)

                code, und = _http_json(
                    f"{url}/api/repair/undo",
                    method="POST",
                    token=tok,
                    body={"undo_id": app["undo_id"]},
                )
                self.assertEqual(code, 200)
                self.assertTrue(und["ok"])
                self.assertEqual(stat.S_IMODE(os.lstat(store).st_mode), 0o644)
            finally:
                srv.stop()

    def test_cli_self_repair_and_fast_boot_import_latency(self) -> None:
        from sios.cli import main as cli_main

        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "sios_home"
            base.mkdir()
            (base / "quick_notes.json").write_text(json.dumps({"notes": []}), encoding="utf-8")
            os.chmod(base / "quick_notes.json", 0o644)

            with mock.patch.dict(os.environ, {"SIOS_HOME": str(base)}):
                from io import StringIO

                buf = StringIO()
                with mock.patch("sys.stdout", buf):
                    rc = cli_main(["self-repair", "--json"])
                self.assertEqual(rc, 0)
                data = json.loads(buf.getvalue())
                self.assertTrue(data["ok"])
                self.assertEqual(len(data["checks"]), 5)

                buf2 = StringIO()
                with mock.patch("sys.stdout", buf2):
                    rc2 = cli_main(["self-repair", "--preview", "--json"])
                self.assertEqual(rc2, 0)
                prev = json.loads(buf2.getvalue())
                self.assertTrue(prev["has_repairs"])
                self.assertTrue(prev["confirm_token"])

        # Fast-boot import median <= 55 ms (3 fresh subprocess runs after pycache warm)
        env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parent.parent / "src"))
        subprocess.run([sys.executable, "-c", "import sios.cli"], env=env, check=True)
        samples: list[float] = []
        for _ in range(3):
            t0 = time.perf_counter()
            subprocess.run([sys.executable, "-c", "import sios.cli"], env=env, check=True)
            samples.append((time.perf_counter() - t0) * 1000.0)
        med = statistics.median(samples)
        self.assertLessEqual(med, 55.0, f"sios.cli import median too slow: {med:.2f} ms ({samples})")

    def test_chat_router_orchestrator_and_command_palette(self) -> None:
        caps = list_capabilities()
        cap_list = caps["capabilities"] if isinstance(caps, dict) else caps
        cap_ids = {c["id"] for c in cap_list}
        self.assertIn("self_repair", cap_ids)
        self.assertGreaterEqual(len(cap_list), 28)

        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "sios_home"
            base.mkdir()

            r1 = route_chat_message("run self repair", base_dir=base)
            self.assertIsNotNone(r1)
            self.assertEqual(r1.intent, "self_repair_preview")
            self.assertFalse(r1.data["mutated"])

            r2 = route_chat_message("diagnose my sios", base_dir=base)
            self.assertIsNotNone(r2)
            self.assertEqual(r2.intent, "self_repair_diagnose")
            self.assertFalse(r2.data["mutated"])

            r3 = route_chat_message("check for broken settings", base_dir=base)
            self.assertIsNotNone(r3)
            self.assertEqual(r3.intent, "self_repair_diagnose")

            orch = run_orchestrated_request("diagnose my sios", sios_home=base)
            self.assertTrue(orch["ok"])
            self.assertEqual(orch["steps"][0]["capability"], "self_repair")

            for q in ("self repair", "fix permissions", "recover settings"):
                pal = search_palette(query=q, limit=10, sios_home=base)
                ids = [it["id"] for it in pal["items"]]
                self.assertTrue(any("self_repair" in i for i in ids), (q, ids))

    def test_protected_core_manifest_healthy(self) -> None:
        status = verify_protected_core()
        self.assertTrue(status.get("healthy"), f"Manifest unhealthy: {status}")

    def test_headless_chrome_self_repair_ui(self) -> None:
        from tests.test_breath_live_panels import _stop_chrome
        from tests.test_hybrid_mode_and_live_setup import _FETCH_LOG, _find_chrome, _open_cdp_session

        chrome = _find_chrome()
        if not chrome:
            self.skipTest("Headless Chrome not installed")

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            base.mkdir()
            home.mkdir()
            (base / "quick_notes.json").write_text(json.dumps({"notes": []}), encoding="utf-8")
            os.chmod(base / "quick_notes.json", 0o644)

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
                        'document.readyState === "complete" && Boolean(window.__siosControlCenter) && Boolean(document.getElementById("cc-self-repair-card"))'
                    )
                )

                # 12 tabs unchanged, 0 eager /api/repair/* fetches on initial load
                init_state = cdp.eval_js(
                    """(() => ({
                      tabCount: document.querySelectorAll(".cc-tab").length,
                      eagerRepair: (window.__ccFetchLog || []).filter(u => u.includes("/api/repair")),
                    }))()"""
                )
                self.assertEqual(init_state["tabCount"], 12)
                self.assertEqual(init_state["eagerRepair"], [])

                # Open Control Center on Health & Activity tab -> lazy loads /api/repair/diagnose and renders 5 checks
                cdp.eval_js('window.__siosControlCenter.openTab("health")')
                titles = cdp.eval_js(
                    _wait_js(
                        'document.querySelectorAll("#cc-self-repair-checks .cc-list-row").length === 5',
                        'Array.from(document.querySelectorAll("#cc-self-repair-checks strong")).map(el => el.textContent)',
                    )
                )
                self.assertEqual(len(titles), 5)
                self.assertIn("Protected Core Integrity", titles)
                self.assertIn("Local Store Health & Permissions", titles)

                page_errs = cdp.eval_js("(window.__pageErrs || []).slice()")
                self.assertEqual(page_errs, [])
                self.assertEqual(cdp.console_errors, [])
                self.assertEqual(cdp.page_errors, [])
            finally:
                _stop_chrome(proc)
                srv.stop()


if __name__ == "__main__":
    unittest.main()
