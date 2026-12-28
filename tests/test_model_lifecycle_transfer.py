"""Tests for Upgrade 71 — Local Model Lifecycle & Zero-Loss Knowledge Transfer (ADR 0147)."""
from __future__ import annotations

import ast
import copy
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from urllib import error as urllib_error
from urllib import request as urllib_request

from sios.core.app_goal_concierge import plan_app_goal
from sios.core.chat_router import route_chat_message
from sios.core.command_palette import search_palette
from sios.core.continuity_engine import record_activity
from sios.core.human_orchestrator import run_orchestrated_request
from sios.core.mode_bridge import switch_mode
from sios.core.model_lifecycle_transfer import (
    BUNDLES_DIRNAME,
    MAX_BUNDLES,
    MAX_SWAP_PLANS,
    MAX_UNDO_RECORDS,
    STORE_FILENAME,
    export_knowledge_bundle,
    get_model_lifecycle_status,
    list_knowledge_bundles,
    plan_model_swap,
    recommend_local_model,
    record_swap_plan,
    undo_model_lifecycle_action,
    verify_knowledge_bundle,
)
from sios.core.nlu_intent import classify_semantic_intent
from sios.core.personal_backup import ALLOWLISTED_PERSONAL_STORES
from sios.core.rewind_hub import (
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
    body: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    headers = {"Accept": "application/json"}
    if token:
        headers["X-SiOS-Token"] = token
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")
    req = urllib_request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib_request.urlopen(req, timeout=15) as resp:
            return int(resp.status), json.loads(resp.read().decode("utf-8"))
    except urllib_error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            payload = json.loads(raw)
        except ValueError:
            payload = {"raw": raw}
        return int(exc.code), payload


def _wait_js(expr: str, timeout_ms: int = 8000) -> str:
    return f"""new Promise((resolve, reject) => {{
      const start = Date.now();
      const tick = () => {{
        try {{
          if ({expr}) return resolve(true);
        }} catch (_e) {{}}
        if (Date.now() - start > {timeout_ms}) return reject(new Error("timeout waiting for: " + {json.dumps(expr)}));
        setTimeout(tick, 40);
      }};
      tick();
    }})"""


class TestModelLifecycleTransfer(unittest.TestCase):
    def test_hardware_tiers_and_ram_headroom(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sios-u71-tiers-") as td:
            ul = recommend_local_model(
                ram_gb_override=3.0, cores_override=2, vram_gb_override=0.0, free_disk_gb_override=25.0, sios_home=td
            )
            self.assertEqual(ul["tier"], "ultra_light")
            self.assertEqual(ul["recommended_model"], "qwen2.5:0.5b")
            self.assertGreaterEqual(ul["reserved_for_user_gb"], 1.5)
            self.assertTrue(ul["glitch_free_guarantee"])
            self.assertTrue(ul["disk_ok"])

            ul2 = recommend_local_model(
                ram_gb_override=4.0, cores_override=2, vram_gb_override=0.0, free_disk_gb_override=25.0, sios_home=td
            )
            self.assertEqual(ul2["tier"], "ultra_light")
            self.assertGreaterEqual(ul2["reserved_for_user_gb"], 1.5)

            wk = recommend_local_model(
                ram_gb_override=6.0, cores_override=4, vram_gb_override=0.0, free_disk_gb_override=25.0, sios_home=td
            )
            self.assertEqual(wk["tier"], "weak")
            self.assertEqual(wk["recommended_model"], "qwen2.5:1.5b")
            self.assertGreaterEqual(wk["reserved_for_user_gb"], 4.0)

            st = recommend_local_model(
                ram_gb_override=16.0, cores_override=8, vram_gb_override=0.0, free_disk_gb_override=50.0, sios_home=td
            )
            self.assertEqual(st["tier"], "standard")
            self.assertEqual(st["recommended_model"], "qwen2.5:3b")
            self.assertGreaterEqual(st["reserved_for_user_gb"], 10.0)

            sg7 = recommend_local_model(
                ram_gb_override=24.0, cores_override=12, vram_gb_override=0.0, free_disk_gb_override=80.0, sios_home=td
            )
            self.assertEqual(sg7["tier"], "strong")
            self.assertEqual(sg7["recommended_model"], "qwen2.5:7b")
            self.assertGreaterEqual(sg7["reserved_for_user_gb"], 8.0)

            sg14 = recommend_local_model(
                ram_gb_override=32.0, cores_override=16, vram_gb_override=16.0, free_disk_gb_override=80.0, sios_home=td
            )
            self.assertEqual(sg14["tier"], "strong")
            self.assertEqual(sg14["recommended_model"], "qwen2.5:14b")
            self.assertGreaterEqual(sg14["reserved_for_user_gb"], 8.0)

            low_disk = recommend_local_model(
                ram_gb_override=16.0, cores_override=8, vram_gb_override=0.0, free_disk_gb_override=0.5, sios_home=td
            )
            self.assertFalse(low_disk["disk_ok"])

    def test_knowledge_bundle_export_verify_tamper_and_secret_exclusion(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sios-u71-bundle-") as td:
            base = Path(td)
            record_activity(
                "file",
                "ProjectAlpha Notes",
                target=str(base / "ProjectAlpha_notes.txt"),
                sios_home=base,
            )
            switch_mode("talk", base_dir=base)
            plan_app_goal("edit a video", save=True, tier_override="Standard", free_gb_override=40.0, sios_home=base)

            exported = export_knowledge_bundle(
                extra_items=[
                    {"note": "Alex prefers calm concise answers"},
                    {"path": "/home/alex/.ssh/id_rsa"},
                    {"secret": "ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ123456"},
                    {"env_file": "/home/alex/ProjectAlpha/.env"},
                ],
                sios_home=base,
            )
            self.assertTrue(exported["ok"])
            self.assertTrue(exported["secrets_excluded"])
            self.assertGreaterEqual(exported["excluded_secret_count"], 3)

            bpath = Path(exported["bundle_path"])
            self.assertTrue(bpath.is_file())
            self.assertEqual(stat.S_IMODE(bpath.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(bpath.parent.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE((base / STORE_FILENAME).stat().st_mode), 0o600)

            raw_text = bpath.read_text(encoding="utf-8")
            self.assertNotIn("id_rsa", raw_text)
            self.assertNotIn("ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ123456", raw_text)
            self.assertNotIn(".env", raw_text)
            self.assertIn("ProjectAlpha Notes", raw_text)

            ver_ok = verify_knowledge_bundle(exported["bundle_id"], sios_home=base)
            self.assertTrue(ver_ok["valid"])
            self.assertFalse(ver_ok["tampered"])
            self.assertTrue(ver_ok["secrets_excluded"])

            tampered_doc = copy.deepcopy(json.loads(raw_text))
            tampered_doc["payload"]["item_count"] = 999
            ver_bad = verify_knowledge_bundle(tampered_doc)
            self.assertFalse(ver_bad["valid"])
            self.assertTrue(ver_bad["tampered"])

    def test_preview_only_swap_plan_and_caps(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sios-u71-caps-") as td:
            base = Path(td)
            plan = plan_model_swap(
                "qwen2.5:3b",
                save=True,
                ram_gb_override=16.0,
                cores_override=8,
                vram_gb_override=0.0,
                free_disk_gb_override=40.0,
                sios_home=base,
            )
            self.assertTrue(plan["ok"])
            self.assertTrue(plan["preview_only"])
            self.assertTrue(plan["requires_approval"])
            self.assertFalse(plan["mutated_active_model"])
            self.assertEqual(len(plan["steps"]), 4)
            self.assertTrue(plan["fits_comfortably"])

            # Cap at 20 swap plans and 20 undo records
            for i in range(25):
                record_swap_plan(
                    {
                        "plan_id": f"swap-cap-{i}",
                        "target_model": "qwen2.5:3b",
                        "previous_model": "qwen2.5:1.5b",
                        "hardware_tier": "standard",
                    },
                    sios_home=base,
                )
            st = json.loads((base / STORE_FILENAME).read_text(encoding="utf-8"))
            self.assertLessEqual(len(st["swap_plans"]), MAX_SWAP_PLANS)
            self.assertLessEqual(len(st["undo_history"]), MAX_UNDO_RECORDS)

            # Cap at 10 newest bundles
            for _ in range(13):
                export_knowledge_bundle(sios_home=base)
            bfiles = list((base / BUNDLES_DIRNAME).glob("*.json"))
            self.assertLessEqual(len(bfiles), MAX_BUNDLES)
            listed = list_knowledge_bundles(sios_home=base)
            self.assertEqual(listed["count"], MAX_BUNDLES)

    def test_rewind_hub_26th_and_personal_backup_16th(self) -> None:
        self.assertGreaterEqual(len(VALID_REWIND_SOURCES), 26)
        self.assertIn("model_lifecycle", VALID_REWIND_SOURCES)
        self.assertGreaterEqual(len(ALLOWLISTED_PERSONAL_STORES), 16)
        self.assertIn("model_lifecycle.json", ALLOWLISTED_PERSONAL_STORES)

        with tempfile.TemporaryDirectory(prefix="sios-u71-rewind-") as td:
            base = Path(td)
            plan = plan_model_swap("qwen2.5:3b", save=True, sios_home=base)
            self.assertTrue(plan["saved"])
            tl = list_rewind_timeline(base_dir=base, limit=25)
            entries = [e for e in tl.get("entries", []) if e.get("source") == "model_lifecycle"]
            self.assertGreaterEqual(len(entries), 1)
            entry_id = entries[0]["entry_id"]

            prev = request_rewind_undo("model_lifecycle", entry_id, base_dir=base)
            self.assertTrue(prev.get("ok"), prev)
            applied = apply_rewind_undo(prev["confirm_token"], base_dir=base)
            self.assertTrue(applied.get("ok"), applied)

            status = get_model_lifecycle_status(sios_home=base)
            self.assertEqual(len(status["swap_plans"]), 0)

    def test_nlu_chat_router_palette_orchestrator_and_cli(self) -> None:
        self.assertEqual(classify_semantic_intent("best local model for my pc")[0], "model_lifecycle_transfer")
        self.assertEqual(classify_semantic_intent("upgrade my local ai")[0], "model_lifecycle_transfer")
        self.assertEqual(classify_semantic_intent("transfer my ai knowledge")[0], "model_lifecycle_transfer")

        # Existing NLU regression check
        self.assertEqual(classify_semantic_intent("undo what I just did")[0], "rewind_timeline")
        self.assertEqual(classify_semantic_intent("save a copy of my setup")[0], "personal_backup")

        pal_fit = search_palette("Best local AI for my PC")
        self.assertTrue(any(r["title"] == "Best local AI for my PC" for r in pal_fit["items"]))
        pal_tr = search_palette("Transfer my AI knowledge")
        self.assertTrue(any(r["title"] == "Transfer my AI knowledge" for r in pal_tr["items"]))

        with tempfile.TemporaryDirectory(prefix="sios-u71-route-") as td:
            base = Path(td)
            r1 = route_chat_message("best local model for my pc", base_dir=base)
            self.assertIsNotNone(r1)
            assert r1 is not None
            self.assertEqual(r1.intent, "model_lifecycle_fit")

            r2 = route_chat_message("upgrade my local ai", base_dir=base)
            self.assertIsNotNone(r2)
            assert r2 is not None
            self.assertEqual(r2.intent, "model_lifecycle_plan")

            r3 = route_chat_message("transfer my ai knowledge", base_dir=base)
            self.assertIsNotNone(r3)
            assert r3 is not None
            self.assertEqual(r3.intent, "model_lifecycle_bundle")

            orch = run_orchestrated_request("best local model for my pc", sios_home=base)
            self.assertTrue(orch.get("ok"))
            self.assertTrue(any(s.get("capability") == "model_lifecycle_fit" for s in orch.get("steps", [])))

            env = dict(os.environ)
            env["SIOS_HOME"] = str(base)
            env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
            p_status = subprocess.run(
                [sys.executable, "-m", "sios.cli", "model-fit", "status", "--json"],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(p_status.returncode, 0, p_status.stderr)
            st_json = json.loads(p_status.stdout)
            self.assertTrue(st_json["ok"])

            p_bundle = subprocess.run(
                [sys.executable, "-m", "sios.cli", "model-fit", "bundle", "--json"],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(p_bundle.returncode, 0, p_bundle.stderr)
            b_json = json.loads(p_bundle.stdout)
            self.assertTrue(b_json["ok"])

            p_ver = subprocess.run(
                [sys.executable, "-m", "sios.cli", "model-fit", "verify", b_json["bundle_id"], "--json"],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(p_ver.returncode, 0, p_ver.stderr)
            self.assertTrue(json.loads(p_ver.stdout)["valid"])

            p_plan = subprocess.run(
                [sys.executable, "-m", "sios.cli", "model-fit", "plan", "qwen2.5:3b", "--json"],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(p_plan.returncode, 0, p_plan.stderr)
            self.assertTrue(json.loads(p_plan.stdout)["preview_only"])

    def test_web_api_endpoints_authenticated(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sios-u71-api-") as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            base.mkdir()
            home.mkdir()
            srv = BreathShellServer(base_dir=base, user_root=home)
            srv.start()
            try:
                url_base = f"http://127.0.0.1:{srv.port}"
                tok = srv.session_token

                st_unauth, _ = _http_json(f"{url_base}/api/model/lifecycle")
                self.assertEqual(st_unauth, 403)

                st_get, get_res = _http_json(f"{url_base}/api/model/lifecycle", token=tok)
                self.assertEqual(st_get, 200, get_res)
                self.assertTrue(get_res["ok"])
                self.assertIn("recommendation", get_res)

                st_plan, plan_res = _http_json(
                    f"{url_base}/api/model/swap-plan",
                    method="POST",
                    token=tok,
                    body={"target_model": "qwen2.5:3b", "save": True, "ram_gb_override": 16.0, "free_disk_gb_override": 50.0},
                )
                self.assertEqual(st_plan, 200, plan_res)
                self.assertTrue(plan_res["preview_only"])
                self.assertEqual(len(plan_res["steps"]), 4)

                st_bun, bun_res = _http_json(
                    f"{url_base}/api/model/knowledge-bundle",
                    method="POST",
                    token=tok,
                    body={"extra_items": [{"note": "Tokyo travel checklist"}, {"path": "/home/alex/.ssh/id_rsa"}]},
                )
                self.assertEqual(st_bun, 200, bun_res)
                self.assertTrue(bun_res["secrets_excluded"])
                self.assertGreaterEqual(bun_res["excluded_secret_count"], 1)

                st_ver, ver_res = _http_json(
                    f"{url_base}/api/model/knowledge-bundle/verify",
                    method="POST",
                    token=tok,
                    body={"bundle_id": bun_res["bundle_id"]},
                )
                self.assertEqual(st_ver, 200, ver_res)
                self.assertTrue(ver_res["valid"])
            finally:
                srv.stop()

    def test_code_hygiene_ast_and_protected_manifest(self) -> None:
        repo = Path(__file__).resolve().parents[1]
        src_path = repo / "src/sios/core/model_lifecycle_transfer.py"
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

    def test_headless_chrome_model_lifecycle_two_viewports(self) -> None:
        from tests.test_breath_live_panels import _stop_chrome
        from tests.test_hybrid_mode_and_live_setup import _FETCH_LOG, _find_chrome, _open_cdp_session

        chrome = _find_chrome()
        if not chrome:
            self.skipTest("Headless Chrome not installed")

        with tempfile.TemporaryDirectory(prefix="sios-u71-chrome-") as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            base.mkdir()
            home.mkdir()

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
                            'document.readyState === "complete" && Boolean(window.__siosControlCenter) && Boolean(document.getElementById("cc-model-lifecycle-card"))'
                        )
                    )
                    init_state = cdp.eval_js(
                        """(() => ({
                          tabCount: document.querySelectorAll(".cc-tab").length,
                          overflow: document.documentElement.scrollWidth > window.innerWidth,
                          eagerFetches: (window.__ccFetchLog || []).filter(u => u.includes("/api/model/")),
                          errs: window.__pageErrs || [],
                        }))()"""
                    )
                    self.assertEqual(init_state["tabCount"], 12)
                    self.assertFalse(init_state["overflow"], f"Horizontal overflow at {width}x{height}")
                    self.assertEqual(init_state["eagerFetches"], [], f"Eager fetches: {init_state['eagerFetches']}")
                    self.assertEqual(init_state["errs"], [])

                # Open Control Center -> Models & Voice tab -> export bundle & preview swap plan
                cdp.eval_js(
                    """(() => {
                      window.__siosControlCenter.open();
                      window.__siosControlCenter.setTab("models");
                    })()"""
                )
                cdp.eval_js(
                    _wait_js(
                        '!document.querySelector("[data-cc-panel=models]").hidden && (document.getElementById("cc-ml-fit-box")?.textContent || "").includes("Recommended:")'
                    )
                )
                cdp.eval_js('document.getElementById("cc-ml-export-bundle-btn").click()')
                cdp.eval_js(
                    _wait_js(
                        '!document.getElementById("cc-ml-verified-badge").hidden && (document.getElementById("cc-ml-verified-badge")?.textContent || "").includes("SHA-256 VERIFIED")'
                    )
                )
                cdp.eval_js('document.getElementById("cc-ml-plan-swap-btn").click()')
                cdp.eval_js(
                    _wait_js(
                        'document.querySelectorAll("#cc-ml-swap-plan-box .cc-ml-step").length === 4'
                    )
                )
                live_state = cdp.eval_js(
                    """(() => ({
                      fitText: (document.getElementById("cc-ml-fit-box")?.textContent || "").trim(),
                      verifiedBadge: (document.getElementById("cc-ml-verified-badge")?.textContent || "").trim(),
                      bundleItems: document.querySelectorAll("#cc-ml-bundles-list .cc-item").length,
                      swapSteps: document.querySelectorAll("#cc-ml-swap-plan-box .cc-ml-step").length,
                      overflow: document.documentElement.scrollWidth > window.innerWidth,
                      errs: window.__pageErrs || [],
                    }))()"""
                )
                self.assertIn("Recommended:", live_state["fitText"])
                self.assertEqual(live_state["verifiedBadge"], "SHA-256 VERIFIED")
                self.assertGreaterEqual(live_state["bundleItems"], 1)
                self.assertEqual(live_state["swapSteps"], 4)
                self.assertFalse(live_state["overflow"])
                self.assertEqual(live_state["errs"], [])
            finally:
                _stop_chrome(proc)
                srv.stop()


if __name__ == "__main__":
    unittest.main()
