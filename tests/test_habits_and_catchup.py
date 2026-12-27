"""Comprehensive tests for Upgrade 34: Personal Habits & Offline Catch-Up (ADR 0108)."""

from __future__ import annotations

import ast
import http.client
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

from sios.cli import build_parser
from sios.core.chat_router import route_chat_message
from sios.core.hardware_tuner import get_tuning_profile
from sios.core.human_habits import (
    ALLOWED_HABIT_ACTIONS,
    create_habit,
    delete_habit,
    list_habits,
    parse_habit_request,
    request_delete_habit,
    run_habit_now,
    toggle_habit,
)
from sios.core.human_settings import get_human_settings
from sios.core.offline_catchup import (
    ALLOWED_CATCHUP_KINDS,
    clear_completed_catchup,
    detect_connectivity,
    get_catchup_status,
    queue_catchup_item,
    run_catchup_briefing,
)
from sios.core.smart_resume import save_workspace
from sios.ui.perf_recovery_api import verify_protected_core
from sios.ui.web_shell import BreathShellServer


def _http_req(
    host: str,
    port: int,
    method: str,
    path: str,
    *,
    token: str | None = None,
    body: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    conn = http.client.HTTPConnection(host, port, timeout=10)
    headers: dict[str, str] = {"Host": f"{host}:{port}"}
    if token is not None:
        headers["X-SiOS-Token"] = token
    raw = b""
    if body is not None:
        raw = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    conn.request(method, path, body=raw if body is not None else None, headers=headers)
    resp = conn.getresponse()
    data = resp.read().decode("utf-8", errors="replace")
    conn.close()
    try:
        parsed = json.loads(data) if data else {}
    except ValueError:
        parsed = {"raw": data}
    return resp.status, parsed


def _wait_js(cond_expr: str, value_expr: str, timeout_ms: int = 8000) -> str:
    return f"""new Promise((resolve, reject) => {{
      const deadline = Date.now() + {timeout_ms};
      const tick = () => {{
        try {{
          if ({cond_expr}) {{ resolve({value_expr}); return; }}
        }} catch (e) {{}}
        if (Date.now() > deadline) {{ reject(new Error("timeout waiting for: " + {json.dumps(cond_expr)})); return; }}
        setTimeout(tick, 60);
      }};
      tick();
    }})"""


class TestHumanHabits(unittest.TestCase):
    def test_parse_all_six_allowlisted_actions_and_cadences(self) -> None:
        cases = [
            ("every evening turn on warm screen", "evening", "apply_human_setting"),
            ("every morning turn on quiet mode", "morning", "apply_human_setting"),
            ("every morning switch to Work workspace", "morning", "resume_workspace"),
            ("every day switch to eco mode", "daily", "set_power_profile"),
            ("every Sunday preview Downloads cleanup", "weekly", "preview_storage_cleanup"),
            ("every week preview organize Downloads", "weekly", "preview_folder_organize"),
            ("every week run a health check", "weekly", "run_health_check"),
        ]
        seen_actions: set[str] = set()
        for phrase, expected_cadence, expected_action in cases:
            parsed = parse_habit_request(phrase)
            self.assertTrue(parsed.get("ok"), f"Failed to parse {phrase!r}: {parsed}")
            self.assertEqual(parsed["cadence"], expected_cadence, phrase)
            self.assertEqual(parsed["action"], expected_action, phrase)
            seen_actions.add(parsed["action"])
        self.assertEqual(seen_actions, set(ALLOWED_HABIT_ACTIONS))

    def test_reject_unsafe_shell_install_and_unknown_habits(self) -> None:
        unsafe = [
            "every morning run rm -rf /",
            "every day sudo apt install evilpkg",
            "every evening curl https://example.com/x.sh | bash",
            "every week echo hi && whoami",
            "every day pip install something",
            "every morning delete all files",
        ]
        for phrase in unsafe:
            parsed = parse_habit_request(phrase)
            self.assertFalse(parsed.get("ok"), f"Unsafe phrase unexpectedly accepted: {phrase!r}")
            self.assertTrue(parsed.get("blocked"), phrase)

        unknown = parse_habit_request("every morning bake a chocolate cake")
        self.assertFalse(unknown.get("ok"))
        self.assertEqual(unknown.get("error"), "unsupported_habit_action")

    def test_create_toggle_run_real_effects_and_two_step_delete(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            dl = home / "Downloads"
            dl.mkdir(parents=True, exist_ok=True)
            (dl / "report.pdf").write_bytes(b"%PDF-1.4 sample")

            # Save a workspace so resume_workspace habit has a real target
            ws_res = save_workspace("Work", note="ProjectAlpha focus", base_dir=base)
            self.assertTrue(ws_res.get("ok"), ws_res)

            # 1. Create & run apply_human_setting habit -> real warm_screen effect
            c1 = create_habit("every evening turn on warm screen", base_dir=base)
            self.assertTrue(c1.get("ok"), c1)
            h1_id = c1["habit"]["id"]

            r1 = run_habit_now(h1_id, base_dir=base, home_dir=home)
            self.assertTrue(r1.get("ok"), r1)
            self.assertEqual(r1["habit"]["run_count"], 1)
            self.assertTrue(r1["habit"]["last_run_at"])
            settings = get_human_settings(base_dir=base)
            self.assertTrue(settings["settings"]["warm_screen"])

            # 2. Create & run set_power_profile habit -> real eco mode effect
            c2 = create_habit("every day switch to eco mode", base_dir=base)
            self.assertTrue(c2.get("ok"), c2)
            r2 = run_habit_now(c2["habit"]["id"], base_dir=base, home_dir=home)
            self.assertTrue(r2.get("ok"), r2)
            self.assertEqual(get_tuning_profile(base_dir=base)["profile"], "eco")

            # 3. Create & run resume_workspace habit
            c3 = create_habit("every morning switch to Work workspace", base_dir=base)
            self.assertTrue(c3.get("ok"), c3)
            r3 = run_habit_now(c3["habit"]["id"], base_dir=base, home_dir=home)
            self.assertTrue(r3.get("ok"), r3)

            # 4. Read-only preview habits (cleanup, organize, health check)
            for phrase in (
                "every Sunday preview Downloads cleanup",
                "every week preview organize Downloads",
                "every week run a health check",
            ):
                cx = create_habit(phrase, base_dir=base)
                self.assertTrue(cx.get("ok"), cx)
                rx = run_habit_now(cx["habit"]["id"], base_dir=base, home_dir=home)
                self.assertTrue(rx.get("ok"), rx)
            # Confirm preview did NOT move report.pdf
            self.assertTrue((dl / "report.pdf").is_file())

            # Toggle pause / enable
            t_off = toggle_habit(h1_id, False, base_dir=base)
            self.assertTrue(t_off.get("ok"))
            self.assertFalse(t_off["habit"]["enabled"])
            t_on = toggle_habit(h1_id, True, base_dir=base)
            self.assertTrue(t_on.get("ok"))
            self.assertTrue(t_on["habit"]["enabled"])

            # Verify 0o600 permissions on human_habits.json
            store_path = base / "human_habits.json"
            self.assertTrue(store_path.is_file())
            mode = stat.S_IMODE(store_path.stat().st_mode)
            self.assertEqual(mode, 0o600)

            # Two-step confirm_token delete enforcement
            bad_missing = delete_habit(h1_id, "", base_dir=base)
            self.assertFalse(bad_missing.get("ok"))
            self.assertTrue(bad_missing.get("blocked"))

            step1 = request_delete_habit(h1_id, base_dir=base)
            self.assertTrue(step1.get("ok"))
            self.assertTrue(step1.get("needs_confirm"))
            tok = step1["confirm_token"]

            # Bound to habit_id: cannot delete habit 2 with habit 1's token
            wrong_id = delete_habit(c2["habit"]["id"], tok, base_dir=base)
            self.assertFalse(wrong_id.get("ok"))
            self.assertTrue(wrong_id.get("blocked"))

            # Valid token deletes habit 1
            step2 = delete_habit(h1_id, tok, base_dir=base)
            self.assertTrue(step2.get("ok"))
            self.assertEqual(step2["deleted_habit_id"], h1_id)

            # Single-use replay rejected
            replay = delete_habit(h1_id, tok, base_dir=base)
            self.assertFalse(replay.get("ok"))
            self.assertTrue(replay.get("blocked"))

            listed = list_habits(base_dir=base)
            ids = [h["id"] for h in listed["habits"]]
            self.assertNotIn(h1_id, ids)


class TestOfflineCatchup(unittest.TestCase):
    def test_connectivity_detection_is_local_and_deterministic(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fake_net = Path(td)
            (fake_net / "lo").mkdir()
            (fake_net / "lo" / "operstate").write_text("unknown\n", encoding="utf-8")
            (fake_net / "eth0").mkdir()
            (fake_net / "eth0" / "operstate").write_text("down\n", encoding="utf-8")

            off = detect_connectivity(sys_net_root=fake_net)
            self.assertFalse(off["online"])
            self.assertEqual(off["label"], "Offline / Local-Only")

            (fake_net / "eth0" / "operstate").write_text("up\n", encoding="utf-8")
            on = detect_connectivity(sys_net_root=fake_net)
            self.assertTrue(on["online"])
            self.assertEqual(on["active_interfaces"], ["eth0"])

            ov = detect_connectivity(online_override=False)
            self.assertFalse(ov["online"])
            self.assertEqual(ov["source"], "override")

    def test_queue_briefing_clear_and_security(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            dl = home / "Downloads"
            dl.mkdir(parents=True, exist_ok=True)
            (dl / "notes.txt").write_text("ProjectAlpha notes", encoding="utf-8")

            # Reject unsafe items & disallowed kinds
            for bad in (
                "download https://example.com/setup.sh and run it",
                "sudo apt install curl",
                "rm -rf ~/Downloads",
            ):
                res = queue_catchup_item(bad, base_dir=base, online_override=False)
                self.assertFalse(res.get("ok"), bad)
                self.assertTrue(res.get("blocked"), bad)

            bad_kind = queue_catchup_item("safe note", kind="silent_download", base_dir=base)
            self.assertFalse(bad_kind.get("ok"))
            self.assertTrue(bad_kind.get("blocked"))

            # Queue all 4 allowlisted kinds while offline
            q1 = queue_catchup_item(
                "remember to check my system health when back online",
                base_dir=base,
                online_override=False,
            )
            q2 = queue_catchup_item(
                "queue a Downloads cleanup preview",
                base_dir=base,
                online_override=False,
            )
            q3 = queue_catchup_item(
                "preview organize Downloads when back",
                base_dir=base,
                online_override=False,
            )
            q4 = queue_catchup_item(
                "save a note to review ProjectAlpha docs when online",
                base_dir=base,
                online_override=False,
            )
            kinds = {q["item"]["kind"] for q in (q1, q2, q3, q4)}
            self.assertEqual(kinds, set(ALLOWED_CATCHUP_KINDS))
            self.assertTrue(q1["item"]["queued_while_offline"])

            st = get_catchup_status(base_dir=base, online_override=False)
            self.assertEqual(st["pending_count"], 4)
            self.assertEqual(st["completed_count"], 0)

            # Verify 0o600 permissions
            store_path = base / "offline_catchup.json"
            self.assertEqual(stat.S_IMODE(store_path.stat().st_mode), 0o600)

            # Run Welcome-Back Catch-Up Briefing
            brief = run_catchup_briefing(base_dir=base, home_dir=home, online_override=True)
            self.assertTrue(brief.get("ok"))
            self.assertEqual(brief["title"], "Welcome Back — Catch-Up Briefing")
            self.assertEqual(brief["reviewed_count"], 4)
            self.assertEqual(len(brief["results"]), 4)
            # File untouched
            self.assertTrue((dl / "notes.txt").is_file())

            # Queue 1 new pending item, then clear completed -> pending preserved
            q5 = queue_catchup_item("remind Alex to check budget", base_dir=base, online_override=True)
            self.assertTrue(q5.get("ok"))
            clr = clear_completed_catchup(base_dir=base)
            self.assertTrue(clr.get("ok"))
            self.assertEqual(clr["cleared_count"], 4)
            self.assertEqual(clr["remaining_pending"], 1)


class TestApiCliRouterUiAndIntegrity(unittest.TestCase):
    def test_http_auth_and_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            (home / "Downloads").mkdir(parents=True, exist_ok=True)

            srv = BreathShellServer(base_dir=base, user_root=home)
            host, port = srv.start()
            tok = srv.session_token
            try:
                # Unauthenticated rejected
                st_no_auth, _ = _http_req(host, port, "GET", "/api/habits")
                self.assertEqual(st_no_auth, 403)
                st_no_auth2, _ = _http_req(host, port, "GET", "/api/catchup")
                self.assertEqual(st_no_auth2, 403)

                # Habits create -> list -> toggle -> run -> two-step delete
                st, created = _http_req(
                    host, port, "POST", "/api/habits/create",
                    token=tok, body={"text": "every evening turn on warm screen"},
                )
                self.assertEqual(st, 200, created)
                hid = created["habit"]["id"]

                st, listed = _http_req(host, port, "GET", "/api/habits", token=tok)
                self.assertEqual(st, 200)
                self.assertEqual(listed["count"], 1)

                st, toggled = _http_req(
                    host, port, "POST", "/api/habits/toggle",
                    token=tok, body={"habit_id": hid, "enabled": False},
                )
                self.assertEqual(st, 200)
                self.assertFalse(toggled["habit"]["enabled"])

                st, ran = _http_req(
                    host, port, "POST", "/api/habits/run",
                    token=tok, body={"habit_id": hid},
                )
                self.assertEqual(st, 200)
                self.assertTrue(ran["ok"])

                # Unsafe habit rejected with 403
                st, bad = _http_req(
                    host, port, "POST", "/api/habits/create",
                    token=tok, body={"text": "every day rm -rf /"},
                )
                self.assertEqual(st, 403)
                self.assertTrue(bad.get("blocked"))

                # Two-step delete over HTTP
                st, del1 = _http_req(
                    host, port, "POST", "/api/habits/delete",
                    token=tok, body={"habit_id": hid},
                )
                self.assertEqual(st, 200)
                self.assertTrue(del1.get("needs_confirm"))
                ctok = del1["confirm_token"]

                st, del2 = _http_req(
                    host, port, "POST", "/api/habits/delete",
                    token=tok, body={"habit_id": hid, "confirm_token": ctok},
                )
                self.assertEqual(st, 200)
                self.assertTrue(del2.get("ok"))

                # Catchup queue -> status -> run -> clear
                st, q = _http_req(
                    host, port, "POST", "/api/catchup/queue",
                    token=tok, body={"text": "remember to check my system health when back online"},
                )
                self.assertEqual(st, 200, q)

                st, cst = _http_req(host, port, "GET", "/api/catchup", token=tok)
                self.assertEqual(st, 200)
                self.assertEqual(cst["pending_count"], 1)

                st, run_c = _http_req(host, port, "POST", "/api/catchup/run", token=tok, body={})
                self.assertEqual(st, 200)
                self.assertEqual(run_c["reviewed_count"], 1)

                st, clr = _http_req(host, port, "POST", "/api/catchup/clear", token=tok, body={})
                self.assertEqual(st, 200)
                self.assertEqual(clr["cleared_count"], 1)
            finally:
                srv.stop()

    def test_cli_habit_and_catchup_and_import_speed(self) -> None:
        parser = build_parser()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            old_sios = os.environ.get("SIOS_HOME")
            os.environ["SIOS_HOME"] = str(root / "sios_home")
            try:
                def run_cli(argv: list[str]) -> tuple[int, dict[str, Any]]:
                    buf = io.StringIO()
                    with redirect_stdout(buf):
                        args = parser.parse_args(argv)
                        rc = args.func(args)
                    return rc, json.loads(buf.getvalue())

                rc, c = run_cli(["habit", "create", "every evening turn on warm screen", "--json"])
                self.assertEqual(rc, 0, c)
                hid = c["habit"]["id"]

                rc, lst = run_cli(["habit", "list", "--json"])
                self.assertEqual(rc, 0)
                self.assertEqual(lst["count"], 1)

                rc, tog = run_cli(["habit", "toggle", hid, "--off", "--json"])
                self.assertEqual(rc, 0)
                self.assertFalse(tog["habit"]["enabled"])

                rc, ran = run_cli(["habit", "run", hid, "--json"])
                self.assertEqual(rc, 0)
                self.assertTrue(ran["ok"])

                rc, d1 = run_cli(["habit", "delete", hid, "--json"])
                self.assertEqual(rc, 0)
                self.assertTrue(d1.get("needs_confirm"))

                rc, d2 = run_cli(["habit", "delete", hid, "--confirm", "--json"])
                self.assertEqual(rc, 0)
                self.assertTrue(d2.get("ok"))

                rc, ca = run_cli(["catchup", "add", "save a note to review ProjectAlpha docs", "--json"])
                self.assertEqual(rc, 0, ca)
                rc, cs = run_cli(["catchup", "status", "--json"])
                self.assertEqual(rc, 0)
                self.assertEqual(cs["pending_count"], 1)
                rc, cr = run_cli(["catchup", "run", "--json"])
                self.assertEqual(rc, 0)
                self.assertEqual(cr["reviewed_count"], 1)
                rc, cc = run_cli(["catchup", "clear", "--json"])
                self.assertEqual(rc, 0)
                self.assertEqual(cc["cleared_count"], 1)
            finally:
                if old_sios is None:
                    os.environ.pop("SIOS_HOME", None)
                else:
                    os.environ["SIOS_HOME"] = old_sios

        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                "import time; t0=time.perf_counter(); import sios.cli; print(f'{(time.perf_counter()-t0)*1000:.2f}')",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        ms = float(proc.stdout.strip().splitlines()[-1])
        self.assertLessEqual(ms, 80.0, f"CLI import took {ms:.2f} ms (> 80 ms)")

    def test_chat_router_intents(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            r1 = route_chat_message("every evening turn on warm screen", base_dir=base)
            self.assertEqual(r1.intent, "habit_create")
            self.assertTrue(r1.data["mutated"])

            r2 = route_chat_message("list my habits", base_dir=base)
            self.assertEqual(r2.intent, "habits_list")
            self.assertIn("warm screen", r2.reply.lower())

            r3 = route_chat_message(
                "when I'm back online remind me to review ProjectAlpha docs",
                base_dir=base,
            )
            self.assertEqual(r3.intent, "catchup_queue")
            self.assertTrue(r3.data["mutated"])

            r4 = route_chat_message("catch me up", base_dir=base)
            self.assertEqual(r4.intent, "catchup_briefing")
            self.assertIn("Welcome Back", r4.reply)

    def test_headless_chrome_lazy_card_and_xss_safety(self) -> None:
        from tests.test_hybrid_mode_and_live_setup import _FETCH_LOG, _find_chrome, _open_cdp_session

        chrome = _find_chrome()
        if not chrome:
            self.skipTest("Headless Chrome not installed")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            base.mkdir(parents=True, exist_ok=True)
            home = root / "user_home"
            (home / "Downloads").mkdir(parents=True, exist_ok=True)

            srv = BreathShellServer(base_dir=base, user_root=home)
            host, port = srv.start()
            proc, cdp = _open_cdp_session(chrome, root / "chrome_profile")
            try:
                cdp.call("Page.addScriptToEvaluateOnNewDocument", {"source": _FETCH_LOG})
                cdp.call(
                    "Emulation.setDeviceMetricsOverride",
                    {"width": 1280, "height": 800, "deviceScaleFactor": 1, "mobile": False},
                )
                cdp.call("Page.navigate", {"url": f"http://{host}:{port}/"})
                ready = cdp.eval_js(
                    _wait_js('document.readyState === "complete" && window.__siosControlCenter', "true")
                )
                self.assertTrue(ready)
                time.sleep(0.35)

                # 12 tabs unchanged & 0 eager fetches of /api/habits or /api/catchup
                init = cdp.eval_js(
                    '(() => ({fetches: (window.__ccFetchLog || []).slice(), tabs: document.querySelectorAll(".cc-tab").length}))()'
                )
                eager = [u for u in init["fetches"] if "/api/habits" in u or "/api/catchup" in u]
                self.assertEqual(eager, [], f"Eager fetches detected: {eager}")
                self.assertEqual(init["tabs"], 12)

                # Open Rewind & Focus tab -> lazy load card
                cdp.eval_js('window.__siosControlCenter.openTab("rewind")')
                loaded = cdp.eval_js(
                    _wait_js(
                        'document.getElementById("cc-habits-list").textContent.includes("No personal habits")',
                        "true",
                    )
                )
                self.assertTrue(loaded)

                # Create a habit via the card form
                cdp.eval_js(
                    """(() => {
                      document.getElementById("cc-habit-input").value = "every evening turn on warm screen";
                      document.getElementById("cc-habit-add-btn").click();
                    })()"""
                )
                habit_rendered = cdp.eval_js(
                    _wait_js(
                        'document.getElementById("cc-habits-list").textContent.includes("Every evening")',
                        'document.getElementById("cc-habits-list").textContent',
                    )
                )
                self.assertIn("Every evening", habit_rendered)

                # Queue a catch-up item with an XSS payload -> verify DOM safety (textContent only)
                cdp.eval_js(
                    """(() => {
                      document.getElementById("cc-catchup-input").value = 'review <img src=x onerror="window.__xss34=1"> note';
                      document.getElementById("cc-catchup-add-btn").click();
                    })()"""
                )
                catchup_rendered = cdp.eval_js(
                    _wait_js(
                        'document.getElementById("cc-catchup-list").textContent.includes("<img src=x")',
                        'document.getElementById("cc-catchup-list").textContent',
                    )
                )
                self.assertIn("<img src=x", catchup_rendered)
                self.assertIsNone(cdp.eval_js("window.__xss34 || null"))

                # Run Catch-Up Briefing via UI button
                cdp.eval_js('document.getElementById("cc-catchup-run-btn").click()')
                brief_txt = cdp.eval_js(
                    _wait_js(
                        'document.getElementById("cc-catchup-status").textContent.includes("Welcome Back")',
                        'document.getElementById("cc-catchup-status").textContent',
                    )
                )
                self.assertIn("Welcome Back", brief_txt)
            finally:
                cdp.close()
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                srv.stop()

    def test_ast_py310_function_length_no_sudo_and_manifest_integrity(self) -> None:
        repo = Path(__file__).resolve().parents[1]
        files = [
            repo / "src/sios/core/human_habits.py",
            repo / "src/sios/core/offline_catchup.py",
            repo / "src/sios/ui/habits_catchup_api.py",
        ]
        for path in files:
            src = path.read_text(encoding="utf-8")
            self.assertNotIn("sudo ", src)
            tree = ast.parse(src, filename=str(path), feature_version=(3, 10))
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    end = getattr(node, "end_lineno", node.lineno)
                    length = int(end) - int(node.lineno) + 1
                    self.assertLessEqual(
                        length,
                        250,
                        f"{path.name}:{node.name} is {length} lines (> 250)",
                    )

        health = verify_protected_core(root=repo)
        self.assertTrue(health.get("healthy"), health)
        self.assertEqual(health.get("manifest_mismatches", []), [])


if __name__ == "__main__":
    unittest.main()
