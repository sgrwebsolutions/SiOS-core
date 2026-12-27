"""Comprehensive tests for One-Ask 'Run Anything' App & Game Concierge (ADR 0122)."""

from __future__ import annotations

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
from typing import Any

from sios.core.app_concierge import (
    discover_installed_apps,
    list_pinned_apps,
    pin_app,
    plan_app_request,
    unpin_app,
)
from sios.core.chat_router import route_chat_message
from sios.core.human_orchestrator import list_capabilities, run_orchestrated_request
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
) -> tuple[int, dict[str, Any]]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers: dict[str, str] = {"Origin": f"http://{host}:{port}"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    if token:
        headers["X-SiOS-Token"] = token
    req = urllib.request.Request(f"http://{host}:{port}{path}", data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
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


def _write_desktop(folder: Path, filename: str, lines: list[str]) -> Path:
    path = folder / filename
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


class TestAppConciergeCore(unittest.TestCase):
    def test_discover_installed_apps_filters_nodisplay_and_deduplicates(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d1 = Path(td) / "sys_apps"
            d2 = Path(td) / "user_apps"
            d1.mkdir()
            d2.mkdir()

            _write_desktop(
                d1,
                "firefox.desktop",
                [
                    "[Desktop Entry]",
                    "Type=Application",
                    "Name=Firefox",
                    "Exec=firefox %u",
                    "Comment=Web Browser",
                    "Categories=Network;WebBrowser;",
                ],
            )
            _write_desktop(
                d2,
                "firefox-dup.desktop",
                [
                    "[Desktop Entry]",
                    "Type=Application",
                    "Name=Firefox",
                    "Exec=/usr/bin/firefox %u",
                ],
            )
            _write_desktop(
                d1,
                "hidden.desktop",
                [
                    "[Desktop Entry]",
                    "Type=Application",
                    "Name=SecretHelper",
                    "Exec=secret-helper",
                    "NoDisplay=true",
                ],
            )
            _write_desktop(
                d1,
                "also-hidden.desktop",
                [
                    "[Desktop Entry]",
                    "Type=Application",
                    "Name=HiddenTool",
                    "Exec=hidden-tool",
                    "Hidden=true",
                ],
            )
            _write_desktop(
                d2,
                "blender.desktop",
                [
                    "[Desktop Entry]",
                    "Type=Application",
                    "Name=Blender",
                    "Exec=/usr/bin/blender %f",
                    "Categories=Graphics;3DGraphics;",
                ],
            )

            res = discover_installed_apps(app_dirs=[d1, d2])
            self.assertTrue(res["ok"])
            names = [a["name"] for a in res["apps"]]
            self.assertEqual(names, ["Blender", "Firefox"])
            self.assertEqual(res["app_count"], 2)
            self.assertIn("runtimes", res)
            self.assertIsInstance(res["available_runtimes"], list)

    def test_plan_app_request_all_paths(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d1 = Path(td) / "apps"
            d1.mkdir()
            _write_desktop(
                d1,
                "firefox.desktop",
                [
                    "[Desktop Entry]",
                    "Type=Application",
                    "Name=Firefox",
                    "Exec=firefox %u",
                ],
            )

            # 1. Already installed app -> ready=True
            ready = plan_app_request("open Firefox", app_dirs=[d1], sios_home=Path(td))
            self.assertTrue(ready["ok"])
            self.assertEqual(ready["status"], "ready")
            self.assertTrue(ready["ready"])
            self.assertIn("Everything is ready — open Firefox now?", ready["prompt"])
            self.assertFalse(ready["mutated"])

            # 2. Known Linux native app -> install-on-demand preview
            vlc = plan_app_request("install VLC", app_dirs=[d1], sios_home=Path(td))
            self.assertTrue(vlc["ok"])
            self.assertEqual(vlc["status"], "install_plan")
            self.assertFalse(vlc["ready"])
            self.assertTrue(vlc["requires_confirmation"])
            self.assertFalse(vlc["mutated"])
            self.assertEqual(vlc["install_plan"]["flatpak_id"], "org.videolan.VLC")

            # 3. PC game (Cyberpunk) -> hardware-aware plan with zero shaming
            game = plan_app_request("play Cyberpunk", app_dirs=[d1], sios_home=Path(td))
            self.assertTrue(game["ok"])
            self.assertEqual(game["status"], "preview_plan")
            self.assertEqual(game["kind"], "game")
            self.assertIn(game["recommended_profile"], ("eco", "balanced", "full"))
            self.assertTrue(any("pre-installed" in s.lower() or "on demand" in s.lower() for s in game["steps"]))

            # 4. Windows .exe -> compatibility preview plan
            exe = plan_app_request("run setup.exe", app_dirs=[d1], sios_home=Path(td))
            self.assertTrue(exe["ok"])
            self.assertEqual(exe["status"], "preview_plan")
            self.assertEqual(exe["kind"], "windows_installer")
            self.assertFalse(exe["mutated"])

            # 5. AppImage -> preview plan
            appimg = plan_app_request("open MyApp.AppImage", app_dirs=[d1], sios_home=Path(td))
            self.assertTrue(appimg["ok"])
            self.assertEqual(appimg["kind"], "appimage")
            self.assertTrue(appimg["requires_confirmation"])

            # 6. macOS .dmg -> friendly alternative, not an error
            dmg = plan_app_request("open archive.dmg", app_dirs=[d1], sios_home=Path(td))
            self.assertTrue(dmg["ok"])
            self.assertEqual(dmg["status"], "alternative_suggested")
            self.assertEqual(dmg["kind"], "macos_image")
            self.assertTrue(len(dmg["alternatives"]) >= 1)

            # 7. Unknown app -> graceful guidance
            unk = plan_app_request("open SuperObscureTool9000", app_dirs=[d1], sios_home=Path(td))
            self.assertTrue(unk["ok"])
            self.assertEqual(unk["status"], "guidance")
            self.assertEqual(unk["kind"], "unknown")
            self.assertTrue(len(unk["steps"]) >= 1)

            # 8. Blocked shell injection
            bad = plan_app_request("setup.exe; rm -rf /", app_dirs=[d1], sios_home=Path(td))
            self.assertFalse(bad["ok"])
            self.assertTrue(bad["blocked"])

    def test_pin_and_unpin_favorites_0600_perms(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            p1 = pin_app("Firefox", category="app", sios_home=base)
            self.assertTrue(p1["ok"])
            self.assertEqual(p1["count"], 1)

            store_file = base / "app_concierge.json"
            self.assertTrue(store_file.exists())
            mode = stat.S_IMODE(os.stat(store_file).st_mode)
            self.assertEqual(mode, 0o600)

            # Deduplicate pin
            p2 = pin_app("firefox", category="web", sios_home=base)
            self.assertTrue(p2["ok"])
            self.assertTrue(p2["already_pinned"])
            self.assertEqual(p2["count"], 1)

            listed = list_pinned_apps(sios_home=base)
            self.assertEqual(listed["count"], 1)

            unp = unpin_app("Firefox", sios_home=base)
            self.assertTrue(unp["ok"])
            self.assertTrue(unp["removed"])
            self.assertEqual(unp["count"], 0)


class TestAppConciergeIntegration(unittest.TestCase):
    def test_authenticated_api_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "sios_home"
            home = Path(td) / "user_home"
            base.mkdir()
            home.mkdir()

            srv = BreathShellServer(base_dir=base, user_root=home)
            host, port = srv.start()
            try:
                token = srv.session_token

                # Unauthenticated rejected
                code, _ = _http_json(host, port, "GET", "/api/apps/concierge")
                self.assertEqual(code, 403)
                code, _ = _http_json(host, port, "POST", "/api/apps/plan", body={"query": "VLC"})
                self.assertEqual(code, 403)

                # Authenticated succeeds
                code, payload = _http_json(host, port, "GET", "/api/apps/concierge", token=token)
                self.assertEqual(code, 200)
                self.assertTrue(payload["ok"])
                self.assertIn("runtimes", payload)

                code, plan = _http_json(host, port, "POST", "/api/apps/plan", token=token, body={"query": "install VLC"})
                self.assertEqual(code, 200)
                self.assertTrue(plan["ok"])

                code, pinned = _http_json(host, port, "POST", "/api/apps/pin", token=token, body={"name": "VLC", "category": "app"})
                self.assertEqual(code, 200)
                self.assertEqual(pinned["count"], 1)

                code, unpinned = _http_json(host, port, "POST", "/api/apps/unpin", token=token, body={"name": "VLC"})
                self.assertEqual(code, 200)
                self.assertEqual(unpinned["count"], 0)
            finally:
                srv.stop()

    def test_cli_apps_ready_and_app_plan(self) -> None:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
        env["SIOS_LLM"] = "mock"
        with tempfile.TemporaryDirectory() as td:
            env["SIOS_HOME"] = td
            r1 = subprocess.run(
                [sys.executable, "-m", "sios.cli", "apps-ready", "--json"],
                capture_output=True,
                text=True,
                env=env,
                timeout=20,
                check=False,
            )
            self.assertEqual(r1.returncode, 0, r1.stderr)
            d1 = json.loads(r1.stdout)
            self.assertTrue(d1["ok"])
            self.assertIn("runtimes", d1)

            r2 = subprocess.run(
                [sys.executable, "-m", "sios.cli", "app-plan", "VLC", "--json"],
                capture_output=True,
                text=True,
                env=env,
                timeout=20,
                check=False,
            )
            self.assertEqual(r2.returncode, 0, r2.stderr)
            d2 = json.loads(r2.stdout)
            self.assertTrue(d2["ok"])
            self.assertIn(d2["status"], ("ready", "install_plan"))

    def test_chat_router_and_orchestrator_compound_chain(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            r_ready = route_chat_message("what apps are ready", base_dir=base)
            self.assertTrue(r_ready.handled)
            self.assertEqual(r_ready.intent, "app_concierge_ready")

            r_plan = route_chat_message("plan app VLC", base_dir=base)
            self.assertTrue(r_plan.handled)
            self.assertEqual(r_plan.intent, "app_concierge_plan")

            # Capability registered in orchestrator
            caps = list_capabilities()
            self.assertIn("app_concierge", {c["id"] for c in caps["capabilities"]})

            # Compound chain: check pc health + see if I can run Cyberpunk
            orch = run_orchestrated_request(
                "check my pc health and see if I can run Cyberpunk",
                execute_readonly=True,
                sios_home=base,
            )
            self.assertTrue(orch["ok"])
            cap_ids = [s["capability"] for s in orch["steps"]]
            self.assertIn("os_checkup", cap_ids)
            self.assertIn("app_concierge", cap_ids)
            self.assertFalse(any(s.get("mutated") for s in orch["steps"]))

            # Protected core manifest healthy
            manifest = verify_protected_core()
            self.assertTrue(manifest["healthy"], manifest)

    def test_headless_chrome_app_concierge_ui(self) -> None:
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
                        + ";window.__pageErrs=[];window.addEventListener('error',e=>window.__pageErrs.push(String(e.message||e)));window.addEventListener('unhandledrejection',e=>window.__pageErrs.push(String(e.reason||e)));"
                    },
                )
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

                # 12 tabs unchanged, 0 eager /api/apps/* fetches on initial load
                init = cdp.eval_js(
                    '(() => ({fetches: (window.__ccFetchLog || []).slice(), tabs: document.querySelectorAll(".cc-tab").length}))()'
                )
                self.assertEqual(init["tabs"], 12)
                eager = [u for u in init["fetches"] if "/api/apps/" in u]
                self.assertEqual(eager, [], f"Eager /api/apps/* fetches detected: {eager}")

                # Open Local Apps tab -> concierge card renders cleanly
                cdp.eval_js('window.__siosControlCenter.openTab("apps")')
                card_txt = cdp.eval_js(
                    _wait_js(
                        'document.getElementById("cc-app-concierge-box").textContent.includes("Ready runtimes:")',
                        'document.getElementById("cc-app-concierge-card").textContent',
                    )
                )
                self.assertIn("One-Ask App & Game Concierge", card_txt)
                self.assertIn("Ready runtimes:", card_txt)
                self.assertEqual(cdp.eval_js("window.__pageErrs || []"), [])
            finally:
                cdp.close()
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                srv.stop()


if __name__ == "__main__":
    unittest.main()
