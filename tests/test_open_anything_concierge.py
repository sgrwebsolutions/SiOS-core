"""Tests for Upgrade 64 (ADR 0140): Universal 'Open Anything' File & Installer Concierge."""

from __future__ import annotations

import ast
import http.client
import json
import os
import statistics
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

from sios.core.chat_router import route_chat_message
from sios.core.command_palette import search_palette
from sios.core.human_orchestrator import run_orchestrated_request
from sios.core.nlu_intent import classify_semantic_intent
from sios.core.open_anything_concierge import list_supported_formats, plan_open_anything
from sios.ui.perf_recovery_api import verify_protected_core
from sios.ui.web_shell import BreathShellServer

SRC = Path(__file__).resolve().parents[1] / "src"


def _wait_js(expr: str, timeout_ms: int = 8000) -> str:
    return (
        "new Promise((resolve, reject) => {"
        "  const deadline = Date.now() + " + str(timeout_ms) + ";"
        "  const tick = () => {"
        "    try {"
        "      if (" + expr + ") return resolve(true);"
        "    } catch (e) {}"
        "    if (Date.now() > deadline) return reject(new Error('timeout waiting for ' + " + json.dumps(expr) + "));"
        "    setTimeout(tick, 40);"
        "  };"
        "  tick();"
        "})"
    )


def _http_req(
    host: str,
    port: int,
    method: str,
    path: str,
    *,
    body: dict[str, Any] | None = None,
    with_auth: bool = True,
) -> tuple[int, dict[str, Any]]:
    conn = http.client.HTTPConnection(host, port, timeout=15)
    try:
        headers: dict[str, str] = {
            "Host": f"{host}:{port}",
            "Origin": f"http://{host}:{port}",
        }
        if with_auth:
            from tests.helpers import fetch_session_token

            headers["X-SiOS-Token"] = fetch_session_token(host, port)
        payload = None
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        conn.request(method, path, body=payload, headers=headers)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", errors="replace")
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            data = {"raw": raw}
        return resp.status, data
    finally:
        conn.close()


class TestOpenAnythingConcierge(unittest.TestCase):
    def test_windows_exe_native_equivalent_and_custom_magic_bytes(self) -> None:
        # 1. Known native Linux equivalent: vlc-setup.exe -> native Linux route first
        vlc_plan = plan_open_anything("vlc-setup.exe", runtimes={"vlc": False, "wine": False})
        self.assertTrue(vlc_plan["ok"])
        self.assertEqual(vlc_plan["category"], "windows_executable")
        self.assertEqual(vlc_plan["recommended_tier"], "native")
        self.assertTrue(vlc_plan["native_route"]["available"])
        self.assertEqual(vlc_plan["native_route"]["native_app"], "VLC Media Player")
        self.assertTrue(vlc_plan["compat_route"]["applicable"])
        self.assertTrue(vlc_plan["manual_option"])

        # 2. Custom Windows .exe with MZ magic bytes on disk -> compatibility route (Wine on demand)
        with tempfile.TemporaryDirectory() as td:
            exe = Path(td) / "custom_app.exe"
            exe.write_bytes(b"MZ" + b"\x90" * 64 + b"PE\x00\x00")
            custom_plan = plan_open_anything(str(exe), runtimes={"wine": False, "proton": False, "bottles": False})
            self.assertTrue(custom_plan["ok"])
            self.assertTrue(custom_plan["exists"])
            self.assertEqual(custom_plan["magic_detected"], "MZ/PE header")
            self.assertEqual(custom_plan["detection_method"], "magic+extension")
            self.assertEqual(custom_plan["recommended_tier"], "compatibility")
            self.assertFalse(custom_plan["native_route"]["available"])
            self.assertTrue(custom_plan["compat_route"]["applicable"])
            self.assertFalse(custom_plan["compat_route"]["installed"])
            self.assertIn("Wine", custom_plan["compat_route"]["layer"])
            self.assertTrue(custom_plan["manual_option"])

    def test_msi_and_macos_dmg_honesty(self) -> None:
        msi_plan = plan_open_anything("accounting-installer.msi", runtimes={"wine": True})
        self.assertTrue(msi_plan["ok"])
        self.assertEqual(msi_plan["category"], "windows_installer")
        self.assertEqual(msi_plan["recommended_tier"], "compatibility")
        self.assertTrue(msi_plan["compat_route"]["installed"])
        self.assertIn("msiexec", msi_plan["manual_option"])

        # spotify.dmg -> honest about macOS + native Linux Spotify route
        spot_plan = plan_open_anything("spotify.dmg", runtimes={"7z": True})
        self.assertTrue(spot_plan["ok"])
        self.assertEqual(spot_plan["category"], "macos_disk_image")
        self.assertEqual(spot_plan["recommended_tier"], "native")
        self.assertEqual(spot_plan["native_route"]["native_app"], "Spotify")
        self.assertIn("macOS", spot_plan["plain_summary"])
        self.assertIn("not run natively", spot_plan["plain_summary"].lower())

        # Generic unknown .dmg -> honest macOS explanation + safe 7z/dmg2img extraction
        dmg_plan = plan_open_anything("notes.dmg", runtimes={"7z": True})
        self.assertTrue(dmg_plan["ok"])
        self.assertEqual(dmg_plan["recommended_tier"], "extract_or_native")
        self.assertFalse(dmg_plan["native_route"]["available"])
        self.assertTrue(dmg_plan["compat_route"]["applicable"])
        self.assertIn("7z", dmg_plan["compat_route"]["layer"])
        self.assertIn("cannot run natively", dmg_plan["plain_summary"].lower())

    def test_linux_packages_archives_docs_media_and_unknown(self) -> None:
        appimg = plan_open_anything("Studio.AppImage", runtimes={"fusermount": True})
        self.assertEqual(appimg["category"], "linux_appimage")
        self.assertEqual(appimg["recommended_tier"], "native")

        deb = plan_open_anything("editor.deb", runtimes={"apt": True})
        self.assertEqual(deb["category"], "linux_package_deb")
        self.assertEqual(deb["recommended_tier"], "native")

        z = plan_open_anything("project_alpha.zip", runtimes={"unzip": True})
        self.assertEqual(z["category"], "archive")
        self.assertEqual(z["recommended_tier"], "native")

        pdf = plan_open_anything("quarterly_report.pdf", runtimes={"evince": True})
        self.assertEqual(pdf["category"], "document")
        self.assertEqual(pdf["native_route"]["handler"], "evince")

        mp4 = plan_open_anything("demo_clip.mp4", runtimes={"vlc": True})
        self.assertEqual(mp4["category"], "media")
        self.assertEqual(mp4["native_route"]["handler"], "vlc")

        unk = plan_open_anything("mystery_file.xyz123")
        self.assertTrue(unk["ok"])
        self.assertEqual(unk["category"], "unknown")
        self.assertEqual(unk["recommended_tier"], "manual")
        self.assertTrue(unk["manual_option"])

        sup = list_supported_formats()
        self.assertTrue(sup["ok"])
        self.assertGreaterEqual(len(sup["categories"]), 7)
        self.assertGreaterEqual(sup["native_equivalents_count"], 20)

    def test_secret_paths_hard_blocked_with_zero_read(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            docs = root / "Documents"
            ssh = root / ".ssh"
            docs.mkdir()
            ssh.mkdir()
            pw = docs / "passwords.txt"
            pw.write_text("TOP_SECRET_SHOULD_NEVER_BE_READ", encoding="utf-8")
            key = ssh / "id_rsa"
            key.write_text("-----BEGIN OPENSSH PRIVATE KEY-----", encoding="utf-8")
            envf = root / ".env"
            envf.write_text("API_KEY=supersecret", encoding="utf-8")

            for secret_target in (str(pw), str(key), str(envf), "~/Documents/passwords.txt", "~/.ssh/id_rsa"):
                res = plan_open_anything(secret_target)
                self.assertFalse(res["ok"], f"Expected secret block for {secret_target}")
                self.assertTrue(res["blocked"], f"Expected blocked=True for {secret_target}")
                self.assertEqual(res["error"], "secret_path_blocked")
                self.assertEqual(res.get("bytes_read"), 0)

    def test_web_api_auth_and_secret_block(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "sios_home"
            home = Path(td) / "user_home"
            base.mkdir()
            home.mkdir()
            srv = BreathShellServer(base_dir=base, user_root=home)
            host, port = srv.start()
            try:
                # Unauthenticated requests must be rejected (401/403)
                st_unauth_get, _ = _http_req(host, port, "GET", "/api/open-anything/supported", with_auth=False)
                self.assertIn(st_unauth_get, (401, 403))

                st_unauth_post, _ = _http_req(
                    host, port, "POST", "/api/open-anything/plan", body={"target": "setup.exe"}, with_auth=False
                )
                self.assertIn(st_unauth_post, (401, 403))

                # Authenticated GET supported
                st_sup, sup = _http_req(host, port, "GET", "/api/open-anything/supported", with_auth=True)
                self.assertEqual(st_sup, 200)
                self.assertTrue(sup.get("ok"))

                # Authenticated POST secret path -> 403
                st_sec, sec = _http_req(
                    host,
                    port,
                    "POST",
                    "/api/open-anything/plan",
                    body={"target": "~/Documents/passwords.txt"},
                    with_auth=True,
                )
                self.assertEqual(st_sec, 403)
                self.assertTrue(sec.get("blocked"))

                # Authenticated POST normal plan -> 200
                st_ok, ok_data = _http_req(
                    host,
                    port,
                    "POST",
                    "/api/open-anything/plan",
                    body={"target": "vlc-setup.exe"},
                    with_auth=True,
                )
                self.assertEqual(st_ok, 200)
                self.assertTrue(ok_data.get("ok"))
                self.assertEqual(ok_data.get("recommended_tier"), "native")
            finally:
                srv.stop()

    def test_cli_open_any_and_fast_import(self) -> None:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(SRC)
        proc = subprocess.run(
            [sys.executable, "-m", "sios.cli", "open-any", "setup.exe", "--json"],
            capture_output=True,
            text=True,
            env=env,
            timeout=15,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertTrue(data.get("ok"))
        self.assertEqual(data.get("category"), "windows_executable")

        # Measure import sios.cli median <= 45 ms
        samples: list[float] = []
        for _ in range(5):
            t0 = time.perf_counter()
            subprocess.run(
                [sys.executable, "-c", "import sios.cli"],
                env=env,
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15,
            )
            samples.append((time.perf_counter() - t0) * 1000.0)
        med = statistics.median(samples)
        self.assertLessEqual(med, 45.0, f"import sios.cli median {med:.2f} ms exceeded 45 ms ({samples})")

    def test_nlu_chat_router_orchestrator_and_palette(self) -> None:
        for phrase in (
            "open setup.exe",
            "how do I run this dmg file",
            "open my AppImage",
            "open anything",
        ):
            cap_id, score = classify_semantic_intent(phrase)
            self.assertEqual(cap_id, "open_anything", f"Phrase {phrase!r} got {cap_id} ({score})")

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            r1 = route_chat_message("open setup.exe", base_dir=base)
            self.assertTrue(r1.handled)
            self.assertEqual(r1.intent, "open_anything")
            self.assertEqual(r1.suggested_tab, "apps")

            r2 = route_chat_message("how do I run this dmg file", base_dir=base)
            self.assertTrue(r2.handled)
            self.assertEqual(r2.intent, "open_anything")

            # Legacy fall-through contract preserved
            r_legacy = route_chat_message("open VLC.dmg", base_dir=base)
            self.assertFalse(r_legacy.handled)

            orch = run_orchestrated_request("open my AppImage", execute_readonly=True, sios_home=base)
            self.assertTrue(orch.get("ok"))
            self.assertEqual(orch["steps"][0]["capability"], "open_anything")

            pal = search_palette("open any file exe dmg", sios_home=base)
            titles = [str(it.get("title") or "") for it in (pal.get("items") or [])]
            self.assertTrue(
                any("Open any file (.exe, .dmg, .AppImage)" in t for t in titles[:3]),
                f"Expected Open any file item in top 3 palette hits, got {titles[:5]}",
            )

    def test_code_hygiene_ast_and_protected_manifest(self) -> None:
        repo = Path(__file__).resolve().parents[1]
        mod_path = repo / "src" / "sios" / "core" / "open_anything_concierge.py"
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

    def test_headless_chrome_lazy_open_anything_card(self) -> None:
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
                        + ";window.__pageErrs=[];window.addEventListener('error',e=>window.__pageErrs.push(String(e.message||e)));window.addEventListener('unhandledrejection',e=>window.__pageErrs.push(String(e.reason||e)));"
                    },
                )
                cdp.call(
                    "Emulation.setDeviceMetricsOverride",
                    {"width": 1280, "height": 800, "deviceScaleFactor": 1, "mobile": False},
                )
                cdp.call("Page.navigate", {"url": srv.launch_url()})
                cdp.eval_js(
                    _wait_js(
                        'document.readyState === "complete" && Boolean(window.__siosControlCenter) && Boolean(document.getElementById("cc-open-anything-card"))'
                    )
                )

                init_state = cdp.eval_js(
                    """(() => ({
                      tabCount: document.querySelectorAll(".cc-tab").length,
                      cardPresent: Boolean(document.getElementById("cc-open-anything-card")),
                      btnText: (document.getElementById("cc-open-anything-btn")?.textContent || "").trim(),
                      eagerOpenAny: (window.__ccFetchLog || []).filter(u => u.includes("/api/open-anything/")),
                      errs: window.__pageErrs || [],
                    }))()"""
                )
                self.assertEqual(init_state["tabCount"], 12)
                self.assertTrue(init_state["cardPresent"])
                self.assertEqual(init_state["btnText"], "Plan how to open")
                self.assertEqual(init_state["eagerOpenAny"], [])
                self.assertEqual(init_state["errs"], [])

                # Open Control Center -> Local Apps, enter vlc-setup.exe and click Plan how to open
                cdp.eval_js(
                    """(() => {
                      window.__siosControlCenter.open();
                      window.__siosControlCenter.setTab("apps");
                      document.getElementById("cc-open-anything-input").value = "vlc-setup.exe";
                      document.getElementById("cc-open-anything-btn").click();
                    })()"""
                )
                cdp.eval_js(
                    _wait_js(
                        'document.querySelectorAll("#cc-open-anything-result .cc-list-card").length >= 3'
                    )
                )
                after = cdp.eval_js(
                    """(() => ({
                      tier: (document.getElementById("cc-open-anything-tier")?.textContent || "").trim(),
                      cardCount: document.querySelectorAll("#cc-open-anything-result .cc-list-card").length,
                      fetched: (window.__ccFetchLog || []).filter(u => u.includes("/api/open-anything/plan")).length,
                      errs: window.__pageErrs || [],
                    }))()"""
                )
                self.assertEqual(after["tier"], "Native Linux")
                self.assertGreaterEqual(after["cardCount"], 3)
                self.assertGreaterEqual(after["fetched"], 1)
                self.assertEqual(after["errs"], [])
            finally:
                _stop_chrome(proc)
                srv.stop()


if __name__ == "__main__":
    unittest.main()
