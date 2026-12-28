"""Tests for Upgrade 69: Goal-to-Ready App & Game Concierge (ADR 0145)."""

from __future__ import annotations

import ast
import io
import json
import os
import stat
import tempfile
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from sios.core.app_goal_concierge import (
    MAX_GOALS,
    STATE_FILENAME,
    dismiss_app_goal,
    list_app_goals,
    mark_goal_ready,
    plan_app_goal,
    undo_app_goal_action,
)
from sios.core.chat_router import route_chat_message
from sios.core.command_palette import search_palette
from sios.core.human_orchestrator import match_clause
from sios.core.nlu_intent import classify_semantic_intent
from sios.core.personal_backup import ALLOWLISTED_PERSONAL_STORES
from sios.ui.perf_recovery_api import verify_protected_core
from sios.core.rewind_hub import (
    VALID_REWIND_SOURCES,
    apply_rewind_undo,
    list_rewind_timeline,
    request_rewind_undo,
)
from sios.ui.web_shell import BreathShellServer


def _http_json(
    url: str,
    *,
    method: str = "GET",
    token: str | None = None,
    body: dict | None = None,
) -> tuple[int, dict]:
    headers = {"Accept": "application/json"}
    if token:
        headers["X-SiOS-Token"] = token
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            return exc.code, json.loads(raw)
        except ValueError:
            return exc.code, {"raw": raw}


def _wait_js(expr: str, timeout_ms: int = 8000) -> str:
    return (
        f"new Promise((resolve, reject) => {{"
        f"const deadline = Date.now() + {timeout_ms};"
        f"(function poll() {{"
        f"  try {{ if ({expr}) return resolve(true); }} catch (e) {{}}"
        f"  if (Date.now() > deadline) return reject(new Error('timeout waiting for ' + {json.dumps(expr)}));"
        f"  setTimeout(poll, 40);"
        f"}})();"
        f"}})"
    )


class TestAppGoalConcierge(unittest.TestCase):
    def test_cyberpunk_weak_vs_strong_hardware_honesty_and_on_demand_store(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sios-u69-hw-") as td:
            base = Path(td)
            weak_plan = plan_app_goal(
                "I want to play Cyberpunk 2077",
                save=True,
                tier_override="Weak",
                free_gb_override=120.0,
                sios_home=base,
            )
            self.assertTrue(weak_plan["ok"])
            self.assertTrue(weak_plan["preview_only"])
            self.assertEqual(weak_plan["app_name"], "Cyberpunk 2077")
            self.assertEqual(weak_plan["hardware_fit"], "heavy_for_this_pc")
            self.assertEqual(weak_plan["recommended_route"], "lightweight_alternative")
            self.assertTrue(weak_plan["game_store_on_demand"])
            self.assertIn("never pre-installed", weak_plan["steps"][0]["detail"].lower())
            self.assertTrue(weak_plan["lightweight_alternative"]["name"])
            self.assertTrue(weak_plan["manual_option"])

            strong_plan = plan_app_goal(
                "Cyberpunk 2077",
                save=True,
                tier_override="Strong",
                free_gb_override=200.0,
                sios_home=base,
            )
            self.assertTrue(strong_plan["ok"])
            self.assertEqual(strong_plan["hardware_fit"], "good_fit")
            self.assertEqual(strong_plan["recommended_route"], "compatibility")
            self.assertIn("never pre-installed", strong_plan["steps"][0]["detail"].lower())

    def test_plain_english_task_goal_and_low_disk_space_warning(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sios-u69-disk-") as td:
            base = Path(td)
            with mock.patch("sios.core.app_goal_concierge.shutil.which", return_value=None):
                plan = plan_app_goal(
                    "I want to edit a video",
                    save=True,
                    tier_override="Standard",
                    free_gb_override=0.3,
                    sios_home=base,
                )
            self.assertTrue(plan["ok"])
            self.assertEqual(plan["app_name"], "Kdenlive")
            self.assertEqual(plan["status"], "planned")
            self.assertTrue(plan["disk_space_warning"])
            self.assertEqual(plan["hardware_fit"], "heavy_for_this_pc")
            self.assertIn("free", plan["hardware_note"].lower())

    def test_already_installed_binary_returns_ready_and_calm_handoff(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sios-u69-ready-") as td:
            base = Path(td)
            with mock.patch(
                "sios.core.app_goal_concierge.shutil.which",
                side_effect=lambda name: "/usr/bin/vlc" if name == "vlc" else None,
            ):
                plan = plan_app_goal(
                    "VLC",
                    save=True,
                    tier_override="Weak",
                    free_gb_override=25.0,
                    sios_home=base,
                )
            self.assertTrue(plan["ok"])
            self.assertEqual(plan["status"], "ready")
            self.assertEqual(plan["installed_binary"], "/usr/bin/vlc")
            self.assertEqual(
                plan["handoff_prompt"],
                "Everything is ready — do you want to open VLC Media Player now?",
            )

    def test_secret_path_blocked_and_permissions_and_cap(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sios-u69-sec-") as td:
            base = Path(td)
            blocked = plan_app_goal(
                "open ~/.ssh/id_rsa with VLC",
                save=True,
                tier_override="Standard",
                free_gb_override=50.0,
                sios_home=base,
            )
            self.assertFalse(blocked["ok"])
            self.assertTrue(blocked["blocked"])
            self.assertEqual(blocked["reason"], "secret_path_blocked")
            self.assertFalse((base / STATE_FILENAME).exists())

            for idx in range(MAX_GOALS + 5):
                res = plan_app_goal(
                    f"VLC project {idx}",
                    save=True,
                    tier_override="Standard",
                    free_gb_override=50.0,
                    sios_home=base,
                )
                self.assertTrue(res["ok"])

            state_file = base / STATE_FILENAME
            self.assertTrue(state_file.is_file())
            mode = stat.S_IMODE(os.stat(state_file).st_mode)
            self.assertEqual(mode, 0o600)

            listed = list_app_goals(sios_home=base)
            self.assertEqual(listed["count"], MAX_GOALS)

    def test_mark_ready_dismiss_and_rewind_hub_25th_and_personal_backup_15th(self) -> None:
        self.assertIn("app_goal_concierge", VALID_REWIND_SOURCES)
        self.assertGreaterEqual(len(VALID_REWIND_SOURCES), 25)
        self.assertIn("app_goals.json", ALLOWLISTED_PERSONAL_STORES)
        self.assertGreaterEqual(len(ALLOWLISTED_PERSONAL_STORES), 15)

        with tempfile.TemporaryDirectory(prefix="sios-u69-rewind-") as td:
            base = Path(td)
            with mock.patch("sios.core.app_goal_concierge.shutil.which", return_value=None):
                planned = plan_app_goal(
                    "edit photos",
                    save=True,
                    tier_override="Standard",
                    free_gb_override=40.0,
                    sios_home=base,
                )
            gid = planned["id"]
            ready = mark_goal_ready(gid, sios_home=base)
            self.assertTrue(ready["ok"])
            self.assertEqual(
                ready["handoff_prompt"],
                "Everything is ready — do you want to open GIMP now?",
            )

            dismissed = dismiss_app_goal(gid, sios_home=base)
            self.assertTrue(dismissed["ok"])
            self.assertEqual(list_app_goals(sios_home=base)["count"], 0)

            timeline = list_rewind_timeline(limit=10, base_dir=base)
            entries = [e for e in timeline["entries"] if e["source"] == "app_goal_concierge"]
            self.assertGreaterEqual(len(entries), 1)
            latest = entries[0]

            req = request_rewind_undo(latest["source"], latest["entry_id"], base_dir=base)
            self.assertTrue(req["ok"])
            applied = apply_rewind_undo(req["confirm_token"], base_dir=base)
            self.assertTrue(applied["ok"], applied)
            self.assertEqual(list_app_goals(sios_home=base)["count"], 1)

            # Direct undo helper works too
            u2 = undo_app_goal_action(sios_home=base)
            self.assertTrue(u2["ok"])

    def test_nlu_chat_router_palette_orchestrator_and_cli(self) -> None:
        intent, _score = classify_semantic_intent("I want to edit a video")
        self.assertEqual(intent, "app_concierge")

        pal = search_palette(query="ask for an app")
        titles = [str(it.get("title") or "") for it in pal.get("items") or []]
        self.assertIn("Ask for an app or game", titles)

        self.assertEqual(match_clause("I want to play Cyberpunk"), "app_goal_concierge")

        with tempfile.TemporaryDirectory(prefix="sios-u69-route-") as td:
            base = Path(td)
            routed = route_chat_message("I want to play Cyberpunk 2077", base_dir=base)
            self.assertEqual(routed.intent, "app_goal_concierge")
            self.assertEqual(routed.suggested_tab, "apps")
            self.assertIn("Cyberpunk 2077", routed.reply)

            # Ensure existing app_concierge routes still work without regression
            existing = route_chat_message("what apps are ready", base_dir=base)
            self.assertEqual(existing.intent, "app_concierge_ready")

            # CLI lazy sios want
            from sios.cli import main as cli_main

            with mock.patch.dict(os.environ, {"SIOS_HOME": str(base)}):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = cli_main(["want", "edit", "a", "video", "--json"])
                self.assertEqual(rc, 0)
                parsed = json.loads(buf.getvalue())
                self.assertTrue(parsed["ok"])
                self.assertEqual(parsed["app_name"], "Kdenlive")
                gid = parsed["id"]

                buf2 = io.StringIO()
                with redirect_stdout(buf2):
                    rc2 = cli_main(["want", "list", "--json"])
                self.assertEqual(rc2, 0)
                listed = json.loads(buf2.getvalue())
                self.assertEqual(listed["count"], 1)

                buf3 = io.StringIO()
                with redirect_stdout(buf3):
                    rc3 = cli_main(["want", "dismiss", gid, "--json"])
                self.assertEqual(rc3, 0)
                dis = json.loads(buf3.getvalue())
                self.assertTrue(dis["ok"])

    def test_web_api_auth_and_crud(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sios-u69-api-") as td:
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

                st_unauth, _ = _http_json(f"{url_base}/api/apps/goals")
                self.assertIn(st_unauth, (401, 403))

                st_plan, plan_res = _http_json(
                    f"{url_base}/api/apps/goal-plan",
                    method="POST",
                    token=tok,
                    body={
                        "request": "Cyberpunk 2077",
                        "save": True,
                        "tier_override": "Weak",
                        "free_gb_override": 100.0,
                    },
                )
                self.assertEqual(st_plan, 200, plan_res)
                self.assertEqual(plan_res["hardware_fit"], "heavy_for_this_pc")
                gid = plan_res["id"]

                st_sec, sec_res = _http_json(
                    f"{url_base}/api/apps/goal-plan",
                    method="POST",
                    token=tok,
                    body={"request": "open ~/.ssh/id_ed25519"},
                )
                self.assertEqual(st_sec, 403, sec_res)
                self.assertEqual(sec_res["reason"], "secret_path_blocked")

                st_list, list_res = _http_json(f"{url_base}/api/apps/goals", token=tok)
                self.assertEqual(st_list, 200)
                self.assertEqual(list_res["count"], 1)

                st_dis, dis_res = _http_json(
                    f"{url_base}/api/apps/goals/dismiss",
                    method="POST",
                    token=tok,
                    body={"goal_id": gid},
                )
                self.assertEqual(st_dis, 200, dis_res)
                self.assertEqual(dis_res["remaining_count"], 0)
            finally:
                srv.stop()

    def test_code_hygiene_ast_and_protected_manifest(self) -> None:
        repo = Path(__file__).resolve().parents[1]
        src_path = repo / "src/sios/core/app_goal_concierge.py"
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

    def test_headless_chrome_goal_concierge_two_viewports(self) -> None:
        from tests.test_breath_live_panels import _stop_chrome
        from tests.test_hybrid_mode_and_live_setup import _FETCH_LOG, _find_chrome, _open_cdp_session

        chrome = _find_chrome()
        if not chrome:
            self.skipTest("Headless Chrome not installed")

        with tempfile.TemporaryDirectory(prefix="sios-u69-chrome-") as td:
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
                            'document.readyState === "complete" && Boolean(window.__siosControlCenter) && Boolean(document.getElementById("cc-app-goal-concierge-card"))'
                        )
                    )
                    init_state = cdp.eval_js(
                        """(() => ({
                          tabCount: document.querySelectorAll(".cc-tab").length,
                          overflow: document.documentElement.scrollWidth > window.innerWidth,
                          eagerFetches: (window.__ccFetchLog || []).filter(u => u.includes("/api/apps/goal")),
                          errs: window.__pageErrs || [],
                        }))()"""
                    )
                    self.assertEqual(init_state["tabCount"], 12)
                    self.assertFalse(init_state["overflow"], f"Horizontal overflow at {width}x{height}")
                    self.assertEqual(init_state["eagerFetches"], [], f"Eager fetches: {init_state['eagerFetches']}")
                    self.assertEqual(init_state["errs"], [])

                # Open Control Center -> Local Apps tab -> submit a goal interactively
                cdp.eval_js(
                    """(() => {
                      window.__siosControlCenter.open();
                      window.__siosControlCenter.setTab("apps");
                    })()"""
                )
                cdp.eval_js(
                    _wait_js(
                        'Boolean(document.getElementById("cc-app-goal-input")) && !document.querySelector("[data-cc-panel=apps]").hidden'
                    )
                )
                cdp.eval_js(
                    """(() => {
                      const inp = document.getElementById("cc-app-goal-input");
                      inp.value = "I want to edit a video";
                      document.getElementById("cc-app-goal-plan-btn").click();
                    })()"""
                )
                cdp.eval_js(
                    _wait_js(
                        '!document.getElementById("cc-app-goal-plan-result").hidden && document.querySelectorAll("#cc-app-goal-saved-list .cc-item").length >= 1'
                    )
                )
                live_state = cdp.eval_js(
                    """(() => ({
                      planText: (document.getElementById("cc-app-goal-plan-result")?.textContent || "").trim(),
                      savedCount: document.querySelectorAll("#cc-app-goal-saved-list .cc-item").length,
                      badge: (document.getElementById("cc-app-goal-fit-badge")?.textContent || "").trim(),
                      overflow: document.documentElement.scrollWidth > window.innerWidth,
                      errs: window.__pageErrs || [],
                    }))()"""
                )
                self.assertIn("Kdenlive", live_state["planText"])
                self.assertIn("Everything is ready", live_state["planText"])
                self.assertGreaterEqual(live_state["savedCount"], 1)
                self.assertFalse(live_state["overflow"])
                self.assertEqual(live_state["errs"], [])
            finally:
                _stop_chrome(proc)
                srv.stop()


if __name__ == "__main__":
    unittest.main()
