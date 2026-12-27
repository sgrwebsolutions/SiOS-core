"""Tests for Self-Improvement Lab, Safe Signed Updates, Manual-Mode Helper & CLI Hygiene (ADR 0086)."""

from __future__ import annotations

import ast
import http.client
import json
from pathlib import Path
import tempfile
import time
import unittest
from typing import Any

from sios.cli import build_parser
from sios.ui.approval_dialog import StaticApprovalVerifier
from sios.ui.web_shell import BreathShellServer
from sios.updates.tuf import (
    UpdateUnit,
    generate_maintainer_key,
    make_root_metadata,
    make_snapshot_metadata,
    make_targets_metadata,
    make_timestamp_metadata,
    sign_metadata,
)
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
        payload = b""
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
            headers["Content-Length"] = str(len(payload))
        if extra_headers:
            headers.update(extra_headers)
        conn.request(method, path, body=payload if body is not None else None, headers=headers)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", errors="replace")
        return resp.status, json.loads(raw) if raw.strip() else {}
    finally:
        conn.close()


def _two_step_token(host: str, port: int, action: str, target: str) -> str:
    st1, d1 = _http_json(
        host,
        port,
        "POST",
        "/api/confirm/challenge",
        {"action": action, "target": target, "summary": f"Confirm {action} on {target}"},
    )
    assert st1 == 200, f"challenge failed: {st1} {d1}"
    st2, d2 = _http_json(
        host,
        port,
        "POST",
        "/api/confirm/approve",
        {"challenge_id": d1["challenge_id"]},
        extra_headers={"X-SiOS-Confirm": "1"},
    )
    assert st2 == 200, f"approve failed: {st2} {d2}"
    return str(d2["approval_token"])


def _build_signed_update_fixture(base: Path) -> tuple[Path, Path]:
    """Create an anchored Ed25519 trusted_root.json and a valid signed TUF update bundle."""
    upd_dir = base / "updates"
    staged_dir = upd_dir / "staged"
    staged_dir.mkdir(parents=True, exist_ok=True)

    signer, pub = generate_maintainer_key(label="release-alex")
    keys = {signer.node_id: pub}
    roles = {
        role: {"keyids": [signer.node_id], "threshold": 1}
        for role in ("root", "targets", "snapshot", "timestamp")
    }

    root_meta = sign_metadata(
        make_root_metadata(version=1, keys=keys, roles=roles, expires_days=30),
        [signer],
    )
    root_path = upd_dir / "trusted_root.json"
    root_path.write_text(json.dumps(root_meta, indent=2) + "\n", encoding="utf-8")

    unit = UpdateUnit(
        name="projectalpha-runtime-patch",
        kind="recipe",
        version="1.0.1",
        files={"runtime/patch.txt": "ProjectAlpha verified update payload\n"},
        summary="Routine signed patch for ProjectAlpha",
    )
    targets_meta = sign_metadata(
        make_targets_metadata(version=1, units=[unit], expires_days=30),
        [signer],
    )
    snapshot_meta = sign_metadata(
        make_snapshot_metadata(version=1, targets_meta=targets_meta, expires_days=7),
        [signer],
    )
    timestamp_meta = sign_metadata(
        make_timestamp_metadata(version=1, snapshot_meta=snapshot_meta, expires_hours=24),
        [signer],
    )

    bundle_path = staged_dir / "projectalpha-1.0.1.json"
    bundle_path.write_text(
        json.dumps(
            {
                "timestamp": timestamp_meta,
                "snapshot": snapshot_meta,
                "targets": targets_meta,
                "unit": unit.to_dict(),
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    return root_path, bundle_path


class TestSelfImproveUpdatesHelperAPI(unittest.TestCase):
    def test_self_improve_live_settings_cycle_and_rollback_gating(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "sios_home"
            base.mkdir(parents=True, exist_ok=True)
            srv = BreathShellServer(base_dir=base, approval_verifier=StaticApprovalVerifier(approved=True))
            host, port = srv.start()
            try:
                # 1. Live status
                st, live = _http_json(host, port, "GET", "/api/self-improve/live")
                self.assertEqual(st, 200)
                self.assertTrue(live["ok"])
                self.assertEqual(live["mode"], "local")
                self.assertEqual(live["sandbox"]["backend"], "bwrap")
                self.assertTrue(live["safety_invariants"]["sandbox_mandatory"])
                self.assertIsInstance(live["history"], list)

                # 2. Local mode hard-blocks share_via_ants: true (HTTP 403)
                st_ants, d_ants = _http_json(
                    host, port, "POST", "/api/self-improve/settings", {"share_via_ants": True}
                )
                self.assertEqual(st_ants, 403)
                self.assertEqual(d_ants["error"], "ants_share_blocked_in_local_mode")

                # 3. Safety-invariant bypass attempt rejected (HTTP 403)
                st_safe, d_safe = _http_json(
                    host, port, "POST", "/api/self-improve/settings", {"disable_sandbox": True}
                )
                self.assertEqual(st_safe, 403)
                self.assertEqual(d_safe["error"], "safety_invariant_immutable")

                # 4. Atomic pause + approval_required update succeeds
                st_set, d_set = _http_json(
                    host,
                    port,
                    "POST",
                    "/api/self-improve/settings",
                    {"paused": True, "approval_required": True},
                )
                self.assertEqual(st_set, 200)
                self.assertFalse(d_set["active"])
                self.assertTrue(d_set["settings"]["paused"])
                self.assertTrue(d_set["settings"]["approval_required"])

                # Unpause for cycle run
                st_unp, _ = _http_json(
                    host, port, "POST", "/api/self-improve/settings", {"paused": False}
                )
                self.assertEqual(st_unp, 200)

                # 5. Blind cycle rejected with HTTP 403
                st_bc, d_bc = _http_json(
                    host, port, "POST", "/api/self-improve/cycle", {"confirmed": True}
                )
                self.assertEqual(st_bc, 403)
                self.assertEqual(d_bc["error"], "approval_token_required")

                # 6. Two-step confirmed cycle runs honestly (no_candidates on clean telemetry)
                tok_cyc = _two_step_token(host, port, "self_improve_cycle", "self_improve_lab")
                st_c, d_c = _http_json(
                    host,
                    port,
                    "POST",
                    "/api/self-improve/cycle",
                    {"confirmed": True, "approval_token": tok_cyc},
                )
                self.assertEqual(st_c, 200)
                self.assertTrue(d_c["ok"])
                self.assertIn(d_c["status"], {"no_candidates", "deferred", "applied", "rejected", "pending_approval"})

                # 7. Blind rollback rejected with HTTP 403
                st_br, d_br = _http_json(
                    host, port, "POST", "/api/self-improve/rollback", {"confirmed": True}
                )
                self.assertEqual(st_br, 403)
                self.assertEqual(d_br["error"], "approval_token_required")

                # 8. Two-step confirmed rollback succeeds honestly (nothing applied -> rolled_back False)
                tok_rb = _two_step_token(host, port, "self_improve_rollback", "last_improvement")
                st_r, d_r = _http_json(
                    host,
                    port,
                    "POST",
                    "/api/self-improve/rollback",
                    {"confirmed": True, "approval_token": tok_rb},
                )
                self.assertEqual(st_r, 200)
                self.assertTrue(d_r["ok"])
                self.assertFalse(d_r["rolled_back"])
                self.assertIn("no applied", d_r["message"].lower())

                # 9. Connected mode allows share_via_ants: true
                (base / "config.json").write_text(json.dumps({"mode": "connected"}), encoding="utf-8")
                st_conn, d_conn = _http_json(
                    host, port, "POST", "/api/self-improve/settings", {"share_via_ants": True}
                )
                self.assertEqual(st_conn, 200)
                self.assertTrue(d_conn["settings"]["share_via_ants"])
            finally:
                srv.stop()

    def test_updates_status_and_cryptographic_verification_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "sios_home"
            base.mkdir(parents=True, exist_ok=True)
            _root_path, bundle_path = _build_signed_update_fixture(base)

            srv = BreathShellServer(base_dir=base, approval_verifier=StaticApprovalVerifier(approved=True))
            host, port = srv.start()
            try:
                # 1. Live updates status
                st, upd = _http_json(host, port, "GET", "/api/updates/status")
                self.assertEqual(st, 200)
                self.assertTrue(upd["ok"])
                self.assertEqual(upd["mode"], "local")
                self.assertFalse(upd["network_fetch_allowed"])
                self.assertTrue(upd["ed25519_trust"]["ready"])
                self.assertEqual(upd["staged"]["count"], 1)
                self.assertTrue(upd["rollback"]["rewind_ready"])

                # 2. Valid Ed25519-signed bundle verifies read-only (HTTP 200)
                st_v, d_v = _http_json(
                    host, port, "POST", "/api/updates/verify", {"bundle_path": str(bundle_path)}
                )
                self.assertEqual(st_v, 200)
                self.assertTrue(d_v["verified"])
                self.assertTrue(d_v["read_only"])
                self.assertEqual(d_v["unit_name"], "projectalpha-runtime-patch")

                # 3. Tampered bundle content fails closed (HTTP 403)
                tampered_path = base / "updates" / "staged" / "tampered.json"
                raw_bundle = json.loads(bundle_path.read_text(encoding="utf-8"))
                raw_bundle["unit"]["files"]["runtime/patch.txt"] = "TAMPERED PAYLOAD\n"
                tampered_path.write_text(json.dumps(raw_bundle), encoding="utf-8")

                st_t, d_t = _http_json(
                    host, port, "POST", "/api/updates/verify", {"bundle_path": str(tampered_path)}
                )
                self.assertEqual(st_t, 403)
                self.assertFalse(d_t["verified"])

                # 4. Unsigned bundle fails closed (HTTP 403)
                unsigned_path = base / "updates" / "staged" / "unsigned.json"
                raw_unsigned = json.loads(bundle_path.read_text(encoding="utf-8"))
                raw_unsigned["targets"]["signatures"] = []
                unsigned_path.write_text(json.dumps(raw_unsigned), encoding="utf-8")

                st_u, d_u = _http_json(
                    host, port, "POST", "/api/updates/verify", {"bundle_path": str(unsigned_path)}
                )
                self.assertEqual(st_u, 403)
                self.assertFalse(d_u["verified"])

                # 5. Symlink bundle path fails closed (HTTP 403)
                sym_path = base / "updates" / "staged" / "link.json"
                sym_path.symlink_to(bundle_path)
                st_s, d_s = _http_json(
                    host, port, "POST", "/api/updates/verify", {"bundle_path": str(sym_path)}
                )
                self.assertEqual(st_s, 403)
                self.assertFalse(d_s["verified"])
            finally:
                srv.stop()

    def test_helper_status_and_toggle_privacy_safe(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "sios_home"
            base.mkdir(parents=True, exist_ok=True)
            srv = BreathShellServer(base_dir=base, approval_verifier=StaticApprovalVerifier(approved=True))
            host, port = srv.start()
            try:
                st0, d0 = _http_json(host, port, "GET", "/api/helper/status")
                self.assertEqual(st0, 200)
                self.assertTrue(d0["ok"])
                self.assertFalse(d0["privacy"]["screen_data_left_pc"])
                self.assertTrue(d0["privacy"]["sensitive_windows_redacted"])
                self.assertEqual(d0["privacy"]["cloud_egress_bytes"], 0)

                st1, d1 = _http_json(host, port, "POST", "/api/helper/toggle", {"enabled": False})
                self.assertEqual(st1, 200)
                self.assertFalse(d1["enabled"])

                st2, d2 = _http_json(host, port, "GET", "/api/helper/status")
                self.assertEqual(st2, 200)
                self.assertFalse(d2["enabled"])

                st3, d3 = _http_json(host, port, "POST", "/api/helper/toggle", {"enabled": True})
                self.assertEqual(st3, 200)
                self.assertTrue(d3["enabled"])
            finally:
                srv.stop()

    def test_cli_hygiene_and_modular_function_lengths(self) -> None:
        parser = build_parser()
        args = parser.parse_args(["improve", "--journal"])
        self.assertEqual(args.command, "improve")
        self.assertTrue(args.journal)

        repo_root = Path(__file__).resolve().parents[1]
        for rel in ("src/sios/cli.py", "src/sios/ui/self_improve_api.py"):
            tree = ast.parse((repo_root / rel).read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    length = (node.end_lineno or node.lineno) - node.lineno + 1
                    self.assertLessEqual(
                        length,
                        250,
                        f"{rel}:{node.name} is {length} lines (> 250)",
                    )


class TestSelfImproveUpdatesHeadlessChrome(unittest.TestCase):
    def test_self_improve_tab_across_viewports(self) -> None:
        chrome = _find_chrome()
        if chrome is None:
            self.skipTest("Headless Chrome not installed")

        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "sios_home"
            base.mkdir(parents=True, exist_ok=True)
            _build_signed_update_fixture(base)

            srv = BreathShellServer(base_dir=base, approval_verifier=StaticApprovalVerifier(approved=True))
            host, port = srv.start()
            proc, cdp = _open_cdp_session(chrome, Path(td) / "chrome-profile")
            try:
                viewports = [
                    ("desktop", 1440, 900),
                    ("tablet", 1024, 768),
                    ("mobile", 390, 844),
                ]
                for label, width, height in viewports:
                    cdp.console_errors.clear()
                    cdp.page_errors.clear()
                    cdp.call(
                        "Emulation.setDeviceMetricsOverride",
                        {
                            "width": width,
                            "height": height,
                            "deviceScaleFactor": 1,
                            "mobile": width < 600,
                        },
                    )
                    cdp.call("Page.navigate", {"url": srv.launch_url()})
                    time.sleep(0.35)

                    # Default canvas clean & drawer closed on load
                    initial = cdp.eval_js(
                        """(() => {
                          const drawer = document.getElementById("control-center-drawer");
                          return {
                            drawerHidden: Boolean(drawer && drawer.hidden),
                            overflow: document.documentElement.scrollWidth - window.innerWidth,
                          };
                        })()"""
                    )
                    self.assertTrue(initial["drawerHidden"], f"{label}: drawer should stay closed on load")
                    self.assertLessEqual(initial["overflow"], 1, f"{label}: initial overflow")

                    # Open Control Center and switch to Self-Improve tab
                    cdp.eval_js(
                        """(() => {
                          document.getElementById("btn-control-center").click();
                          document.querySelector('.cc-tab[data-cc-tab="self-improve"]').click();
                        })()"""
                    )

                    # Wait for metrics to populate
                    loaded = cdp.eval_js(
                        """new Promise((resolve) => {
                          const wait = () => {
                            const si = document.getElementById("cc-si-metrics")?.textContent || "";
                            const upd = document.getElementById("cc-upd-metrics")?.textContent || "";
                            const hlp = document.getElementById("cc-helper-metrics")?.textContent || "";
                            if (si.includes("Lab Status") && upd.includes("Ed25519 Trust") && hlp.includes("Sensitive Guard")) {
                              resolve({
                                si,
                                upd,
                                hlp,
                                overflow: document.documentElement.scrollWidth - window.innerWidth,
                              });
                            } else {
                              setTimeout(wait, 40);
                            }
                          };
                          wait();
                        })"""
                    )
                    self.assertIn("Lab Status", loaded["si"])
                    self.assertIn("Root v1", loaded["upd"])
                    self.assertIn("Redacted", loaded["hlp"])
                    self.assertLessEqual(loaded["overflow"], 1, f"{label}: overflow on self-improve tab")

                    # Toggle approval_required and verify bundle on desktop viewport
                    if label == "desktop":
                        toggle_res = cdp.eval_js(
                            """new Promise((resolve) => {
                              const cb = document.getElementById("cc-si-approval-toggle");
                              cb.checked = !cb.checked;
                              cb.dispatchEvent(new Event("change", { bubbles: true }));
                              const wait = () => {
                                const msg = (document.getElementById("cc-si-status")?.textContent || "").trim();
                                if (msg.includes("Settings updated")) {
                                  resolve(msg);
                                } else {
                                  setTimeout(wait, 40);
                                }
                              };
                              wait();
                            })"""
                        )
                        self.assertIn("Settings updated", toggle_res)

                        verify_res = cdp.eval_js(
                            """new Promise((resolve) => {
                              document.getElementById("cc-upd-verify-btn").click();
                              const wait = () => {
                                const msg = (document.getElementById("cc-upd-verify-status")?.textContent || "").trim();
                                if (msg.includes("Verified Ed25519")) {
                                  resolve(msg);
                                } else {
                                  setTimeout(wait, 40);
                                }
                              };
                              wait();
                            })"""
                        )
                        self.assertIn("Verified Ed25519", verify_res)

                        helper_res = cdp.eval_js(
                            """new Promise((resolve) => {
                              const cb = document.getElementById("cc-helper-enabled-toggle");
                              cb.checked = !cb.checked;
                              cb.dispatchEvent(new Event("change", { bubbles: true }));
                              const wait = () => {
                                const msg = (document.getElementById("cc-helper-status")?.textContent || "").trim();
                                if (msg.includes("Manual-Mode Struggle Helper")) {
                                  resolve(msg);
                                } else {
                                  setTimeout(wait, 40);
                                }
                              };
                              wait();
                            })"""
                        )
                        self.assertIn("Manual-Mode Struggle Helper", helper_res)

                    self.assertEqual(cdp.console_errors, [], f"{label}: console errors: {cdp.console_errors}")
                    self.assertEqual(cdp.page_errors, [], f"{label}: page errors: {cdp.page_errors}")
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
