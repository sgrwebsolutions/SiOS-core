"""Tests for Upgrade 41: Focus & Distraction Shield + Instant Everyday File Converter (ADR 0115)."""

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
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

from sios.core.chat_router import route_chat_message
from sios.core.file_converter import (
    execute_conversion,
    list_supported_conversions,
    preview_conversion,
    undo_conversion,
)
from sios.core.focus_shield import (
    get_focus_status,
    start_focus_session,
    stop_focus_session,
)
from sios.core.human_settings import apply_human_setting, get_human_settings
from sios.ui.perf_recovery_api import verify_protected_core
from sios.ui.web_shell import BreathShellServer


def _wait_js(cond: str, value: str, timeout_ms: int = 8000) -> str:
    return (
        "new Promise((resolve) => {"
        "const t0 = Date.now();"
        "(function tick() {"
        f"  try {{ if ({cond}) return resolve({value}); }} catch (_e) {{}}"
        f"  if (Date.now() - t0 > {timeout_ms}) return resolve(null);"
        "  setTimeout(tick, 40);"
        "})();"
        "})"
    )


def _http_json(
    url: str,
    *,
    method: str = "GET",
    token: str | None = None,
    body: dict | None = None,
) -> tuple[int, dict]:
    headers = {"Accept": "application/json"}
    if token is not None:
        headers["X-SiOS-Token"] = token
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8", errors="replace")
        try:
            payload = json.loads(raw)
        except Exception:
            payload = {"raw": raw}
        return err.code, payload


class TestFocusShield(unittest.TestCase):
    def test_start_status_stop_restore_and_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "sios_home"
            base.mkdir()

            # Establish known baseline settings
            apply_human_setting(key="quiet_mode", value=False, base_dir=base)
            apply_human_setting(key="interface_mode", value="hybrid", base_dir=base)
            apply_human_setting(key="power_profile", value="eco", base_dir=base)

            t0 = 1_750_000_000.0
            started = start_focus_session(
                minutes=30,
                label="Writing Draft",
                preset="deep",
                sios_home=base,
                now=t0,
            )
            self.assertTrue(started["ok"])
            self.assertTrue(started["active"])
            self.assertEqual(started["remaining_seconds"], 1800)
            self.assertEqual(started["preset"], "deep")
            self.assertTrue(started["quiet_mode"])

            # Verify preset was applied
            during = get_human_settings(base_dir=base)["settings"]
            self.assertTrue(during["quiet_mode"])
            self.assertEqual(during["interface_mode"], "talk")
            self.assertEqual(during["power_profile"], "balanced")

            # Verify 0o600 permissions on focus_state.json
            state_file = base / "focus_state.json"
            self.assertTrue(state_file.exists())
            self.assertEqual(stat.S_IMODE(state_file.stat().st_mode), 0o600)

            # Check status mid-session
            mid = get_focus_status(sios_home=base, now=t0 + 600)
            self.assertTrue(mid["active"])
            self.assertEqual(mid["remaining_seconds"], 1200)

            # Stop and verify exact restoration
            stopped = stop_focus_session(reason="user_ended", sios_home=base, now=t0 + 900)
            self.assertTrue(stopped["ok"])
            self.assertTrue(stopped["stopped"])
            self.assertFalse(stopped["active"])

            after = get_human_settings(base_dir=base)["settings"]
            self.assertFalse(after["quiet_mode"])
            self.assertEqual(after["interface_mode"], "hybrid")
            self.assertEqual(after["power_profile"], "eco")

            # Verify 0o600 permissions on focus_history.json
            hist_file = base / "focus_history.json"
            self.assertTrue(hist_file.exists())
            self.assertEqual(stat.S_IMODE(hist_file.stat().st_mode), 0o600)
            self.assertEqual(len(stopped["history"]), 1)
            self.assertEqual(stopped["history"][0]["label"], "Writing Draft")

    def test_timer_clamping_and_auto_expiry_restoration(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "sios_home"
            base.mkdir()
            apply_human_setting(key="quiet_mode", value=False, base_dir=base)
            apply_human_setting(key="warm_screen", value=False, base_dir=base)

            t0 = 1_750_000_000.0
            low = start_focus_session(minutes=1, label="Quick", preset="reading", sios_home=base, now=t0)
            self.assertTrue(low["ok"])
            self.assertTrue(low["clamped"])
            self.assertEqual(low["session"]["minutes"], 5)

            high = start_focus_session(minutes=999, label="Long", preset="reading", sios_home=base, now=t0)
            self.assertTrue(high["ok"])
            self.assertTrue(high["clamped"])
            self.assertEqual(high["session"]["minutes"], 240)

            # Auto-expire after 240 minutes
            expired = get_focus_status(sios_home=base, now=t0 + 240 * 60 + 5)
            self.assertFalse(expired["active"])
            self.assertTrue(expired["auto_expired"])
            after = get_human_settings(base_dir=base)["settings"]
            self.assertFalse(after["quiet_mode"])
            self.assertFalse(after["warm_screen"])
            self.assertEqual(expired["history"][0]["reason"], "timer_expired")


class TestEverydayFileConverter(unittest.TestCase):
    def test_allowlist_security_refusals(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            base = root / "sios_home"
            docs = home / "Documents"
            ssh_dir = home / ".ssh"
            docs.mkdir(parents=True)
            ssh_dir.mkdir(parents=True)
            base.mkdir(parents=True)

            # 1. Refuses /etc/passwd
            r_etc = preview_conversion("/etc/passwd", "txt", base_dir=base, home_dir=home)
            self.assertFalse(r_etc["ok"])
            self.assertTrue(r_etc.get("refused"))

            # 2. Refuses .ssh secret file
            key_file = ssh_dir / "id_rsa"
            key_file.write_text("SECRET", encoding="utf-8")
            r_ssh = preview_conversion(str(key_file), "txt", base_dir=base, home_dir=home)
            self.assertFalse(r_ssh["ok"])

            # 3. Refuses path traversal from Documents to .ssh
            r_trav = preview_conversion(str(docs / ".." / ".ssh" / "id_rsa"), "txt", base_dir=base, home_dir=home)
            self.assertFalse(r_trav["ok"])

            # 4. Refuses hidden .env inside Documents
            env_file = docs / ".env"
            env_file.write_text("TOKEN=123", encoding="utf-8")
            r_env = preview_conversion(str(env_file), "txt", base_dir=base, home_dir=home)
            self.assertFalse(r_env["ok"])

            # 5. Refuses symlink inside Documents pointing outside
            outside = root / "outside.md"
            outside.write_text("# Outside", encoding="utf-8")
            link = docs / "sneaky.md"
            link.symlink_to(outside)
            r_sym = preview_conversion(str(link), "txt", base_dir=base, home_dir=home)
            self.assertFalse(r_sym["ok"])

            # 6. Allows SIOS_HOME regular file
            in_base = base / "notes.md"
            in_base.write_text("# ProjectAlpha", encoding="utf-8")
            r_base = preview_conversion(str(in_base), "txt", base_dir=base, home_dir=home)
            self.assertTrue(r_base["ok"])

    def test_md_html_xss_escape_and_html_to_txt(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            base = root / "sios_home"
            docs = home / "Documents"
            docs.mkdir(parents=True)
            base.mkdir(parents=True)

            md_file = docs / "note.md"
            md_file.write_text(
                "# ProjectAlpha\n\nHello <script>alert(1)</script> and <img src=x onerror=alert(2)>\n\n- **Bold** item\n",
                encoding="utf-8",
            )
            prev = preview_conversion(str(md_file), "html", base_dir=base, home_dir=home)
            self.assertTrue(prev["ok"])
            tok = prev["confirm_token"]

            res = execute_conversion(tok, base_dir=base, home_dir=home)
            self.assertTrue(res["ok"])
            html_out = Path(res["output_path"]).read_text(encoding="utf-8")
            self.assertNotIn("<script>alert(1)</script>", html_out)
            self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html_out)
            self.assertNotIn("<img src=x", html_out)
            self.assertNotIn("http://", html_out)
            self.assertNotIn("https://", html_out)

            # Single-use confirm_token cannot be reused
            reuse = execute_conversion(tok, base_dir=base, home_dir=home)
            self.assertFalse(reuse["ok"])

            # Convert that HTML back to clean text (also verifying script/style stripping)
            raw_html = docs / "page.html"
            raw_html.write_text(
                "<html><head><style>body{color:red}</style><script>evil()</script></head>"
                "<body><h1>Hello Alex</h1><p>Clean &amp; safe text.</p></body></html>",
                encoding="utf-8",
            )
            p2 = preview_conversion(str(raw_html), "txt", base_dir=base, home_dir=home)
            self.assertTrue(p2["ok"])
            r2 = execute_conversion(p2["confirm_token"], base_dir=base, home_dir=home)
            self.assertTrue(r2["ok"])
            txt_out = Path(r2["output_path"]).read_text(encoding="utf-8")
            self.assertIn("Hello Alex", txt_out)
            self.assertIn("Clean & safe text.", txt_out)
            self.assertNotIn("evil()", txt_out)
            self.assertNotIn("color:red", txt_out)

    def test_csv_json_roundtrip_collision_safety_and_undo(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            base = root / "sios_home"
            docs = home / "Documents"
            docs.mkdir(parents=True)
            base.mkdir(parents=True)

            csv_file = docs / "team.csv"
            csv_file.write_text("name,role\nAlex,Lead\nSam,Designer\n", encoding="utf-8")

            # CSV -> JSON
            p1 = preview_conversion(str(csv_file), "json", base_dir=base, home_dir=home)
            self.assertTrue(p1["ok"])
            r1 = execute_conversion(p1["confirm_token"], base_dir=base, home_dir=home)
            self.assertTrue(r1["ok"])
            out1 = Path(r1["output_path"])
            self.assertTrue(out1.exists())
            parsed = json.loads(out1.read_text(encoding="utf-8"))
            self.assertEqual(parsed[0]["name"], "Alex")

            # Collision safety: running again does NOT overwrite out1
            p2 = preview_conversion(str(csv_file), "json", base_dir=base, home_dir=home)
            self.assertTrue(p2["ok"])
            self.assertNotEqual(p2["output_path"], str(out1))
            r2 = execute_conversion(p2["confirm_token"], base_dir=base, home_dir=home)
            self.assertTrue(r2["ok"])
            out2 = Path(r2["output_path"])
            self.assertTrue(out1.exists())
            self.assertTrue(out2.exists())

            # JSON -> CSV
            p3 = preview_conversion(str(out1), "csv", base_dir=base, home_dir=home)
            self.assertTrue(p3["ok"])
            self.assertNotEqual(p3["output_path"], str(csv_file))
            r3 = execute_conversion(p3["confirm_token"], base_dir=base, home_dir=home)
            self.assertTrue(r3["ok"])
            self.assertIn("Alex,Lead", Path(r3["output_path"]).read_text(encoding="utf-8"))

            # JSON -> TXT
            p4 = preview_conversion(str(out1), "txt", base_dir=base, home_dir=home)
            self.assertTrue(p4["ok"])
            r4 = execute_conversion(p4["confirm_token"], base_dir=base, home_dir=home)
            self.assertTrue(r4["ok"])
            self.assertIn("Alex", Path(r4["output_path"]).read_text(encoding="utf-8"))

            # Undo removes ONLY out2, leaves original csv_file untouched
            u = undo_conversion(r2["undo_id"], base_dir=base, home_dir=home)
            self.assertTrue(u["ok"])
            self.assertTrue(u["removed"])
            self.assertFalse(out2.exists())
            self.assertTrue(csv_file.exists())

            # History file has 0o600 permissions
            hist = base / "convert_history.json"
            self.assertEqual(stat.S_IMODE(hist.stat().st_mode), 0o600)

    def test_graceful_pillow_unavailable(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            base = root / "sios_home"
            pics = home / "Pictures"
            pics.mkdir(parents=True)
            base.mkdir(parents=True)
            img = pics / "sample.png"
            img.write_bytes(b"\x89PNG\r\n\x1a\n")

            with mock.patch("sios.core.file_converter._pillow_available", return_value=False):
                listed = list_supported_conversions()
                self.assertTrue(listed["ok"])
                self.assertFalse(listed["pillow_available"])
                prev = preview_conversion(str(img), "jpg", base_dir=base, home_dir=home)
                self.assertFalse(prev["ok"])
                self.assertIn("Pillow", prev["error"])


class TestFocusAndConverterIntegration(unittest.TestCase):
    def test_authenticated_api_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            docs = home / "Documents"
            base.mkdir()
            docs.mkdir(parents=True)
            (docs / "hello.txt").write_text("Hello from ProjectAlpha", encoding="utf-8")

            srv = BreathShellServer(base_dir=base, user_root=home)
            host, port = srv.start()
            base_url = f"http://{host}:{port}"
            token = srv.session_token
            try:
                # Unauthenticated rejected
                s_unauth, _ = _http_json(f"{base_url}/api/focus")
                self.assertEqual(s_unauth, 403)
                s_unauth2, _ = _http_json(f"{base_url}/api/convert/formats")
                self.assertEqual(s_unauth2, 403)
                s_unauth3, _ = _http_json(
                    f"{base_url}/api/focus/start", method="POST", body={"minutes": 15}
                )
                self.assertEqual(s_unauth3, 403)

                # Authenticated focus lifecycle
                s1, d1 = _http_json(f"{base_url}/api/focus", token=token)
                self.assertEqual(s1, 200)
                self.assertFalse(d1["active"])

                s2, d2 = _http_json(
                    f"{base_url}/api/focus/start",
                    method="POST",
                    token=token,
                    body={"minutes": 20, "label": "Deep Work", "preset": "quiet"},
                )
                self.assertEqual(s2, 200)
                self.assertTrue(d2["active"])

                s3, d3 = _http_json(
                    f"{base_url}/api/focus/stop",
                    method="POST",
                    token=token,
                    body={"reason": "done"},
                )
                self.assertEqual(s3, 200)
                self.assertFalse(d3["active"])
                self.assertTrue(d3["stopped"])

                # Authenticated converter lifecycle
                sf, df = _http_json(f"{base_url}/api/convert/formats", token=token)
                self.assertEqual(sf, 200)
                self.assertTrue(df["ok"])

                sp, dp = _http_json(
                    f"{base_url}/api/convert/preview",
                    method="POST",
                    token=token,
                    body={"source_path": str(docs / "hello.txt"), "target_format": "md"},
                )
                self.assertEqual(sp, 200)
                self.assertTrue(dp["ok"])

                sr, dr = _http_json(
                    f"{base_url}/api/convert/run",
                    method="POST",
                    token=token,
                    body={"confirm_token": dp["confirm_token"]},
                )
                self.assertEqual(sr, 200)
                self.assertTrue(dr["ok"])
                self.assertTrue(Path(dr["output_path"]).exists())

                su, du = _http_json(
                    f"{base_url}/api/convert/undo",
                    method="POST",
                    token=token,
                    body={"undo_id": dr["undo_id"]},
                )
                self.assertEqual(su, 200)
                self.assertTrue(du["ok"])
                self.assertFalse(Path(dr["output_path"]).exists())
            finally:
                srv.stop()

    def test_cli_subcommands_and_chat_router(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env = dict(os.environ)
            env["SIOS_HOME"] = td
            env["PYTHONPATH"] = str(REPO_ROOT / "src")

            p1 = subprocess.run(
                [sys.executable, "-m", "sios.cli", "focus", "--json"],
                capture_output=True,
                text=True,
                env=env,
                timeout=15,
            )
            self.assertEqual(p1.returncode, 0, p1.stderr)
            d1 = json.loads(p1.stdout)
            self.assertTrue(d1["ok"])
            self.assertFalse(d1["active"])

            p2 = subprocess.run(
                [sys.executable, "-m", "sios.cli", "convert", "formats", "--json"],
                capture_output=True,
                text=True,
                env=env,
                timeout=15,
            )
            self.assertEqual(p2.returncode, 0, p2.stderr)
            d2 = json.loads(p2.stdout)
            self.assertTrue(d2["ok"])
            self.assertGreaterEqual(len(d2["conversions"]), 7)

            # Chat router intents (read-only / preview)
            base = Path(td)
            r_status = route_chat_message("focus mode status", base_dir=base)
            self.assertIsNotNone(r_status)
            self.assertEqual(r_status.intent, "focus_shield_status")
            self.assertFalse(r_status.data["mutated"])

            r_left = route_chat_message("how long left in focus mode", base_dir=base)
            self.assertIsNotNone(r_left)
            self.assertEqual(r_left.intent, "focus_shield_status")

            r_help = route_chat_message("help me focus for 30 minutes", base_dir=base)
            self.assertIsNotNone(r_help)
            self.assertEqual(r_help.intent, "focus_shield_preview")
            self.assertIn("30 minutes", r_help.reply)
            self.assertFalse(r_help.data["mutated"])

            r_conv1 = route_chat_message("what file conversions can you do", base_dir=base)
            self.assertIsNotNone(r_conv1)
            self.assertEqual(r_conv1.intent, "file_converter_info")
            self.assertFalse(r_conv1.data["mutated"])

            r_conv2 = route_chat_message("convert file", base_dir=base)
            self.assertIsNotNone(r_conv2)
            self.assertEqual(r_conv2.intent, "file_converter_info")

    def test_headless_chrome_lazy_cards_and_dom_safety(self) -> None:
        from tests.test_hybrid_mode_and_live_setup import (
            _FETCH_LOG,
            _find_chrome,
            _open_cdp_session,
        )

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

                init = cdp.eval_js(
                    '(() => ({tabs: document.querySelectorAll(".cc-tab").length, fetches: (window.__ccFetchLog || []).slice()}))()'
                )
                self.assertEqual(init["tabs"], 12)
                eager = [u for u in init["fetches"] if "/api/focus" in u or "/api/convert" in u]
                self.assertEqual(eager, [], f"Unexpected eager fetches on initial load: {eager}")

                # Open Rewind & Focus tab -> triggers lazy /api/focus
                cdp.eval_js('window.__siosControlCenter.openTab("rewind")')
                focus_ok = cdp.eval_js(
                    _wait_js(
                        '(document.getElementById("cc-focus-shield-box").textContent || "").includes("Focus Shield")',
                        "true",
                    )
                )
                self.assertTrue(focus_ok)

                # Open Files tab -> triggers lazy /api/convert/formats
                cdp.eval_js('window.__siosControlCenter.openTab("files")')
                conv_ok = cdp.eval_js(
                    _wait_js(
                        '(document.getElementById("cc-convert-formats-badge").textContent || "").includes("offline")',
                        "true",
                    )
                )
                self.assertTrue(conv_ok)

                errs = cdp.eval_js("window.__pageErrs || []")
                self.assertEqual(errs, [], f"Unexpected console/page errors: {errs}")
            finally:
                try:
                    cdp.close()
                except Exception:
                    pass
                try:
                    proc.terminate()
                    proc.wait(timeout=5)
                except Exception:
                    pass
                srv.stop()

    def test_ast_python310_compat_function_length_and_manifest(self) -> None:
        targets = (
            REPO_ROOT / "src/sios/core/focus_shield.py",
            REPO_ROOT / "src/sios/core/file_converter.py",
            REPO_ROOT / "src/sios/ui/focus_convert_api.py",
        )
        for path in targets:
            src = path.read_text(encoding="utf-8")
            tree = ast.parse(src, filename=str(path), feature_version=(3, 10))
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    length = (node.end_lineno or node.lineno) - node.lineno + 1
                    self.assertLessEqual(
                        length,
                        250,
                        f"{path.name}:{node.name} is {length} lines (> 250)",
                    )

        js_src = (REPO_ROOT / "src/sios/ui/web/control_center.js").read_text(encoding="utf-8")
        marker = js_src.index("Upgrade 41: Focus & Distraction Shield")
        self.assertNotIn("innerHTML", js_src[marker:])

        report = verify_protected_core(root=REPO_ROOT)
        self.assertTrue(report["healthy"], f"Manifest unhealthy: {report}")
        self.assertEqual(report.get("mismatches", []), [])
        self.assertEqual(report.get("extras", []), [])
        self.assertEqual(report.get("missing_from_disk", []), [])


if __name__ == "__main__":
    unittest.main()
