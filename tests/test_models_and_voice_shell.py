"""Live HTTP security, validation, and Headless Chrome tests for Hardware Profile,
Model Scout, and Voice Controls in Breath Evolved (ADR 0083)."""

from __future__ import annotations

import http.client
import json
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

from sios.ui.models_voice_api import HARDWARE_TIERS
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
    summary: str = "Confirm model switch",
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


class TestModelsAndVoiceLiveHTTP(unittest.TestCase):
    """Live HTTP tests against the default fail-closed BreathShellServer."""

    def test_hardware_models_voice_and_fail_closed_model_switch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "sios_home"
            base.mkdir(parents=True, exist_ok=True)
            # Seed a real local memory store with generic placeholder data (Alex / ProjectAlpha)
            (base / "memory.json").write_text(
                json.dumps(
                    {
                        "facts": [
                            {"text": "ProjectAlpha workspace ready", "time": "2026-12-26T06:00:00"},
                            {"text": "Alex prefers local models", "time": "2026-12-26T06:01:00"},
                        ],
                        "preferences": {"theme": "glass"},
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )

            srv = BreathShellServer(base_dir=base, approval_verifier=StaticApprovalVerifier(approved=True))
            host, port = srv.start()
            try:
                # 1. GET /api/hardware/profile
                st_hw, d_hw = _http_json(host, port, "GET", "/api/hardware/profile")
                self.assertEqual(st_hw, 200)
                self.assertTrue(d_hw.get("ok"))
                self.assertIn(d_hw.get("tier"), HARDWARE_TIERS)
                self.assertGreaterEqual(int(d_hw["cpu"]["cores"]), 1)
                self.assertGreater(int(d_hw["memory"]["total_mb"]), 0)
                self.assertGreaterEqual(float(d_hw["disk"]["free_gb"]), 0.0)
                self.assertIsInstance(d_hw.get("gpus"), list)
                self.assertTrue(d_hw["recommended_model_tier"]["llm_model"])

                # 2. GET /api/models/live
                st_m, d_m = _http_json(host, port, "GET", "/api/models/live")
                self.assertEqual(st_m, 200)
                self.assertTrue(d_m.get("ok"))
                self.assertEqual(d_m.get("mode"), "local")
                self.assertFalse(d_m.get("cloud_models_allowed"))
                self.assertTrue(d_m.get("active_model"))
                self.assertTrue(d_m["catalog"]["verified"])
                self.assertGreater(d_m["catalog"]["model_count"], 0)
                self.assertTrue(d_m["knowledge_transfer"]["ready"])
                self.assertEqual(d_m["knowledge_transfer"]["stores"]["facts"], 2)
                self.assertEqual(d_m["knowledge_transfer"]["stores"]["preferences"], 1)

                # 3. GET /api/voice/settings + POST /api/voice/settings valid persistence
                st_v0, d_v0 = _http_json(host, port, "GET", "/api/voice/settings")
                self.assertEqual(st_v0, 200)
                self.assertTrue(d_v0.get("ok"))
                self.assertEqual(d_v0.get("persona"), "male")
                self.assertIn("voice_id", d_v0)
                self.assertFalse(d_v0.get("hands_free"))

                st_v1, d_v1 = _http_json(
                    host,
                    port,
                    "POST",
                    "/api/voice/settings",
                    {"persona": "female", "speed": 1.15, "hands_free": True},
                )
                self.assertEqual(st_v1, 200)
                self.assertTrue(d_v1.get("ok"))
                self.assertTrue(d_v1.get("saved"))
                self.assertEqual(d_v1.get("persona"), "female")
                self.assertAlmostEqual(float(d_v1.get("speed")), 1.15, places=2)
                self.assertTrue(d_v1.get("hands_free"))

                # Confirm persisted on disk & returned on fresh GET
                st_v2, d_v2 = _http_json(host, port, "GET", "/api/voice/settings")
                self.assertEqual(st_v2, 200)
                self.assertEqual(d_v2.get("persona"), "female")
                self.assertAlmostEqual(float(d_v2.get("speed")), 1.15, places=2)
                self.assertTrue(d_v2.get("hands_free"))
                disk_cfg = json.loads((base / "config.json").read_text(encoding="utf-8"))
                self.assertEqual(disk_cfg["voice"]["gender"], "female")
                self.assertTrue(disk_cfg["voice"]["wake_word_enabled"])

                # 4. POST /api/voice/settings strict HTTP 400 validation errors
                for bad_body in (
                    {"persona": "robot"},
                    {"speed": 0.5},
                    {"speed": 1.8},
                    {"speed": True},
                    {"hands_free": "yes"},
                    {},
                ):
                    st_bad, d_bad = _http_json(host, port, "POST", "/api/voice/settings", bad_body)
                    self.assertEqual(st_bad, 400, f"Expected 400 for {bad_body}, got {st_bad} {d_bad}")
                    self.assertFalse(d_bad.get("ok"))

                # 5. POST /api/models/switch — blind confirmed=true without approval_token -> HTTP 403
                target_model = "qwen2.5:1.5b" if d_m["active_model"] != "qwen2.5:1.5b" else "qwen2.5:3b"
                st_blind, d_blind = _http_json(
                    host,
                    port,
                    "POST",
                    "/api/models/switch",
                    {"model": target_model, "confirmed": True},
                )
                self.assertEqual(st_blind, 403)
                self.assertFalse(d_blind.get("ok"))
                self.assertEqual(d_blind.get("error"), "approval_token_required")

                # 6. POST /api/models/switch — cloud/OpenAI models hard-blocked in Local mode -> HTTP 403
                for cloud_model in ("gpt-4o", "openai:gpt-4o-mini", "claude-3-5-sonnet"):
                    tok_cloud = _two_step_token(host, port, "model_switch", cloud_model)
                    st_cl, d_cl = _http_json(
                        host,
                        port,
                        "POST",
                        "/api/models/switch",
                        {"model": cloud_model, "confirmed": True, "approval_token": tok_cloud},
                        extra_headers={"X-SiOS-Approval-Token": tok_cloud},
                    )
                    self.assertEqual(st_cl, 403, f"Cloud model {cloud_model} must be blocked in Local mode")
                    self.assertEqual(d_cl.get("error"), "cloud_model_blocked_in_local_mode")

                # 7. Wrong-target token -> HTTP 403
                wrong_tok = _two_step_token(host, port, "model_switch", "qwen2.5:0.5b")
                st_wt, d_wt = _http_json(
                    host,
                    port,
                    "POST",
                    "/api/models/switch",
                    {"model": target_model, "confirmed": True, "approval_token": wrong_tok},
                    extra_headers={"X-SiOS-Approval-Token": wrong_tok},
                )
                self.assertEqual(st_wt, 403)
                self.assertEqual(d_wt.get("error"), "invalid_approval_token")

                # 8. Legitimate two-step confirmation flow -> HTTP 200 switched with knowledge intact
                good_tok = _two_step_token(host, port, "model_switch", target_model)
                st_ok, d_ok = _http_json(
                    host,
                    port,
                    "POST",
                    "/api/models/switch",
                    {"model": target_model, "confirmed": True, "approval_token": good_tok},
                    extra_headers={"X-SiOS-Approval-Token": good_tok},
                )
                self.assertEqual(st_ok, 200, f"Expected 200 switch, got {st_ok} {d_ok}")
                self.assertTrue(d_ok.get("ok"))
                self.assertEqual(d_ok.get("active_model"), target_model)
                self.assertTrue(d_ok.get("knowledge_preserved"))

                # Replay of the same token must fail with HTTP 403
                st_rep, d_rep = _http_json(
                    host,
                    port,
                    "POST",
                    "/api/models/switch",
                    {"model": target_model, "confirmed": True, "approval_token": good_tok},
                    extra_headers={"X-SiOS-Approval-Token": good_tok},
                )
                self.assertEqual(st_rep, 403)
                self.assertEqual(d_rep.get("error"), "invalid_approval_token")

                # Verify active model & knowledge stores intact on live read
                st_m2, d_m2 = _http_json(host, port, "GET", "/api/models/live")
                self.assertEqual(st_m2, 200)
                self.assertEqual(d_m2.get("active_model"), target_model)
                self.assertEqual(d_m2["knowledge_transfer"]["stores"]["facts"], 2)
                self.assertEqual(d_m2["knowledge_transfer"]["stores"]["preferences"], 1)
            finally:
                srv.stop()


class TestModelsAndVoiceHeadlessChrome(unittest.TestCase):
    """Live Headless Chrome E2E verification across desktop, tablet, and mobile viewports."""

    def test_models_voice_tab_and_confirm_modal_in_chrome(self) -> None:
        chrome_bin = _find_chrome()
        if not chrome_bin:
            self.skipTest("Chrome/Chromium binary not available")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            base.mkdir(parents=True, exist_ok=True)
            srv = BreathShellServer(base_dir=base, approval_verifier=StaticApprovalVerifier(approved=True))
            host, port = srv.start()
            url = srv.launch_url()

            proc, cdp = _open_cdp_session(chrome_bin, root / "chrome-profile")
            try:
                viewports = [
                    ("desktop", 1440, 900),
                    ("tablet", 1024, 768),
                    ("mobile", 390, 844),
                ]
                for idx, (label, vw, vh) in enumerate(viewports):
                    cdp.console_errors.clear()
                    cdp.page_errors.clear()
                    cdp.call(
                        "Emulation.setDeviceMetricsOverride",
                        {
                            "width": vw,
                            "height": vh,
                            "deviceScaleFactor": 1,
                            "mobile": label == "mobile",
                        },
                    )
                    cdp.call("Page.navigate", {"url": f"{url}&vp={label}"})
                    time.sleep(0.15)
                    ready = cdp.eval_js(
                        """new Promise((resolve) => {
                          const wait = () => {
                            if (document.readyState === "complete" && window.__siosControlCenter && document.getElementById("btn-control-center")) {
                              resolve({
                                drawerHidden: document.getElementById("control-center-drawer").hidden,
                                modalHidden: document.getElementById("cc-confirm-modal").hidden,
                              });
                            } else {
                              setTimeout(wait, 40);
                            }
                          };
                          wait();
                        })"""
                    )
                    self.assertTrue(ready["drawerHidden"], f"{label}: drawer must stay closed on load")
                    self.assertTrue(ready["modalHidden"], f"{label}: confirm modal must stay hidden on load")

                    # Open Control Center and switch to Models & Voice tab
                    loaded = cdp.eval_js(
                        """new Promise((resolve) => {
                          document.getElementById("btn-control-center").click();
                          const tabBtn = document.querySelector('.cc-tab[data-cc-tab="models"]');
                          if (tabBtn) tabBtn.click();
                          const wait = () => {
                            const tier = (document.getElementById("cc-hw-tier-badge")?.textContent || "").trim();
                            const btns = document.querySelectorAll("[data-cc-model-switch]:not([disabled])");
                            if (tier && tier !== "detecting" && btns.length > 0) {
                              resolve({
                                tier,
                                switchButtons: btns.length,
                                firstTarget: btns[0].getAttribute("data-cc-model-switch"),
                                activeBefore: (document.getElementById("cc-active-model-badge")?.textContent || "").trim(),
                              });
                            } else {
                              setTimeout(wait, 50);
                            }
                          };
                          wait();
                        })"""
                    )
                    self.assertIn(loaded["tier"].lower(), HARDWARE_TIERS, f"{label}: invalid hardware tier")
                    self.assertGreater(loaded["switchButtons"], 0, f"{label}: expected switchable models")

                    # Toggle voice persona live and verify status confirmation
                    target_persona = "female" if idx % 2 == 0 else "male"
                    voice_res = cdp.eval_js(
                        f"""new Promise((resolve) => {{
                          const btn = document.querySelector('.cc-voice-persona-btn[data-cc-voice-persona="{target_persona}"]');
                          btn.click();
                          const wait = () => {{
                            const st = (document.getElementById("cc-voice-status")?.textContent || "").trim();
                            if (st.startsWith("Saved voice:")) {{
                              resolve({{
                                status: st,
                                pressed: btn.getAttribute("aria-pressed"),
                                meta: (document.getElementById("cc-voice-meta")?.textContent || "").trim(),
                              }});
                            }} else {{
                              setTimeout(wait, 40);
                            }}
                          }};
                          wait();
                        }})"""
                    )
                    self.assertEqual(voice_res["pressed"], "true", f"{label}: persona toggle did not activate")
                    self.assertIn("Saved voice:", voice_res["status"])

                    # Click Switch model -> confirm modal opens -> click Confirm -> active model switches
                    switch_res = cdp.eval_js(
                        """new Promise((resolve) => {
                          const btn = document.querySelector("[data-cc-model-switch]:not([disabled])");
                          const target = btn.getAttribute("data-cc-model-switch");
                          btn.click();
                          const waitModal = () => {
                            const modal = document.getElementById("cc-confirm-modal");
                            if (modal && !modal.hidden) {
                              const modalAction = (document.getElementById("cc-confirm-action-badge")?.textContent || "").trim();
                              document.getElementById("cc-confirm-approve-btn").click();
                              const waitDone = () => {
                                const st = (document.getElementById("cc-models-status")?.textContent || "").trim();
                                const active = (document.getElementById("cc-active-model-badge")?.textContent || "").trim();
                                if (modal.hidden && active === target && st.includes("Switched active local model")) {
                                  resolve({
                                    target,
                                    modalAction,
                                    status: st,
                                    active,
                                    overflow: document.documentElement.scrollWidth - window.innerWidth,
                                  });
                                } else {
                                  setTimeout(waitDone, 50);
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
                    self.assertEqual(switch_res["modalAction"], "model_switch")
                    self.assertEqual(switch_res["active"], switch_res["target"])
                    self.assertIn("knowledge stores intact", switch_res["status"])
                    self.assertLessEqual(
                        switch_res["overflow"],
                        1,
                        f"{label}: horizontal overflow detected ({switch_res['overflow']}px)",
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