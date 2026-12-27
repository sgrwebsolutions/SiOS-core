"""Unit, HTTP, CLI, chat router, and headless Chrome tests for Upgrade 31 (ADR 0105):
Zero-Jargon Human Settings with one-click Undo & Plain-English Live PC Explainer.
"""

from __future__ import annotations

import ast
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
from pathlib import Path

from sios.core.chat_router import route_chat_message
from sios.core.hardware_tuner import get_tuning_profile
from sios.core.human_settings import (
    HUMAN_SETTINGS_FILENAME,
    HUMAN_SETTINGS_HISTORY_FILENAME,
    apply_human_setting,
    get_human_settings,
    parse_human_setting_request,
    reset_display_defaults,
    undo_last_setting,
)
from sios.core.live_explainer import (
    answer_live_question,
    explain_pc_now,
    friendly_app_name,
    sanitize_process_name,
)
from sios.core.workspace_mode import get_interface_mode
from sios.ui.perf_recovery_api import verify_protected_core
from sios.ui.web_shell import BreathShellServer


def _http_json(
    url: str,
    *,
    token: str | None = None,
    method: str = "GET",
    payload: dict | None = None,
    extra_headers: dict[str, str] | None = None,
) -> tuple[int, dict]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers: dict[str, str] = {}
    if token is not None:
        headers["X-SiOS-Token"] = token
    if data is not None:
        headers["Content-Type"] = "application/json"
    if extra_headers:
        headers.update(extra_headers)
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        try:
            return exc.code, json.loads(body)
        except ValueError:
            return exc.code, {"raw": body}


class TestHumanSettingsUnit(unittest.TestCase):
    def test_defaults_apply_persistence_and_undo(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            init = get_human_settings(base_dir=base)
            self.assertTrue(init["ok"])
            self.assertFalse(init["can_undo"])
            self.assertEqual(init["settings"]["text_size"], "normal")
            self.assertFalse(init["settings"]["high_contrast"])
            self.assertFalse(init["settings"]["warm_screen"])
            self.assertFalse(init["settings"]["quiet_mode"])
            self.assertFalse(init["settings"]["voice_muted"])
            self.assertEqual(init["settings"]["voice_speed"], "normal")

            # Apply via plain English
            r1 = apply_human_setting(request="make text bigger", base_dir=base)
            self.assertTrue(r1["ok"])
            self.assertTrue(r1["changed"])
            self.assertEqual(r1["settings"]["text_size"], "large")
            self.assertTrue(r1["can_undo"])

            # Check 0o600 permissions on persisted files
            st_mode = stat.S_IMODE((base / HUMAN_SETTINGS_FILENAME).stat().st_mode)
            hist_mode = stat.S_IMODE((base / HUMAN_SETTINGS_HISTORY_FILENAME).stat().st_mode)
            self.assertEqual(st_mode, 0o600)
            self.assertEqual(hist_mode, 0o600)

            # Bigger again -> extra_large
            r2 = apply_human_setting(request="make text bigger", base_dir=base)
            self.assertEqual(r2["settings"]["text_size"], "extra_large")

            # Wire to real workspace_mode.py and hardware_tuner.py
            r3 = apply_human_setting(key="interface_mode", value="hybrid", base_dir=base)
            self.assertEqual(r3["settings"]["interface_mode"], "hybrid")
            self.assertEqual(get_interface_mode(base)["mode"], "hybrid")

            r4 = apply_human_setting(key="power_profile", value="eco", base_dir=base)
            self.assertEqual(r4["settings"]["power_profile"], "eco")
            self.assertEqual(get_tuning_profile(base)["profile"], "eco")

            # Undo reverts power_profile AND hardware_tuner.py
            u1 = undo_last_setting(base_dir=base)
            self.assertTrue(u1["ok"])
            self.assertTrue(u1["undone"])
            self.assertNotEqual(u1["settings"]["power_profile"], "")
            self.assertEqual(get_tuning_profile(base)["profile"], u1["settings"]["power_profile"])

            # Undo reverts interface_mode AND workspace_mode.py
            u2 = undo_last_setting(base_dir=base)
            self.assertTrue(u2["ok"])
            self.assertEqual(u2["settings"]["interface_mode"], "talk")
            self.assertEqual(get_interface_mode(base)["mode"], "talk")

            # Undo reverts text_size from extra_large -> large -> normal
            u3 = undo_last_setting(base_dir=base)
            self.assertEqual(u3["settings"]["text_size"], "large")
            u4 = undo_last_setting(base_dir=base)
            self.assertEqual(u4["settings"]["text_size"], "normal")
            self.assertFalse(u4["can_undo"])

            # Empty undo returns ok=False cleanly
            u5 = undo_last_setting(base_dir=base)
            self.assertFalse(u5["ok"])

    def test_parser_and_reset_display_undo(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            self.assertEqual(parse_human_setting_request("high contrast on"), {"action": "apply", "key": "high_contrast", "value": True})
            self.assertEqual(parse_human_setting_request("make screen warmer"), {"action": "apply", "key": "warm_screen", "value": True})
            self.assertEqual(parse_human_setting_request("turn on quiet mode"), {"action": "apply", "key": "quiet_mode", "value": True})
            self.assertEqual(parse_human_setting_request("do not disturb"), {"action": "apply", "key": "quiet_mode", "value": True})
            self.assertEqual(parse_human_setting_request("speak slower"), {"action": "apply", "key": "voice_speed", "value": "slower"})
            self.assertEqual(parse_human_setting_request("mute voice"), {"action": "apply", "key": "voice_muted", "value": True})
            self.assertEqual(parse_human_setting_request("undo that setting"), {"action": "undo"})

            apply_human_setting(key="text_size", value="large", base_dir=base)
            apply_human_setting(key="high_contrast", value=True, base_dir=base)
            apply_human_setting(key="warm_screen", value=True, base_dir=base)
            rst = reset_display_defaults(base_dir=base)
            self.assertTrue(rst["ok"])
            self.assertEqual(rst["settings"]["text_size"], "normal")
            self.assertFalse(rst["settings"]["high_contrast"])
            self.assertFalse(rst["settings"]["warm_screen"])

            # One-click undo restores all 3 display settings at once
            und = undo_last_setting(base_dir=base)
            self.assertTrue(und["ok"])
            self.assertEqual(und["settings"]["text_size"], "large")
            self.assertTrue(und["settings"]["high_contrast"])
            self.assertTrue(und["settings"]["warm_screen"])

            # Invalid setting rejected cleanly
            with self.assertRaises(ValueError):
                apply_human_setting(key="not_a_real_key", value="x", base_dir=base)
            with self.assertRaises(ValueError):
                apply_human_setting(key="text_size", value="gigantic", base_dir=base)


class TestLiveExplainerUnit(unittest.TestCase):
    def test_sanitize_and_friendly_names(self) -> None:
        # Never leaks CLI flags, paths, or tokens
        self.assertEqual(sanitize_process_name("/usr/bin/python3 --token=sk-secret-123"), "python3")
        self.assertEqual(friendly_app_name("/usr/bin/google-chrome --proxy=http://secret"), "Web browser")
        self.assertEqual(friendly_app_name("python3.13"), "Python / SiOS")

    def test_live_snapshot_and_mock_battery_handling(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios"
            base.mkdir()
            empty_ps = root / "no_power_supply"
            empty_ps.mkdir()

            snap = explain_pc_now(base_dir=base, home_dir=root, power_supply_root=empty_ps)
            self.assertTrue(snap["ok"])
            self.assertEqual(len(snap["summary_lines"]), 3)
            self.assertIn(snap["cpu"]["feel"], ("relaxed", "busy", "working hard"))
            self.assertIn(snap["memory"]["feel"], ("plenty of room", "moderate", "tight"))
            self.assertIsNone(snap["battery"])
            self.assertNotIn("battery", snap["summary"].lower())

            # With a real-looking mock battery, reports honestly
            bat_dir = root / "ps" / "BAT0"
            bat_dir.mkdir(parents=True)
            (bat_dir / "type").write_text("Battery\n", encoding="utf-8")
            (bat_dir / "capacity").write_text("84\n", encoding="utf-8")
            (bat_dir / "status").write_text("Charging\n", encoding="utf-8")
            snap2 = explain_pc_now(base_dir=base, home_dir=root, power_supply_root=root / "ps")
            self.assertIsNotNone(snap2["battery"])
            self.assertEqual(snap2["battery"]["percent"], 84)
            self.assertIn("84%", snap2["battery"]["plain"])

            ans = answer_live_question("what's using my ram", base_dir=base, home_dir=root)
            self.assertTrue(ans["ok"])
            self.assertIn("Memory", ans["answer"])


class TestHumanSettingsHTTPAndRouter(unittest.TestCase):
    def test_http_auth_apply_undo_and_explain(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "sios_home"
            base.mkdir()
            srv = BreathShellServer(base_dir=base)
            host, port = srv.start()
            try:
                tok = srv.session_token
                url = f"http://{host}:{port}"

                # Missing token -> 403
                st, _ = _http_json(f"{url}/api/settings/human", token=None)
                self.assertEqual(st, 403)
                st, _ = _http_json(f"{url}/api/explain/now", token="bad-token")
                self.assertEqual(st, 403)
                # Evil Origin -> 403
                st, _ = _http_json(
                    f"{url}/api/settings/human/apply",
                    token=tok,
                    method="POST",
                    payload={"request": "make text bigger"},
                    extra_headers={"Origin": "https://evil.example"},
                )
                self.assertEqual(st, 403)

                # Authenticated GET /api/settings/human
                st, body = _http_json(f"{url}/api/settings/human", token=tok)
                self.assertEqual(st, 200)
                self.assertEqual(body["settings"]["text_size"], "normal")
                self.assertFalse(body["can_undo"])

                # Empty undo -> 409
                st, _ = _http_json(f"{url}/api/settings/human/undo", token=tok, method="POST", payload={})
                self.assertEqual(st, 409)

                # Plain-English apply
                st, applied = _http_json(
                    f"{url}/api/settings/human/apply",
                    token=tok,
                    method="POST",
                    payload={"request": "make the text bigger"},
                )
                self.assertEqual(st, 200, applied)
                self.assertEqual(applied["settings"]["text_size"], "large")
                self.assertTrue(applied["can_undo"])

                # Structured apply
                st, applied2 = _http_json(
                    f"{url}/api/settings/human/apply",
                    token=tok,
                    method="POST",
                    payload={"key": "warm_screen", "value": True},
                )
                self.assertEqual(st, 200, applied2)
                self.assertTrue(applied2["settings"]["warm_screen"])

                # Undo reverts warm_screen
                st, undone = _http_json(
                    f"{url}/api/settings/human/undo",
                    token=tok,
                    method="POST",
                    payload={},
                )
                self.assertEqual(st, 200, undone)
                self.assertFalse(undone["settings"]["warm_screen"])
                self.assertEqual(undone["settings"]["text_size"], "large")

                # Live explainer endpoint
                st, exp = _http_json(f"{url}/api/explain/now", token=tok)
                self.assertEqual(st, 200, exp)
                self.assertTrue(exp["ok"])
                self.assertEqual(len(exp["summary_lines"]), 3)
            finally:
                srv.stop()

    def test_chat_router_intents_no_collision(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            r1 = route_chat_message("make the text bigger", base_dir=base)
            self.assertTrue(r1.handled)
            self.assertEqual(r1.intent, "human_setting_apply")
            self.assertEqual(get_human_settings(base)["settings"]["text_size"], "large")

            r2 = route_chat_message("turn on quiet mode", base_dir=base)
            self.assertTrue(r2.handled)
            self.assertTrue(get_human_settings(base)["settings"]["quiet_mode"])

            r3 = route_chat_message("turn on warm screen", base_dir=base)
            self.assertTrue(r3.handled)
            self.assertTrue(get_human_settings(base)["settings"]["warm_screen"])

            r4 = route_chat_message("undo that setting", base_dir=base)
            self.assertTrue(r4.handled)
            self.assertEqual(r4.intent, "human_setting_undo")
            self.assertFalse(get_human_settings(base)["settings"]["warm_screen"])

            r5 = route_chat_message("what is my pc doing right now", base_dir=base)
            self.assertTrue(r5.handled)
            self.assertEqual(r5.intent, "live_pc_explain")
            self.assertTrue(r5.data["read_only"])

            r6 = route_chat_message("what's using my ram", base_dir=base)
            self.assertTrue(r6.handled)
            self.assertEqual(r6.intent, "live_pc_explain")

            # Existing intents unaffected
            r_health = route_chat_message("why is my pc slow", base_dir=base)
            self.assertEqual(r_health.intent, "system_health")
            r_a11y = route_chat_message("high contrast", base_dir=base)
            self.assertEqual(r_a11y.suggested_tab, "profiles")


class TestCLIAndCodeQuality(unittest.TestCase):
    def test_cli_quickset_explain_and_import_speed(self) -> None:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
        with tempfile.TemporaryDirectory() as td:
            env["SIOS_HOME"] = td

            # Measure CLI import time <= 80 ms (best of 3 warm runs)
            times_ms: list[float] = []
            for _ in range(3):
                p = subprocess.run(
                    [sys.executable, "-c", "import time; t0=time.perf_counter(); import sios.cli; print((time.perf_counter()-t0)*1000)"],
                    env=env,
                    capture_output=True,
                    text=True,
                    check=True,
                )
                times_ms.append(float(p.stdout.strip()))
            self.assertLessEqual(min(times_ms), 80.0, f"CLI import too slow: {times_ms}")

            # sios quickset apply + undo + explain
            p1 = subprocess.run(
                [sys.executable, "-m", "sios.cli", "quickset", "make text bigger", "--json"],
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            d1 = json.loads(p1.stdout)
            self.assertTrue(d1["ok"])
            self.assertEqual(d1["settings"]["text_size"], "large")

            p2 = subprocess.run(
                [sys.executable, "-m", "sios.cli", "quickset", "--undo", "--json"],
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            d2 = json.loads(p2.stdout)
            self.assertTrue(d2["ok"])
            self.assertEqual(d2["settings"]["text_size"], "normal")

            p3 = subprocess.run(
                [sys.executable, "-m", "sios.cli", "explain", "--json"],
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            d3 = json.loads(p3.stdout)
            self.assertTrue(d3["ok"])
            self.assertEqual(len(d3["summary_lines"]), 3)

    def test_ast_python310_compat_and_manifest(self) -> None:
        root = Path(__file__).resolve().parents[1]
        for rel in (
            "src/sios/core/human_settings.py",
            "src/sios/core/live_explainer.py",
            "src/sios/ui/human_settings_api.py",
            "src/sios/core/chat_router.py",
            "src/sios/cli.py",
        ):
            src = (root / rel).read_text(encoding="utf-8")
            tree = ast.parse(src, feature_version=(3, 10))
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    length = (node.end_lineno or node.lineno) - node.lineno + 1
                    self.assertLessEqual(length, 250, f"{rel}:{node.name} is {length} lines (>250)")

        res = verify_protected_core(root=root)
        self.assertTrue(res.get("healthy"), res)
        self.assertEqual(res.get("manifest_mismatches") or [], [])


class TestHumanSettingsHeadlessChrome(unittest.TestCase):
    def test_lazy_load_visual_css_undo_and_xss_safety(self) -> None:
        from tests.test_hybrid_mode_and_live_setup import _FETCH_LOG, _find_chrome, _open_cdp_session, _wait_js

        chrome = _find_chrome()
        if not chrome:
            self.skipTest("Chrome/Chromium not installed")

        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "sios_home"
            base.mkdir()
            srv = BreathShellServer(base_dir=base)
            host, port = srv.start()
            proc, cdp = _open_cdp_session(chrome, Path(td) / "chrome_profile")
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

                # 0 eager /api/settings/human or /api/explain/now fetches on initial load; 12 tabs unchanged
                init = cdp.eval_js(
                    '(() => ({fetches: (window.__ccFetchLog || []).slice(), tabs: document.querySelectorAll(".cc-tab").length}))()'
                )
                eager = [
                    u for u in init["fetches"]
                    if "/api/settings/human" in u or "/api/explain/now" in u
                ]
                self.assertEqual(eager, [], f"eager human settings/explainer fetches: {eager}")
                self.assertEqual(init["tabs"], 12)

                # Open Health & Activity tab -> lazy-loads Quick Switches & Live Explainer
                cdp.eval_js('window.__siosControlCenter.openTab("health")')
                loaded = cdp.eval_js(
                    _wait_js(
                        'document.querySelectorAll("#cc-hs-controls [data-hs-key]").length >= 8 && '
                        'document.getElementById("cc-explain-now-box").textContent.includes("Right now your PC feels")',
                        'document.getElementById("cc-explain-now-box").textContent',
                    )
                )
                self.assertIn("Right now your PC feels", loaded)

                # Submit plain-English request with XSS-like prefix -> DOM-safe + updates CSS attribute
                xss_req = json.dumps("<img src=x onerror=window.__xss=1> make the text bigger")
                cdp.eval_js(
                    f'(() => {{ document.getElementById("cc-hs-input").value = {xss_req}; '
                    f'document.getElementById("cc-hs-form").requestSubmit(); }})()'
                )
                size_attr = cdp.eval_js(
                    _wait_js(
                        'document.documentElement.getAttribute("data-text-size") === "large"',
                        'document.documentElement.getAttribute("data-text-size")',
                    )
                )
                self.assertEqual(size_attr, "large")
                self.assertIsNone(cdp.eval_js("window.__xss || null"))

                # Toggle Warm Screen -> updates data-warm-screen="true"
                cdp.eval_js("""document.querySelector('#cc-hs-controls [data-hs-key="warm_screen"]').click()""")
                warm_attr = cdp.eval_js(
                    _wait_js(
                        'document.documentElement.getAttribute("data-warm-screen") === "true"',
                        'document.documentElement.getAttribute("data-warm-screen")',
                    )
                )
                self.assertEqual(warm_attr, "true")

                # Click Undo -> reverts warm_screen attribute cleanly
                cdp.eval_js('document.getElementById("cc-hs-undo-btn").click()')
                warm_after = cdp.eval_js(
                    _wait_js(
                        'document.documentElement.getAttribute("data-warm-screen") === null',
                        'document.documentElement.getAttribute("data-warm-screen")',
                    )
                )
                self.assertIsNone(warm_after)

                # Click Undo again -> reverts data-text-size cleanly
                cdp.eval_js('document.getElementById("cc-hs-undo-btn").click()')
                size_after = cdp.eval_js(
                    _wait_js(
                        'document.documentElement.getAttribute("data-text-size") === null',
                        'document.documentElement.getAttribute("data-text-size")',
                    )
                )
                self.assertIsNone(size_after)

                self.assertEqual(cdp.console_errors, [])
                self.assertEqual(cdp.page_errors, [])
            finally:
                cdp.close()
                proc.terminate()
                proc.wait(timeout=5)
                srv.stop()


if __name__ == "__main__":
    unittest.main()
