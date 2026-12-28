"""Comprehensive tests for Talk / Hybrid / Manual Mode Switcher & Calm Struggle-Assist (ADR 0139)."""

from __future__ import annotations

import ast
import json
import os
import stat
import statistics
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
from pathlib import Path

from sios.core.chat_router import route_chat_message
from sios.core.command_palette import search_palette
from sios.core.focus_shield import start_focus_session, stop_focus_session
from sios.core.human_errors import record_friendly_error
from sios.core.human_orchestrator import run_orchestrated_request
from sios.core.mode_bridge import (
    DEFAULT_MODE,
    MAX_MODE_HISTORY,
    MODE_BRIDGE_FILENAME,
    dismiss_assist_hint,
    evaluate_struggle_assist,
    get_mode_state,
    reset_dismissed_hints,
    switch_mode,
    undo_last_mode_switch,
)
from sios.core.nlu_intent import classify_semantic_intent
from sios.core.personal_backup import ALLOWLISTED_PERSONAL_STORES, create_backup_bundle
from sios.core.rewind_hub import (
    VALID_REWIND_SOURCES,
    apply_rewind_undo,
    list_rewind_timeline,
    request_rewind_undo,
)
from sios.ui.perf_recovery_api import verify_protected_core
from sios.ui.web_shell import BreathShellServer
from tests.test_helper_recipes import _request


class TestModeBridgeCore(unittest.TestCase):
    def test_persistence_0o600_switching_and_bounded_history(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            initial = get_mode_state(sios_home=base)
            self.assertTrue(initial["ok"])
            self.assertEqual(initial["mode"], DEFAULT_MODE)
            self.assertTrue(initial["assist_enabled"])

            sw1 = switch_mode("talk", reason="testing sk-secret1234567890", sios_home=base)
            self.assertTrue(sw1["ok"])
            self.assertTrue(sw1["changed"])
            self.assertEqual(sw1["mode"], "talk")
            self.assertEqual(sw1["previous_mode"], "hybrid")
            self.assertTrue(sw1["undo_id"].startswith("mb-"))

            store_file = base / MODE_BRIDGE_FILENAME
            self.assertTrue(store_file.is_file())
            self.assertEqual(stat.S_IMODE(store_file.stat().st_mode), 0o600)
            raw_text = store_file.read_text(encoding="utf-8")
            self.assertNotIn("sk-secret1234567890", raw_text)

            # Switch > MAX_MODE_HISTORY times and verify history stays bounded at 20
            modes = ("manual", "hybrid", "talk")
            for i in range(25):
                switch_mode(modes[i % 3], reason=f"step {i}", sios_home=base)
            st = get_mode_state(sios_home=base)
            self.assertEqual(st["history_count"], MAX_MODE_HISTORY)

            # Invalid mode rejected cleanly
            with self.assertRaises(ValueError):
                switch_mode("turbo_mode", sios_home=base)

    def test_rewind_hub_22nd_subsystem_and_personal_backup_12th_store(self) -> None:
        self.assertIn("mode_bridge", VALID_REWIND_SOURCES)
        self.assertGreaterEqual(len(VALID_REWIND_SOURCES), 22)
        self.assertIn(MODE_BRIDGE_FILENAME, ALLOWLISTED_PERSONAL_STORES)
        self.assertGreaterEqual(len(ALLOWLISTED_PERSONAL_STORES), 12)

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            sw = switch_mode("manual", reason="user_test", sios_home=base)
            self.assertEqual(get_mode_state(sios_home=base)["mode"], "manual")

            tl = list_rewind_timeline(limit=10, base_dir=base)
            mb_entries = [e for e in tl["entries"] if e["source"] == "mode_bridge"]
            self.assertTrue(mb_entries)
            self.assertEqual(mb_entries[0]["entry_id"], sw["undo_id"])

            prev = request_rewind_undo(source="mode_bridge", entry_id=sw["undo_id"], base_dir=base)
            self.assertTrue(prev["ok"])
            applied = apply_rewind_undo(prev["confirm_token"], base_dir=base)
            self.assertTrue(applied["ok"])
            self.assertEqual(get_mode_state(sios_home=base)["mode"], "hybrid")

            # Direct undo when nothing left returns clean error
            res_empty = undo_last_mode_switch(sios_home=base)
            self.assertFalse(res_empty["ok"])
            self.assertEqual(res_empty["error"], "nothing_to_undo")

            # Personal backup includes mode_bridge.json
            bak = create_backup_bundle(label="Mode Backup Test", sios_home=base)
            self.assertTrue(bak["ok"])
            self.assertIn(MODE_BRIDGE_FILENAME, bak.get("stores_included", []))

    def test_struggle_assist_signals_errors_silence_and_non_nagging_dismissal(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            # Clean state: no friction detected
            calm = evaluate_struggle_assist(sios_home=base)
            self.assertTrue(calm["ok"])
            self.assertFalse(calm["should_offer"])
            self.assertEqual(calm["reason"], "no_friction_detected")

            # Explicit signal in Hybrid mode offers calm preview-only help
            for sig in (
                "missing_app",
                "file_not_found",
                "exe_or_dmg_click",
                "slow_pc",
                "permission_blocked",
                "offline_error",
            ):
                offer = evaluate_struggle_assist(signals=[sig], sios_home=base)
                self.assertTrue(offer["should_offer"], sig)
                self.assertEqual(offer["code"], sig)
                self.assertEqual(offer["headline"], "Need a hand?")
                self.assertIn("is this what you wanted to do?", offer["question"])
                self.assertTrue(offer["preview_only"])

            # Friendly error journal triggers assist automatically
            record_friendly_error(
                FileNotFoundError("essay.txt not found"),
                context="opening essay",
                sios_home=base,
            )
            err_offer = evaluate_struggle_assist(sios_home=base)
            self.assertTrue(err_offer["should_offer"])
            self.assertEqual(err_offer["code"], "file_not_found")
            self.assertEqual(err_offer["source"], "friendly_errors")

            # Dismissing once prevents nagging
            d_res = dismiss_assist_hint("file_not_found", sios_home=base)
            self.assertTrue(d_res["ok"])
            after_dismiss = evaluate_struggle_assist(sios_home=base)
            self.assertFalse(after_dismiss["should_offer"])
            self.assertEqual(after_dismiss["reason"], "all_dismissed")

            # Reset restores hint eligibility
            reset_dismissed_hints(sios_home=base)
            after_reset = evaluate_struggle_assist(sios_home=base)
            self.assertTrue(after_reset["should_offer"])

            # Focus Shield silences assist strictly
            start_focus_session(minutes=15, preset="quiet", sios_home=base)
            try:
                during_focus = evaluate_struggle_assist(signals=["slow_pc"], sios_home=base)
                self.assertFalse(during_focus["should_offer"])
                self.assertEqual(during_focus["reason"], "focus_shield_active")
            finally:
                stop_focus_session(reason="test_done", sios_home=base)

            # Manual mode silences assist strictly
            switch_mode("manual", reason="quiet_work", sios_home=base)
            in_manual = evaluate_struggle_assist(signals=["slow_pc"], sios_home=base)
            self.assertFalse(in_manual["should_offer"])
            self.assertEqual(in_manual["reason"], "manual_mode_quiet")


class TestModeBridgeSurfaces(unittest.TestCase):
    def test_web_api_auth_enforcement_and_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            srv = BreathShellServer(base_dir=base)
            host, port = srv.start()
            try:
                # Unauthenticated GET / leaks no token
                with urllib.request.urlopen(f"http://{host}:{port}/", timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    html_root = resp.read().decode("utf-8", errors="replace")
                self.assertNotIn(srv.session_token, html_root)

                # Unauthenticated requests to all 4 endpoints return 401/403
                for method, path, payload in (
                    ("GET", "/api/mode/state", None),
                    ("GET", "/api/mode/assist", None),
                    ("POST", "/api/mode/switch", {"mode": "manual"}),
                    ("POST", "/api/mode/assist/dismiss", {"code": "slow_pc"}),
                ):
                    st_u, _ = _request(host, port, method, path, payload, extra={"X-SiOS-Token": ""})
                    self.assertIn(st_u, (401, 403), f"{method} {path} returned {st_u}")

                # Authenticated calls work cleanly
                st_g, d_g = _request(host, port, "GET", "/api/mode/state")
                self.assertEqual(st_g, 200)
                self.assertEqual(d_g["mode"], "hybrid")

                st_sw, d_sw = _request(host, port, "POST", "/api/mode/switch", {"mode": "manual"})
                self.assertEqual(st_sw, 200)
                self.assertEqual(d_sw["mode"], "manual")
                self.assertFalse(d_sw["assist_enabled"])

                st_bad, _ = _request(host, port, "POST", "/api/mode/switch", {"mode": "bogus"})
                self.assertEqual(st_bad, 400)

                st_a, d_a = _request(host, port, "GET", "/api/mode/assist")
                self.assertEqual(st_a, 200)
                self.assertFalse(d_a["should_offer"])
                self.assertEqual(d_a["reason"], "manual_mode_quiet")

                st_d, d_d = _request(host, port, "POST", "/api/mode/assist/dismiss", {"code": "slow_pc"})
                self.assertEqual(st_d, 200)
                self.assertIn("slow_pc", d_d["dismissed_codes"])
            finally:
                srv.stop()

    def test_cli_smoke_and_lazy_import_speed(self) -> None:
        repo = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as td:
            env = dict(os.environ)
            env["SIOS_HOME"] = td
            env["PYTHONPATH"] = str(repo / "src")

            r1 = subprocess.run(
                [sys.executable, "-m", "sios.cli", "mode", "status", "--json"],
                capture_output=True,
                text=True,
                env=env,
                timeout=15,
            )
            self.assertEqual(r1.returncode, 0, r1.stderr)
            d1 = json.loads(r1.stdout)
            self.assertEqual(d1["mode"], "hybrid")

            r2 = subprocess.run(
                [sys.executable, "-m", "sios.cli", "mode", "manual", "--json"],
                capture_output=True,
                text=True,
                env=env,
                timeout=15,
            )
            self.assertEqual(r2.returncode, 0, r2.stderr)
            d2 = json.loads(r2.stdout)
            self.assertEqual(d2["mode"], "manual")

            r3 = subprocess.run(
                [sys.executable, "-m", "sios.cli", "mode", "assist", "--json"],
                capture_output=True,
                text=True,
                env=env,
                timeout=15,
            )
            self.assertEqual(r3.returncode, 0, r3.stderr)
            d3 = json.loads(r3.stdout)
            self.assertFalse(d3["should_offer"])
            self.assertEqual(d3["reason"], "manual_mode_quiet")

            # CLI import latency median <= 45 ms
            samples = []
            for _ in range(5):
                t0 = time.perf_counter()
                p = subprocess.run(
                    [sys.executable, "-c", "import sios.cli"],
                    capture_output=True,
                    env=env,
                    timeout=10,
                )
                self.assertEqual(p.returncode, 0)
                samples.append((time.perf_counter() - t0) * 1000.0)
            # Measure in-process pure import time (excluding python startup overhead)
            imp_times = []
            for _ in range(5):
                p = subprocess.run(
                    [
                        sys.executable,
                        "-c",
                        "import time; t0=time.perf_counter(); import sios.cli; print((time.perf_counter()-t0)*1000.0)",
                    ],
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=10,
                )
                self.assertEqual(p.returncode, 0)
                imp_times.append(float(p.stdout.strip()))
            med_ms = statistics.median(imp_times)
            self.assertLessEqual(med_ms, 45.0, f"import sios.cli median {med_ms:.2f} ms > 45 ms")

    def test_nlu_chat_orchestrator_and_palette_routing(self) -> None:
        for phrase in (
            "I wanna use the pc manually",
            "switch to manual mode",
            "switch to hybrid mode",
            "back to talk mode",
            "leave me alone for now",
            "do you see what I'm stuck on",
        ):
            cap_id, score = classify_semantic_intent(phrase)
            self.assertEqual(cap_id, "mode_bridge", f"{phrase!r} -> {cap_id} ({score})")

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            r_hyb = route_chat_message("switch to hybrid mode", base_dir=base)
            self.assertEqual(r_hyb.intent, "interface_mode_switch")
            self.assertEqual(get_mode_state(sios_home=base)["mode"], "hybrid")

            r_man = route_chat_message("leave me alone for now", base_dir=base)
            self.assertEqual(r_man.intent, "interface_mode_switch")
            self.assertEqual(get_mode_state(sios_home=base)["mode"], "manual")

            r_talk = route_chat_message("back to talk mode", base_dir=base)
            self.assertEqual(r_talk.intent, "interface_mode_switch")
            self.assertEqual(get_mode_state(sios_home=base)["mode"], "talk")

            r_stuck = route_chat_message("do you see what I'm stuck on", base_dir=base)
            self.assertEqual(r_stuck.intent, "mode_bridge_assist")

            orch = run_orchestrated_request(
                "I wanna use the pc manually", execute_readonly=True, sios_home=base
            )
            self.assertTrue(orch.get("ok"))
            self.assertEqual(orch["steps"][0]["capability"], "mode_bridge")

            pal = search_palette("hybrid mode", sios_home=base)
            titles = [str(it.get("title") or "") for it in (pal.get("items") or [])]
            self.assertTrue(
                any("Hybrid" in t or "Mode" in t for t in titles[:5]),
                f"Expected mode switcher in top 5 palette items, got {titles[:5]}",
            )

    def test_code_hygiene_ast_and_protected_manifest(self) -> None:
        repo = Path(__file__).resolve().parents[1]
        mod_path = repo / "src" / "sios" / "core" / "mode_bridge.py"
        src = mod_path.read_text(encoding="utf-8")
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

    def test_headless_chrome_topbar_mode_pill(self) -> None:
        from tests.test_breath_live_panels import _stop_chrome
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
            srv = BreathShellServer(base_dir=base, user_root=home)
            host, port = srv.start()
            proc, cdp = _open_cdp_session(chrome, root / "chrome_profile")
            try:
                cdp.call(
                    "Page.addScriptToEvaluateOnNewDocument",
                    {
                        "source": _FETCH_LOG
                        + ";window.__pageErrs=[];window.addEventListener('error',e=>window.__pageErrs.push(String(e.message||e)));"
                    },
                )
                cdp.call(
                    "Emulation.setDeviceMetricsOverride",
                    {"width": 1280, "height": 800, "deviceScaleFactor": 1, "mobile": False},
                )
                cdp.call("Page.navigate", {"url": srv.launch_url()})
                time.sleep(1.2)

                init_eval = cdp.call(
                    "Runtime.evaluate",
                    {
                        "expression": """(() => {
                            const btns = [...document.querySelectorAll('#interface-mode-toggle [data-interface-mode]')];
                            const tabs = document.querySelectorAll('.cc-tab').length;
                            const eagerMode = (window.__ccFetchLog || []).filter(u => String(u).includes('/api/mode/'));
                            return {
                                pillCount: btns.length,
                                labels: btns.map(b => b.textContent.trim()),
                                tabs,
                                eagerModeCount: eagerMode.length,
                                errs: window.__pageErrs || [],
                            };
                        })()""",
                        "returnByValue": True,
                    },
                )["result"]["value"]
                self.assertEqual(init_eval["pillCount"], 3)
                self.assertEqual(init_eval["labels"], ["Talk", "Hybrid", "Manual"])
                self.assertEqual(init_eval["tabs"], 12)
                self.assertEqual(init_eval["eagerModeCount"], 0)
                self.assertEqual(init_eval["errs"], [])

                # Click Hybrid segment and confirm POST /api/mode/switch updates pill & status
                cdp.call(
                    "Runtime.evaluate",
                    {
                        "expression": """document.querySelector('#interface-mode-toggle [data-interface-mode="hybrid"]').click()""",
                        "returnByValue": True,
                    },
                )
                time.sleep(0.8)
                after_eval = cdp.call(
                    "Runtime.evaluate",
                    {
                        "expression": """(() => {
                            const hyb = document.querySelector('#interface-mode-toggle [data-interface-mode=hybrid]');
                            const st = document.getElementById('mode-bridge-status');
                            const modeFetches = (window.__ccFetchLog || []).filter(u => String(u).includes('/api/mode/switch'));
                            return {
                                active: hyb && hyb.classList.contains('active'),
                                statusText: st ? st.textContent.trim() : '',
                                modeSwitchCalls: modeFetches.length,
                                errs: window.__pageErrs || [],
                            };
                        })()""",
                        "returnByValue": True,
                    },
                )["result"]["value"]
                self.assertTrue(after_eval["active"])
                self.assertEqual(after_eval["statusText"], "Hybrid mode")
                self.assertGreaterEqual(after_eval["modeSwitchCalls"], 1)
                self.assertEqual(after_eval["errs"], [])
                self.assertEqual(get_mode_state(sios_home=base)["mode"], "hybrid")
            finally:
                _stop_chrome(proc, cdp)
                srv.stop()


if __name__ == "__main__":
    unittest.main()
