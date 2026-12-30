"""Live HTTP, PermissionBroker, and headless Chrome tests for Rewind, Workspaces/Focus & Automations (ADR 0081)."""

from __future__ import annotations

import http.client
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from sios.rewind.engine import RewindEngine
from sios.rewind.store import RewindStore
from sios.security.broker import PermissionBroker
from sios.ui.approval_dialog import StaticApprovalVerifier
from sios.ui.web_shell import BreathShellServer
from sios.workspace.automations import AutomationEngine
from sios.workspace.modes import WorkspaceStore
from tests.test_breath_live_panels import _find_chrome, _open_cdp_session


def _http_json(
    host: str,
    port: int,
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    conn = http.client.HTTPConnection(host, port, timeout=15)
    try:
        from tests.helpers import fetch_session_token
        headers: dict[str, str] = {"Host": f"{host}:{port}", "Origin": f"http://{host}:{port}", "X-SiOS-Token": fetch_session_token(host, port)}
        payload = None
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
            headers["Origin"] = f"http://{host}:{port}"
        conn.request(method, path, body=payload, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        return resp.status, json.loads(raw.decode("utf-8"))
    finally:
        conn.close()


def _tree_fingerprint(root: Path) -> list[tuple[str, int, int]]:
    items: list[tuple[str, int, int]] = []
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root).as_posix()
        st = p.lstat()
        size = st.st_size if p.is_file() else -1
        items.append((rel, size, st.st_mtime_ns))
    return items


class TestRewindWorkspacesAndAutomationsShell(unittest.TestCase):
    def test_rewind_timeline_readonly_preview_broker_and_restore(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            work_dir = root / "project_alpha"
            work_dir.mkdir(parents=True)
            doc = work_dir / "notes.txt"
            doc.write_text("ProjectAlpha v1 baseline content\n", encoding="utf-8")

            store = RewindStore(base / "rewind")
            engine = RewindEngine(store, roots={"home": work_dir}, settings_file=base / "config.json")
            snap1 = engine.snapshot(trigger="manual", label="Before v2 edit")
            self.assertIsNotNone(snap1)
            assert snap1 is not None

            # Modify file after checkpoint
            doc.write_text("ProjectAlpha v2 modified content (to be rewound)\n", encoding="utf-8")

            # 1. Fail-closed server (default broker has confirm=None -> denies)
            srv_closed = BreathShellServer(base_dir=base, approval_verifier=StaticApprovalVerifier(approved=True))
            host, port = srv_closed.start()
            try:
                st_tl, d_tl = _http_json(host, port, "GET", "/api/rewind/timeline")
                self.assertEqual(st_tl, 200)
                self.assertTrue(d_tl["ok"])
                self.assertEqual(d_tl["count"], 1)
                self.assertEqual(d_tl["checkpoints"][0]["id"], snap1.id)
                self.assertEqual(d_tl["checkpoints"][0]["label"], "Before v2 edit")
                self.assertTrue(d_tl["checkpoints"][0]["protected_core_ok"])

                # Preview MUST be strictly read-only (zero disk mutation)
                before_fp = _tree_fingerprint(root)
                st_prev, d_prev = _http_json(host, port, "POST", "/api/rewind/preview", {"checkpoint_id": snap1.id})
                after_fp = _tree_fingerprint(root)
                self.assertEqual(st_prev, 200)
                self.assertTrue(d_prev["ok"])
                self.assertTrue(d_prev["read_only"])
                self.assertTrue(d_prev["protected_core_untouched"])
                self.assertIn("home:notes.txt", d_prev["files_to_restore"])
                self.assertEqual(before_fp, after_fp, "Preview must perform zero disk mutation")

                # Restore without confirmed=True -> 403
                st_nc, d_nc = _http_json(host, port, "POST", "/api/rewind/restore", {"checkpoint_id": snap1.id})
                self.assertEqual(st_nc, 403)
                self.assertEqual(d_nc["error"], "permission_denied")

                # Restore with confirmed=True but fail-closed broker -> 403
                st_fc, d_fc = _http_json(
                    host,
                    port,
                    "POST",
                    "/api/rewind/restore",
                    {"checkpoint_id": snap1.id, "confirmed": True},
                )
                self.assertEqual(st_fc, 403)
                self.assertEqual(d_fc["error"], "permission_denied")
                self.assertIn("v2 modified", doc.read_text(encoding="utf-8"))
            finally:
                srv_closed.stop()

            # 2. Approving broker -> restore rolls back file & creates pre_rewind safety checkpoint
            approving_broker = PermissionBroker(confirm=lambda _prompt: True, base_dir=base)
            srv_open = BreathShellServer(base_dir=base, permission_broker=approving_broker, approval_verifier=StaticApprovalVerifier(approved=True))
            host, port = srv_open.start()
            try:
                st_res, d_res = _http_json(
                    host,
                    port,
                    "POST",
                    "/api/rewind/restore",
                    {"checkpoint_id": snap1.id, "confirmed": True},
                )
                self.assertEqual(st_res, 200)
                self.assertTrue(d_res["ok"])
                self.assertEqual(d_res["files_restored"], 1)
                self.assertTrue(d_res["pre_rewind_snapshot_id"])
                self.assertEqual(doc.read_text(encoding="utf-8"), "ProjectAlpha v1 baseline content\n")

                # Timeline now includes the pre_rewind safety checkpoint
                st_tl2, d_tl2 = _http_json(host, port, "GET", "/api/rewind/timeline")
                self.assertEqual(st_tl2, 200)
                self.assertEqual(d_tl2["count"], 2)
                ids = [c["id"] for c in d_tl2["checkpoints"]]
                self.assertIn(d_res["pre_rewind_snapshot_id"], ids)
            finally:
                srv_open.stop()

    def test_workspaces_and_focus_gaming_mode_switching_and_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "sios_home"
            ws_store = WorkspaceStore(base_dir=base)
            ws_store.save_workspace("ProjectAlpha Dev", apps=["editor", "terminal"])
            ws_store.save_workspace("Deep Research", apps=["browser", "notes"])

            srv = BreathShellServer(base_dir=base, approval_verifier=StaticApprovalVerifier(approved=True))
            host, port = srv.start()
            try:
                st_get, d_get = _http_json(host, port, "GET", "/api/workspaces")
                self.assertEqual(st_get, 200)
                self.assertTrue(d_get["ok"])
                self.assertEqual(d_get["mode"], "normal")
                self.assertEqual(len(d_get["workspaces"]), 2)

                # Invalid mode rejected honestly
                st_bad, d_bad = _http_json(host, port, "POST", "/api/workspaces/switch", {"mode": "turbo_invalid"})
                self.assertEqual(st_bad, 400)
                self.assertEqual(d_bad["error"], "invalid_mode")

                # Unknown workspace rejected honestly
                st_nf, d_nf = _http_json(host, port, "POST", "/api/workspaces/switch", {"workspace": "does-not-exist"})
                self.assertEqual(st_nf, 404)
                self.assertEqual(d_nf["error"], "workspace_not_found")

                # Switch workspace + Focus mode
                st_sw, d_sw = _http_json(
                    host,
                    port,
                    "POST",
                    "/api/workspaces/switch",
                    {"workspace": "projectalpha-dev", "mode": "focus"},
                )
                self.assertEqual(st_sw, 200)
                self.assertEqual(d_sw["active_workspace"], "projectalpha-dev")
                self.assertEqual(d_sw["mode"], "focus")
                self.assertTrue(d_sw["mode_state"]["flags"]["dnd_enabled"])

                # Switch to Gaming mode
                st_gm, d_gm = _http_json(host, port, "POST", "/api/workspaces/switch", {"mode": "gaming"})
                self.assertEqual(st_gm, 200)
                self.assertEqual(d_gm["mode"], "gaming")
                self.assertTrue(d_gm["mode_state"]["flags"]["ants_gossip_paused"])
            finally:
                srv.stop()

            # Verify persistence across server restart
            srv2 = BreathShellServer(base_dir=base, approval_verifier=StaticApprovalVerifier(approved=True))
            host2, port2 = srv2.start()
            try:
                st_p, d_p = _http_json(host2, port2, "GET", "/api/workspaces")
                self.assertEqual(st_p, 200)
                self.assertEqual(d_p["active_workspace"], "projectalpha-dev")
                self.assertEqual(d_p["mode"], "gaming")

                # Return to Normal mode restores flags cleanly
                st_n, d_n = _http_json(host2, port2, "POST", "/api/workspaces/switch", {"mode": "normal"})
                self.assertEqual(st_n, 200)
                self.assertEqual(d_n["mode"], "normal")
                self.assertFalse(d_n["mode_state"]["flags"]["dnd_enabled"])
            finally:
                srv2.stop()

    def test_local_automations_listing_broker_and_approved_run(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            user_root = root / "user_home"
            (user_root / "Downloads").mkdir(parents=True)
            (user_root / "Documents" / "PDFs").mkdir(parents=True)
            pdf_file = user_root / "Downloads" / "alex_report.pdf"
            pdf_file.write_bytes(b"%PDF-1.4\nProjectAlpha\n")

            eng = AutomationEngine(base_dir=base, user_root=user_root)
            added = eng.add_rule_from_text("Every time a PDF lands in Downloads, move it to Documents/PDFs")
            self.assertTrue(added["ok"])
            rule_id = added["rule"]["id"]

            # 1. Fail-closed server denies without confirmed=True and when broker denies
            srv_closed = BreathShellServer(base_dir=base, user_root=user_root, approval_verifier=StaticApprovalVerifier(approved=True))
            host, port = srv_closed.start()
            try:
                st_ls, d_ls = _http_json(host, port, "GET", "/api/automations")
                self.assertEqual(st_ls, 200)
                self.assertEqual(d_ls["count"], 1)
                self.assertEqual(d_ls["automations"][0]["id"], rule_id)
                self.assertTrue(d_ls["automations"][0]["enabled"])

                st_nc, d_nc = _http_json(host, port, "POST", "/api/automations/run", {"automation_id": rule_id})
                self.assertEqual(st_nc, 403)
                self.assertEqual(d_nc["error"], "permission_denied")

                st_fc, d_fc = _http_json(
                    host,
                    port,
                    "POST",
                    "/api/automations/run",
                    {"automation_id": rule_id, "confirmed": True},
                )
                self.assertEqual(st_fc, 403)
                self.assertEqual(d_fc["error"], "permission_denied")
                self.assertTrue(pdf_file.exists())
            finally:
                srv_closed.stop()

            # 2. Approved run executes automation and creates Rewind snapshot
            approving_broker = PermissionBroker(confirm=lambda _prompt: True, base_dir=base)
            srv_open = BreathShellServer(base_dir=base, permission_broker=approving_broker, user_root=user_root, approval_verifier=StaticApprovalVerifier(approved=True))
            host, port = srv_open.start()
            try:
                st_run, d_run = _http_json(
                    host,
                    port,
                    "POST",
                    "/api/automations/run",
                    {"automation_id": rule_id, "confirmed": True},
                )
                self.assertEqual(st_run, 200)
                self.assertTrue(d_run["ok"])
                self.assertEqual(d_run["result"]["moved"], 1)
                self.assertTrue(d_run["rewind_snapshot_id"])
                self.assertFalse(pdf_file.exists())
                self.assertTrue((user_root / "Documents" / "PDFs" / "alex_report.pdf").exists())
            finally:
                srv_open.stop()

    def test_headless_chrome_rewind_focus_tab_across_viewports(self) -> None:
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
            (user_root / "Documents" / "PDFs").mkdir(parents=True)

            doc = work_dir / "plan.txt"
            doc.write_text("ProjectAlpha initial plan\n", encoding="utf-8")
            store = RewindStore(base / "rewind")
            rw_eng = RewindEngine(store, roots={"home": work_dir}, settings_file=base / "config.json")
            snap = rw_eng.snapshot(trigger="manual", label="Clean baseline")
            assert snap is not None
            doc.write_text("ProjectAlpha changed plan\n", encoding="utf-8")

            ws_store = WorkspaceStore(base_dir=base)
            ws_store.save_workspace("ProjectAlpha Dev", apps=["editor"])
            ws_store.save_workspace("Alex Notes", apps=["notes"])

            (user_root / "Downloads" / "sample.pdf").write_bytes(b"%PDF-1.4\nSample\n")
            auto_eng = AutomationEngine(base_dir=base, user_root=user_root)
            added = auto_eng.add_rule_from_text("Every time a PDF lands in Downloads, move it to Documents/PDFs")
            rule_id = added["rule"]["id"]

            approving_broker = PermissionBroker(confirm=lambda _prompt: True, base_dir=base)
            srv = BreathShellServer(base_dir=base, permission_broker=approving_broker, user_root=user_root, approval_verifier=StaticApprovalVerifier(approved=True))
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

                    default_state = cdp.eval_js(
                        """(() => ({
                            drawerHidden: document.getElementById("control-center-drawer").hidden,
                            overflow: document.documentElement.scrollWidth > window.innerWidth + 2,
                        }))()"""
                    )
                    self.assertTrue(default_state["drawerHidden"], f"{label}: drawer must be hidden on load")
                    self.assertFalse(default_state["overflow"], f"{label}: unexpected horizontal overflow on load")

                    cdp.eval_js(
                        """(async () => {
                            document.getElementById("btn-control-center").click();
                            document.querySelector('[data-cc-tab="rewind"]').click();
                            await (async () => { const start = Date.now(); while (!(!document.querySelector('[data-cc-panel="rewind"]').hidden && document.getElementById("cc-rewind-timeline").textContent.includes("Clean baseline") && document.getElementById("cc-workspaces-list").textContent.includes("ProjectAlpha Dev") && document.getElementById("cc-automations-list").textContent.includes("Move .PDF")) && Date.now() - start < 10000) await new Promise((r) => setTimeout(r, 25)); })();
                            return true;
                        })()"""
                    )
                    tab_state = cdp.eval_js(
                        """(() => ({
                            panelHidden: document.querySelector('[data-cc-panel="rewind"]').hidden,
                            tabSelected: document.querySelector('[data-cc-tab="rewind"]').getAttribute("aria-selected"),
                            overflow: document.documentElement.scrollWidth > window.innerWidth + 2,
                            timelineText: document.getElementById("cc-rewind-timeline").textContent,
                            wsText: document.getElementById("cc-workspaces-list").textContent,
                            autoText: document.getElementById("cc-automations-list").textContent,
                        }))()"""
                    )
                    self.assertFalse(tab_state["panelHidden"], f"{label}: Rewind & Focus panel must be visible")
                    self.assertEqual(tab_state["tabSelected"], "true")
                    self.assertFalse(tab_state["overflow"], f"{label}: unexpected horizontal overflow in drawer")
                    self.assertIn("Clean baseline", tab_state["timelineText"])
                    self.assertIn("ProjectAlpha Dev", tab_state["wsText"])
                    self.assertIn("Move .PDF", tab_state["autoText"])

                    if label == "desktop":
                        res_ui = cdp.eval_js(
                            f"""(async () => {{
                                document.querySelector('[data-cc-mode="focus"]').click();
                                await (async () => {{ const start = Date.now(); while (!(document.getElementById("cc-focus-mode-badge").textContent === "focus") && Date.now() - start < 10000) await new Promise((r) => setTimeout(r, 25)); }})();
                                const modeBadge = document.getElementById("cc-focus-mode-badge").textContent;

                                document.querySelector('[data-cc-rewind-preview={json.dumps(snap.id)}]').click();
                                await (async () => {{ const start = Date.now(); while (!(document.getElementById("cc-rewind-preview-box").textContent.includes("home:plan.txt")) && Date.now() - start < 10000) await new Promise((r) => setTimeout(r, 25)); }})();
                                const previewText = document.getElementById("cc-rewind-preview-box").textContent;

                                document.querySelector('[data-cc-rewind-restore={json.dumps(snap.id)}]').click();
                                await (async () => {{ const start = Date.now(); while (!(!document.getElementById("cc-confirm-modal").hidden) && Date.now() - start < 10000) await new Promise((r) => setTimeout(r, 25)); }})();
                                document.getElementById("cc-confirm-approve-btn").click();
                                await (async () => {{ const start = Date.now(); while (!(document.getElementById("cc-confirm-modal").hidden && /Restored|failed|blocked|error/i.test(document.getElementById("cc-rewind-status").textContent)) && Date.now() - start < 10000) await new Promise((r) => setTimeout(r, 25)); }})();
                                const restoreStatus = document.getElementById("cc-rewind-status").textContent;

                                document.querySelector('[data-cc-auto-run={json.dumps(rule_id)}]').click();
                                await (async () => {{ const start = Date.now(); while (!(!document.getElementById("cc-confirm-modal").hidden) && Date.now() - start < 10000) await new Promise((r) => setTimeout(r, 25)); }})();
                                document.getElementById("cc-confirm-approve-btn").click();
                                await (async () => {{ const start = Date.now(); while (!(document.getElementById("cc-confirm-modal").hidden && /Ran '|cancelled|blocked|failed|error/i.test(document.getElementById("cc-automations-status").textContent)) && Date.now() - start < 10000) await new Promise((r) => setTimeout(r, 25)); }})();
                                const autoStatus = document.getElementById("cc-automations-status").textContent;

                                return {{ modeBadge, previewText, restoreStatus, autoStatus }};
                            }})()"""
                        )
                        self.assertEqual(res_ui["modeBadge"], "focus")
                        self.assertIn("home:plan.txt", res_ui["previewText"])
                        self.assertIn("Restored 1 file(s)", res_ui["restoreStatus"])
                        self.assertIn("moved 1", res_ui["autoStatus"])
                        self.assertEqual(doc.read_text(encoding="utf-8"), "ProjectAlpha initial plan\n")
                        self.assertTrue((user_root / "Documents" / "PDFs" / "sample.pdf").exists())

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
