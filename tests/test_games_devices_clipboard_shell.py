"""Tests for Games Compatibility Hub, Linux Peripherals & Secret-Safe Clipboard in Breath Evolved (ADR 0087)."""

from __future__ import annotations

import ast
import http.client
import json
from pathlib import Path
import tempfile
import time
from typing import Any
import unittest

from sios.ants.signing import load_or_create
from sios.games.compat import export_compat_dataset, sign_compat_dataset
from sios.ui.approval_dialog import StaticApprovalVerifier
from sios.ui.web_shell import BreathShellServer
from sios.workspace.clipboard import ClipboardStore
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


class TestGamesDevicesClipboardShell(unittest.TestCase):
    def test_games_live_and_compat_checks_honest(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "sios_home"
            base.mkdir(parents=True, exist_ok=True)
            srv = BreathShellServer(base_dir=base, approval_verifier=StaticApprovalVerifier(approved=True))
            host, port = srv.start()
            try:
                # 1. GET /api/games/live — honest runtime & zero pre-installed store policy
                st, live = _http_json(host, port, "GET", "/api/games/live")
                self.assertEqual(st, 200)
                self.assertTrue(live["ok"])
                self.assertTrue(live["stores_never_preinstalled"])
                self.assertEqual(live["preinstalled_stores_default"], [])
                self.assertTrue(live["dataset"]["verified"])
                self.assertGreaterEqual(live["dataset"]["entry_count"], 8)
                self.assertGreaterEqual(live["recipe_count"], 8)
                self.assertIn("runtimes", live)
                self.assertIn("gpu", live)

                # 2. Signed Ed25519 ProtonDB dataset envelope verification
                games_dir = base / "games"
                games_dir.mkdir(parents=True, exist_ok=True)
                signer = load_or_create(games_dir / "test_signer.json")
                env = sign_compat_dataset(export_compat_dataset(), signer)
                (games_dir / "compat_dataset.signed.json").write_text(
                    json.dumps(env), encoding="utf-8"
                )
                (games_dir / "trusted_keys.json").write_text(
                    json.dumps({signer.node_id: signer.public}), encoding="utf-8"
                )
                st_s, live_s = _http_json(host, port, "GET", "/api/games/live")
                self.assertEqual(st_s, 200)
                self.assertTrue(live_s["dataset"]["verified"])
                self.assertEqual(live_s["dataset"]["mode"], "ed25519_signed_envelope")

                # 3. GET /api/games/check?q=Cyberpunk+2077
                st_cp, cp = _http_json(host, port, "GET", "/api/games/check?q=Cyberpunk+2077")
                self.assertEqual(st_cp, 200)
                self.assertTrue(cp["ok"])
                self.assertTrue(cp["known"])
                self.assertEqual(cp["protondb_tier"], "gold")
                self.assertFalse(cp["anti_cheat"]["blocked"])
                self.assertIn("Proton", cp["compat_layer"]["proton_version"])
                self.assertTrue(any("Dry-run only" in s for s in cp["dry_run_plan"]))

                # 4. Anti-cheat blocked title (Valorant — Vanguard)
                st_val, val = _http_json(host, port, "GET", "/api/games/check?q=Valorant")
                self.assertEqual(st_val, 200)
                self.assertTrue(val["known"])
                self.assertTrue(val["anti_cheat"]["blocked"])
                self.assertFalse(val["linux_supported"])
                self.assertTrue(len(val["anti_cheat"].get("alternatives") or []) >= 1)

                # 5. Unknown title — honest unknown response
                st_unk, unk = _http_json(
                    host, port, "GET", "/api/games/check?q=ProjectAlphaUnknownQuest999"
                )
                self.assertEqual(st_unk, 200)
                self.assertTrue(unk["ok"])
                self.assertFalse(unk["known"])
                self.assertEqual(unk["protondb_tier"], "unknown")

                # 6. Missing query returns HTTP 400
                st_bad, bad = _http_json(host, port, "GET", "/api/games/check")
                self.assertEqual(st_bad, 400)
                self.assertEqual(bad["error"], "query_required")
            finally:
                srv.stop()

    def test_peripherals_status_honest_linux_probe(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "sios_home"
            base.mkdir(parents=True, exist_ok=True)
            srv = BreathShellServer(base_dir=base, approval_verifier=StaticApprovalVerifier(approved=True))
            host, port = srv.start()
            try:
                st, data = _http_json(host, port, "GET", "/api/peripherals/status")
                self.assertEqual(st, 200)
                self.assertTrue(data["ok"])
                self.assertIsInstance(data["headless"], bool)
                for key in ("audio", "input", "displays", "usb", "printers", "bluetooth", "power", "privacy"):
                    self.assertIn(key, data)
                self.assertIsInstance(data["audio"]["cards"], list)
                self.assertIsInstance(data["input"]["devices"], list)
                self.assertIsInstance(data["usb"]["devices"], list)
                self.assertIsInstance(data["printers"]["devices"], list)
                self.assertIsInstance(data["bluetooth"]["adapter_present"], bool)
            finally:
                srv.stop()

    def test_clipboard_secrets_never_exposed_and_clear_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "sios_home"
            base.mkdir(parents=True, exist_ok=True)

            # Seed safe entry + attempt to record secrets (private key, API token, password)
            store = ClipboardStore(base_dir=base)
            store.record("ProjectAlpha meeting notes for Alex", source_app="notes")
            store.record("-----BEGIN RSA PRIVATE KEY-----\nMIIEpAIBAAKCAQEA", source_app="terminal")
            store.record("sk-live-secret-token-99999999999999999999", source_app="browser")
            store.record("password=SuperSecretValue123!", source_app="keepassxc")

            srv = BreathShellServer(base_dir=base, approval_verifier=StaticApprovalVerifier(approved=True))
            host, port = srv.start()
            try:
                # 1. GET /api/clipboard/status — safe item present, secrets excluded & never leaked
                st, data = _http_json(host, port, "GET", "/api/clipboard/status")
                self.assertEqual(st, 200)
                self.assertTrue(data["ok"])
                self.assertTrue(data["secrets_never_exposed"])
                self.assertEqual(data["stats"]["item_count"], 1)
                self.assertGreaterEqual(data["stats"]["secrets_skipped_count"], 3)
                raw_dump = json.dumps(data)
                self.assertIn("ProjectAlpha meeting notes", raw_dump)
                self.assertNotIn("PRIVATE KEY", raw_dump)
                self.assertNotIn("sk-live-secret-token", raw_dump)
                self.assertNotIn("SuperSecretValue123", raw_dump)

                # 2. Blind confirmed=true MUST be rejected with HTTP 403
                st_b, d_b = _http_json(
                    host, port, "POST", "/api/clipboard/clear", {"confirmed": True}
                )
                self.assertEqual(st_b, 403)
                self.assertEqual(d_b["error"], "approval_token_required")

                # 3. Wrong-action token MUST be rejected with HTTP 403
                wrong_tok = _two_step_token(host, port, "backup_run", "local_backup")
                st_w, d_w = _http_json(
                    host,
                    port,
                    "POST",
                    "/api/clipboard/clear",
                    {"confirmed": True, "approval_token": wrong_tok},
                )
                self.assertEqual(st_w, 403)
                self.assertEqual(d_w["error"], "invalid_approval_token")

                # 4. Valid two-step confirmed token clears clipboard history (HTTP 200)
                ok_tok = _two_step_token(host, port, "clipboard_clear", "clipboard_history")
                st_ok, d_ok = _http_json(
                    host,
                    port,
                    "POST",
                    "/api/clipboard/clear",
                    {"confirmed": True, "approval_token": ok_tok},
                )
                self.assertEqual(st_ok, 200)
                self.assertTrue(d_ok["ok"])
                self.assertEqual(d_ok["cleared"], 1)
                self.assertEqual(d_ok["remaining"], 0)

                # 5. Replaying single-use token is rejected with HTTP 403
                st_rep, d_rep = _http_json(
                    host,
                    port,
                    "POST",
                    "/api/clipboard/clear",
                    {"confirmed": True, "approval_token": ok_tok},
                )
                self.assertEqual(st_rep, 403)
                self.assertEqual(d_rep["error"], "invalid_approval_token")
            finally:
                srv.stop()

    def test_games_clipboard_api_py310_and_modular(self) -> None:
        src = Path(__file__).resolve().parents[1] / "src" / "sios" / "ui" / "games_clipboard_api.py"
        tree = ast.parse(src.read_text(encoding="utf-8"), feature_version=(3, 10))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                span = (node.end_lineno or node.lineno) - node.lineno + 1
                self.assertLessEqual(span, 250, f"{node.name} exceeds 250 lines ({span})")

    def test_headless_chrome_games_devices_tab_all_viewports(self) -> None:
        chrome = _find_chrome()
        if not chrome:
            self.skipTest("Headless Chrome not installed")

        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "sios_home"
            base.mkdir(parents=True, exist_ok=True)
            ClipboardStore(base_dir=base).record("Alex clipboard note for ProjectAlpha", source_app="editor")

            srv = BreathShellServer(base_dir=base, approval_verifier=StaticApprovalVerifier(approved=True))
            host, port = srv.start()
            proc, cdp = _open_cdp_session(chrome, Path(td) / "chrome_profile")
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
                    self.assertTrue(initial["drawerHidden"], f"{label}: drawer must be closed on load")
                    self.assertLessEqual(initial["overflow"], 1, f"{label}: initial overflow")

                    # Open Control Center and switch to Games & Devices tab
                    cdp.eval_js(
                        """(() => {
                          document.getElementById("btn-control-center").click();
                          document.querySelector('.cc-tab[data-cc-tab="games-devices"]').click();
                        })()"""
                    )

                    loaded = cdp.eval_js(
                        """new Promise((resolve) => {
                          const wait = () => {
                            const g = document.getElementById("cc-games-metrics")?.textContent || "";
                            const p = document.getElementById("cc-periph-metrics")?.textContent || "";
                            const c = document.getElementById("cc-clip-metrics")?.textContent || "";
                            if (g.includes("ProtonDB Dataset") && p.includes("Displays") && c.includes("Secrets Blocked")) {
                              resolve({
                                g, p, c,
                                overflow: document.documentElement.scrollWidth - window.innerWidth,
                              });
                            } else {
                              setTimeout(wait, 40);
                            }
                          };
                          wait();
                        })"""
                    )
                    self.assertIn("Never pre-installed", loaded["g"])
                    self.assertIn("Displays", loaded["p"])
                    self.assertIn("Cloud egress: 0 B", loaded["c"])
                    self.assertLessEqual(loaded["overflow"], 1, f"{label}: overflow on Games & Devices tab")

                    # Run a live game compatibility check on every viewport
                    check_text = cdp.eval_js(
                        """new Promise((resolve) => {
                          const inp = document.getElementById("cc-games-query");
                          inp.value = "Cyberpunk 2077";
                          document.getElementById("cc-games-check-form").dispatchEvent(
                            new Event("submit", { bubbles: true, cancelable: true })
                          );
                          const wait = () => {
                            const txt = (document.getElementById("cc-games-check-result")?.textContent || "").trim();
                            if (txt.includes("Cyberpunk 2077") && txt.includes("GOLD")) {
                              resolve({
                                txt,
                                overflow: document.documentElement.scrollWidth - window.innerWidth,
                              });
                            } else {
                              setTimeout(wait, 40);
                            }
                          };
                          wait();
                        })"""
                    )
                    self.assertIn("Proton Experimental", check_text["txt"])
                    self.assertLessEqual(check_text["overflow"], 1, f"{label}: overflow after game check")

                    # Verify two-step frosted-glass confirmation modal clears clipboard on desktop
                    if label == "desktop":
                        clear_msg = cdp.eval_js(
                            """new Promise((resolve) => {
                              document.getElementById("cc-clip-clear-btn").click();
                              const waitModal = () => {
                                const modal = document.getElementById("cc-confirm-modal");
                                if (modal && !modal.hidden) {
                                  document.getElementById("cc-confirm-approve-btn").click();
                                  const waitDone = () => {
                                    const msg = (document.getElementById("cc-clip-status")?.textContent || "").trim();
                                    if (msg.includes("Cleared 1 clipboard")) {
                                      resolve(msg);
                                    } else {
                                      setTimeout(waitDone, 40);
                                    }
                                  };
                                  waitDone();
                                } else {
                                  setTimeout(waitModal, 40);
                                }
                              };
                              waitModal();
                            })"""
                        )
                        self.assertIn("Cleared 1 clipboard", clear_msg)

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
