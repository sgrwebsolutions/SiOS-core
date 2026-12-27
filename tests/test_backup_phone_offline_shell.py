"""Live HTTP security, validation, and Headless Chrome tests for Encrypted Backups,
ISO-18004 Phone Pairing QR, and Offline Catch-Up Queue in Breath Evolved (ADR 0084)."""

from __future__ import annotations

import base64
import http.client
import json
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

from sios.backup._crypto_compat import x25519_exchange, x25519_generate
from sios.offline.queue import OfflineGoalQueue
from sios.phone.pairing import PhonePairingManager, b64u_decode, b64u_encode, compute_pair_proof, _derive_pair_keys
from sios.phone.qr import encode_qr_matrix
from sios.ui.approval_dialog import StaticApprovalVerifier
from sios.ui.web_shell import BreathShellServer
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
    summary: str = "Confirm protected action",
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


class TestBackupPhoneOfflineLiveHTTP(unittest.TestCase):
    """Live HTTP security & functionality tests against default fail-closed BreathShellServer."""

    def test_backup_status_verify_and_two_step_run_with_secret_exclusion(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "sios_home"
            docs = Path(td) / "docs"
            base.mkdir(parents=True, exist_ok=True)
            docs.mkdir(parents=True, exist_ok=True)

            # Seed generic placeholder data (Alex / ProjectAlpha) + nested secret folder
            (docs / "project_alpha_notes.txt").write_text(
                "ProjectAlpha milestone notes by Alex.\n" * 20, encoding="utf-8"
            )
            ssh_dir = docs / ".ssh"
            ssh_dir.mkdir(parents=True, exist_ok=True)
            (ssh_dir / "id_rsa").write_text("PRIVATE-KEY-PLACEHOLDER", encoding="utf-8")

            srv = BreathShellServer(base_dir=base, user_root=docs, approval_verifier=StaticApprovalVerifier(approved=True))
            host, port = srv.start()
            try:
                # 1. GET /api/backup/status on fresh repo -> honest zeros
                st0, d0 = _http_json(host, port, "GET", "/api/backup/status")
                self.assertEqual(st0, 200)
                self.assertTrue(d0.get("ok"))
                self.assertEqual(d0["snapshot_count"], 0)
                self.assertEqual(d0["chunk_count"], 0)
                self.assertEqual(d0["deduplicated_bytes"], 0)

                # 2. POST /api/backup/verify on empty repo -> honest empty status
                stv0, dv0 = _http_json(host, port, "POST", "/api/backup/verify", {})
                self.assertEqual(stv0, 200)
                self.assertTrue(dv0.get("empty"))
                self.assertFalse(dv0.get("verified"))

                # 3. Blind POST /api/backup/run without approval_token -> HTTP 403
                stb, db = _http_json(
                    host,
                    port,
                    "POST",
                    "/api/backup/run",
                    {"source_dir": str(docs), "confirmed": True},
                )
                self.assertEqual(stb, 403)
                self.assertEqual(db.get("error"), "approval_token_required")

                # 4. Direct secret folder target -> HTTP 403
                tok_sec = _two_step_token(host, port, "backup_run", str(ssh_dir.resolve()))
                sts, ds = _http_json(
                    host,
                    port,
                    "POST",
                    "/api/backup/run",
                    {"source_dir": str(ssh_dir), "confirmed": True, "approval_token": tok_sec},
                )
                self.assertEqual(sts, 403)
                self.assertFalse(ds.get("ok"))

                # 5. Legitimate two-step confirmed backup run -> HTTP 200 real encrypted snapshot
                resolved_docs = str(docs.resolve())
                tok = _two_step_token(host, port, "backup_run", resolved_docs)
                strun, drun = _http_json(
                    host,
                    port,
                    "POST",
                    "/api/backup/run",
                    {"source_dir": resolved_docs, "confirmed": True, "approval_token": tok},
                )
                self.assertEqual(strun, 200, f"Backup run failed: {strun} {drun}")
                self.assertTrue(drun.get("ok"))
                self.assertTrue(drun.get("snapshot_id"))
                self.assertEqual(drun.get("files_backed_up"), 1)
                self.assertGreaterEqual(int(drun.get("skipped_secret_paths", 0)), 1)
                self.assertTrue(drun["sealed_key"]["sealed"])
                self.assertFalse(drun["sealed_key"]["plaintext_present"])
                self.assertFalse((base / "backup" / "vault.json").exists())

                # 6. Replay of consumed approval_token -> HTTP 403
                strep, drep = _http_json(
                    host,
                    port,
                    "POST",
                    "/api/backup/run",
                    {"source_dir": resolved_docs, "confirmed": True, "approval_token": tok},
                )
                self.assertEqual(strep, 403)
                self.assertEqual(drep.get("error"), "invalid_approval_token")

                # 7. Read-only POST /api/backup/verify -> verified True!
                stv1, dv1 = _http_json(host, port, "POST", "/api/backup/verify", {})
                self.assertEqual(stv1, 200)
                self.assertTrue(dv1.get("verified"), f"Verify failed: {dv1}")
                self.assertTrue(dv1.get("signature_ok"))
                self.assertTrue(dv1.get("decryption_ready"))
                self.assertEqual(dv1.get("files_checked"), 1)
                self.assertGreaterEqual(int(dv1.get("chunks_checked", 0)), 1)

                # 8. GET /api/backup/status reflects real snapshot & dedup bytes
                st1, d1 = _http_json(host, port, "GET", "/api/backup/status")
                self.assertEqual(st1, 200)
                self.assertEqual(d1["snapshot_count"], 1)
                self.assertGreater(d1["chunk_count"], 0)
                self.assertGreater(d1["deduplicated_bytes"], 0)
                self.assertTrue(d1["sealed_key"]["sealed"])
            finally:
                srv.stop()

    def test_phone_status_iso_qr_and_two_step_revoke(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "sios_home"
            base.mkdir(parents=True, exist_ok=True)

            srv = BreathShellServer(base_dir=base, approval_verifier=StaticApprovalVerifier(approved=True))
            host, port = srv.start()
            try:
                # 1. GET /api/phone/status -> E2EE & sealed key
                st0, d0 = _http_json(host, port, "GET", "/api/phone/status")
                self.assertEqual(st0, 200)
                self.assertTrue(d0.get("ok"))
                self.assertTrue(d0["e2ee"]["enabled"])
                self.assertTrue(d0["sealed_key"]["sealed"])
                self.assertFalse(d0["sealed_key"]["plaintext_present"])
                self.assertFalse((base / "phone" / "pc_x25519.json").exists())

                # 2. POST /api/phone/pair-qr -> genuine ISO-18004 QR SVG
                stq, dq = _http_json(
                    host,
                    port,
                    "POST",
                    "/api/phone/pair-qr",
                    {"lan_url": f"http://{host}:{port}"},
                )
                self.assertEqual(stq, 200)
                self.assertTrue(dq.get("ok"))
                self.assertTrue(dq.get("qr_svg_b64"))
                self.assertIn("/pair#code=", dq.get("pair_url", ""))
                self.assertRegex(dq.get("short_code", ""), r"^[A-Z0-9]{4}-[A-Z0-9]{4}$")

                svg_text = base64.b64decode(dq["qr_svg_b64"]).decode("utf-8")
                self.assertIn("<svg", svg_text)
                self.assertIn("<rect", svg_text)
                mat = encode_qr_matrix(dq["pair_url"])
                self.assertGreaterEqual(len(mat), 21)
                self.assertEqual(len(mat), len(mat[0]))

                # 3. Pair a real device via PhonePairingManager on the same phone store
                pm = PhonePairingManager(base_dir=base / "phone")
                ch = pm.create_pairing_challenge(f"http://{host}:{port}")
                phone_priv, phone_pub = x25519_generate()
                pc_pub_raw = b64u_decode(ch["payload"]["pc_x25519_pub"])
                shared = x25519_exchange(phone_priv, pc_pub_raw)
                nonce_raw = b64u_decode(ch["nonce"])
                _, auth_key = _derive_pair_keys(shared, nonce_raw)
                proof = compute_pair_proof(auth_key, ch["nonce"], phone_pub, pc_pub_raw)
                paired = pm.complete_pairing(
                    nonce=ch["nonce"],
                    phone_x25519_pub_b64=b64u_encode(phone_pub),
                    proof_mac_b64=proof,
                    phone_name="Alex-Phone",
                )
                dev_id = paired.device_id

                st1, d1 = _http_json(host, port, "GET", "/api/phone/status")
                self.assertEqual(st1, 200)
                self.assertEqual(d1["active_count"], 1)

                # 4. Blind DELETE without approval_token -> HTTP 403
                stbl, dbl = _http_json(
                    host,
                    port,
                    "DELETE",
                    f"/api/phone/device/{dev_id}",
                    {"confirmed": True},
                )
                self.assertEqual(stbl, 403)
                self.assertEqual(dbl.get("error"), "approval_token_required")

                # 5. Two-step confirmed DELETE -> HTTP 200 revoked
                tok = _two_step_token(host, port, "phone_revoke", dev_id)
                stdel, ddel = _http_json(
                    host,
                    port,
                    "DELETE",
                    f"/api/phone/device/{dev_id}",
                    {"confirmed": True, "approval_token": tok},
                )
                self.assertEqual(stdel, 200)
                self.assertTrue(ddel.get("revoked"))

                st2, d2 = _http_json(host, port, "GET", "/api/phone/status")
                self.assertEqual(st2, 200)
                self.assertEqual(d2["active_count"], 0)
                self.assertEqual(d2["revoked_count"], 1)
            finally:
                srv.stop()

    def test_offline_queue_local_mode_block_and_connected_two_step_sync(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "sios_home"
            base.mkdir(parents=True, exist_ok=True)
            q = OfflineGoalQueue(base_dir=base / "offline")
            q.enqueue("ProjectAlpha summary sync", priority="user_goal", estimated_mb=1.5)

            srv = BreathShellServer(base_dir=base, approval_verifier=StaticApprovalVerifier(approved=True))
            host, port = srv.start()
            try:
                # 1. Default local mode -> queue visible, sync_allowed False
                st0, d0 = _http_json(host, port, "GET", "/api/offline/queue")
                self.assertEqual(st0, 200)
                self.assertEqual(d0["mode"], "local")
                self.assertFalse(d0["sync_allowed"])
                self.assertEqual(d0["pending_count"], 1)

                # 2. POST /api/offline/sync in local mode -> HTTP 403 even with a token
                tok_loc = _two_step_token(host, port, "offline_sync", "offline_queue")
                stloc, dloc = _http_json(
                    host,
                    port,
                    "POST",
                    "/api/offline/sync",
                    {"confirmed": True, "approval_token": tok_loc},
                )
                self.assertEqual(stloc, 403)
                self.assertEqual(dloc.get("error"), "offline_sync_blocked_in_local_mode")

                # 3. Switch to Connected mode -> blind sync still HTTP 403
                (base / "config.json").write_text(json.dumps({"mode": "connected"}), encoding="utf-8")
                st1, d1 = _http_json(host, port, "GET", "/api/offline/queue")
                self.assertEqual(st1, 200)
                self.assertEqual(d1["mode"], "connected")
                self.assertTrue(d1["sync_allowed"])

                stbl, dbl = _http_json(
                    host,
                    port,
                    "POST",
                    "/api/offline/sync",
                    {"confirmed": True},
                )
                self.assertEqual(stbl, 403)
                self.assertEqual(dbl.get("error"), "approval_token_required")

                # 4. Two-step confirmed sync in Connected mode -> HTTP 200 & drains queue
                tok_con = _two_step_token(host, port, "offline_sync", "offline_queue")
                stsyn, dsyn = _http_json(
                    host,
                    port,
                    "POST",
                    "/api/offline/sync",
                    {"confirmed": True, "approval_token": tok_con},
                )
                self.assertEqual(stsyn, 200, f"Offline sync failed: {stsyn} {dsyn}")
                self.assertTrue(dsyn.get("ok"))
                self.assertEqual(dsyn.get("queued_tasks_done"), 1)
                self.assertEqual(dsyn.get("pending_after"), 0)
            finally:
                srv.stop()


class TestBackupPhoneOfflineHeadlessChrome(unittest.TestCase):
    """Live Headless Chrome E2E across desktop, tablet, and mobile viewports."""

    def test_backup_qr_and_modal_confirmation_in_chrome(self) -> None:
        chrome = _find_chrome()
        if chrome is None:
            self.skipTest("Headless Chrome not installed")

        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "sios_home"
            docs = Path(td) / "docs"
            base.mkdir(parents=True, exist_ok=True)
            docs.mkdir(parents=True, exist_ok=True)
            (docs / "alpha.txt").write_text("ProjectAlpha backup check by Alex.\n", encoding="utf-8")

            srv = BreathShellServer(base_dir=base, user_root=docs, approval_verifier=StaticApprovalVerifier(approved=True))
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
                    self.assertTrue(initial["drawerHidden"], f"{label}: drawer should be closed on load")
                    self.assertLessEqual(initial["overflow"], 1, f"{label}: initial horizontal overflow")

                    # Open Control Center and switch to Backup & Phone tab
                    cdp.eval_js(
                        """(() => {
                          document.getElementById("btn-control-center").click();
                          document.querySelector('.cc-tab[data-cc-tab="backup"]').click();
                        })()"""
                    )

                    # Generate & render real ISO-18004 QR <img>
                    qr_res = cdp.eval_js(
                        """new Promise((resolve) => {
                          document.getElementById("cc-phone-qr-btn").click();
                          const wait = () => {
                            const box = document.getElementById("cc-phone-qr-box");
                            const img = document.getElementById("cc-phone-qr-img");
                            if (box && !box.hidden && img && img.src.startsWith("data:image/svg+xml;base64,") && img.complete && img.naturalWidth > 0) {
                              resolve({
                                srcPrefix: img.src.slice(0, 26),
                                width: img.naturalWidth,
                                height: img.naturalHeight,
                                status: (document.getElementById("cc-phone-action-status")?.textContent || "").trim(),
                              });
                            } else {
                              setTimeout(wait, 40);
                            }
                          };
                          wait();
                        })"""
                    )
                    self.assertEqual(qr_res["srcPrefix"], "data:image/svg+xml;base64,")
                    self.assertGreater(qr_res["width"], 0)
                    self.assertIn("ISO/IEC 18004", qr_res["status"])

                    # Confirm encrypted backup via frosted-glass modal + run read-only verify
                    bkp_res = cdp.eval_js(
                        """new Promise((resolve) => {
                          document.getElementById("cc-backup-run-btn").click();
                          const waitModal = () => {
                            const modal = document.getElementById("cc-confirm-modal");
                            if (modal && !modal.hidden) {
                              const action = (document.getElementById("cc-confirm-action-badge")?.textContent || "").trim();
                              document.getElementById("cc-confirm-approve-btn").click();
                              const waitBackup = () => {
                                const snaps = document.querySelectorAll("#cc-backup-snapshots .cc-row");
                                const st = (document.getElementById("cc-backup-action-status")?.textContent || "").trim();
                                if (modal.hidden && snaps.length >= 1 && st.startsWith("Backed up")) {
                                  document.getElementById("cc-backup-verify-btn").click();
                                  const waitVerify = () => {
                                    const vst = (document.getElementById("cc-backup-action-status")?.textContent || "").trim();
                                    if (vst.includes("Verified")) {
                                      resolve({
                                        action,
                                        snapshotRows: snaps.length,
                                        verifyStatus: vst,
                                        overflow: document.documentElement.scrollWidth - window.innerWidth,
                                      });
                                    } else {
                                      setTimeout(waitVerify, 40);
                                    }
                                  };
                                  waitVerify();
                                } else {
                                  setTimeout(waitBackup, 50);
                                }
                              };
                              waitBackup();
                            } else {
                              setTimeout(waitModal, 40);
                            }
                          };
                          waitModal();
                        })"""
                    )
                    self.assertEqual(bkp_res["action"], "backup_run")
                    self.assertGreaterEqual(bkp_res["snapshotRows"], 1)
                    self.assertIn("Verified", bkp_res["verifyStatus"])
                    self.assertLessEqual(
                        bkp_res["overflow"],
                        1,
                        f"{label}: horizontal overflow detected ({bkp_res['overflow']}px)",
                    )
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
