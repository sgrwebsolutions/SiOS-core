"""Comprehensive tests for Upgrade 68: Offline Catch-Up Queue & Verifiable Weekly Privacy Receipt (ADR 0144)."""

from __future__ import annotations

import ast
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from sios.cli import build_parser
from sios.core.chat_router import route_chat_message
from sios.core.command_palette import search_palette
from sios.core.nlu_intent import classify_semantic_intent
from sios.core.offline_catchup_receipt import (
    MAX_QUEUED_ITEMS,
    STATE_FILENAME,
    build_weekly_privacy_receipt,
    clear_catchup_queue,
    dismiss_catchup_item,
    get_catchup_plan,
    mark_offline_since,
    mark_online_now,
    queue_offline_item,
    verify_privacy_receipt,
)
from sios.core.personal_backup import ALLOWLISTED_PERSONAL_STORES, create_backup_bundle
from sios.core.rewind_hub import (
    SOURCE_LABELS,
    apply_rewind_undo,
    list_rewind_timeline,
    request_rewind_undo,
)
from sios.ui.perf_recovery_api import verify_protected_core
from sios.ui.web_shell import BreathShellServer


def _wait_js(expr: str, timeout_ms: int = 8000) -> str:
    return f"""new Promise((resolve, reject) => {{
      const start = Date.now();
      const tick = () => {{
        try {{
          if ({expr}) return resolve(true);
        }} catch (_e) {{}}
        if (Date.now() - start > {timeout_ms}) return reject(new Error("timeout waiting for: " + {json.dumps(expr)}));
        setTimeout(tick, 50);
      }};
      tick();
    }})"""


def _http_json(
    url: str,
    *,
    method: str = "GET",
    token: str | None = None,
    body: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    headers: dict[str, str] = {"Accept": "application/json"}
    if token:
        headers["X-SiOS-Token"] = token
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")
    req = Request(url, data=data, headers=headers, method=method)
    try:
        with urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw)
        except Exception:
            parsed = {"raw": raw}
        return exc.code, parsed


class TestOfflineCatchupAndWeeklyPrivacyReceipt(unittest.TestCase):
    def test_secret_path_refusal_token_scrubbing_and_chmod_600(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            for secret_target in (
                "~/.ssh/id_rsa",
                "/home/alex/.env",
                "/home/alex/Documents/passwords.txt",
                "~/.aws/credentials",
            ):
                res = queue_offline_item(
                    "custom",
                    f"Sync {secret_target}",
                    target=secret_target,
                    sios_home=base,
                )
                self.assertFalse(res["ok"])
                self.assertFalse(res["queued"])
                self.assertEqual(res["reason"], "secret_path_blocked")

            # Safe item with secret token in hint gets scrubbed
            safe = queue_offline_item(
                "app_install",
                "Install VLC player",
                action_hint="use token=ghp_1234567890abcdef12345",
                target="vlc",
                sios_home=base,
            )
            self.assertTrue(safe["ok"])
            self.assertTrue(safe["queued"])
            self.assertNotIn("ghp_1234567890abcdef12345", safe["item"]["action_hint"])
            self.assertIn("[REDACTED]", safe["item"]["action_hint"])

            state_file = base / STATE_FILENAME
            self.assertTrue(state_file.is_file())
            mode = stat.S_IMODE(state_file.stat().st_mode)
            self.assertEqual(mode, 0o600, f"Expected 0o600, got {oct(mode)}")

    def test_deduplication_30_item_cap_offline_span_plan_dismiss_clear(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            # Mark offline 10 days ago
            ten_days_ago = (datetime.now(timezone.utc) - timedelta(days=10)).isoformat()
            off_res = mark_offline_since(ten_days_ago, sios_home=base)
            self.assertTrue(off_res["ok"])
            self.assertGreaterEqual(off_res["days_offline"], 9.9)

            # Deduplication
            r1 = queue_offline_item("app_install", "Install Blender", sios_home=base)
            self.assertTrue(r1["queued"])
            r1_dup = queue_offline_item("app_install", "Install Blender", sios_home=base)
            self.assertTrue(r1_dup["ok"])
            self.assertFalse(r1_dup["queued"])
            self.assertTrue(r1_dup["deduplicated"])
            self.assertEqual(r1_dup["queue_count"], 1)

            # Priority grouping & preview_only=True
            queue_offline_item("improvement_check", "Check signed kernel updates", sios_home=base)
            queue_offline_item("model_refresh", "Refresh local speech model", sios_home=base)
            plan = get_catchup_plan(sios_home=base)
            self.assertTrue(plan["ok"])
            self.assertTrue(plan["preview_only"])
            self.assertEqual(plan["queue_count"], 3)
            self.assertGreaterEqual(plan["days_offline"], 9.9)
            self.assertEqual(plan["groups"][0]["kind"], "improvement_check")
            self.assertEqual(plan["groups"][1]["kind"], "app_install")
            self.assertEqual(plan["groups"][2]["kind"], "model_refresh")
            for item in plan["items"]:
                self.assertTrue(item["preview_step"])

            # Dismiss 1 item
            d_res = dismiss_catchup_item(r1["item"]["id"], sios_home=base)
            self.assertTrue(d_res["ok"])
            self.assertEqual(d_res["queue_count"], 2)

            # Mark online now
            on_res = mark_online_now(sios_home=base)
            self.assertTrue(on_res["ok"])
            self.assertIsNone(on_res["offline_since"])
            self.assertIsNotNone(on_res["last_online"])
            self.assertGreaterEqual(on_res["previous_days_offline"], 9.9)

            # Clear queue
            c_res = clear_catchup_queue(sios_home=base)
            self.assertTrue(c_res["ok"])
            self.assertEqual(c_res["cleared_count"], 2)
            self.assertEqual(get_catchup_plan(sios_home=base)["queue_count"], 0)

            # 30-item cap
            for i in range(MAX_QUEUED_ITEMS + 5):
                queue_offline_item("custom", f"Deferred task #{i}", sios_home=base)
            capped_plan = get_catchup_plan(sios_home=base)
            self.assertEqual(capped_plan["queue_count"], MAX_QUEUED_ITEMS)

    def test_weekly_privacy_receipt_real_data_and_tamper_detection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            # Empty SIOS_HOME: all dynamic counts must be honestly 0
            rec0 = build_weekly_privacy_receipt(days=7, sios_home=base)
            self.assertTrue(rec0["ok"])
            self.assertEqual(rec0["receipt_version"], 1)
            self.assertEqual(rec0["period_days"], 7)
            self.assertEqual(rec0["local_inventory"]["continuity_items"], 0)
            self.assertEqual(rec0["local_inventory"]["file_snapshots"], 0)
            self.assertEqual(rec0["local_inventory"]["offline_catchup_queued"], 0)
            self.assertEqual(rec0["local_inventory"]["rewind_hub_sources"], len(SOURCE_LABELS))
            self.assertEqual(rec0["local_inventory"]["personal_backup_stores"], len(ALLOWLISTED_PERSONAL_STORES))
            self.assertEqual(rec0["guard_checks"], 0)
            self.assertFalse(rec0["ants_p2p"]["enabled"])
            self.assertTrue(rec0["ants_p2p"]["local_only_mode"])
            self.assertTrue(rec0["guarantees"]["zero_cloud_telemetry"])
            self.assertTrue(rec0["guarantees"]["local_state_chmod_600"])
            self.assertTrue(rec0["guarantees"]["secret_paths_never_indexed"])
            self.assertTrue(rec0["guarantees"]["manual_approval_required_for_network_catchup"])
            self.assertIn("SHA-256 Digest:", rec0["plain_text"])

            v0 = verify_privacy_receipt(rec0)
            self.assertTrue(v0["valid"])
            self.assertEqual(v0["expected_digest"], v0["actual_digest"])

            # Mutating any single field must fail SHA-256 verification
            tampered = dict(rec0)
            tampered["guard_checks"] = 42
            vt = verify_privacy_receipt(tampered)
            self.assertFalse(vt["valid"])
            self.assertNotEqual(vt["expected_digest"], vt["actual_digest"])

            # Add real local state and verify counts update honestly
            queue_offline_item("custom", "Blocked ~/.ssh/id_rsa", target="~/.ssh/id_rsa", sios_home=base)
            queue_offline_item("app_install", "Install GIMP", sios_home=base)
            rec1 = build_weekly_privacy_receipt(days=7, sios_home=base)
            self.assertEqual(rec1["local_inventory"]["offline_catchup_queued"], 1)
            self.assertEqual(rec1["guard_checks"], 1)
            self.assertTrue(verify_privacy_receipt(rec1)["valid"])

    def test_rewind_hub_24th_subsystem_and_personal_backup_14th_store(self) -> None:
        self.assertIn("offline_catchup", SOURCE_LABELS)
        self.assertGreaterEqual(len(SOURCE_LABELS), 24)
        self.assertIn("offline_catchup.json", ALLOWLISTED_PERSONAL_STORES)
        self.assertGreaterEqual(len(ALLOWLISTED_PERSONAL_STORES), 14)

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            q = queue_offline_item("app_install", "Install Audacity", sios_home=base)
            item_id = q["item"]["id"]
            dismiss_catchup_item(item_id, sios_home=base)
            self.assertEqual(get_catchup_plan(sios_home=base)["queue_count"], 0)

            tl = list_rewind_timeline(limit=20, base_dir=base)
            oc_entries = [e for e in tl.get("entries", []) if e.get("source") == "offline_catchup" and e.get("reversible")]
            self.assertTrue(oc_entries, f"Expected offline_catchup entries in Rewind Hub: {tl}")

            # Undo the dismiss via two-step Rewind Hub confirm token
            dismiss_entry = oc_entries[0]
            req = request_rewind_undo("offline_catchup", dismiss_entry["entry_id"], base_dir=base)
            self.assertTrue(req.get("ok"), req)
            applied = apply_rewind_undo(req["confirm_token"], base_dir=base)
            self.assertTrue(applied.get("ok"), applied)
            self.assertEqual(get_catchup_plan(sios_home=base)["queue_count"], 1)

            # Personal Backup includes offline_catchup.json
            bundle = create_backup_bundle(label="U68 backup", sios_home=base)
            self.assertTrue(bundle.get("ok"), bundle)
            self.assertIn("offline_catchup.json", bundle.get("stores_included", []))

    def test_nlu_chat_router_and_command_palette(self) -> None:
        self.assertEqual(classify_semantic_intent("offline catch up")[0], "offline_catchup")
        self.assertEqual(classify_semantic_intent("what did I queue offline")[0], "offline_catchup")
        self.assertEqual(classify_semantic_intent("weekly privacy receipt")[0], "privacy_receipt")
        self.assertEqual(classify_semantic_intent("prove my privacy")[0], "privacy_receipt")

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            r_cu = route_chat_message("offline catch up", base_dir=base)
            self.assertEqual(r_cu.intent, "offline_catchup_plan")
            self.assertTrue(r_cu.data.get("preview_only"))

            r_q = route_chat_message("what did I queue offline", base_dir=base)
            self.assertEqual(r_q.intent, "offline_catchup_plan")

            r_wpr = route_chat_message("weekly privacy receipt", base_dir=base)
            self.assertEqual(r_wpr.intent, "weekly_privacy_receipt")
            self.assertTrue(r_wpr.data["verification"]["valid"])

            r_pmp = route_chat_message("prove my privacy", base_dir=base)
            self.assertEqual(r_pmp.intent, "privacy_receipt")

            pal_cu = search_palette("Offline catch-up plan", sios_home=base)
            self.assertTrue(any(it.get("id") == "cap:offline_catchup_plan" for it in pal_cu.get("items", [])))
            pal_pr = search_palette("Weekly privacy receipt", sios_home=base)
            self.assertTrue(any(it.get("id") == "cap:weekly_privacy_receipt" for it in pal_pr.get("items", [])))

    def test_cli_lazy_commands_and_import_speed(self) -> None:
        parser = build_parser()
        with tempfile.TemporaryDirectory() as td:
            old_home = os.environ.get("SIOS_HOME")
            os.environ["SIOS_HOME"] = td
            try:
                def run_cli(argv: list[str]) -> tuple[int, dict[str, Any]]:
                    ns = parser.parse_args(argv)
                    buf = io.StringIO()
                    with redirect_stdout(buf):
                        rc = ns.func(ns)
                    return rc, json.loads(buf.getvalue())

                rc_add, out_add = run_cli(["catchup", "add", "--kind", "app_install", "Install", "Krita", "--json"])
                self.assertEqual(rc_add, 0, out_add)
                self.assertTrue(out_add["queued"])

                rc_st, out_st = run_cli(["catchup", "status", "--json"])
                self.assertEqual(rc_st, 0, out_st)
                self.assertTrue(out_st["catchup_plan"]["preview_only"])
                self.assertEqual(out_st["catchup_plan"]["queue_count"], 1)

                rc_pr, out_pr = run_cli(["privacy-receipt", "--verify", "--json"])
                self.assertEqual(rc_pr, 0, out_pr)
                self.assertTrue(out_pr["verification"]["valid"])
                self.assertEqual(out_pr["receipt"]["local_inventory"]["offline_catchup_queued"], 1)

                rc_cl, out_cl = run_cli(["catchup", "clear", "--json"])
                self.assertEqual(rc_cl, 0, out_cl)
                self.assertEqual(out_cl["plan_cleared_count"], 1)
            finally:
                if old_home is None:
                    os.environ.pop("SIOS_HOME", None)
                else:
                    os.environ["SIOS_HOME"] = old_home

        # Measure fresh subprocess import sios.cli speed (must be <= 45 ms median)
        repo = Path(__file__).resolve().parents[1]
        env = dict(os.environ)
        env["PYTHONPATH"] = str(repo / "src")
        times_ms: list[float] = []
        for _ in range(3):
            out = subprocess.check_output(
                [sys.executable, "-c", "import time; t0=time.perf_counter(); import sios.cli; print((time.perf_counter()-t0)*1000)"],
                env=env,
                text=True,
            )
            times_ms.append(float(out.strip()))
        median_ms = sorted(times_ms)[1]
        self.assertLessEqual(median_ms, 45.0, f"import sios.cli too slow: {times_ms}")

    def test_authenticated_web_api_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            base.mkdir()
            home.mkdir()
            srv = BreathShellServer(base_dir=base, user_root=home)
            host, port = srv.start()
            url_base = f"http://{host}:{port}"
            try:
                # Unauthenticated requests must be rejected
                st_u1, _ = _http_json(f"{url_base}/api/catchup/summary")
                self.assertIn(st_u1, (401, 403))
                st_u2, _ = _http_json(f"{url_base}/api/catchup/queue", method="POST", body={"kind": "custom", "title": "hi"})
                self.assertIn(st_u2, (401, 403))

                tok = srv.session_token

                # Queue secret path -> 403
                st_sec, r_sec = _http_json(
                    f"{url_base}/api/catchup/queue",
                    method="POST",
                    token=tok,
                    body={"kind": "custom", "title": "Check ~/.ssh/id_rsa", "target": "~/.ssh/id_rsa"},
                )
                self.assertEqual(st_sec, 403, r_sec)
                self.assertEqual(r_sec["reason"], "secret_path_blocked")

                # Queue safe item -> 200
                st_q, r_q = _http_json(
                    f"{url_base}/api/catchup/queue",
                    method="POST",
                    token=tok,
                    body={"kind": "app_install", "title": "Install Inkscape", "action_hint": "Flatpak"},
                )
                self.assertEqual(st_q, 200, r_q)
                self.assertTrue(r_q["queued"])
                item_id = r_q["item"]["id"]

                # GET /api/catchup/summary
                st_s, r_s = _http_json(f"{url_base}/api/catchup/summary", token=tok)
                self.assertEqual(st_s, 200, r_s)
                self.assertTrue(r_s["preview_only"])
                self.assertEqual(r_s["queue_count"], 1)

                # GET /api/privacy/receipt + POST /api/privacy/receipt/verify
                st_pr, r_pr = _http_json(f"{url_base}/api/privacy/receipt", token=tok)
                self.assertEqual(st_pr, 200, r_pr)
                self.assertTrue(r_pr["ok"])
                self.assertTrue(r_pr["weekly_verification"]["valid"])
                self.assertEqual(r_pr["weekly_receipt"]["local_inventory"]["offline_catchup_queued"], 1)

                st_v, r_v = _http_json(
                    f"{url_base}/api/privacy/receipt/verify",
                    method="POST",
                    token=tok,
                    body={"receipt": r_pr["weekly_receipt"]},
                )
                self.assertEqual(st_v, 200, r_v)
                self.assertTrue(r_v["valid"])

                # POST /api/catchup/dismiss
                st_d, r_d = _http_json(
                    f"{url_base}/api/catchup/dismiss",
                    method="POST",
                    token=tok,
                    body={"item_id": item_id},
                )
                self.assertEqual(st_d, 200, r_d)
                self.assertEqual(r_d["queue_count"], 0)

                # Queue another then POST /api/catchup/clear
                _http_json(
                    f"{url_base}/api/catchup/queue",
                    method="POST",
                    token=tok,
                    body={"kind": "model_refresh", "title": "Refresh embeddings"},
                )
                st_c, r_c = _http_json(
                    f"{url_base}/api/catchup/clear",
                    method="POST",
                    token=tok,
                    body={"scope": "plan", "all": True},
                )
                self.assertEqual(st_c, 200, r_c)
                self.assertEqual(r_c["cleared_count"], 1)
            finally:
                srv.stop()

    def test_code_hygiene_ast_and_protected_manifest(self) -> None:
        repo = Path(__file__).resolve().parents[1]
        src_path = repo / "src/sios/core/offline_catchup_receipt.py"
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

    def test_headless_chrome_cards_two_viewports(self) -> None:
        from tests.test_breath_live_panels import _stop_chrome
        from tests.test_hybrid_mode_and_live_setup import _FETCH_LOG, _find_chrome, _open_cdp_session

        chrome = _find_chrome()
        if not chrome:
            self.skipTest("Headless Chrome not installed")

        with tempfile.TemporaryDirectory(prefix="sios-u68-chrome-") as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            base.mkdir()
            home.mkdir()
            queue_offline_item("app_install", "Install VLC", action_hint="Check Flatpak", sios_home=base)
            queue_offline_item("improvement_check", "Check signed updates", sios_home=base)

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
                            'document.readyState === "complete" && Boolean(window.__siosControlCenter) && Boolean(document.getElementById("cc-offline-catchup-plan-card")) && Boolean(document.getElementById("cc-weekly-privacy-receipt-card"))'
                        )
                    )
                    init_state = cdp.eval_js(
                        """(() => ({
                          tabCount: document.querySelectorAll(".cc-tab").length,
                          overflow: document.documentElement.scrollWidth > window.innerWidth,
                          eagerFetches: (window.__ccFetchLog || []).filter(u => u.includes("/api/catchup") || u.includes("/api/privacy/receipt")),
                          errs: window.__pageErrs || [],
                        }))()"""
                    )
                    self.assertEqual(init_state["tabCount"], 12)
                    self.assertFalse(init_state["overflow"], f"Horizontal overflow at {width}x{height}")
                    self.assertEqual(init_state["eagerFetches"], [], f"Eager fetches on load: {init_state['eagerFetches']}")
                    self.assertEqual(init_state["errs"], [])

                # Open Control Center -> Backup & Phone tab -> verify Offline Catch-Up Plan card
                cdp.eval_js(
                    """(() => {
                      window.__siosControlCenter.open();
                      window.__siosControlCenter.setTab("backup");
                    })()"""
                )
                cdp.eval_js(
                    _wait_js(
                        'document.querySelectorAll("#cc-catchup-plan-list .cc-item").length >= 2'
                    )
                )
                backup_state = cdp.eval_js(
                    """(() => ({
                      items: document.querySelectorAll("#cc-catchup-plan-list .cc-item").length,
                      badge: (document.getElementById("cc-catchup-plan-badge")?.textContent || "").trim(),
                      overflow: document.documentElement.scrollWidth > window.innerWidth,
                      errs: window.__pageErrs || [],
                    }))()"""
                )
                self.assertEqual(backup_state["items"], 2)
                self.assertIn("2 QUEUED", backup_state["badge"])
                self.assertFalse(backup_state["overflow"])
                self.assertEqual(backup_state["errs"], [])

                # Switch to Privacy & Kernel tab -> verify Weekly Privacy Receipt card & click Verify receipt
                cdp.eval_js(
                    """(() => {
                      window.__siosControlCenter.setTab("privacy");
                    })()"""
                )
                cdp.eval_js(
                    _wait_js(
                        'document.querySelectorAll("#cc-weekly-pr-inventory .cc-item").length >= 6 && (document.getElementById("cc-weekly-pr-digest")?.textContent || "").length > 30'
                    )
                )
                cdp.eval_js('document.getElementById("cc-weekly-pr-verify-btn").click()')
                cdp.eval_js(
                    _wait_js(
                        '!(document.getElementById("cc-weekly-pr-status-msg")?.hidden) && (document.getElementById("cc-weekly-pr-status-msg")?.textContent || "").includes("Verified")'
                    )
                )
                priv_state = cdp.eval_js(
                    """(() => ({
                      rows: document.querySelectorAll("#cc-weekly-pr-inventory .cc-item").length,
                      badge: (document.getElementById("cc-weekly-pr-badge")?.textContent || "").trim(),
                      status: (document.getElementById("cc-weekly-pr-status-msg")?.textContent || "").trim(),
                      overflow: document.documentElement.scrollWidth > window.innerWidth,
                      errs: window.__pageErrs || [],
                    }))()"""
                )
                self.assertGreaterEqual(priv_state["rows"], 6)
                self.assertEqual(priv_state["badge"], "SHA-256 VERIFIED")
                self.assertIn("Verified", priv_state["status"])
                self.assertFalse(priv_state["overflow"])
                self.assertEqual(priv_state["errs"], [])
            finally:
                _stop_chrome(proc)
                srv.stop()


if __name__ == "__main__":
    unittest.main()
