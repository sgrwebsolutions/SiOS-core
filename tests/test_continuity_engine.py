"""Unit & headless Chrome tests for Upgrade 67: Living Continuity & 7-Day Local Adaptation (ADR 0143)."""

from __future__ import annotations

import ast
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from sios.core.chat_router import route_chat_message
from sios.core.command_palette import search_palette
from sios.core.continuity_engine import (
    MAX_RECENT_ITEMS,
    STATE_FILENAME,
    forget_item,
    forget_trait,
    get_adaptation_summary,
    get_resume_summary,
    preview_resume_item,
    record_activity,
    reset_continuity,
)
from sios.core.nlu_intent import classify_semantic_intent
from sios.core.personal_backup import ALLOWLISTED_PERSONAL_STORES
from sios.core.rewind_hub import (
    VALID_REWIND_SOURCES,
    apply_rewind_undo,
    list_rewind_timeline,
    request_rewind_undo,
)
from sios.ui.perf_recovery_api import verify_protected_core
from sios.ui.web_shell import BreathShellServer


def _wait_js(expr: str, timeout_ms: int = 8000) -> str:
    return (
        "new Promise((resolve, reject) => {"
        "const start = Date.now();"
        "const tick = () => {"
        f"  try {{ if ({expr}) return resolve(true); }} catch (e) {{}}"
        f"  if (Date.now() - start > {timeout_ms}) return reject(new Error('timeout waiting for condition'));"
        "  setTimeout(tick, 40);"
        "};"
        "tick();"
        "})"
    )


class TestContinuityEngine(unittest.TestCase):
    def test_secret_paths_are_strictly_blocked_and_never_recorded(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sios-u67-sec-") as td:
            base = Path(td) / "sios_home"
            secret_cases = [
                ("file", "My passwords", "~/Documents/passwords.txt"),
                ("file", "Project env", "/home/alex/ProjectAlpha/.env"),
                ("file", "SSH key", "/home/alex/.ssh/id_rsa"),
                ("file", "KeePass vault", "/home/alex/vault.kdbx"),
                ("file", "TLS cert", "/home/alex/certs/server.pem"),
                ("action", "Edit /home/alex/.env", ""),
            ]
            for kind, title, target in secret_cases:
                res = record_activity(kind, title, target=target, sios_home=base)
                self.assertTrue(res["ok"])
                self.assertFalse(res["recorded"], f"Secret case was recorded: {(kind, title, target)}")
                self.assertEqual(res["reason"], "secret_path_blocked")

            # State file should not even be created when everything was blocked
            self.assertFalse((base / STATE_FILENAME).exists())
            summary = get_resume_summary(sios_home=base)
            self.assertFalse(summary["has_items"])
            self.assertEqual(summary["total_items"], 0)

    def test_secret_token_scrubbing_and_0600_atomic_persistence(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sios-u67-perm-") as td:
            base = Path(td) / "sios_home"
            res = record_activity(
                "intent",
                "Check repo with ghp_1234567890abcdef123456 and password=supersecret",
                target="/home/alex/ProjectAlpha/notes.md",
                mode="hybrid",
                intent="check_notes",
                sios_home=base,
            )
            self.assertTrue(res["recorded"])
            state_file = base / STATE_FILENAME
            self.assertTrue(state_file.is_file())
            mode_bits = stat.S_IMODE(os.stat(state_file).st_mode)
            self.assertEqual(mode_bits, 0o600)

            raw_text = state_file.read_text(encoding="utf-8")
            self.assertNotIn("ghp_1234567890abcdef123456", raw_text)
            self.assertNotIn("supersecret", raw_text)
            self.assertIn("[REDACTED]", raw_text)

    def test_deduplication_newest_first_and_bounded_history(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sios-u67-bound-") as td:
            base = Path(td) / "sios_home"
            for idx in range(30):
                record_activity(
                    "file",
                    f"ProjectAlpha Doc {idx}",
                    target=f"/home/alex/ProjectAlpha/doc_{idx}.md",
                    sios_home=base,
                )
            summary = get_resume_summary(limit=25, sios_home=base)
            self.assertEqual(summary["total_items"], MAX_RECENT_ITEMS)
            self.assertEqual(summary["items"][0]["title"], "ProjectAlpha Doc 29")

            # Re-recording an existing item deduplicates and moves it to front
            first_id = summary["items"][-1]["id"]
            first_target = summary["items"][-1]["target"]
            first_title = summary["items"][-1]["title"]
            record_activity("file", first_title, target=first_target, sios_home=base)
            after = get_resume_summary(limit=25, sios_home=base)
            self.assertEqual(after["total_items"], MAX_RECENT_ITEMS)
            self.assertEqual(after["items"][0]["id"], first_id)
            self.assertEqual(after["items"][0]["visits"], 2)

    def test_7_day_adaptation_progression_and_transparent_traits(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sios-u67-7d-") as td:
            base = Path(td) / "sios_home"
            days = [
                "2026-12-01",
                "2026-12-02",
                "2026-12-03",
                "2026-12-04",
                "2026-12-05",
                "2026-12-06",
                "2026-12-07",
            ]
            for i, d in enumerate(days):
                r = record_activity(
                    "workspace",
                    f"ProjectAlpha Sprint {i + 1}",
                    mode="hybrid",
                    intent="focus_session",
                    input_style="text",
                    reply_style="brief",
                    day=d,
                    sios_home=base,
                )
                self.assertEqual(r["day_number"], i + 1)

            ad = get_adaptation_summary(sios_home=base, now_day="2026-12-07")
            self.assertEqual(ad["day_number"], 7)
            self.assertEqual(ad["phase_label"], "Week 1 complete — Tuned to your rhythm")
            self.assertEqual(ad["active_day_count"], 7)
            self.assertTrue(ad["local_only"])
            self.assertFalse(ad["cloud_telemetry"])
            trait_keys = {t["trait_key"] for t in ad["learned_traits"]}
            self.assertIn("preferred_mode", trait_keys)
            self.assertIn("input_style", trait_keys)
            self.assertIn("reply_style", trait_keys)
            self.assertIn("frequent_intent:focus_session", trait_keys)

            # Forget one trait individually
            ft = forget_trait("preferred_mode", sios_home=base)
            self.assertTrue(ft["ok"])
            ad2 = get_adaptation_summary(sios_home=base, now_day="2026-12-07")
            self.assertNotIn("preferred_mode", {t["trait_key"] for t in ad2["learned_traits"]})

    def test_preview_forget_reset_and_rewind_hub_personal_backup(self) -> None:
        self.assertIn("continuity_engine", VALID_REWIND_SOURCES)
        self.assertGreaterEqual(len(VALID_REWIND_SOURCES), 23)
        self.assertIn("continuity_state.json", ALLOWLISTED_PERSONAL_STORES)
        self.assertGreaterEqual(len(ALLOWLISTED_PERSONAL_STORES), 13)

        with tempfile.TemporaryDirectory(prefix="sios-u67-rw-") as td:
            root = Path(td)
            base = root / "sios_home"
            sample = root / "report.pdf"
            sample.write_bytes(b"%PDF-1.7\nhello")

            rec = record_activity("file", "Quarterly Report", target=str(sample), mode="talk", sios_home=base)
            item_id = rec["item"]["id"]

            prev = preview_resume_item(item_id, sios_home=base)
            self.assertTrue(prev["ok"])
            self.assertTrue(prev["preview_only"])
            self.assertTrue(prev["target_exists"])
            self.assertGreaterEqual(len(prev["steps"]), 1)

            # Forget item -> appears in Rewind Hub -> undo restores it!
            fg = forget_item(item_id, sios_home=base)
            self.assertTrue(fg["ok"])
            self.assertEqual(get_resume_summary(sios_home=base)["total_items"], 0)

            tl = list_rewind_timeline(limit=10, base_dir=base)
            entries = [e for e in tl["entries"] if e["source"] == "continuity_engine"]
            self.assertEqual(len(entries), 1)
            req = request_rewind_undo(source="continuity_engine", entry_id=entries[0]["entry_id"], base_dir=base)
            self.assertTrue(req["ok"])
            applied = apply_rewind_undo(req["confirm_token"], base_dir=base)
            self.assertTrue(applied["ok"])
            self.assertEqual(get_resume_summary(sios_home=base)["total_items"], 1)

            # Full reset wipes cleanly
            rst = reset_continuity(clear_adaptation=True, sios_home=base)
            self.assertTrue(rst["ok"])
            after_rst = get_resume_summary(sios_home=base)
            self.assertFalse(after_rst["has_items"])
            self.assertEqual(after_rst["adaptation"]["active_day_count"], 0)

    def test_nlu_chat_router_and_command_palette(self) -> None:
        resume_phrases = [
            "pick up where I left off",
            "what was I doing",
            "resume my work",
            "continue where I left off",
        ]
        for phrase in resume_phrases:
            hit = classify_semantic_intent(phrase)
            self.assertIsNotNone(hit, f"No NLU match for {phrase!r}")
            self.assertEqual(hit[0], "continuity_resume", f"Wrong NLU intent for {phrase!r}: {hit}")

        adapt_hit = classify_semantic_intent("what have you learned about me")
        self.assertIsNotNone(adapt_hit)
        self.assertEqual(adapt_hit[0], "continuity_adaptation")

        with tempfile.TemporaryDirectory(prefix="sios-u67-chat-") as td:
            base = Path(td)
            r1 = route_chat_message("continue where I left off", base_dir=base)
            self.assertTrue(r1.handled)
            self.assertEqual(r1.intent, "continuity_resume")
            self.assertEqual(r1.suggested_tab, "memory")
            r2 = route_chat_message("show my 7-day rhythm", base_dir=base)
            self.assertTrue(r2.handled)
            self.assertEqual(r2.intent, "continuity_adaptation")
            self.assertEqual(r2.suggested_tab, "memory")

            pal = search_palette("pick up where I left off", sios_home=base)
            ids = [it["id"] for it in pal.get("items") or []]
            self.assertIn("cap:continuity_resume", ids)

    def test_cli_sios_resume_json(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sios-u67-cli-") as td:
            env = dict(os.environ)
            env["SIOS_HOME"] = td
            env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
            base = Path(td)
            rec = record_activity("workspace", "Tokyo Notes", mode="hybrid", sios_home=base)
            item_id = rec["item"]["id"]

            p1 = subprocess.run(
                [sys.executable, "-m", "sios.cli", "resume", "--json"],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(p1.returncode, 0, p1.stderr)
            d1 = json.loads(p1.stdout)
            self.assertTrue(d1["ok"])
            self.assertEqual(d1["items"][0]["title"], "Tokyo Notes")

            p2 = subprocess.run(
                [sys.executable, "-m", "sios.cli", "resume", "forget", item_id, "--json"],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(p2.returncode, 0, p2.stderr)
            d2 = json.loads(p2.stdout)
            self.assertTrue(d2["forgotten"])

            p3 = subprocess.run(
                [sys.executable, "-m", "sios.cli", "resume", "forget", "--all", "--json"],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(p3.returncode, 0, p3.stderr)
            d3 = json.loads(p3.stdout)
            self.assertTrue(d3["reset"])

    def test_authenticated_web_api_endpoints(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sios-u67-api-") as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            base.mkdir()
            home.mkdir()
            rec = record_activity("workspace", "London Draft", mode="hybrid", sios_home=base)
            item_id = rec["item"]["id"]

            srv = BreathShellServer(base_dir=base, user_root=home)
            host, port = srv.start()
            try:
                url_base = f"http://{host}:{port}"
                # Unauthenticated request must be rejected (401/403)
                with self.assertRaises(HTTPError) as ctx:
                    urlopen(f"{url_base}/api/continuity/summary", timeout=5)
                self.assertIn(ctx.exception.code, (401, 403))

                headers = {
                    "X-SiOS-Token": srv.session_token,
                    "Origin": url_base,
                    "Content-Type": "application/json",
                }
                req_sum = Request(f"{url_base}/api/continuity/summary", headers=headers)
                with urlopen(req_sum, timeout=5) as resp:
                    sdata = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(sdata["ok"])
                self.assertEqual(sdata["items"][0]["id"], item_id)

                req_prev = Request(
                    f"{url_base}/api/continuity/preview",
                    data=json.dumps({"item_id": item_id}).encode("utf-8"),
                    headers=headers,
                    method="POST",
                )
                with urlopen(req_prev, timeout=5) as resp:
                    pdata = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(pdata["ok"])
                self.assertTrue(pdata["preview_only"])

                req_fg = Request(
                    f"{url_base}/api/continuity/forget",
                    data=json.dumps({"item_id": item_id}).encode("utf-8"),
                    headers=headers,
                    method="POST",
                )
                with urlopen(req_fg, timeout=5) as resp:
                    fdata = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(fdata["forgotten"])

                req_rst = Request(
                    f"{url_base}/api/continuity/reset",
                    data=json.dumps({"clear_adaptation": True}).encode("utf-8"),
                    headers=headers,
                    method="POST",
                )
                with urlopen(req_rst, timeout=5) as resp:
                    rdata = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(rdata["reset"])
            finally:
                srv.stop()

    def test_code_hygiene_ast_and_protected_manifest(self) -> None:
        repo = Path(__file__).resolve().parents[1]
        src_path = repo / "src/sios/core/continuity_engine.py"
        src = src_path.read_text(encoding="utf-8")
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

    def test_headless_chrome_continuity_card_two_viewports(self) -> None:
        from tests.test_breath_live_panels import _stop_chrome
        from tests.test_hybrid_mode_and_live_setup import _FETCH_LOG, _find_chrome, _open_cdp_session

        chrome = _find_chrome()
        if not chrome:
            self.skipTest("Headless Chrome not installed")

        with tempfile.TemporaryDirectory(prefix="sios-u67-chrome-") as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            base.mkdir()
            home.mkdir()
            from datetime import date, timedelta
            d_today = date.today()
            d_yest = d_today - timedelta(days=1)
            record_activity("workspace", "ProjectAlpha Notes", mode="hybrid", intent="focus_session", day=d_yest.isoformat(), sios_home=base)
            record_activity("app", "LibreOffice Writer", mode="hybrid", intent="focus_session", day=d_today.isoformat(), sios_home=base)

            srv = BreathShellServer(base_dir=base, user_root=home)
            srv.start()
            proc, cdp = _open_cdp_session(chrome, root / "chrome_profile")
            try:
                cdp.call(
                    "Page.addScriptToEvaluateOnNewDocument",
                    {
                        "source": _FETCH_LOG
                        + ";window.__pageErrs=[];window.addEventListener('error',e=>window.__pageErrs.push(String(e.message||e)));window.addEventListener('unhandledrejection',e=>window.__pageErrs.push(String(e.reason||e)));"
                    },
                )
                for width, height in ((1280, 800), (1024, 768)):
                    cdp.call(
                        "Emulation.setDeviceMetricsOverride",
                        {"width": width, "height": height, "deviceScaleFactor": 1, "mobile": False},
                    )
                    cdp.call("Page.navigate", {"url": srv.launch_url()})
                    cdp.eval_js(
                        _wait_js(
                            'document.readyState === "complete" && Boolean(window.__siosControlCenter) && Boolean(document.getElementById("cc-living-continuity-card"))'
                        )
                    )
                    init_state = cdp.eval_js(
                        """(() => ({
                          tabCount: document.querySelectorAll(".cc-tab").length,
                          overflow: document.documentElement.scrollWidth > window.innerWidth,
                          eagerFetches: (window.__ccFetchLog || []).filter(u => u.includes("/api/continuity/")),
                          errs: window.__pageErrs || [],
                        }))()"""
                    )
                    self.assertEqual(init_state["tabCount"], 12)
                    self.assertFalse(init_state["overflow"], f"Horizontal overflow at {width}x{height}")
                    self.assertEqual(init_state["eagerFetches"], [], f"Eager fetches on load: {init_state['eagerFetches']}")
                    self.assertEqual(init_state["errs"], [])

                # Open Control Center -> Memory & Habits tab -> verify lazy load + preview + reset
                cdp.eval_js(
                    """(() => {
                      window.__siosControlCenter.open();
                      window.__siosControlCenter.setTab("memory");
                    })()"""
                )
                cdp.eval_js(
                    _wait_js(
                        'document.querySelectorAll("#cc-living-continuity-items .cc-list-card").length >= 2'
                    )
                )
                loaded = cdp.eval_js(
                    """(() => ({
                      items: document.querySelectorAll("#cc-living-continuity-items .cc-list-card").length,
                      phase: (document.getElementById("cc-living-rhythm-phase")?.textContent || "").trim(),
                      traits: document.querySelectorAll("#cc-living-rhythm-traits .cc-list-card").length,
                      overflow: document.documentElement.scrollWidth > window.innerWidth,
                      errs: window.__pageErrs || [],
                    }))()"""
                )
                self.assertEqual(loaded["items"], 2)
                self.assertIn("Day 2", loaded["phase"])
                self.assertGreaterEqual(loaded["traits"], 1)
                self.assertFalse(loaded["overflow"])
                self.assertEqual(loaded["errs"], [])
            finally:
                _stop_chrome(proc)
                srv.stop()


if __name__ == "__main__":
    unittest.main()
