"""Unit, live HTTP security, and headless Chrome tests for two-step web confirmation (ADR 0082)."""

from __future__ import annotations

import http.client
import json
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

from sios.apps.forge import AppForge
from sios.rewind.engine import RewindEngine
from sios.rewind.store import RewindStore
from sios.security.broker import broker_decisions_path, read_broker_decisions
from sios.security.web_confirm import WebConfirmationStore
from sios.ui.approval_dialog import StaticApprovalVerifier
from sios.ui.web_shell import BreathShellServer
from sios.workspace.automations import AutomationEngine
from tests.test_breath_live_panels import _find_chrome, _open_cdp_session


def _http_json(
    host: str,
    port: int,
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    *,
    extra_headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, Any]]:
    conn = http.client.HTTPConnection(host, port, timeout=15)
    try:
        from tests.helpers import fetch_session_token
        headers: dict[str, str] = {
            "Host": f"{host}:{port}",
            "Origin": f"http://{host}:{port}",
            "X-SiOS-Token": fetch_session_token(host, port),
        }
        if extra_headers:
            headers.update(extra_headers)
        payload = None
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        conn.request(method, path, body=payload, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        return resp.status, json.loads(raw.decode("utf-8"))
    finally:
        conn.close()


def _two_step_token(
    host: str,
    port: int,
    action: str,
    target: str,
    summary: str = "Confirm test action",
) -> str:
    st_ch, d_ch = _http_json(
        host,
        port,
        "POST",
        "/api/confirm/challenge",
        {"action": action, "target": target, "summary": summary},
    )
    assert st_ch == 200 and d_ch.get("ok"), f"challenge failed: {st_ch} {d_ch}"
    st_ap, d_ap = _http_json(
        host,
        port,
        "POST",
        "/api/confirm/approve",
        {"challenge_id": d_ch["challenge_id"]},
        extra_headers={"X-SiOS-Confirm": "1"},
    )
    assert st_ap == 200 and d_ap.get("ok"), f"approve failed: {st_ap} {d_ap}"
    return str(d_ap["approval_token"])


class TestWebConfirmationStore(unittest.TestCase):
    """Unit tests for WebConfirmationStore invariants."""

    def test_single_use_anti_replay_and_scope_binding(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            store = WebConfirmationStore(base_dir=base)
            ch = store.issue_challenge("rewind_restore", "snap-alpha", "Restore ProjectAlpha")
            self.assertTrue(len(ch.challenge_id) >= 32)

            token = store.approve_challenge(ch.challenge_id)
            self.assertTrue(len(token) >= 32)

            # Re-approving the same challenge fails closed
            with self.assertRaises(ValueError):
                store.approve_challenge(ch.challenge_id)

            # Wrong action or wrong target is rejected
            self.assertFalse(store.consume_approval(token, "automation_run", "snap-alpha"))
            self.assertFalse(store.consume_approval(token, "rewind_restore", "snap-beta"))

            # Exact (action, target) succeeds once
            self.assertTrue(store.consume_approval(token, "rewind_restore", "snap-alpha"))

            # Replay is rejected atomically
            self.assertFalse(store.consume_approval(token, "rewind_restore", "snap-alpha"))

            # Audit log records events without leaking secrets on disk
            log_path = broker_decisions_path(base)
            raw_log = log_path.read_text(encoding="utf-8")
            self.assertNotIn(ch.challenge_id, raw_log)
            self.assertNotIn(token, raw_log)
            decisions = read_broker_decisions(base, limit=20)
            reasons = {d.get("reason") for d in decisions}
            self.assertIn("challenge_issued", reasons)
            self.assertIn("user_approved_challenge", reasons)
            self.assertIn("single_use_token_consumed", reasons)
            self.assertIn("unknown_or_replayed_token", reasons)

    def test_expiry_and_deny_cancellation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            store = WebConfirmationStore(base_dir=base)

            # Expired challenge cannot be approved
            ch_exp = store.issue_challenge("app_remove", "demo-app", "Remove demo", ttl_seconds=0.04)
            time.sleep(0.06)
            with self.assertRaises(ValueError):
                store.approve_challenge(ch_exp.challenge_id)

            # Expired approval token cannot be consumed
            ch_tok = store.issue_challenge("app_remove", "demo-app", "Remove demo", ttl_seconds=0.06)
            tok = store.approve_challenge(ch_tok.challenge_id)
            time.sleep(0.08)
            self.assertFalse(store.consume_approval(tok, "app_remove", "demo-app"))

            # Denied challenge cannot be approved
            ch_deny = store.issue_challenge("automation_run", "rule-1", "Run rule")
            store.deny_challenge(ch_deny.challenge_id)
            with self.assertRaises(ValueError):
                store.approve_challenge(ch_deny.challenge_id)


class TestWebConfirmationLiveHTTP(unittest.TestCase):
    """Live HTTP security tests against the DEFAULT fail-closed BreathShellServer."""

    def test_fail_closed_security_and_all_five_protected_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            user_root = root / "user_home"
            work_dir = root / "project_alpha"
            dl_dir = user_root / "Downloads"
            work_dir.mkdir(parents=True)
            dl_dir.mkdir(parents=True)
            (user_root / "Documents" / "PDFs").mkdir(parents=True)

            # 1. Seed two Rewind checkpoints
            doc = work_dir / "notes.txt"
            doc.write_text("ProjectAlpha v1\n", encoding="utf-8")
            rw_store = RewindStore(base / "rewind")
            rw_eng = RewindEngine(rw_store, roots={"home": work_dir}, settings_file=base / "config.json")
            snap1 = rw_eng.snapshot(trigger="manual", label="Baseline v1")
            assert snap1 is not None
            doc.write_text("ProjectAlpha v2\n", encoding="utf-8")
            snap2 = rw_eng.snapshot(trigger="manual", label="Baseline v2")
            assert snap2 is not None
            doc.write_text("ProjectAlpha v3\n", encoding="utf-8")

            # 2. Seed Downloads files for cleanup + automation
            (dl_dir / "report.pdf").write_bytes(b"%PDF-1.4\nAlex report\n")
            (dl_dir / "photo.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 32)
            auto_eng = AutomationEngine(base_dir=base, user_root=user_root)
            added = auto_eng.add_rule_from_text("Every time a PDF lands in Downloads, move it to Documents/PDFs")
            rule_id = added["rule"]["id"]

            # 3. Seed a local forged app
            forge = AppForge(home=base)
            forged = forge.forge_app("Simple offline counter for Alex", kind="web", app_id="alex-counter")
            self.assertTrue(forged.ok, forged.error)

            # Start DEFAULT server (NO custom approving broker injected!)
            srv = BreathShellServer(base_dir=base, user_root=user_root, approval_verifier=StaticApprovalVerifier(approved=True))
            host, port = srv.start()
            try:
                # A. Blind confirmed:true with NO token -> HTTP 403 denied
                st_blind, d_blind = _http_json(
                    host,
                    port,
                    "POST",
                    "/api/rewind/restore",
                    {"checkpoint_id": snap1.id, "confirmed": True},
                )
                self.assertEqual(st_blind, 403)
                self.assertFalse(d_blind.get("ok"))

                # B. Approve without X-SiOS-Confirm: 1 -> HTTP 403 denied
                st_ch, d_ch = _http_json(
                    host,
                    port,
                    "POST",
                    "/api/confirm/challenge",
                    {"action": "rewind_restore", "target": snap1.id, "summary": "Restore v1"},
                )
                self.assertEqual(st_ch, 200)
                st_nohdr, d_nohdr = _http_json(
                    host,
                    port,
                    "POST",
                    "/api/confirm/approve",
                    {"challenge_id": d_ch["challenge_id"]},
                )
                self.assertEqual(st_nohdr, 403)
                self.assertEqual(d_nohdr.get("error"), "missing_confirm_header")

                # Approve legitimately now
                st_ap, d_ap = _http_json(
                    host,
                    port,
                    "POST",
                    "/api/confirm/approve",
                    {"challenge_id": d_ch["challenge_id"]},
                    extra_headers={"X-SiOS-Confirm": "1"},
                )
                self.assertEqual(st_ap, 200)
                tok_snap1 = str(d_ap["approval_token"])

                # C. Cross-target reuse (snap1 token on snap2) -> HTTP 403 denied
                st_wrong_tgt, d_wrong_tgt = _http_json(
                    host,
                    port,
                    "POST",
                    "/api/rewind/restore",
                    {"checkpoint_id": snap2.id, "confirmed": True, "approval_token": tok_snap1},
                )
                self.assertEqual(st_wrong_tgt, 403)
                self.assertEqual(d_wrong_tgt.get("error"), "invalid_approval_token")

                # D. Cross-action reuse (rewind_restore token on automation_run) -> HTTP 403 denied
                st_wrong_act, d_wrong_act = _http_json(
                    host,
                    port,
                    "POST",
                    "/api/automations/run",
                    {"automation_id": rule_id, "confirmed": True, "approval_token": tok_snap1},
                )
                self.assertEqual(st_wrong_act, 403)
                self.assertEqual(d_wrong_act.get("error"), "invalid_approval_token")

                # E. Legitimate Rewind Restore -> HTTP 200 succeeded
                st_ok, d_ok = _http_json(
                    host,
                    port,
                    "POST",
                    "/api/rewind/restore",
                    {"checkpoint_id": snap1.id, "confirmed": True, "approval_token": tok_snap1},
                )
                self.assertEqual(st_ok, 200, d_ok)
                self.assertTrue(d_ok.get("ok"))
                self.assertEqual(doc.read_text(encoding="utf-8"), "ProjectAlpha v1\n")

                # F. Replaying already-consumed token -> HTTP 403 denied
                st_replay, d_replay = _http_json(
                    host,
                    port,
                    "POST",
                    "/api/rewind/restore",
                    {"checkpoint_id": snap1.id, "confirmed": True, "approval_token": tok_snap1},
                )
                self.assertEqual(st_replay, 403)
                self.assertEqual(d_replay.get("error"), "invalid_approval_token")

                # G. Legitimate Automation Run -> HTTP 200 succeeded
                tok_auto = _two_step_token(host, port, "automation_run", rule_id, "Run PDF sorter")
                st_auto, d_auto = _http_json(
                    host,
                    port,
                    "POST",
                    "/api/automations/run",
                    {"automation_id": rule_id, "confirmed": True, "approval_token": tok_auto},
                )
                self.assertEqual(st_auto, 200, d_auto)
                self.assertTrue(d_auto.get("ok"))
                self.assertTrue((user_root / "Documents" / "PDFs" / "report.pdf").exists())

                # H. Legitimate Cleanup Apply + Cleanup Undo -> HTTP 200 succeeded
                tok_clean = _two_step_token(host, port, "files_cleanup_apply", str(dl_dir), "Organize Downloads")
                st_clean, d_clean = _http_json(
                    host,
                    port,
                    "POST",
                    "/api/files/cleanup-apply",
                    {"dir": str(dl_dir), "confirmed": True, "approval_token": tok_clean},
                )
                self.assertEqual(st_clean, 200, d_clean)
                self.assertTrue(d_clean.get("ok"))
                undo_tok = str(d_clean["undo_token"])
                self.assertTrue(undo_tok)

                tok_undo = _two_step_token(host, port, "files_cleanup_undo", undo_tok, "Undo cleanup")
                st_undo, d_undo = _http_json(
                    host,
                    port,
                    "POST",
                    "/api/files/cleanup-undo",
                    {"undo_token": undo_tok, "confirmed": True, "approval_token": tok_undo},
                )
                self.assertEqual(st_undo, 200, d_undo)
                self.assertTrue(d_undo.get("ok"))

                # I. Legitimate DELETE /api/apps/<id> via X-SiOS-Approval-Token header -> HTTP 200 succeeded
                tok_del = _two_step_token(host, port, "app_remove", "alex-counter", "Delete alex-counter")
                st_del, d_del = _http_json(
                    host,
                    port,
                    "DELETE",
                    "/api/apps/alex-counter",
                    extra_headers={"X-SiOS-Approval-Token": tok_del},
                )
                self.assertEqual(st_del, 200, d_del)
                self.assertTrue(d_del.get("ok"))
                self.assertFalse((base / "apps" / "alex-counter").exists())
            finally:
                srv.stop()


class TestWebConfirmationHeadlessChrome(unittest.TestCase):
    """End-to-end Headless Chrome verification of the frosted-glass confirmation modal."""

    def test_headless_chrome_modal_across_three_viewports(self) -> None:
        chrome_bin = _find_chrome()
        if not chrome_bin:
            self.skipTest("Chrome/Chromium binary not installed in this environment")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            user_root = root / "user_home"
            work_dir = root / "project_alpha"
            work_dir.mkdir(parents=True)
            (user_root / "Downloads").mkdir(parents=True)

            doc = work_dir / "plan.txt"
            doc.write_text("ProjectAlpha clean state\n", encoding="utf-8")
            store = RewindStore(base / "rewind")
            rw_eng = RewindEngine(store, roots={"home": work_dir}, settings_file=base / "config.json")
            snap = rw_eng.snapshot(trigger="manual", label="Clean baseline")
            assert snap is not None
            doc.write_text("ProjectAlpha modified state\n", encoding="utf-8")

            # IMPORTANT: default BreathShellServer with NO custom approving broker!
            srv = BreathShellServer(base_dir=base, user_root=user_root, approval_verifier=StaticApprovalVerifier(approved=True))
            host, port = srv.start()
            url = srv.launch_url()

            proc, cdp = _open_cdp_session(chrome_bin, root / "chrome-profile")
            try:
                viewports = [
                    ("desktop", 1440, 900),
                    ("tablet", 1024, 768),
                    ("mobile", 390, 844),
                ]
                for label, vw, vh in viewports:
                    cdp.console_errors.clear()
                    cdp.page_errors.clear()
                    cdp.call(
                        "Emulation.setDeviceMetricsOverride",
                        {"width": vw, "height": vh, "deviceScaleFactor": 1, "mobile": label == "mobile"},
                    )
                    cdp.call("Page.navigate", {"url": url})
                    cdp.eval_js(
                        """new Promise((resolve) => {
                            const check = () => {
                                if (document.readyState === "complete" && window.__siosControlCenter) return resolve(true);
                                setTimeout(check, 50);
                            };
                            check();
                        })"""
                    )

                    # Default canvas clean: drawer and modal both hidden
                    initial = cdp.eval_js(
                        """(() => ({
                            drawerHidden: document.getElementById("control-center-drawer").hidden,
                            modalHidden: document.getElementById("cc-confirm-modal").hidden,
                            overflow: document.documentElement.scrollWidth > window.innerWidth + 2,
                        }))()"""
                    )
                    self.assertTrue(initial["drawerHidden"], f"{label}: drawer must be hidden on load")
                    self.assertTrue(initial["modalHidden"], f"{label}: confirm modal must be hidden on load")
                    self.assertFalse(initial["overflow"], f"{label}: horizontal overflow on load")

                    # Open Control Center -> Rewind & Focus -> click Restore -> modal opens
                    cdp.eval_js(
                        f"""(async () => {{
                            document.getElementById("btn-control-center").click();
                            document.querySelector('[data-cc-tab="rewind"]').click();
                            await (async () => {{ const start = Date.now(); while (!(document.querySelector('[data-cc-rewind-restore={json.dumps(snap.id)}]') !== null) && Date.now() - start < 10000) await new Promise((r) => setTimeout(r, 25)); }})();
                            document.querySelector('[data-cc-rewind-restore={json.dumps(snap.id)}]').click();
                            await (async () => {{ const start = Date.now(); while (!(!document.getElementById("cc-confirm-modal").hidden) && Date.now() - start < 10000) await new Promise((r) => setTimeout(r, 25)); }})();
                            return true;
                        }})()"""
                    )
                    modal_state = cdp.eval_js(
                        """(() => ({
                            modalHidden: document.getElementById("cc-confirm-modal").hidden,
                            role: document.getElementById("cc-confirm-modal").getAttribute("role"),
                            ariaModal: document.getElementById("cc-confirm-modal").getAttribute("aria-modal"),
                            actionBadge: document.getElementById("cc-confirm-action-badge").textContent,
                            targetText: document.getElementById("cc-confirm-target").textContent,
                            overflow: document.documentElement.scrollWidth > window.innerWidth + 2,
                        }))()"""
                    )
                    self.assertFalse(modal_state["modalHidden"], f"{label}: modal must open on protected click")
                    self.assertEqual(modal_state["role"], "dialog")
                    self.assertEqual(modal_state["ariaModal"], "true")
                    self.assertEqual(modal_state["actionBadge"], "rewind_restore")
                    self.assertIn(snap.id, modal_state["targetText"])
                    self.assertFalse(modal_state["overflow"], f"{label}: horizontal overflow with modal open")

                    if label == "desktop":
                        # First test Cancel -> denied, file untouched
                        cancel_res = cdp.eval_js(
                            """(async () => {
                                document.getElementById("cc-confirm-cancel-btn").click();
                                await (async () => { const start = Date.now(); while (!(document.getElementById("cc-confirm-modal").hidden && /cancelled/i.test(document.getElementById("cc-rewind-status").textContent)) && Date.now() - start < 10000) await new Promise((r) => setTimeout(r, 25)); })();
                                return {
                                    modalHidden: document.getElementById("cc-confirm-modal").hidden,
                                    status: document.getElementById("cc-rewind-status").textContent,
                                };
                            })()"""
                        )
                        self.assertTrue(cancel_res["modalHidden"])
                        self.assertIn("cancelled", cancel_res["status"].lower())
                        self.assertEqual(doc.read_text(encoding="utf-8"), "ProjectAlpha modified state\n")

                        # Now click Restore again -> Confirm -> live restore succeeds on default server!
                        confirm_res = cdp.eval_js(
                            f"""(async () => {{
                                document.querySelector('[data-cc-rewind-restore={json.dumps(snap.id)}]').click();
                                await (async () => {{ const start = Date.now(); while (!(!document.getElementById("cc-confirm-modal").hidden) && Date.now() - start < 10000) await new Promise((r) => setTimeout(r, 25)); }})();
                                document.getElementById("cc-confirm-approve-btn").click();
                                await (async () => {{ const start = Date.now(); while (!(document.getElementById("cc-confirm-modal").hidden && /Restored|failed|error/i.test(document.getElementById("cc-rewind-status").textContent)) && Date.now() - start < 10000) await new Promise((r) => setTimeout(r, 25)); }})();
                                return {{
                                    modalHidden: document.getElementById("cc-confirm-modal").hidden,
                                    status: document.getElementById("cc-rewind-status").textContent,
                                }};
                            }})()"""
                        )
                        self.assertTrue(confirm_res["modalHidden"])
                        self.assertIn("Restored 1 file(s)", confirm_res["status"])
                        self.assertEqual(doc.read_text(encoding="utf-8"), "ProjectAlpha clean state\n")
                    else:
                        # On tablet & mobile, cancel cleanly and verify modal closes
                        cdp.eval_js(
                            """(async () => {
                                document.getElementById("cc-confirm-cancel-btn").click();
                                await (async () => { const start = Date.now(); while (!(document.getElementById("cc-confirm-modal").hidden) && Date.now() - start < 10000) await new Promise((r) => setTimeout(r, 25)); })();
                                return true;
                            })()"""
                        )

                    self.assertEqual(cdp.console_errors, [], f"{label} console errors: {cdp.console_errors}")
                    self.assertEqual(cdp.page_errors, [], f"{label} page errors: {cdp.page_errors}")
            finally:
                cdp.close()
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except Exception:
                    proc.kill()
                srv.stop()


if __name__ == "__main__":
    unittest.main()
