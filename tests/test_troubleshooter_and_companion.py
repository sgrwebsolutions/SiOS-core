"""Unit, HTTP, CLI, and headless Chrome tests for Upgrade 30 (ADR 0104):
Plain-English "Fix It For Me" Troubleshooter & Manual-Mode Help Companion.
"""

from __future__ import annotations

import ast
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

from sios.core.chat_router import route_chat_message
from sios.core.help_companion import (
    accept_offer,
    check_offer,
    clear_signals,
    dismiss_offer,
    record_signal,
    sanitize_topic,
    set_enabled,
)
from sios.core.troubleshooter import (
    FixConfirmTokenStore,
    apply_fix,
    classify_issue,
    diagnose,
)
from sios.ui.perf_recovery_api import verify_protected_core
from sios.ui.web_shell import BreathShellServer


def _make_fake_home(root: Path) -> tuple[Path, Path]:
    home = root / "home_alex"
    for folder in ("Documents", "Downloads", "Pictures", "Music", "Videos", "Desktop"):
        (home / folder).mkdir(parents=True, exist_ok=True)
    base = home / ".sios"
    base.mkdir(parents=True, exist_ok=True)
    return home, base


def _http_json(
    url: str,
    *,
    token: str,
    method: str = "GET",
    payload: dict | None = None,
) -> tuple[int, dict]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"X-SiOS-Token": token}
    if data is not None:
        headers["Content-Type"] = "application/json"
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


class TestTroubleshooterAndCompanion(unittest.TestCase):
    def test_01_diagnose_all_five_categories_and_general(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home, base = _make_fake_home(Path(td))
            cache_dir = home / ".cache" / "thumbnails"
            cache_dir.mkdir(parents=True, exist_ok=True)
            (cache_dir / "thumb_demo.tmp").write_bytes(b"x" * 2048)

            cases = [
                ("my wifi isn't working", "network"),
                ("no sound from speakers", "audio"),
                ("my pc is slow and loud fan", "performance"),
                ("disk is full", "storage"),
                ("ProjectAlpha.dmg won't open", "app_compat"),
                ("check what's wrong", "general"),
            ]
            store = FixConfirmTokenStore()
            for query, expected_cat in cases:
                self.assertEqual(classify_issue(query), expected_cat)
                diag = diagnose(query, base_dir=base, home_dir=home, token_store=store)
                self.assertTrue(diag["ok"])
                self.assertEqual(diag["category"], expected_cat)
                self.assertTrue(diag["issue_id"].startswith("issue-"))
                self.assertIsInstance(diag["headline"], str)
                self.assertGreater(len(diag["headline"]), 10)
                self.assertIsInstance(diag["findings"], dict)
                self.assertIsInstance(diag["suggested_fixes"], list)
                for fx in diag["suggested_fixes"]:
                    self.assertIn("action_id", fx)
                    self.assertIn("label", fx)
                    self.assertIn("plain_description", fx)
                    self.assertIn("reversible", fx)
                    self.assertIn("needs_confirm", fx)
                    if fx["needs_confirm"]:
                        self.assertTrue(fx.get("confirm_token"))

    def test_02_confirm_token_enforcement_and_safe_fixes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home, base = _make_fake_home(Path(td))
            store = FixConfirmTokenStore()
            diag = diagnose("my pc is slow", base_dir=base, home_dir=home, token_store=store)
            fx = diag["suggested_fixes"][0]
            self.assertEqual(fx["action_id"], "set_tune_profile")
            tok = fx["confirm_token"]

            # Reject missing token
            r_missing = apply_fix(
                "set_tune_profile",
                confirm_token="",
                params=fx["params"],
                base_dir=base,
                home_dir=home,
                token_store=store,
            )
            self.assertFalse(r_missing["ok"])
            self.assertTrue(r_missing.get("requires_confirmation"))

            # Reject wrong token
            r_wrong = apply_fix(
                "set_tune_profile",
                confirm_token="not-a-valid-token",
                params=fx["params"],
                base_dir=base,
                home_dir=home,
                token_store=store,
            )
            self.assertFalse(r_wrong["ok"])

            # Reject tampered params
            r_tamper = apply_fix(
                "set_tune_profile",
                confirm_token=tok,
                params={"profile": "full"},
                base_dir=base,
                home_dir=home,
                token_store=store,
            )
            self.assertFalse(r_tamper["ok"])

            # Reject non-allowlisted action
            r_blocked = apply_fix(
                "run_arbitrary_shell",
                confirm_token=tok,
                params={},
                base_dir=base,
                home_dir=home,
                token_store=store,
            )
            self.assertFalse(r_blocked["ok"])
            self.assertTrue(r_blocked.get("blocked"))

            # Valid token succeeds once
            r_ok = apply_fix(
                "set_tune_profile",
                confirm_token=tok,
                params=fx["params"],
                base_dir=base,
                home_dir=home,
                token_store=store,
            )
            self.assertTrue(r_ok["ok"], r_ok)
            self.assertTrue(r_ok["reversible"])

            # Reusing the same token fails
            r_reuse = apply_fix(
                "set_tune_profile",
                confirm_token=tok,
                params=fx["params"],
                base_dir=base,
                home_dir=home,
                token_store=store,
            )
            self.assertFalse(r_reuse["ok"])
            self.assertTrue(r_reuse.get("requires_confirmation"))

    def test_03_help_companion_flow_privacy_and_autonomy(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home, base = _make_fake_home(Path(td))
            store = FixConfirmTokenStore()

            # Privacy sanitization
            self.assertEqual(sanitize_topic("api_key=sk-secret123456"), "[redacted]")
            self.assertEqual(sanitize_topic("/home/alex/Downloads/ProjectAlpha.dmg"), "ProjectAlpha.dmg")

            # Single open_failed does not trigger yet
            r1 = record_signal("open_failed", "/home/alex/Downloads/ProjectAlpha.dmg", base_dir=base, token_store=store)
            self.assertTrue(r1["ok"])
            self.assertFalse(r1["has_offer"])

            # Second related open_failed triggers gentle two-step offer
            r2 = record_signal("open_failed", "ProjectAlpha.dmg", base_dir=base, token_store=store)
            self.assertTrue(r2["ok"])
            self.assertTrue(r2["has_offer"])
            offer = r2["offer"]
            self.assertEqual(offer["step1_prompt"], "Do you want some help?")
            self.assertIn("is that what you wanted to do?", offer["step2_confirm"])
            self.assertEqual(offer["engine"], "compat_runner")
            self.assertTrue(offer.get("confirm_token"))

            # Accepting without valid token fails
            bad_acc = accept_offer(offer["offer_id"], confirm_token="wrong", base_dir=base, home_dir=home, token_store=store)
            self.assertFalse(bad_acc["ok"])
            self.assertTrue(bad_acc.get("requires_confirmation"))

            # Accepting with valid token hands off cleanly and clears offer
            ok_acc = accept_offer(
                offer["offer_id"],
                confirm_token=offer["confirm_token"],
                base_dir=base,
                home_dir=home,
                token_store=store,
            )
            self.assertTrue(ok_acc["ok"], ok_acc)
            self.assertEqual(ok_acc["engine"], "compat_runner")
            self.assertFalse(check_offer(base_dir=base, token_store=store)["has_offer"])

            # Explicit user_stuck triggers immediately, then dismiss suppresses it
            r_stuck = record_signal("user_stuck", "no sound", base_dir=base, token_store=store)
            self.assertTrue(r_stuck["has_offer"])
            oid = r_stuck["offer"]["offer_id"]
            self.assertTrue(dismiss_offer(oid, base_dir=base)["ok"])
            self.assertFalse(check_offer(base_dir=base, token_store=store)["has_offer"])

            # Pause/mute companion suppresses offers
            set_enabled(False, base_dir=base)
            r_muted = record_signal("user_stuck", "wifi down", base_dir=base, token_store=store)
            self.assertFalse(r_muted["has_offer"])
            set_enabled(True, base_dir=base)
            self.assertTrue(check_offer(base_dir=base, token_store=store)["has_offer"])
            self.assertTrue(clear_signals(base_dir=base)["ok"])
            self.assertEqual(check_offer(base_dir=base, token_store=store)["signal_count"], 0)

    def test_04_http_api_auth_and_confirm_tokens(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home, base = _make_fake_home(Path(td))
            prev_home = os.environ.get("HOME")
            os.environ["HOME"] = str(home)
            try:
                srv = BreathShellServer(base_dir=base)
                host, port = srv.start()
                tok = srv.session_token
                try:
                    base_url = f"http://{host}:{port}"

                    # Diagnose returns confirm_token
                    code, diag = _http_json(
                        f"{base_url}/api/troubleshoot/diagnose",
                        token=tok,
                        method="POST",
                        payload={"query": "my pc is slow"},
                    )
                    self.assertEqual(code, 200)
                    fx = diag["suggested_fixes"][0]
                    self.assertTrue(fx.get("confirm_token"))

                    # Apply without confirm_token -> 403
                    code_no, _ = _http_json(
                        f"{base_url}/api/troubleshoot/apply",
                        token=tok,
                        method="POST",
                        payload={"action_id": fx["action_id"], "params": fx["params"]},
                    )
                    self.assertEqual(code_no, 403)

                    # Apply with valid token -> 200
                    code_ok, res_ok = _http_json(
                        f"{base_url}/api/troubleshoot/apply",
                        token=tok,
                        method="POST",
                        payload={
                            "action_id": fx["action_id"],
                            "confirm_token": fx["confirm_token"],
                            "params": fx["params"],
                        },
                    )
                    self.assertEqual(code_ok, 200, res_ok)
                    self.assertTrue(res_ok["ok"])

                    # Reuse token -> 403
                    code_reuse, _ = _http_json(
                        f"{base_url}/api/troubleshoot/apply",
                        token=tok,
                        method="POST",
                        payload={
                            "action_id": fx["action_id"],
                            "confirm_token": fx["confirm_token"],
                            "params": fx["params"],
                        },
                    )
                    self.assertEqual(code_reuse, 403)

                    # Companion endpoints
                    c_stat, d_stat = _http_json(f"{base_url}/api/companion/status", token=tok)
                    self.assertEqual(c_stat, 200)
                    self.assertFalse(d_stat["has_offer"])

                    c_sig, d_sig = _http_json(
                        f"{base_url}/api/companion/signal",
                        token=tok,
                        method="POST",
                        payload={"event_type": "user_stuck", "topic": "my wifi"},
                    )
                    self.assertEqual(c_sig, 200)
                    self.assertTrue(d_sig["has_offer"])
                    oid = d_sig["offer"]["offer_id"]
                    ctok = d_sig["offer"]["confirm_token"]

                    c_acc, d_acc = _http_json(
                        f"{base_url}/api/companion/respond",
                        token=tok,
                        method="POST",
                        payload={"action": "accept", "offer_id": oid, "confirm_token": ctok},
                    )
                    self.assertEqual(c_acc, 200, d_acc)
                    self.assertEqual(d_acc["engine"], "troubleshooter")
                finally:
                    srv.stop()
            finally:
                if prev_home is not None:
                    os.environ["HOME"] = prev_home

    def test_05_cli_chat_intents_import_speed_and_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home, base = _make_fake_home(Path(td))
            env = dict(os.environ)
            env["HOME"] = str(home)
            env["SIOS_HOME"] = str(base)
            env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")

            # CLI sios fix --scan --json
            p = subprocess.run(
                [sys.executable, "-m", "sios.cli", "fix", "--scan", "--json"],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(p.returncode, 0, p.stderr)
            parsed = json.loads(p.stdout)
            self.assertTrue(parsed["ok"])
            self.assertEqual(parsed["category"], "general")

            # CLI import time <= 80 ms
            t_proc = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    "import time; t0=time.perf_counter(); import sios.cli; print((time.perf_counter()-t0)*1000.0)",
                ],
                capture_output=True,
                text=True,
                env=env,
                check=True,
            )
            import_ms = float(t_proc.stdout.strip())
            self.assertLessEqual(import_ms, 80.0, f"CLI import took {import_ms:.2f} ms (> 80 ms)")

            # Chat intents + no regression on existing intents
            prev_home = os.environ.get("HOME")
            os.environ["HOME"] = str(home)
            try:
                for phrase in ("my wifi isn't working", "no sound", "my pc is slow", "fix my pc"):
                    r = route_chat_message(phrase, base_dir=base)
                    self.assertIsNotNone(r, phrase)
                    self.assertEqual(r.intent, "troubleshoot_diagnose")
                    self.assertFalse(r.data.get("mutated"))

                r_stuck = route_chat_message("I'm stuck, help me with what I was doing", base_dir=base)
                self.assertIsNotNone(r_stuck)
                self.assertEqual(r_stuck.intent, "help_companion_offer")
                self.assertIn("Do you want some help?", r_stuck.reply)

                r_disk = route_chat_message("why is my disk full", base_dir=base)
                self.assertIsNotNone(r_disk)
                self.assertEqual(r_disk.intent, "storage_cleanup_scan")
            finally:
                if prev_home is not None:
                    os.environ["HOME"] = prev_home

        # Protected core manifest integrity
        ver = verify_protected_core()
        self.assertTrue(ver["healthy"], ver)
        self.assertEqual(ver.get("mismatches") or [], [])

        # Static checks: Python 3.10 AST compatibility, no sudo, functions <= 250 lines
        repo = Path(__file__).resolve().parents[1]
        for rel in (
            "src/sios/core/troubleshooter.py",
            "src/sios/core/help_companion.py",
            "src/sios/ui/troubleshoot_companion_api.py",
        ):
            src = (repo / rel).read_text(encoding="utf-8")
            self.assertNotIn("sudo ", src.lower(), f"sudo found in {rel}")
            tree = ast.parse(src, filename=rel, feature_version=(3, 10))
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    length = (node.end_lineno or node.lineno) - node.lineno + 1
                    self.assertLessEqual(length, 250, f"{rel}:{node.name} is {length} lines")

    def test_06_headless_chrome_lazy_card_xss_safe_and_hybrid_companion(self) -> None:
        from tests.test_hybrid_mode_and_live_setup import _FETCH_LOG, _OVERFLOW, _find_chrome, _open_cdp_session, _wait_js

        chrome = _find_chrome()
        if not chrome:
            self.skipTest("Chrome/Chromium binary not available")

        with tempfile.TemporaryDirectory() as td:
            home, base = _make_fake_home(Path(td))
            prev_home = os.environ.get("HOME")
            os.environ["HOME"] = str(home)
            try:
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

                    # 0 eager /api/troubleshoot/ or /api/companion/ fetches on initial load; 12 tabs unchanged
                    init = cdp.eval_js(
                        '(() => ({fetches: (window.__ccFetchLog || []).slice(), '
                        'tabs: document.querySelectorAll(".cc-tab").length, ' + _OVERFLOW + "}))()"
                    )
                    eager = [
                        u for u in init["fetches"]
                        if "/api/troubleshoot/" in u or "/api/companion/" in u
                    ]
                    self.assertEqual(eager, [], f"eager troubleshoot/companion fetches: {eager}")
                    self.assertEqual(init["tabs"], 12)

                    # Open Health & Activity tab -> lazy-loads companion status
                    cdp.eval_js('window.__siosControlCenter.openTab("health")')
                    comp_txt = cdp.eval_js(
                        _wait_js(
                            'document.getElementById("cc-companion-offer") && '
                            'document.getElementById("cc-companion-offer").textContent.includes("No active help offers")',
                            'document.getElementById("cc-companion-offer").textContent',
                        )
                    )
                    self.assertIn("No active help offers", comp_txt)

                    # Submit XSS-like query to Diagnose -> DOM-safe textContent rendering
                    xss_q = json.dumps("<img src=x onerror=window.__xss=1> my pc is slow")
                    cdp.eval_js(
                        f'(() => {{ document.getElementById("cc-fix-query").value = {xss_q}; '
                        f'document.getElementById("cc-fix-form").requestSubmit(); }})()'
                    )
                    fix_txt = cdp.eval_js(
                        _wait_js(
                            'document.getElementById("cc-fix-result") && '
                            'document.getElementById("cc-fix-result").textContent.includes("Category: performance")',
                            'document.getElementById("cc-fix-result").textContent',
                        )
                    )
                    self.assertIn("Category: performance", fix_txt)
                    self.assertIsNone(cdp.eval_js("window.__xss || null"))

                    # Click first safe fix button -> applies cleanly
                    cdp.eval_js('document.querySelector("#cc-fix-result [data-fix-action]").click()')
                    status_txt = cdp.eval_js(
                        _wait_js(
                            'document.getElementById("cc-fix-status") && '
                            '!document.getElementById("cc-fix-status").hidden && '
                            'document.getElementById("cc-fix-status").textContent.length > 0',
                            'document.getElementById("cc-fix-status").textContent',
                        )
                    )
                    self.assertIn("Switched hardware tuning profile", status_txt)

                    # Close drawer and test Hybrid "Need help?" button
                    cdp.eval_js('window.__siosControlCenter.close(); document.getElementById("btn-hybrid-need-help").click();')
                    banner_txt = cdp.eval_js(
                        _wait_js(
                            'document.getElementById("companion-offer-banner") && '
                            '!document.getElementById("companion-offer-banner").hidden && '
                            'document.getElementById("companion-offer-banner").textContent.includes("Do you want some help?")',
                            'document.getElementById("companion-offer-banner").textContent',
                        )
                    )
                    self.assertIn("Do you want some help?", banner_txt)

                    self.assertEqual(cdp.console_errors, [])
                    self.assertEqual(cdp.page_errors, [])
                finally:
                    cdp.close()
                    proc.terminate()
                    proc.wait(timeout=5)
                    srv.stop()
            finally:
                if prev_home is not None:
                    os.environ["HOME"] = prev_home


if __name__ == "__main__":
    unittest.main()
