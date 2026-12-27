"""Unit, HTTP API, security, CLI, chat router, and headless-Chrome tests for Upgrade 27 (ADR 0101)."""

from __future__ import annotations

import http.client
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from sios.core.chat_router import route_chat_message
from sios.core.compat_runner import detect_local_runtimes, resolve_compat
from sios.core.hardware_tuner import detect_hardware_tier, get_tuning_profile, set_tuning_profile
from sios.ui.perf_recovery_api import verify_protected_core
from sios.ui.web_shell import BreathShellServer


WEAK_HW = {"ram_gb": 2.0, "cores": 2, "has_gpu": False, "has_battery": True}
MID_HW = {"ram_gb": 4.0, "cores": 4, "has_gpu": False, "has_battery": False}
STRONG_HW = {"ram_gb": 16.0, "cores": 8, "has_gpu": True, "has_discrete_gpu": True, "has_battery": False}


def _http_json(
    host: str,
    port: int,
    method: str,
    path: str,
    *,
    token: str | None = None,
    body: dict | None = None,
) -> tuple[int, dict]:
    conn = http.client.HTTPConnection(host, port, timeout=10)
    headers = {"Host": f"{host}:{port}"}
    if token:
        headers["X-SiOS-Token"] = token
        headers["Origin"] = f"http://{host}:{port}"
    raw = None
    if body is not None:
        raw = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    conn.request(method, path, body=raw, headers=headers)
    resp = conn.getresponse()
    data = json.loads(resp.read().decode("utf-8"))
    conn.close()
    return resp.status, data


class TestHardwareTuner(unittest.TestCase):
    def test_auto_defaults_by_hardware_tier(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            w = get_tuning_profile(base, hardware=WEAK_HW)
            self.assertEqual(w["hardware_tier"], "Weak")
            self.assertEqual(w["profile"], "eco")
            self.assertTrue(w["is_auto_default"])
            self.assertEqual(w["max_background_workers"], 1)
            self.assertFalse(w["animations_enabled"])

            m = get_tuning_profile(base, hardware=MID_HW)
            self.assertEqual(m["hardware_tier"], "Mid")
            self.assertEqual(m["profile"], "balanced")
            self.assertEqual(m["max_background_workers"], 2)
            self.assertTrue(m["animations_enabled"])

            s = get_tuning_profile(base, hardware=STRONG_HW)
            self.assertEqual(s["hardware_tier"], "Strong")
            self.assertEqual(s["profile"], "full")
            self.assertGreaterEqual(s["max_background_workers"], 4)
            self.assertTrue(s["animations_enabled"])

    def test_persist_and_reject_invalid_profile(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            res = set_tuning_profile("eco", base, source="test", hardware=STRONG_HW)
            self.assertEqual(res["profile"], "eco")
            self.assertFalse(res["is_auto_default"])
            self.assertTrue((base / "perf_tune.json").is_file())

            reloaded = get_tuning_profile(base, hardware=STRONG_HW)
            self.assertEqual(reloaded["profile"], "eco")
            self.assertEqual(reloaded["source"], "test")
            self.assertFalse(reloaded["animations_enabled"])

            with self.assertRaises(ValueError):
                set_tuning_profile("turbo_overclock_9000", base)

    def test_detect_hardware_tier_live(self) -> None:
        hw = detect_hardware_tier()
        self.assertIn(hw["tier"], ("Weak", "Mid", "Strong"))
        self.assertGreaterEqual(hw["cores"], 1)
        self.assertGreater(hw["ram_gb"], 0)


class TestCompatRunner(unittest.TestCase):
    def test_extensions_and_missing_runtimes(self) -> None:
        exe_no_wine = resolve_compat("setup.exe", hardware=MID_HW, runtimes_override={"wine": False})
        self.assertEqual(exe_no_wine.strategy, "wine")
        self.assertIn("wine", exe_no_wine.missing_runtimes)
        self.assertIn("Wine", exe_no_wine.plain_summary)
        self.assertFalse(exe_no_wine.blocked)

        exe_with_wine = resolve_compat("setup.exe", hardware=STRONG_HW, runtimes_override={"wine": True})
        self.assertEqual(exe_with_wine.strategy, "wine")
        self.assertEqual(exe_with_wine.missing_runtimes, [])

        dmg = resolve_compat("installer.dmg", hardware=MID_HW, runtimes_override={})
        self.assertEqual(dmg.strategy, "web_or_extract")

        appimg = resolve_compat("Obsidian.AppImage", hardware=MID_HW, runtimes_override={"fusermount3": True})
        self.assertEqual(appimg.strategy, "appimage")
        self.assertEqual(appimg.missing_runtimes, [])

        deb = resolve_compat("tool.deb", hardware=MID_HW, runtimes_override={})
        self.assertEqual(deb.strategy, "deb_package")

        fp = resolve_compat("app.flatpak", hardware=MID_HW, runtimes_override={"flatpak": False})
        self.assertEqual(fp.strategy, "flatpak")
        self.assertIn("flatpak", fp.missing_runtimes)

        script = resolve_compat("hello.py", hardware=MID_HW, runtimes_override={"python3": True})
        self.assertEqual(script.strategy, "script")
        self.assertTrue(script.requires_confirmation)

        pdf = resolve_compat("report.pdf", hardware=WEAK_HW, runtimes_override={"evince": True})
        self.assertEqual(pdf.strategy, "native")
        self.assertEqual(pdf.hardware_fit, "great")

        media = resolve_compat("movie.mp4", hardware=WEAK_HW, runtimes_override={})
        self.assertEqual(media.strategy, "native")
        self.assertEqual(media.missing_runtimes, ["mpv"])

    def test_apps_and_games_adapt_to_hardware_tier(self) -> None:
        blender_weak = resolve_compat("Blender", hardware=WEAK_HW, runtimes_override={})
        self.assertEqual(blender_weak.strategy, "lightweight_alternative")
        self.assertEqual(blender_weak.hardware_fit, "heavy_for_this_pc")
        self.assertIn("Weak", blender_weak.plain_summary)

        blender_strong = resolve_compat("Blender", hardware=STRONG_HW, runtimes_override={"blender": True})
        self.assertEqual(blender_strong.strategy, "native")
        self.assertEqual(blender_strong.hardware_fit, "great")

        cp_strong = resolve_compat("Cyberpunk", hardware=STRONG_HW, runtimes_override={"steam": False})
        self.assertEqual(cp_strong.strategy, "proton")
        self.assertIn("steam", cp_strong.missing_runtimes)
        self.assertIn("never pre-installed", cp_strong.plain_summary.lower())

        cp_weak = resolve_compat("Cyberpunk", hardware=WEAK_HW, runtimes_override={"steam": False})
        self.assertEqual(cp_weak.hardware_fit, "heavy_for_this_pc")

        ps = resolve_compat("Photoshop", hardware=MID_HW, runtimes_override={})
        self.assertEqual(ps.strategy, "lightweight_alternative")
        self.assertIn("Photopea", ps.plain_summary)

        word = resolve_compat("Microsoft Word", hardware=MID_HW, runtimes_override={"libreoffice": True})
        self.assertEqual(word.strategy, "native")

        discord_weak = resolve_compat("Discord", hardware=WEAK_HW, runtimes_override={})
        self.assertEqual(discord_weak.strategy, "web_or_extract")

        vlc = resolve_compat("VLC", hardware=WEAK_HW, runtimes_override={"vlc": True})
        self.assertEqual(vlc.strategy, "native")
        self.assertEqual(vlc.hardware_fit, "great")

        vscode = resolve_compat("VS Code", hardware=STRONG_HW, runtimes_override={"code": True})
        self.assertEqual(vscode.strategy, "native")

        spotify = resolve_compat("Spotify", hardware=STRONG_HW, runtimes_override={"flatpak": True})
        self.assertEqual(spotify.strategy, "flatpak")

    def test_security_blocks_secret_hidden_and_shell_injection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            (home / "Downloads").mkdir()
            safe_file = home / "Downloads" / "setup.exe"
            safe_file.write_bytes(b"MZ")

            ok = resolve_compat(str(safe_file), home_dir=home, hardware=MID_HW, runtimes_override={})
            self.assertFalse(ok.blocked)
            self.assertEqual(ok.strategy, "wine")

            for bad in (
                str(home / ".ssh" / "id_rsa"),
                str(home / ".config" / "gh" / "hosts.yml"),
                str(home / ".aws" / "credentials"),
                "~/.ssh/id_rsa",
                "~/.config/gh/hosts.yml",
                ".env",
                "setup.exe; rm -rf /",
                "vlc && cat /etc/shadow",
                "$(whoami).exe",
            ):
                res = resolve_compat(bad, home_dir=home, hardware=MID_HW, runtimes_override={})
                self.assertTrue(res.blocked, f"Expected blocked for {bad!r}, got {res}")
                self.assertEqual(res.strategy, "blocked")

    def test_real_runtime_detection_returns_booleans(self) -> None:
        rt = detect_local_runtimes()
        self.assertIsInstance(rt, dict)
        self.assertIn("python3", rt)
        self.assertTrue(rt["python3"])
        self.assertIn("fuse", rt)


class TestCompatHttpCliAndChatRouter(unittest.TestCase):
    def test_http_endpoints_and_auth(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            srv = BreathShellServer(base_dir=base)
            host, port = srv.start()
            try:
                # Missing token rejected
                st_unauth, _ = _http_json(host, port, "GET", "/api/compat/profile")
                self.assertEqual(st_unauth, 403)

                token = srv.session_token
                st_get, data_get = _http_json(host, port, "GET", "/api/compat/profile", token=token)
                self.assertEqual(st_get, 200)
                self.assertTrue(data_get["ok"])
                self.assertIn(data_get["profile"], ("eco", "balanced", "full"))
                self.assertIn("detected_runtimes", data_get)

                st_set, data_set = _http_json(
                    host, port, "POST", "/api/compat/profile", token=token, body={"profile": "eco"}
                )
                self.assertEqual(st_set, 200)
                self.assertEqual(data_set["profile"], "eco")
                self.assertFalse(data_set["animations_enabled"])

                st_bad, _ = _http_json(
                    host, port, "POST", "/api/compat/profile", token=token, body={"profile": "invalid"}
                )
                self.assertEqual(st_bad, 400)

                st_chk, data_chk = _http_json(
                    host, port, "POST", "/api/compat/check", token=token, body={"target": "setup.exe"}
                )
                self.assertEqual(st_chk, 200)
                self.assertTrue(data_chk["dry_run"])
                self.assertEqual(data_chk["advice"]["strategy"], "wine")

                st_sec, data_sec = _http_json(
                    host, port, "POST", "/api/compat/check", token=token, body={"target": "~/.ssh/id_rsa"}
                )
                self.assertEqual(st_sec, 403)
                self.assertTrue(data_sec["blocked"])

                st_hid, data_hid = _http_json(
                    host, port, "POST", "/api/compat/check", token=token, body={"target": "~/.config/gh/hosts.yml"}
                )
                self.assertEqual(st_hid, 403)
                self.assertTrue(data_hid["blocked"])
            finally:
                srv.stop()

    def test_cli_run_check_and_tune(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env = dict(os.environ)
            env["SIOS_HOME"] = td
            env["PYTHONPATH"] = str(ROOT / "src")

            p1 = subprocess.run(
                [sys.executable, "-m", "sios", "tune", "eco", "--json"],
                capture_output=True,
                text=True,
                env=env,
                timeout=15,
            )
            self.assertEqual(p1.returncode, 0, p1.stderr)
            d1 = json.loads(p1.stdout)
            self.assertEqual(d1["profile"], "eco")

            p2 = subprocess.run(
                [sys.executable, "-m", "sios", "run-check", "Photoshop", "--json"],
                capture_output=True,
                text=True,
                env=env,
                timeout=15,
            )
            self.assertEqual(p2.returncode, 0, p2.stderr)
            d2 = json.loads(p2.stdout)
            self.assertTrue(d2["ok"])
            self.assertEqual(d2["advice"]["strategy"], "lightweight_alternative")

            p3 = subprocess.run(
                [sys.executable, "-m", "sios", "run-check", "~/.ssh/id_rsa", "--json"],
                capture_output=True,
                text=True,
                env=env,
                timeout=15,
            )
            self.assertEqual(p3.returncode, 1)
            d3 = json.loads(p3.stdout)
            self.assertFalse(d3["ok"])
            self.assertTrue(d3["advice"]["blocked"])

    def test_chat_router_intents_and_no_regression(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            r_eco = route_chat_message("save battery", base_dir=base)
            self.assertTrue(r_eco.handled)
            self.assertEqual(r_eco.intent, "hardware_tune_switch")
            self.assertEqual(r_eco.data["profile"], "eco")

            r_full = route_chat_message("full power mode", base_dir=base)
            self.assertTrue(r_full.handled)
            self.assertEqual(r_full.data["profile"], "full")

            r_bal = route_chat_message("balanced mode", base_dir=base)
            self.assertTrue(r_bal.handled)
            self.assertEqual(r_bal.data["profile"], "balanced")

            r_cap = route_chat_message("what can this pc run", base_dir=base)
            self.assertTrue(r_cap.handled)
            self.assertEqual(r_cap.intent, "hardware_capabilities")

            r_chk = route_chat_message("can my pc run Photoshop", base_dir=base)
            self.assertTrue(r_chk.handled)
            self.assertEqual(r_chk.intent, "compat_check")
            self.assertIn("Photopea", r_chk.reply)

            # Existing game compatibility route remains untouched
            r_game = route_chat_message("can I run Cyberpunk 2077", base_dir=base)
            self.assertTrue(r_game.handled)
            self.assertEqual(r_game.intent, "game_compatibility")

    def test_protected_core_manifest_healthy(self) -> None:
        report = verify_protected_core(root=ROOT)
        self.assertTrue(report["healthy"], f"manifest mismatches: {report.get('mismatches')}")


class TestCompatAndTunerHeadlessChrome(unittest.TestCase):
    def test_games_devices_compat_card_lazy_and_interactive(self) -> None:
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
            srv = BreathShellServer(base_dir=base)
            host, port = srv.start()
            proc, cdp = _open_cdp_session(chrome, Path(td) / "chrome_profile")
            try:
                cdp.call("Page.addScriptToEvaluateOnNewDocument", {"source": _FETCH_LOG})
                for label, width, height in VIEWPORTS:
                    cdp.console_errors.clear()
                    cdp.page_errors.clear()
                    cdp.call(
                        "Emulation.setDeviceMetricsOverride",
                        {"width": width, "height": height, "deviceScaleFactor": 1, "mobile": width < 600},
                    )
                    cdp.call("Page.navigate", {"url": f"http://{host}:{port}/"})
                    ready = cdp.eval_js(
                        _wait_js('document.readyState === "complete" && window.__siosControlCenter', "true")
                    )
                    self.assertTrue(ready, f"{label}: shell did not load")
                    time.sleep(0.35)

                    # 0 eager /api/compat/ fetches on initial load, 12 tab buttons unchanged
                    init = cdp.eval_js(
                        '(() => ({fetches: (window.__ccFetchLog || []).slice(), '
                        'tabs: document.querySelectorAll(".cc-tab").length, ' + _OVERFLOW + '}))()'
                    )
                    eager_compat = [u for u in init["fetches"] if "/api/compat/" in u]
                    self.assertEqual(eager_compat, [], f"{label}: eager compat fetches {eager_compat}")
                    self.assertEqual(init["tabs"], 12, f"{label}: tab count changed")

                    # Open Control Center -> Games & Devices tab -> lazy-loads /api/compat/profile
                    cdp.eval_js('window.__siosControlCenter.openTab("games-devices")')
                    loaded = cdp.eval_js(
                        _wait_js(
                            'document.getElementById("cc-tune-tier-badge") && '
                            'document.getElementById("cc-tune-tier-badge").textContent.includes("PC")',
                            'document.getElementById("cc-tune-tier-badge").textContent',
                        )
                    )
                    self.assertIn("PC", loaded, f"{label}: tuning badge did not load")

                    # Click Eco pill -> persists perf_tune.json
                    cdp.eval_js('document.getElementById("cc-tune-eco-btn").click()')
                    eco_on = cdp.eval_js(
                        _wait_js(
                            'document.getElementById("cc-tune-eco-btn").getAttribute("aria-pressed") === "true"',
                            "true",
                        )
                    )
                    self.assertTrue(eco_on, f"{label}: Eco pill did not activate")
                    self.assertEqual(get_tuning_profile(base)["profile"], "eco")

                    # Submit "setup.exe" in "Can my PC run..." input -> pure-DOM result renders
                    cdp.eval_js(
                        '(() => { const i = document.getElementById("cc-compat-target"); '
                        'i.value = "setup.exe"; '
                        'document.getElementById("cc-compat-check-form").dispatchEvent(new Event("submit", {cancelable: true})); })()'
                    )
                    advice_text = cdp.eval_js(
                        _wait_js(
                            '!document.getElementById("cc-compat-result").hidden && '
                            'document.getElementById("cc-compat-result").textContent.includes("Wine")',
                            'document.getElementById("cc-compat-result").textContent',
                        )
                    )
                    self.assertIn("Wine", advice_text, f"{label}: compat advice did not render")
                    self.assertEqual(cdp.console_errors, [], f"{label}: console errors {cdp.console_errors}")
                    self.assertEqual(cdp.page_errors, [], f"{label}: page errors {cdp.page_errors}")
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
