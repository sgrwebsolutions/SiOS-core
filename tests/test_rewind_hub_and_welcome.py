"""Comprehensive tests for Unified Rewind Anything Hub & Guided Welcome (ADR 0110)."""

from __future__ import annotations

import ast
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

from sios.core.chat_router import route_chat_message
from sios.core.folder_organizer import apply_organization, plan_organization
from sios.core.guided_welcome import (
    apply_welcome_choices,
    get_welcome_status,
    skip_welcome,
)
from sios.core.hardware_tuner import get_tuning_profile
from sios.core.human_settings import apply_human_setting, get_human_settings
from sios.core.rewind_hub import (
    apply_rewind_undo,
    list_rewind_timeline,
    request_rewind_undo,
)
from sios.core.smart_resume import resume_workspace, save_workspace
from sios.core.workspace_mode import get_interface_mode
from sios.ui.perf_recovery_api import verify_protected_core
from sios.ui.web_shell import BreathShellServer


def _http_json(
    host: str,
    port: int,
    method: str,
    path: str,
    *,
    token: str | None = None,
    body: dict[str, Any] | None = None,
    origin: str | None = None,
) -> tuple[int, dict[str, Any]]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers: dict[str, str] = {"Origin": origin or f"http://{host}:{port}"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    if token:
        headers["X-SiOS-Token"] = token
    req = urllib.request.Request(f"http://{host}:{port}{path}", data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            payload = {"raw": raw}
        return exc.code, payload


def _wait_js(cond: str, ret: str, timeout_ms: int = 15000) -> str:
    return (
        f"new Promise((resolve, reject) => {{"
        f"  const deadline = Date.now() + {timeout_ms};"
        f"  (function poll() {{"
        f"    try {{ if ({cond}) return resolve({ret}); }} catch (e) {{}}"
        f"    if (Date.now() > deadline) return reject(new Error('timeout waiting for condition'));"
        f"    setTimeout(poll, 50);"
        f"  }})();"
        f"}})"
    )


class TestRewindHubCore(unittest.TestCase):
    def test_empty_timeline_is_read_only_and_zero_fabricated(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "sios_home"
            base.mkdir()
            tl = list_rewind_timeline(limit=25, base_dir=base)
            self.assertTrue(tl["ok"])
            self.assertEqual(tl["entries"], [])
            self.assertEqual(tl["total_count"], 0)
            self.assertEqual(tl["reversible_count"], 0)
            self.assertEqual(list(base.iterdir()), [])

            req = request_rewind_undo(base_dir=base)
            self.assertFalse(req["ok"])
            self.assertEqual(req["error"], "nothing_to_undo")

    def test_unified_timeline_ordering_and_real_undo_across_subsystems(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            dl = home / "Downloads"
            base.mkdir()
            dl.mkdir(parents=True)
            (dl / "report.pdf").write_text("pdf", encoding="utf-8")
            (dl / "photo.png").write_text("png", encoding="utf-8")

            # 1. Human setting change
            hs_res = apply_human_setting("warm_screen", True, base_dir=base)
            self.assertTrue(hs_res["ok"])
            self.assertTrue(get_human_settings(base)["settings"]["warm_screen"])
            time.sleep(0.02)

            # 2. Smart workspace save & switch
            save_workspace("ProjectAlpha", note="Notes", base_dir=base, home_dir=home)
            apply_human_setting("text_size", "large", base_dir=base)
            sw_res = resume_workspace("ProjectAlpha", base_dir=base)
            self.assertTrue(sw_res["ok"])
            time.sleep(1.05)

            # 3. Folder organizer tidy
            plan = plan_organization("Downloads", base_dir=base, home_dir=home)
            self.assertTrue(plan["ok"])
            org = apply_organization(plan["confirm_token"], base_dir=base, home_dir=home)
            self.assertTrue(org["ok"])
            self.assertFalse((dl / "report.pdf").exists())
            self.assertTrue((dl / "Documents" / "report.pdf").is_file())

            # Unified timeline should contain all 3 sources, newest-first
            tl = list_rewind_timeline(limit=25, base_dir=base)
            self.assertTrue(tl["ok"])
            sources_seen = {e["source"] for e in tl["entries"]}
            self.assertTrue({"human_settings", "smart_resume", "folder_organizer"}.issubset(sources_seen))
            self.assertEqual(tl["entries"][0]["source"], "folder_organizer")
            self.assertGreaterEqual(tl["reversible_count"], 3)

            # Two-step undo of latest (folder_organizer) -> restores files
            req1 = request_rewind_undo(base_dir=base)
            self.assertTrue(req1["ok"])
            self.assertTrue(req1["needs_confirm"])
            token1 = req1["confirm_token"]
            self.assertEqual(req1["entry"]["source"], "folder_organizer")

            # Mismatched target rejected without consuming token
            bad = apply_rewind_undo(token1, base_dir=base, home_dir=home, expected_source="human_settings")
            self.assertFalse(bad["ok"])
            self.assertEqual(bad["error"], "token_target_mismatch")

            # Valid apply restores original files
            done1 = apply_rewind_undo(token1, base_dir=base, home_dir=home)
            self.assertTrue(done1["ok"])
            self.assertEqual(done1["source"], "folder_organizer")
            self.assertTrue((dl / "report.pdf").is_file())
            self.assertTrue((dl / "photo.png").is_file())

            # Token reuse strictly rejected
            replay = apply_rewind_undo(token1, base_dir=base, home_dir=home)
            self.assertFalse(replay["ok"])
            self.assertEqual(replay["error"], "invalid_or_expired_token")

            # Targeted undo of smart_resume restores text_size="large"
            req_ws = request_rewind_undo(source="smart_resume", base_dir=base)
            self.assertTrue(req_ws["ok"])
            done_ws = apply_rewind_undo(req_ws["confirm_token"], base_dir=base, home_dir=home)
            self.assertTrue(done_ws["ok"])
            self.assertEqual(get_human_settings(base)["settings"]["text_size"], "large")

            # Targeted undo of human_settings reverts text_size back to "normal"
            req_hs = request_rewind_undo(source="human_settings", base_dir=base)
            self.assertTrue(req_hs["ok"])
            done_hs = apply_rewind_undo(req_hs["confirm_token"], base_dir=base, home_dir=home)
            self.assertTrue(done_hs["ok"])
            self.assertEqual(get_human_settings(base)["settings"]["text_size"], "normal")


class TestGuidedWelcomeCore(unittest.TestCase):
    def test_status_apply_and_skip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "sios_home"
            base.mkdir()

            st = get_welcome_status(base_dir=base)
            self.assertTrue(st["ok"])
            self.assertFalse(st["completed"])
            self.assertFalse(st["skipped"])
            self.assertTrue(st["needs_welcome"])
            self.assertEqual(len(st["starter_prompts"]), 3)
            self.assertEqual(len(st["choices"]["interface_styles"]), 3)
            self.assertEqual(len(st["choices"]["hardware_feels"]), 3)
            self.assertEqual(len(st["choices"]["comfort_presets"]), 2)
            # Read-only status must not create welcome_state.json
            self.assertFalse((base / "welcome_state.json").exists())

            # Invalid choice rejected
            bad = apply_welcome_choices("turbo", "eco", base_dir=base)
            self.assertFalse(bad["ok"])
            self.assertEqual(bad["error"], "invalid_mode")

            # Apply hybrid + eco + easy_read + local_only=True
            res = apply_welcome_choices("hybrid", "eco", comfort="easy_read", local_only=True, base_dir=base)
            self.assertTrue(res["ok"])
            self.assertTrue(res["completed"])
            self.assertEqual(len(res["starter_prompts"]), 3)
            self.assertEqual(get_interface_mode(base)["mode"], "hybrid")
            self.assertEqual(get_tuning_profile(base)["profile"], "eco")
            hs = get_human_settings(base)["settings"]
            self.assertEqual(hs["text_size"], "large")
            self.assertTrue(hs["warm_screen"])

            # Verify 0o600 permissions on welcome_state.json
            wpath = base / "welcome_state.json"
            self.assertTrue(wpath.is_file())
            mode_bits = stat.S_IMODE(wpath.stat().st_mode)
            self.assertEqual(mode_bits, 0o600)

            # Skip in a separate fresh dir does not alter existing settings
            base2 = Path(td) / "sios_home_skip"
            base2.mkdir()
            apply_human_setting("warm_screen", True, base_dir=base2)
            sk = skip_welcome(base_dir=base2)
            self.assertTrue(sk["ok"])
            self.assertTrue(sk["skipped"])
            self.assertTrue(get_human_settings(base2)["settings"]["warm_screen"])
            st2 = get_welcome_status(base_dir=base2)
            self.assertTrue(st2["skipped"])
            self.assertFalse(st2["needs_welcome"])


class TestRewindWelcomeApiCliChatUi(unittest.TestCase):
    def test_http_auth_and_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            base.mkdir()
            home.mkdir()
            apply_human_setting("warm_screen", True, base_dir=base)

            srv = BreathShellServer(base_dir=base, user_root=home)
            host, port = srv.start()
            token = srv.session_token
            try:
                # Auth enforcement: POST without token rejected
                st_noauth, _ = _http_json(host, port, "POST", "/api/rewind/undo", body={})
                self.assertIn(st_noauth, (401, 403))
                st_badorg, _ = _http_json(
                    host, port, "POST", "/api/welcome/apply",
                    token=token, body={"skip": True}, origin="http://evil.example",
                )
                self.assertEqual(st_badorg, 403)

                # GET /api/rewind/timeline returns both checkpoints and unified entries
                st_tl, tl = _http_json(host, port, "GET", "/api/rewind/timeline?limit=20", token=token)
                self.assertEqual(st_tl, 200)
                self.assertTrue(tl["ok"])
                self.assertIn("checkpoints", tl)
                self.assertIn("entries", tl)
                self.assertGreaterEqual(tl["reversible_count"], 1)

                # Two-step POST /api/rewind/undo
                st_req, req = _http_json(host, port, "POST", "/api/rewind/undo", token=token, body={})
                self.assertEqual(st_req, 200)
                self.assertTrue(req["needs_confirm"])
                st_app, app = _http_json(
                    host, port, "POST", "/api/rewind/undo",
                    token=token, body={"confirm_token": req["confirm_token"]},
                )
                self.assertEqual(st_app, 200)
                self.assertTrue(app["ok"])
                self.assertFalse(get_human_settings(base)["settings"]["warm_screen"])

                # GET /api/welcome/status & POST /api/welcome/apply
                st_ws, ws = _http_json(host, port, "GET", "/api/welcome/status", token=token)
                self.assertEqual(st_ws, 200)
                self.assertTrue(ws["ok"])
                st_wa, wa = _http_json(
                    host, port, "POST", "/api/welcome/apply",
                    token=token,
                    body={"mode": "manual", "power_profile": "full", "comfort": "easy_read", "local_only": True},
                )
                self.assertEqual(st_wa, 200)
                self.assertTrue(wa["ok"])
                self.assertEqual(get_interface_mode(base)["mode"], "manual")
                self.assertEqual(get_tuning_profile(base)["profile"], "full")
            finally:
                srv.stop()

    def test_cli_rewind_hub_welcome_and_import_speed(self) -> None:
        from sios.cli import main as cli_main

        with tempfile.TemporaryDirectory() as td:
            old_env = os.environ.get("SIOS_HOME")
            os.environ["SIOS_HOME"] = td
            try:
                apply_human_setting("warm_screen", True, base_dir=td)

                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = cli_main(["rewind-hub", "list", "--json"])
                self.assertEqual(rc, 0)
                data = json.loads(buf.getvalue())
                self.assertTrue(data["ok"])
                self.assertGreaterEqual(data["reversible_count"], 1)

                # Undo preview without --confirm does not mutate
                buf2 = io.StringIO()
                with redirect_stdout(buf2):
                    rc2 = cli_main(["rewind-hub", "undo", "--latest", "--json"])
                self.assertEqual(rc2, 0)
                self.assertTrue(json.loads(buf2.getvalue())["needs_confirm"])
                self.assertTrue(get_human_settings(td)["settings"]["warm_screen"])

                # Undo with --confirm executes real undo
                buf3 = io.StringIO()
                with redirect_stdout(buf3):
                    rc3 = cli_main(["rewind-hub", "undo", "--latest", "--confirm", "--json"])
                self.assertEqual(rc3, 0)
                self.assertTrue(json.loads(buf3.getvalue())["ok"])
                self.assertFalse(get_human_settings(td)["settings"]["warm_screen"])

                # sios welcome status / apply / skip
                buf4 = io.StringIO()
                with redirect_stdout(buf4):
                    rc4 = cli_main(["welcome", "status", "--json"])
                self.assertEqual(rc4, 0)
                self.assertTrue(json.loads(buf4.getvalue())["ok"])

                buf5 = io.StringIO()
                with redirect_stdout(buf5):
                    rc5 = cli_main([
                        "welcome", "apply",
                        "--mode", "hybrid", "--power", "eco", "--comfort", "easy_read", "--json",
                    ])
                self.assertEqual(rc5, 0)
                self.assertTrue(json.loads(buf5.getvalue())["ok"])
                self.assertEqual(get_interface_mode(td)["mode"], "hybrid")
            finally:
                if old_env is None:
                    os.environ.pop("SIOS_HOME", None)
                else:
                    os.environ["SIOS_HOME"] = old_env

        # CLI import speed <= 80 ms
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
            apply_human_setting("warm_screen", True, base_dir=base)

            r1 = route_chat_message("undo what I just did", base_dir=base)
            self.assertTrue(r1.handled)
            self.assertEqual(r1.intent, "rewind_hub_undo_preview")
            self.assertEqual(r1.suggested_tab, "rewind")
            self.assertFalse(r1.data["mutated"])

            r2 = route_chat_message("show my rewind timeline", base_dir=base)
            self.assertTrue(r2.handled)
            self.assertEqual(r2.intent, "rewind_hub_timeline")
            self.assertFalse(r2.data["mutated"])

            r3 = route_chat_message("rewind my last change", base_dir=base)
            self.assertTrue(r3.handled)
            self.assertEqual(r3.intent, "rewind_restore_preview")
            self.assertFalse(r3.data["mutated"])
            self.assertIn("Nothing was changed", r3.reply)

            for phrase in ("show me how sios works", "guided setup"):
                rw = route_chat_message(phrase, base_dir=base)
                self.assertTrue(rw.handled, phrase)
                self.assertEqual(rw.intent, "guided_welcome")
                self.assertEqual(rw.suggested_tab, "rewind")
                self.assertFalse(rw.data["mutated"])

    def test_headless_chrome_lazy_card_xss_safety_and_interactions(self) -> None:
        from tests.test_hybrid_mode_and_live_setup import _FETCH_LOG, _find_chrome, _open_cdp_session

        chrome = _find_chrome()
        if not chrome:
            self.skipTest("Headless Chrome not installed")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            base.mkdir()
            home.mkdir()

            # Seed XSS-like workspace name + switch so Rewind Hub renders it safely via textContent
            save_workspace('<img src=x onerror="window.__xss36=1">', note="safe", base_dir=base, home_dir=home)
            resume_workspace('<img src=x onerror="window.__xss36=1">', base_dir=base)

            srv = BreathShellServer(base_dir=base, user_root=home)
            host, port = srv.start()
            proc, cdp = _open_cdp_session(chrome, root / "chrome_profile")
            try:
                cdp.call("Page.addScriptToEvaluateOnNewDocument", {"source": _FETCH_LOG + ";window.__pageErrs=[];window.addEventListener('error',e=>window.__pageErrs.push(String(e.message||e)));window.addEventListener('unhandledrejection',e=>window.__pageErrs.push(String(e.reason||e)));"})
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

                # 12 tabs unchanged & 0 eager fetches of /api/rewind/timeline or /api/welcome/status
                init = cdp.eval_js(
                    '(() => ({fetches: (window.__ccFetchLog || []).slice(), tabs: document.querySelectorAll(".cc-tab").length}))()'
                )
                eager = [u for u in init["fetches"] if "/api/rewind/timeline" in u or "/api/welcome/status" in u]
                self.assertEqual(eager, [], f"Eager fetches detected: {eager}")
                self.assertEqual(init["tabs"], 12)

                # Open Rewind & Focus tab -> lazy-loads unified timeline + welcome status
                cdp.eval_js('window.__siosControlCenter.openTab("rewind")')
                tl_txt = cdp.eval_js(
                    _wait_js(
                        'document.getElementById("cc-rh-timeline-list").textContent.includes("Workspace")',
                        'document.getElementById("cc-rh-timeline-list").textContent',
                    )
                )
                self.assertIn("<img src=x", tl_txt)
                self.assertIsNone(cdp.eval_js("window.__xss36 || null"))

                # Click Rewind Latest Change -> shows confirm box -> Confirm Undo
                cdp.eval_js('document.getElementById("cc-rh-undo-latest-btn").click()')
                confirm_ready = cdp.eval_js(
                    _wait_js(
                        'Boolean(document.getElementById("cc-rh-confirm-apply-btn"))',
                        "true",
                    )
                )
                self.assertTrue(confirm_ready)
                cdp.eval_js('document.getElementById("cc-rh-confirm-apply-btn").click()')
                undone_msg = cdp.eval_js(
                    _wait_js(
                        'document.getElementById("cc-rh-status-msg").textContent.length > 0',
                        'document.getElementById("cc-rh-status-msg").textContent',
                    )
                )
                self.assertTrue(len(undone_msg) > 0)

                # Apply Welcome Choices via card UI
                cdp.eval_js(
                    '(() => { document.getElementById("cc-welcome-mode").value = "hybrid"; document.getElementById("cc-welcome-power").value = "eco"; document.getElementById("cc-welcome-comfort").value = "easy_read"; document.getElementById("cc-welcome-apply-btn").click(); })()'
                )
                wel_msg = cdp.eval_js(
                    _wait_js(
                        'document.getElementById("cc-welcome-status-msg").textContent.includes("All set!")',
                        'document.getElementById("cc-welcome-status-msg").textContent',
                    )
                )
                self.assertIn("All set!", wel_msg)
                self.assertEqual(get_interface_mode(base)["mode"], "hybrid")
                self.assertEqual(cdp.eval_js("window.__pageErrs || []"), [])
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
            repo / "src/sios/core/rewind_hub.py",
            repo / "src/sios/core/guided_welcome.py",
            repo / "src/sios/ui/rewind_welcome_api.py",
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
        self.assertEqual(health.get("mismatches", []), [])


if __name__ == "__main__":
    unittest.main()
