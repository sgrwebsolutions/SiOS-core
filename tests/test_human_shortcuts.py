"""Unit, API, security, CLI, chat-router, and headless-Chrome tests for Upgrade 28 (ADR 0102)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from sios.core.chat_router import route_chat_message
from sios.core.hardware_tuner import get_tuning_profile
from sios.core.human_shortcuts import (
    ShortcutValidationError,
    build_first_week_digest,
    delete_shortcut,
    list_shortcuts,
    parse_shortcut_request,
    run_shortcut,
    save_shortcut,
    validate_shortcut_actions,
)
from sios.core.workspace_mode import get_interface_mode
from sios.ui.perf_recovery_api import verify_protected_core
from sios.ui.approval_dialog import StaticApprovalVerifier
from sios.ui.web_shell import BreathShellServer


def _http_json(
    host: str,
    port: int,
    method: str,
    path: str,
    *,
    token: str | None = None,
    body: dict | None = None,
    extra_headers: dict[str, str] | None = None,
) -> tuple[int, dict]:
    url = f"http://{host}:{port}{path}"
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Origin": f"http://{host}:{port}"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    if token is not None:
        headers["X-SiOS-Token"] = token
    if extra_headers:
        headers.update(extra_headers)
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            return exc.code, json.loads(raw)
        except Exception:
            return exc.code, {"raw": raw}


class TestHumanShortcutsCore(unittest.TestCase):
    def test_parse_natural_language_shortcuts(self) -> None:
        p1 = parse_shortcut_request("save shortcut focus time to switch to talk mode and set eco power")
        self.assertEqual(p1["name"], "focus time")
        self.assertEqual(p1["trigger_phrase"], "focus time")
        self.assertEqual(
            p1["actions"],
            [
                {"type": "set_interface_mode", "value": "talk"},
                {"type": "set_tune_profile", "value": "eco"},
            ],
        )

        p2 = parse_shortcut_request("whenever I say morning setup, switch to hybrid mode and check system health")
        self.assertEqual(p2["name"], "morning setup")
        self.assertEqual(
            p2["actions"],
            [
                {"type": "set_interface_mode", "value": "hybrid"},
                {"type": "health_summary"},
            ],
        )

        p3 = parse_shortcut_request("app check: check compatibility for Photoshop and preview plan to organize my downloads")
        self.assertEqual(p3["name"], "app check")
        self.assertEqual(p3["actions"][0], {"type": "compat_check", "target": "Photoshop"})
        self.assertEqual(p3["actions"][1], {"type": "plan_preview", "goal": "organize my downloads"})

    def test_rejects_shell_sudo_and_secret_paths(self) -> None:
        unsafe_sentences = [
            "save shortcut evil to run bash -c id",
            "whenever I say hack, sudo apt install nmap",
            "save shortcut wipe to rm -rf /",
            "save shortcut leak to check compatibility for ~/.ssh/id_rsa",
            "save shortcut gh to check compatibility for ~/.config/gh/hosts.yml",
            "save shortcut env to preview plan for reading /etc/shadow",
        ]
        for sentence in unsafe_sentences:
            with self.subTest(sentence=sentence):
                with self.assertRaises(ShortcutValidationError) as ctx:
                    parse_shortcut_request(sentence)
                self.assertTrue(ctx.exception.blocked, f'expected blocked=True for {sentence}')

        with self.assertRaises(ShortcutValidationError) as ctx:
            validate_shortcut_actions([{"type": "shell", "cmd": "id"}])
        self.assertTrue(ctx.exception.blocked)

        with self.assertRaises(ShortcutValidationError) as ctx:
            validate_shortcut_actions([{"type": "compat_check", "target": "~/.ssh/id_rsa"}])
        self.assertTrue(ctx.exception.blocked)

        with self.assertRaises(ShortcutValidationError) as ctx:
            validate_shortcut_actions([{"type": "plan_preview", "goal": "copy ~/.config/gh/hosts.yml"}])
        self.assertTrue(ctx.exception.blocked)

    def test_save_run_digest_and_delete(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            saved = save_shortcut(
                sentence="save shortcut focus time to switch to talk mode and set eco power and check system health",
                base_dir=base,
            )
            self.assertEqual(saved["run_count"], 0)
            self.assertTrue((base / "human_shortcuts.json").is_file())
            self.assertEqual(len(list_shortcuts(base)), 1)

            res = run_shortcut("focus time", base_dir=base)
            self.assertTrue(res["ok"])
            self.assertEqual(len(res["steps"]), 3)
            self.assertEqual(res["shortcut"]["run_count"], 1)
            self.assertIsNotNone(res["shortcut"]["last_run_at"])
            self.assertEqual(get_interface_mode(base)["mode"], "talk")
            self.assertEqual(get_tuning_profile(base)["profile"], "eco")

            # Plan preview step stays strictly dry-run (never creates or mutates files)
            plan_sc = save_shortcut(
                sentence="tidy preview: preview plan to organize my downloads",
                base_dir=base,
            )
            plan_res = run_shortcut(plan_sc["id"], base_dir=base)
            self.assertTrue(plan_res["ok"])
            self.assertIn("Dry-run preview", plan_res["steps"][0]["summary"])

            digest = build_first_week_digest(base)
            self.assertTrue(digest["ok"])
            self.assertFalse(digest["telemetry"])
            self.assertEqual(digest["interface_mode"], "talk")
            self.assertEqual(digest["tune_profile"], "eco")
            self.assertEqual(digest["shortcut_count"], 2)
            self.assertEqual(digest["total_shortcut_runs"], 2)
            self.assertEqual(digest["most_used_shortcut"], "focus time")
            self.assertGreaterEqual(len(digest["sentences"]), 3)
            self.assertLessEqual(len(digest["sentences"]), 4)
            self.assertIn("zero cloud telemetry", digest["summary"].lower())

            del_res = delete_shortcut(saved["id"], base_dir=base)
            self.assertTrue(del_res["ok"])
            self.assertEqual(del_res["remaining"], 1)


class TestHumanShortcutsAPIAndCLI(unittest.TestCase):
    def test_http_endpoints_auth_security_and_two_step_delete(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            srv = BreathShellServer(base_dir=base, approval_verifier=StaticApprovalVerifier(approved=True))
            host, port = srv.start()
            try:
                # Unauthenticated GET/POST rejected with 403
                st_unauth, _ = _http_json(host, port, "GET", "/api/shortcuts/list")
                self.assertEqual(st_unauth, 403)

                token = srv.session_token
                st_list, data_list = _http_json(host, port, "GET", "/api/shortcuts/list", token=token)
                self.assertEqual(st_list, 200)
                self.assertTrue(data_list["ok"])
                self.assertEqual(data_list["count"], 0)
                self.assertIn("digest", data_list)
                self.assertFalse(data_list["digest"]["telemetry"])

                # Unsafe shell & secret-path saves rejected with 403
                st_shell, data_shell = _http_json(
                    host, port, "POST", "/api/shortcuts/save",
                    token=token,
                    body={"sentence": "save shortcut bad to sudo rm -rf /"},
                )
                self.assertEqual(st_shell, 403)
                self.assertTrue(data_shell["blocked"])

                st_sec, data_sec = _http_json(
                    host, port, "POST", "/api/shortcuts/save",
                    token=token,
                    body={"name": "ssh", "actions": [{"type": "compat_check", "target": "~/.ssh/id_rsa"}]},
                )
                self.assertEqual(st_sec, 403)
                self.assertTrue(data_sec["blocked"])

                # Save valid shortcut
                st_save, data_save = _http_json(
                    host, port, "POST", "/api/shortcuts/save",
                    token=token,
                    body={"sentence": "whenever I say morning setup, switch to hybrid mode and set balanced power"},
                )
                self.assertEqual(st_save, 200)
                sc_id = data_save["shortcut"]["id"]

                # Run shortcut
                st_run, data_run = _http_json(
                    host, port, "POST", "/api/shortcuts/run",
                    token=token,
                    body={"id": sc_id},
                )
                self.assertEqual(st_run, 200)
                self.assertEqual(data_run["shortcut"]["run_count"], 1)

                # Delete without confirm_token rejected with 403
                st_del_no, data_del_no = _http_json(
                    host, port, "POST", "/api/shortcuts/delete",
                    token=token,
                    body={"id": sc_id},
                )
                self.assertEqual(st_del_no, 403)
                self.assertTrue(data_del_no["requires_confirmation"])

                # Real two-step challenge + approve -> delete succeeds
                st_ch, ch = _http_json(
                    host, port, "POST", "/api/confirm/challenge",
                    token=token,
                    body={"action": "shortcut_delete", "target": sc_id, "summary": "Delete shortcut"},
                )
                self.assertEqual(st_ch, 200)
                st_ap, ap = _http_json(
                    host, port, "POST", "/api/confirm/approve",
                    token=token,
                    extra_headers={"X-SiOS-Confirm": "1"},
                    body={"challenge_id": ch["challenge_id"]},
                )
                self.assertEqual(st_ap, 200)
                st_del_ok, data_del_ok = _http_json(
                    host, port, "POST", "/api/shortcuts/delete",
                    token=token,
                    body={"id": sc_id, "confirm_token": ap["approval_token"]},
                )
                self.assertEqual(st_del_ok, 200)
                self.assertTrue(data_del_ok["ok"])
                self.assertEqual(data_del_ok["remaining"], 0)
            finally:
                srv.stop()

    def test_cli_shortcut_subcommands(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env = dict(os.environ)
            env["SIOS_HOME"] = td
            env["PYTHONPATH"] = str(SRC)

            def run_cli(*args: str) -> subprocess.CompletedProcess[str]:
                return subprocess.run(
                    [sys.executable, "-m", "sios", "shortcut", *args],
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=15,
                )

            p_save = run_cli("save", "focus time: switch to talk mode and set eco power", "--json")
            self.assertEqual(p_save.returncode, 0, p_save.stderr)
            saved = json.loads(p_save.stdout)
            self.assertTrue(saved["ok"])
            sc_id = saved["shortcut"]["id"]

            p_list = run_cli("list", "--json")
            self.assertEqual(p_list.returncode, 0)
            self.assertEqual(json.loads(p_list.stdout)["count"], 1)

            p_run = run_cli("run", "focus time", "--json")
            self.assertEqual(p_run.returncode, 0)
            self.assertEqual(json.loads(p_run.stdout)["shortcut"]["run_count"], 1)

            p_dig = run_cli("digest", "--json")
            self.assertEqual(p_dig.returncode, 0)
            self.assertFalse(json.loads(p_dig.stdout)["telemetry"])

            p_del_no = run_cli("delete", sc_id, "--json")
            self.assertEqual(p_del_no.returncode, 1)
            self.assertTrue(json.loads(p_del_no.stdout)["requires_confirmation"])

            p_del_yes = run_cli("delete", sc_id, "--yes", "--json")
            self.assertEqual(p_del_yes.returncode, 0)
            self.assertTrue(json.loads(p_del_yes.stdout)["ok"])

    def test_chat_router_intents_and_no_regression(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            r_save = route_chat_message("save shortcut focus time to switch to talk mode and set eco power", base_dir=base)
            self.assertTrue(r_save.handled)
            self.assertEqual(r_save.intent, "human_shortcut_save")
            self.assertEqual(r_save.suggested_tab, "rewind")

            r_list = route_chat_message("show my shortcuts", base_dir=base)
            self.assertTrue(r_list.handled)
            self.assertEqual(r_list.intent, "human_shortcuts_list")
            self.assertIn("focus time", r_list.reply)

            r_run = route_chat_message("run shortcut focus time", base_dir=base)
            self.assertTrue(r_run.handled)
            self.assertEqual(r_run.intent, "human_shortcut_run")
            self.assertEqual(get_interface_mode(base)["mode"], "talk")
            self.assertEqual(get_tuning_profile(base)["profile"], "eco")

            r_dig = route_chat_message("how has sios adapted to me", base_dir=base)
            self.assertTrue(r_dig.handled)
            self.assertEqual(r_dig.intent, "human_adaptation_digest")
            self.assertIn("Talk", r_dig.reply)

            # Existing routes still work untouched
            r_mode = route_chat_message("switch to manual mode", base_dir=base)
            self.assertTrue(r_mode.handled)
            self.assertEqual(r_mode.intent, "interface_mode_switch")

            r_tune = route_chat_message("balanced mode", base_dir=base)
            self.assertTrue(r_tune.handled)
            self.assertEqual(r_tune.intent, "hardware_tune_switch")

    def test_protected_core_manifest_healthy(self) -> None:
        report = verify_protected_core(root=ROOT)
        self.assertTrue(report['healthy'], f"manifest mismatches: {report.get('mismatches')}")


class TestHumanShortcutsHeadlessChrome(unittest.TestCase):
    def test_rewind_shortcuts_card_lazy_save_run_and_confirmed_delete(self) -> None:
        from tests.test_hybrid_mode_and_live_setup import (
            VIEWPORTS,
            _FETCH_LOG,
            _OVERFLOW,
            _find_chrome,
            _open_cdp_session,
            _wait_js,
        )

        chrome = _find_chrome()
        if not chrome:
            self.skipTest("No headless Chromium/Chrome binary available")

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            base = Path(td) / "sios_home"
            base.mkdir()
            srv = BreathShellServer(base_dir=base, approval_verifier=StaticApprovalVerifier(approved=True))
            host, port = srv.start()
            proc, cdp = _open_cdp_session(chrome, Path(td) / "chrome_profile")
            try:
                cdp.call("Page.addScriptToEvaluateOnNewDocument", {"source": _FETCH_LOG})
                label, width, height = VIEWPORTS[0]
                cdp.console_errors.clear()
                cdp.page_errors.clear()
                cdp.call(
                    "Emulation.setDeviceMetricsOverride",
                    {"width": width, "height": height, "deviceScaleFactor": 1, "mobile": False},
                )
                cdp.call("Page.navigate", {"url": srv.launch_url()})
                ready = cdp.eval_js(
                    _wait_js('document.readyState === "complete" && window.__siosControlCenter', 'true')
                )
                self.assertTrue(ready, f"{label}: shell did not load")
                time.sleep(0.35)

                # 0 eager /api/shortcuts/ fetches on load, 12 tabs unchanged
                init = cdp.eval_js(
                    '(() => ({fetches: (window.__ccFetchLog || []).slice(), '
                    'tabs: document.querySelectorAll(".cc-tab").length, ' + _OVERFLOW + '}))()'
                )
                eager = [u for u in init["fetches"] if "/api/shortcuts/" in u]
                self.assertEqual(eager, [], f"eager shortcut fetches: {eager}")
                self.assertEqual(init["tabs"], 12)

                # Open Rewind & Focus tab -> lazy loads digest & shortcuts
                cdp.eval_js('window.__siosControlCenter.openTab("rewind")')
                digest_txt = cdp.eval_js(
                    _wait_js(
                        'document.getElementById("cc-adaptation-digest") && '
                        'document.getElementById("cc-adaptation-digest").textContent.includes("How SiOS adapted to you")',
                        'document.getElementById("cc-adaptation-digest").textContent',
                    )
                )
                self.assertIn("How SiOS adapted to you", digest_txt)

                # Save a shortcut via the form
                cdp.eval_js(
                    '(() => { const i = document.getElementById("cc-shortcut-input"); '
                    'i.value = "morning setup: switch to hybrid mode and set eco power"; '
                    'document.getElementById("cc-shortcut-form").dispatchEvent(new Event("submit", {cancelable: true})); })()'
                )
                saved_badge = cdp.eval_js(
                    _wait_js(
                        'document.getElementById("cc-shortcuts-count-badge").textContent === "1"',
                        'document.getElementById("cc-shortcuts-count-badge").textContent',
                    )
                )
                self.assertEqual(saved_badge, "1")

                # Click Run button
                cdp.eval_js('document.querySelector("[data-shortcut-run]").click()')
                run_msg = cdp.eval_js(
                    _wait_js(
                        'document.getElementById("cc-shortcuts-status").textContent.includes("morning setup")',
                        'document.getElementById("cc-shortcuts-status").textContent',
                    )
                )
                self.assertIn("morning setup", run_msg)
                self.assertEqual(get_tuning_profile(base)["profile"], "eco")

                # Click Remove -> two-step confirmation modal opens -> click Approve
                cdp.eval_js('document.querySelector("[data-shortcut-delete]").click()')
                modal_open = cdp.eval_js(
                    _wait_js('!document.getElementById("cc-confirm-modal").hidden', 'true')
                )
                self.assertTrue(modal_open)
                cdp.eval_js('document.getElementById("cc-confirm-approve-btn").click()')
                after_del = cdp.eval_js(
                    _wait_js(
                        'document.getElementById("cc-shortcuts-count-badge").textContent === "0"',
                        'document.getElementById("cc-shortcuts-count-badge").textContent',
                    )
                )
                self.assertEqual(after_del, "0")
                self.assertEqual(cdp.console_errors, [], f"console errors: {cdp.console_errors}")
                self.assertEqual(cdp.page_errors, [], f"page errors: {cdp.page_errors}")
            finally:
                cdp.close()
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                srv.stop()


if __name__ == "__main__":
    unittest.main()
