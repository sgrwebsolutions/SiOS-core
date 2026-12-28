"""Tests for Upgrade 74 — Boot-Safety Sentinel & Verifiable Self-Improvement Ledger (ADR 0150)."""

from __future__ import annotations

import ast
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

from sios.core.boot_safety_sentinel import (
    GENESIS_HASH,
    MAX_LEDGER_ENTRIES,
    SENTINEL_STATE_FILENAME,
    get_improvement_ledger,
    record_improvement_cycle,
    run_boot_safety_sentinel,
    undo_sentinel_action,
    verify_improvement_ledger,
)
from sios.core.chat_router import route_chat_message
from sios.core.command_palette import search_palette
from sios.core.nlu_intent import classify_semantic_intent
from sios.core.personal_backup import ALLOWLISTED_PERSONAL_STORES
from sios.core.rewind_hub import (
    SOURCE_LABELS,
    VALID_REWIND_SOURCES,
    apply_rewind_undo,
    list_rewind_timeline,
    request_rewind_undo,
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
    if token:
        headers["X-SiOS-Token"] = token
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            payload = json.loads(raw)
        except ValueError:
            payload = {"raw": raw}
        return exc.code, payload


class TestBootSafetySentinel(unittest.TestCase):
    def test_five_pillar_sentinel_all_safe(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sios-u74-safe-") as td:
            base = Path(td)
            res = run_boot_safety_sentinel(sios_home=base)
            self.assertTrue(res["ok"])
            self.assertTrue(res["read_only"])
            self.assertEqual(res["verdict"], "all_safe", res)
            self.assertEqual(res["verdict_label"], "All systems safe")
            self.assertTrue(res["can_talk_to_user"])
            self.assertTrue(res["safe_to_reboot"])
            self.assertEqual(len(res["pillars"]), 5)
            ids = [p["id"] for p in res["pillars"]]
            self.assertEqual(
                ids,
                [
                    "protected_core",
                    "talk_to_user",
                    "rewind_and_backup",
                    "private_state_permissions",
                    "recovery_guards",
                ],
            )
            for p in res["pillars"]:
                self.assertEqual(p["status"], "safe", p)
            # Strictly read-only: must not create boot_safety_sentinel.json
            self.assertFalse((base / SENTINEL_STATE_FILENAME).exists())

    def test_loose_permission_detection_on_temp_json(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sios-u74-perm-") as td:
            base = Path(td)
            loose = base / "loose_sample_state.json"
            loose.write_text('{"note": "ProjectAlpha private content"}\n', encoding="utf-8")
            os.chmod(loose, 0o644)

            res = run_boot_safety_sentinel(sios_home=base)
            self.assertEqual(res["verdict"], "check_recommended", res)
            self.assertEqual(res["verdict_label"], "Needs one quick check")
            self.assertTrue(res["can_talk_to_user"])
            perm_pillar = next(p for p in res["pillars"] if p["id"] == "private_state_permissions")
            self.assertEqual(perm_pillar["status"], "check")
            self.assertIn("loose_sample_state.json", perm_pillar["details"]["loose_files"])
            # Must never expose file contents
            self.assertNotIn("ProjectAlpha private content", json.dumps(res))

    def test_ledger_recording_hash_chain_and_tamper_detection(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sios-u74-ledger-") as td:
            base = Path(td)
            # Empty ledger verifies cleanly
            empty_ver = verify_improvement_ledger(sios_home=base)
            self.assertTrue(empty_ver["valid"])
            self.assertEqual(empty_ver["entries_checked"], 0)

            r1 = record_improvement_cycle(
                title="Tune startup cache",
                observe="CLI cold start was 38 ms",
                propose="Defer optional helper import",
                sandbox_result="41/41 tests passed in sandbox",
                measure="CLI cold start dropped to 19 ms",
                outcome="applied",
                rollback_ref="snap-001",
                sios_home=base,
            )
            self.assertTrue(r1["ok"], r1)
            self.assertEqual(r1["entry"]["prev_hash"], GENESIS_HASH)

            r2 = record_improvement_cycle(
                title="Aggressive prefetch experiment",
                observe="Idle RAM usage steady",
                propose="Preload extra index",
                sandbox_result="Exceeded Weak-PC RAM budget",
                measure="+180 MiB RSS",
                outcome="rejected",
                rollback_ref="snap-002",
                sios_home=base,
            )
            self.assertTrue(r2["ok"], r2)
            self.assertEqual(r2["entry"]["prev_hash"], r1["entry"]["entry_hash"])

            # File permissions must be 0o600
            state_file = base / SENTINEL_STATE_FILENAME
            self.assertEqual(stat.S_IMODE(state_file.stat().st_mode), 0o600)

            ver_ok = verify_improvement_ledger(sios_home=base)
            self.assertTrue(ver_ok["valid"], ver_ok)
            self.assertEqual(ver_ok["entries_checked"], 2)
            self.assertIsNone(ver_ok["broken_index"])

            # Tamper with 1 field in entry 0 -> must detect tamper immediately!
            raw = json.loads(state_file.read_text(encoding="utf-8"))
            raw["ledger"][0]["measure"] = "Tampered measurement"
            state_file.write_text(json.dumps(raw, indent=2), encoding="utf-8")
            os.chmod(state_file, 0o600)

            ver_bad = verify_improvement_ledger(sios_home=base)
            self.assertFalse(ver_bad["valid"])
            self.assertEqual(ver_bad["broken_index"], 0)
            self.assertEqual(ver_bad["status_label"], "TAMPER DETECTED")

    def test_secret_path_blocking_and_invalid_outcome(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sios-u74-sec-") as td:
            base = Path(td)
            bad_out = record_improvement_cycle(
                title="Bad outcome",
                observe="x",
                propose="y",
                sandbox_result="z",
                measure="m",
                outcome="maybe",
                sios_home=base,
            )
            self.assertFalse(bad_out["ok"])
            self.assertEqual(bad_out["error"], "invalid_outcome")

            blocked = record_improvement_cycle(
                title="Read SSH key",
                observe="Checked /home/alex/.ssh/id_rsa",
                propose="No-op",
                sandbox_result="Blocked",
                measure="N/A",
                outcome="rejected",
                sios_home=base,
            )
            self.assertFalse(blocked["ok"])
            self.assertEqual(blocked["error"], "secret_path_blocked")
            self.assertFalse((base / SENTINEL_STATE_FILENAME).exists())

    def test_ledger_30_entry_cap_keeps_chain_valid(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sios-u74-cap-") as td:
            base = Path(td)
            for i in range(MAX_LEDGER_ENTRIES + 5):
                res = record_improvement_cycle(
                    title=f"Cycle {i + 1}",
                    observe=f"Observed metric {i + 1}",
                    propose=f"Proposed tune {i + 1}",
                    sandbox_result="Sandbox green",
                    measure=f"Delta -{i + 1} ms",
                    outcome="applied" if i % 2 == 0 else "rejected",
                    sios_home=base,
                )
                self.assertTrue(res["ok"], res)

            ledger = get_improvement_ledger(limit=50, sios_home=base)
            self.assertEqual(ledger["total_entries"], MAX_LEDGER_ENTRIES)
            self.assertEqual(len(ledger["entries"]), MAX_LEDGER_ENTRIES)
            self.assertTrue(ledger["verification"]["valid"], ledger["verification"])
            self.assertEqual(ledger["verification"]["entries_checked"], MAX_LEDGER_ENTRIES)

    def test_rewind_hub_28th_and_personal_backup_18th(self) -> None:
        self.assertIn("boot_safety_sentinel", SOURCE_LABELS)
        self.assertIn("boot_safety_sentinel", VALID_REWIND_SOURCES)
        self.assertGreaterEqual(len(VALID_REWIND_SOURCES), 28)
        self.assertIn("boot_safety_sentinel.json", ALLOWLISTED_PERSONAL_STORES)
        self.assertGreaterEqual(len(ALLOWLISTED_PERSONAL_STORES), 18)

        with tempfile.TemporaryDirectory(prefix="sios-u74-rewind-") as td:
            base = Path(td)
            rec = record_improvement_cycle(
                title="Rewindable test cycle",
                observe="Obs",
                propose="Prop",
                sandbox_result="Pass",
                measure="Good",
                outcome="applied",
                sios_home=base,
            )
            self.assertTrue(rec["ok"])

            tl = list_rewind_timeline(limit=20, base_dir=base)
            self.assertTrue(tl["ok"])
            entries = [e for e in tl["entries"] if e["source"] == "boot_safety_sentinel"]
            self.assertEqual(len(entries), 1)
            entry_id = entries[0]["entry_id"]

            req = request_rewind_undo("boot_safety_sentinel", entry_id, base_dir=base)
            self.assertTrue(req["ok"], req)
            app = apply_rewind_undo(req["confirm_token"], base_dir=base)
            self.assertTrue(app["ok"], app)

            after = get_improvement_ledger(sios_home=base)
            self.assertEqual(after["total_entries"], 0)
            self.assertTrue(after["verification"]["valid"])

    def test_nlu_chat_router_and_command_palette(self) -> None:
        for phrase in ("check boot safety", "am I safe to reboot", "show self-improvement audit log"):
            intent_id, score = classify_semantic_intent(phrase)
            self.assertEqual(intent_id, "boot_safety_sentinel", f"phrase={phrase!r} got {intent_id} ({score})")

        with tempfile.TemporaryDirectory(prefix="sios-u74-route-") as td:
            base = Path(td)
            r_boot = route_chat_message("check boot safety", base_dir=base)
            self.assertIsNotNone(r_boot)
            self.assertEqual(r_boot.intent, "boot_safety_sentinel")
            self.assertTrue(r_boot.data["can_talk_to_user"])

            r_reboot = route_chat_message("am I safe to reboot", base_dir=base)
            self.assertIsNotNone(r_reboot)
            self.assertEqual(r_reboot.intent, "boot_safety_sentinel")

            r_log = route_chat_message("show self-improvement audit log", base_dir=base)
            self.assertIsNotNone(r_log)
            self.assertEqual(r_log.intent, "boot_safety_ledger")

        pal1 = search_palette("Check boot & voice safety")["items"]
        self.assertTrue(any("boot" in str(c.get("title", "")).lower() and "safety" in str(c.get("title", "")).lower() for c in pal1), pal1)
        pal2 = search_palette("Self-improvement audit log")["items"]
        self.assertTrue(any("audit log" in str(c.get("title", "")).lower() for c in pal2), pal2)

    def test_cli_sentinel_commands(self) -> None:
        repo = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory(prefix="sios-u74-cli-") as td:
            env = dict(os.environ)
            env["SIOS_HOME"] = td
            env["PYTHONPATH"] = str(repo / "src")

            for sub in ("status", "ledger", "verify"):
                proc = subprocess.run(
                    [sys.executable, "-m", "sios.cli", "sentinel", sub, "--json"],
                    cwd=str(repo),
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=20,
                    check=False,
                )
                self.assertEqual(proc.returncode, 0, f"{sub} stderr={proc.stderr} stdout={proc.stdout}")
                parsed = json.loads(proc.stdout)
                self.assertTrue(parsed.get("ok"), parsed)

    def test_authenticated_web_api(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sios-u74-api-") as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            base.mkdir()
            home.mkdir()
            record_improvement_cycle(
                title="API test cycle",
                observe="Checked latency",
                propose="Cache metadata",
                sandbox_result="All green",
                measure="Saved 12 ms",
                outcome="applied",
                sios_home=base,
            )

            srv = BreathShellServer(base_dir=base, user_root=home)
            srv.start()
            try:
                url_base = f"http://127.0.0.1:{srv.port}"
                tok = srv.session_token

                st_unauth, _ = _http_json(f"{url_base}/api/sentinel/status")
                self.assertEqual(st_unauth, 403)

                st_s, s_res = _http_json(f"{url_base}/api/sentinel/status", token=tok)
                self.assertEqual(st_s, 200, s_res)
                self.assertEqual(s_res["verdict"], "all_safe")
                self.assertTrue(s_res["can_talk_to_user"])

                st_l, l_res = _http_json(f"{url_base}/api/sentinel/ledger", token=tok)
                self.assertEqual(st_l, 200, l_res)
                self.assertEqual(l_res["total_entries"], 1)
                self.assertTrue(l_res["verification"]["valid"])

                st_v, v_res = _http_json(
                    f"{url_base}/api/sentinel/verify-ledger",
                    method="POST",
                    token=tok,
                    body={},
                )
                self.assertEqual(st_v, 200, v_res)
                self.assertTrue(v_res["valid"])
                self.assertEqual(v_res["status_label"], "CHAIN VERIFIED")
            finally:
                srv.stop()

    def test_code_hygiene_ast_and_protected_manifest(self) -> None:
        repo = Path(__file__).resolve().parents[1]
        src_path = repo / "src/sios/core/boot_safety_sentinel.py"
        src = src_path.read_text(encoding="utf-8")
        tree = ast.parse(src, feature_version=(3, 10))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                span = (node.end_lineno or node.lineno) - node.lineno + 1
                self.assertLessEqual(span, 250, f"{node.name} is {span} lines")
        self.assertNotIn("shell=True", src)
        self.assertNotIn('"sudo"', src)
        self.assertNotIn("'sudo'", src)
        self.assertNotIn("eval(", src)
        self.assertNotIn("exec(", src)

        status = verify_protected_core(root=repo)
        self.assertTrue(status.get("healthy"), f"Manifest unhealthy: {status}")

    def test_headless_chrome_sentinel_card_two_viewports(self) -> None:
        from tests.test_breath_live_panels import _stop_chrome
        from tests.test_hybrid_mode_and_live_setup import _FETCH_LOG, _find_chrome, _open_cdp_session

        chrome = _find_chrome()
        if not chrome:
            self.skipTest("Headless Chrome not installed")

        def _wait_js(expr: str, timeout_ms: int = 8000) -> str:
            return (
                "new Promise((resolve, reject) => {"
                f"const deadline = Date.now() + {timeout_ms};"
                "const tick = () => {"
                f"  try {{ if ({expr}) return resolve(true); }} catch (e) {{}}"
                "  if (Date.now() > deadline) return reject(new Error('timeout waiting for condition'));"
                "  setTimeout(tick, 50);"
                "}; tick();})"
            )

        with tempfile.TemporaryDirectory(prefix="sios-u74-chrome-") as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            base.mkdir()
            home.mkdir()
            record_improvement_cycle(
                title="Breath card cycle",
                observe="Observed steady boot",
                propose="Verified core hashes",
                sandbox_result="All green",
                measure="0 mismatches",
                outcome="applied",
                sios_home=base,
            )

            srv = BreathShellServer(base_dir=base, user_root=home)
            srv.start()
            proc, cdp = _open_cdp_session(chrome, root / "chrome_profile")
            try:
                cdp.call(
                    "Page.addScriptToEvaluateOnNewDocument",
                    {
                        "source": _FETCH_LOG
                        + ";window.__pageErrs=[];window.addEventListener('error',e=>window.__pageErrs.push(String(e.message||e)));window.addEventListener('unhandledrejection',e=>window.__pageErrs.push(String(e.reason||e)));"
                    },
                )
                for width, height in ((1280, 800), (1024, 768)):
                    cdp.call(
                        "Emulation.setDeviceMetricsOverride",
                        {"width": width, "height": height, "deviceScaleFactor": 1, "mobile": False},
                    )
                    cdp.call("Page.navigate", {"url": srv.launch_url()})
                    cdp.eval_js(
                        _wait_js(
                            'document.readyState === "complete" && Boolean(window.__siosControlCenter) && Boolean(document.getElementById("cc-boot-safety-sentinel-card"))'
                        )
                    )
                    init_state = cdp.eval_js(
                        """(() => ({
                          tabCount: document.querySelectorAll(".cc-tab").length,
                          overflow: document.documentElement.scrollWidth > window.innerWidth,
                          eagerFetches: (window.__ccFetchLog || []).filter(u => u.includes("/api/sentinel/")),
                          errs: window.__pageErrs || [],
                        }))()"""
                    )
                    self.assertEqual(init_state["tabCount"], 12)
                    self.assertFalse(init_state["overflow"], f"Horizontal overflow at {width}x{height}")
                    self.assertEqual(init_state["eagerFetches"], [], f"Eager fetches: {init_state['eagerFetches']}")
                    self.assertEqual(init_state["errs"], [])

                # Open Control Center -> Privacy & Kernel tab -> verify 5 pillars + interactive ledger verification
                cdp.eval_js(
                    """(() => {
                      window.__siosControlCenter.open();
                      window.__siosControlCenter.setTab("privacy");
                    })()"""
                )
                cdp.eval_js(
                    _wait_js(
                        'document.querySelectorAll("#cc-sentinel-pillars .cc-sentinel-pillar-row").length === 5'
                    )
                )
                cdp.eval_js('document.getElementById("cc-sentinel-verify-btn").click()')
                cdp.eval_js(
                    _wait_js(
                        '(document.getElementById("cc-sentinel-chain-badge")?.textContent || "").includes("CHAIN VERIFIED") && !(document.getElementById("cc-sentinel-status-msg")?.hidden)'
                    )
                )
                live_state = cdp.eval_js(
                    """(() => ({
                      verdict: (document.getElementById("cc-sentinel-verdict-badge")?.textContent || "").trim(),
                      chain: (document.getElementById("cc-sentinel-chain-badge")?.textContent || "").trim(),
                      pillars: document.querySelectorAll("#cc-sentinel-pillars .cc-sentinel-pillar-row").length,
                      ledgerRows: document.querySelectorAll("#cc-sentinel-ledger-list .cc-sentinel-ledger-row").length,
                      overflow: document.documentElement.scrollWidth > window.innerWidth,
                      errs: window.__pageErrs || [],
                    }))()"""
                )
                self.assertIn(live_state["verdict"].upper(), ("ALL SYSTEMS SAFE", "NEEDS ONE QUICK CHECK"))
                self.assertIn("CHAIN VERIFIED", live_state["chain"].upper())
                self.assertEqual(live_state["pillars"], 5)
                self.assertEqual(live_state["ledgerRows"], 1)
                self.assertFalse(live_state["overflow"])
                self.assertEqual(live_state["errs"], [])
            finally:
                _stop_chrome(proc)
                srv.stop()


if __name__ == "__main__":
    unittest.main()
