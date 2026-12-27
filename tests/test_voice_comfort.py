"""Tests for Plain-English Voice, Comfort & Accessibility Studio + Spoken Daily Brief (ADR 0132)."""

from __future__ import annotations

import json
import os
import stat
import statistics
import subprocess
import sys
import tempfile
import time
import unittest
from io import StringIO
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from sios.core.chat_router import route_chat_message
from sios.core.command_palette import search_palette
from sios.core.focus_shield import start_focus_session
from sios.core.human_orchestrator import list_capabilities, run_orchestrated_request
from sios.core.personal_backup import ALLOWLISTED_PERSONAL_STORES, create_backup_bundle
from sios.ui.perf_recovery_api import verify_protected_core
from sios.core.quick_notes import add_note
from sios.core.rewind_hub import (
    VALID_REWIND_SOURCES,
    apply_rewind_undo,
    list_rewind_timeline,
    request_rewind_undo,
)
from sios.core.session_continuity import capture_moment
from sios.core.voice_comfort import (
    COMFORT_PRESETS,
    DEFAULT_COMFORT_PROFILE,
    STORE_FILENAME,
    apply_comfort_update,
    build_spoken_brief,
    get_voice_comfort_profile,
    preview_comfort_update,
    undo_comfort_update,
)
from sios.ui.web_shell import BreathShellServer


def _http_json(
    url: str,
    *,
    method: str = "GET",
    token: str | None = None,
    body: dict | None = None,
) -> tuple[int, dict]:
    headers: dict[str, str] = {}
    if token:
        headers["X-SiOS-Token"] = token
    data_bytes = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data_bytes = json.dumps(body).encode("utf-8")
    req = Request(url, data=data_bytes, headers=headers, method=method)
    try:
        with urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            payload = {"raw": raw}
        return exc.code, payload


class TestVoiceComfortStudio(unittest.TestCase):
    def test_default_profile_presets_and_spoken_brief_respects_focus_shield(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "sios_home"
            base.mkdir()

            prof = get_voice_comfort_profile(sios_home=base)
            self.assertTrue(prof["ok"])
            self.assertEqual(prof["profile"], DEFAULT_COMFORT_PROFILE)
            self.assertEqual(prof["active_preset"], "default")
            preset_ids = {p["id"] for p in prof["presets"]}
            self.assertEqual(
                preset_ids,
                {"default", "calm_reading", "low_vision", "weak_pc_still", "voice_first"},
            )
            self.assertIn("piper_available", prof["voice_engines"])
            self.assertIn("faster_whisper_available", prof["voice_engines"])

            # Seed local signals with markdown-like text to prove prose sanitization
            capture_moment(
                label="**ProjectAlpha** `review`",
                note="Finish **ProjectAlpha** `draft` notes",
                sios_home=base,
            )
            add_note("Check **Alex** checklist", pinned=True, sios_home=base)

            brief = build_spoken_brief(sios_home=base)
            self.assertTrue(brief["ok"])
            self.assertTrue(brief["should_speak_aloud"])
            self.assertEqual(brief["quiet_reason"], "")
            self.assertGreaterEqual(brief["sentence_count"], 3)
            self.assertLessEqual(brief["sentence_count"], 4)
            spoken = brief["spoken_text"]
            self.assertNotIn("`", spoken)
            self.assertNotIn("**", spoken)
            self.assertNotIn("#", spoken)
            self.assertIn("ProjectAlpha", spoken)

            # Activate Focus Shield -> spoken brief must respect quiet_hours_respect
            started = start_focus_session(minutes=25, preset="deep", sios_home=base)
            self.assertTrue(started["ok"])

            quiet_brief = build_spoken_brief(sios_home=base)
            self.assertTrue(quiet_brief["ok"])
            self.assertFalse(quiet_brief["should_speak_aloud"])
            self.assertEqual(quiet_brief["quiet_reason"], "Focus Shield is active")
            self.assertTrue(quiet_brief["focus_active"])

    def test_preview_apply_validation_single_use_token_undo_and_0600_perms(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "sios_home"
            base.mkdir()

            # Invalid preset & invalid field must be rejected
            bad_preset = preview_comfort_update(preset="nonexistent_preset", sios_home=base)
            self.assertFalse(bad_preset["ok"])

            bad_field = preview_comfort_update(changes={"unknown_key": True}, sios_home=base)
            self.assertFalse(bad_field["ok"])

            bad_persona = preview_comfort_update(changes={"voice_persona": "robot_9000"}, sios_home=base)
            self.assertFalse(bad_persona["ok"])

            bad_scale = preview_comfort_update(changes={"text_scale": "gigantic"}, sios_home=base)
            self.assertFalse(bad_scale["ok"])

            # Missing or wrong confirm_token must be rejected
            no_tok = apply_comfort_update(preset="low_vision", confirm_token="", sios_home=base)
            self.assertFalse(no_tok["ok"])
            wrong_tok = apply_comfort_update(preset="low_vision", confirm_token="vc-wrong", sios_home=base)
            self.assertFalse(wrong_tok["ok"])

            # Valid preview -> apply
            prev = preview_comfort_update(preset="low_vision", sios_home=base)
            self.assertTrue(prev["ok"])
            tok = prev["confirm_token"]
            self.assertTrue(tok.startswith("vc-"))
            self.assertGreater(prev["changed_count"], 0)

            # Mismatched payload against token must be rejected
            mismatch = apply_comfort_update(
                preset="calm_reading", confirm_token=tok, sios_home=base
            )
            self.assertFalse(mismatch["ok"])

            applied = apply_comfort_update(preset="low_vision", confirm_token=tok, sios_home=base)
            self.assertTrue(applied["ok"])
            self.assertEqual(applied["profile"], COMFORT_PRESETS["low_vision"]["profile"])
            self.assertEqual(applied["profile"]["speech_speed"], 0.88)

            # Store file must be 0o600
            store_path = base / STORE_FILENAME
            self.assertTrue(store_path.exists())
            self.assertEqual(stat.S_IMODE(os.lstat(store_path).st_mode), 0o600)

            # Reusing single-use token must fail
            reused = apply_comfort_update(preset="low_vision", confirm_token=tok, sios_home=base)
            self.assertFalse(reused["ok"])

            # Undo must restore default profile
            undone = undo_comfort_update(undo_id=applied["undo_id"], sios_home=base)
            self.assertTrue(undone["ok"])
            self.assertEqual(undone["profile"], DEFAULT_COMFORT_PROFILE)
            after = get_voice_comfort_profile(sios_home=base)
            self.assertEqual(after["profile"], DEFAULT_COMFORT_PROFILE)

    def test_rewind_hub_20th_subsystem_and_personal_backup_11_stores(self) -> None:
        self.assertIn("voice_comfort", VALID_REWIND_SOURCES)
        self.assertGreaterEqual(len(VALID_REWIND_SOURCES), 20)
        self.assertIn("voice_comfort.json", ALLOWLISTED_PERSONAL_STORES)
        self.assertEqual(len(ALLOWLISTED_PERSONAL_STORES), 11)

        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "sios_home"
            base.mkdir()

            prev = preview_comfort_update(preset="calm_reading", sios_home=base)
            applied = apply_comfort_update(
                preset="calm_reading", confirm_token=prev["confirm_token"], sios_home=base
            )
            self.assertTrue(applied["ok"])

            # Backup must pick up voice_comfort.json
            bak = create_backup_bundle(label="Comfort Backup", sios_home=base)
            self.assertTrue(bak["ok"])
            self.assertIn("voice_comfort.json", bak["stores_included"])

            # Rewind Hub timeline must list voice_comfort entry and undo it
            tl = list_rewind_timeline(limit=25, base_dir=base)
            vc_entries = [e for e in tl["entries"] if e["source"] == "voice_comfort"]
            self.assertEqual(len(vc_entries), 1)

            req = request_rewind_undo(
                source="voice_comfort",
                entry_id=vc_entries[0]["entry_id"],
                base_dir=base,
            )
            self.assertTrue(req["ok"])
            exec_res = apply_rewind_undo(req["confirm_token"], base_dir=base)
            self.assertTrue(exec_res["ok"])
            self.assertEqual(
                get_voice_comfort_profile(sios_home=base)["profile"],
                DEFAULT_COMFORT_PROFILE,
            )

    def test_authenticated_comfort_http_api(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "sios_home"
            home = root / "user_home"
            base.mkdir()
            home.mkdir()

            srv = BreathShellServer(base_dir=base, user_root=home)
            host, port = srv.start()
            try:
                url = f"http://{host}:{port}"
                tok = srv.session_token

                # Unauthenticated requests rejected
                for path, method, body in (
                    ("/api/comfort/profile", "GET", None),
                    ("/api/comfort/brief", "GET", None),
                    ("/api/comfort/preview", "POST", {"preset": "low_vision"}),
                    ("/api/comfort/apply", "POST", {"confirm_token": "x"}),
                    ("/api/comfort/undo", "POST", {}),
                ):
                    code, _ = _http_json(f"{url}{path}", method=method, body=body)
                    self.assertIn(code, (401, 403), (path, code))

                # Authenticated full flow
                code, prof = _http_json(f"{url}/api/comfort/profile", token=tok)
                self.assertEqual(code, 200)
                self.assertTrue(prof["ok"])

                code, brief = _http_json(f"{url}/api/comfort/brief", token=tok)
                self.assertEqual(code, 200)
                self.assertTrue(brief["ok"])
                self.assertTrue(brief["spoken_text"])

                code, prev = _http_json(
                    f"{url}/api/comfort/preview",
                    method="POST",
                    token=tok,
                    body={"preset": "weak_pc_still"},
                )
                self.assertEqual(code, 200)
                self.assertTrue(prev["confirm_token"])

                code, app = _http_json(
                    f"{url}/api/comfort/apply",
                    method="POST",
                    token=tok,
                    body={"preset": "weak_pc_still", "confirm_token": prev["confirm_token"]},
                )
                self.assertEqual(code, 200)
                self.assertTrue(app["ok"])
                self.assertTrue(app["profile"]["reduced_motion"])

                code, und = _http_json(
                    f"{url}/api/comfort/undo",
                    method="POST",
                    token=tok,
                    body={"undo_id": app["undo_id"]},
                )
                self.assertEqual(code, 200)
                self.assertTrue(und["ok"])
                self.assertFalse(und["profile"]["reduced_motion"])
            finally:
                srv.stop()

    def test_cli_comfort_and_fast_boot_import_latency(self) -> None:
        from sios.cli import main as cli_main

        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "sios_home"
            base.mkdir()

            with mock.patch.dict(os.environ, {"SIOS_HOME": str(base)}):
                buf = StringIO()
                with mock.patch("sys.stdout", buf):
                    rc = cli_main(["comfort", "--json"])
                self.assertEqual(rc, 0)
                data = json.loads(buf.getvalue())
                self.assertTrue(data["ok"])
                self.assertEqual(data["active_preset"], "default")

                buf2 = StringIO()
                with mock.patch("sys.stdout", buf2):
                    rc2 = cli_main(["comfort", "--brief", "--json"])
                self.assertEqual(rc2, 0)
                brief = json.loads(buf2.getvalue())
                self.assertTrue(brief["ok"])
                self.assertTrue(brief["spoken_text"])

                buf3 = StringIO()
                with mock.patch("sys.stdout", buf3):
                    rc3 = cli_main(["comfort", "--preset", "low_vision", "--preview", "--json"])
                self.assertEqual(rc3, 0)
                prev = json.loads(buf3.getvalue())
                self.assertTrue(prev["ok"])
                self.assertTrue(prev["confirm_token"])

        env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parent.parent / "src"))
        subprocess.run([sys.executable, "-c", "import sios.cli"], env=env, check=True)
        samples: list[float] = []
        for _ in range(3):
            t0 = time.perf_counter()
            subprocess.run([sys.executable, "-c", "import sios.cli"], env=env, check=True)
            samples.append((time.perf_counter() - t0) * 1000.0)
        med = statistics.median(samples)
        self.assertLessEqual(med, 45.0, f"sios.cli import median too slow: {med:.2f} ms ({samples})")

    def test_chat_router_orchestrator_and_command_palette(self) -> None:
        caps = list_capabilities()
        cap_list = caps["capabilities"] if isinstance(caps, dict) else caps
        cap_ids = {c["id"] for c in cap_list}
        self.assertIn("voice_comfort", cap_ids)
        self.assertGreaterEqual(len(cap_list), 29)

        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "sios_home"
            base.mkdir()

            r1 = route_chat_message("read my daily brief", base_dir=base)
            self.assertIsNotNone(r1)
            self.assertEqual(r1.intent, "voice_comfort_brief")
            self.assertFalse(r1.data["mutated"])

            r2 = route_chat_message("make text bigger", base_dir=base)
            self.assertIsNotNone(r2)
            self.assertEqual(r2.intent, "voice_comfort_preview")
            self.assertFalse(r2.data["mutated"])

            r3 = route_chat_message("enable reduced motion", base_dir=base)
            self.assertIsNotNone(r3)
            self.assertEqual(r3.intent, "voice_comfort_preview")

            r4 = route_chat_message("voice comfort", base_dir=base)
            self.assertIsNotNone(r4)
            self.assertEqual(r4.intent, "voice_comfort_profile")

            orch = run_orchestrated_request("read my daily brief", sios_home=base)
            self.assertTrue(orch["ok"])
            self.assertEqual(orch["steps"][0]["capability"], "voice_comfort")

            for q in ("voice comfort", "spoken brief", "accessibility", "reduced motion", "high contrast"):
                pal = search_palette(query=q, limit=10, sios_home=base)
                ids = [it["id"] for it in pal["items"]]
                self.assertTrue(any("voice_comfort" in i for i in ids), (q, ids))

    def test_protected_core_manifest_healthy(self) -> None:
        status = verify_protected_core()
        self.assertTrue(status.get("healthy"), f"Manifest unhealthy: {status}")

    def test_headless_chrome_voice_comfort_ui(self) -> None:
        from tests.test_breath_live_panels import _stop_chrome
        from tests.test_hybrid_mode_and_live_setup import _FETCH_LOG, _find_chrome, _open_cdp_session

        chrome = _find_chrome()
        if not chrome:
            self.skipTest("Headless Chrome not installed")

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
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
                time.sleep(1.5)

                # Initial load: 12 tabs unchanged, 0 eager /api/comfort/* fetches
                init = cdp.eval_js(
                    """(() => {
                        const tabs = document.querySelectorAll('.cc-tab').length;
                        const comfortFetches = (window.__ccFetchLog || []).filter(u => String(u).includes('/api/comfort'));
                        return { tabs, comfortFetches, errs: window.__pageErrs || [] };
                    })()"""
                )
                self.assertEqual(init["tabs"], 12)
                self.assertEqual(init["comfortFetches"], [])
                self.assertEqual(init["errs"], [])

                # Open Control Center -> Models & Voice tab -> card loads lazily
                cdp.eval_js("window.__siosControlCenter.openTab('models')")
                time.sleep(1.0)
                cdp.eval_js("document.getElementById('cc-voice-comfort-brief-btn').click()")
                time.sleep(0.8)

                after = cdp.eval_js(
                    """(() => {
                        const card = document.getElementById('cc-voice-comfort-card');
                        const pill = document.getElementById('cc-voice-comfort-pill');
                        const briefBox = document.getElementById('cc-voice-comfort-brief-box');
                        const comfortFetches = (window.__ccFetchLog || []).filter(u => String(u).includes('/api/comfort'));
                        return {
                            hasCard: Boolean(card),
                            pillText: pill ? pill.textContent : '',
                            briefText: briefBox ? briefBox.textContent : '',
                            comfortFetchCount: comfortFetches.length,
                            errs: window.__pageErrs || [],
                        };
                    })()"""
                )
                self.assertTrue(after["hasCard"])
                self.assertIn("DEFAULT", after["pillText"])
                self.assertIn("Spoken Daily Brief", after["briefText"])
                self.assertGreaterEqual(after["comfortFetchCount"], 2)
                self.assertEqual(after["errs"], [])
            finally:
                _stop_chrome(proc, cdp)
                srv.stop()


if __name__ == "__main__":
    unittest.main()
