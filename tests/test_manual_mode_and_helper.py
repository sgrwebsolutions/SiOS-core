"""End-to-end tests for Manual Mode shell and 'Do you want some help?' struggle helper (ADR 0037)."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from sios.helper import (
    FocusedWindow,
    HelpFlowSession,
    HelpFlowState,
    HelperSettings,
    StruggleDetector,
    StruggleEvent,
    SuppressionContext,
    UserHelperProfile,
    guess_intent,
    helper_copy,
    read_ocr_labels,
)
from sios.ui.icons import FILE_ICONS, SYSTEM_ICONS, file_icon_path, system_icon_path
from sios.ui.manual import (
    AppLauncherIndex,
    FileBrowserModel,
    ManualShellState,
    NotificationCenter,
    QuickSettingsBackend,
    WindowEntry,
    WindowSwitcherBackend,
    is_help_search_query,
)
from sios.ui.state import (
    ComfortMotion,
    UIController,
    UIScreen,
    transition_duration_ms,
)


class TestManualModeShell(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._old_home = os.environ.get("SIOS_HOME")
        os.environ["SIOS_HOME"] = str(Path(self._tmp.name) / ".sios")
        self.fake_home = Path(self._tmp.name) / "home"
        self.fake_home.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        if self._old_home is None:
            os.environ.pop("SIOS_HOME", None)
        else:
            os.environ["SIOS_HOME"] = self._old_home
        self._tmp.cleanup()

    def test_breath_evolved_svg_icons_complete_and_distinct(self) -> None:
        for key, filename in SYSTEM_ICONS.items():
            p = system_icon_path(key)
            self.assertTrue(p.is_file(), f"missing system icon {key}: {p}")
            svg = p.read_text(encoding="utf-8")
            self.assertIn("<svg", svg)
            self.assertIn("#ff9b82", svg)
            self.assertIn("#8ea8f8", svg)

        self.assertEqual(file_icon_path("track.mp3").name, FILE_ICONS["audio"])
        self.assertEqual(file_icon_path("clip.mp4").name, FILE_ICONS["video"])
        self.assertEqual(file_icon_path("backup.7z").name, FILE_ICONS["archive"])
        self.assertEqual(file_icon_path("thesis.docx").name, FILE_ICONS["doc"])
        self.assertEqual(file_icon_path("script.py").name, FILE_ICONS["code"])
        self.assertEqual(file_icon_path("game.exe").name, FILE_ICONS["app"])

    def test_quick_settings_and_undo(self) -> None:
        qs = QuickSettingsBackend(dry_run=True)
        self.assertEqual(qs.state.display_scale, 1.0)
        qs.set_display_scale(1.5)
        self.assertEqual(qs.state.display_scale, 1.5)
        self.assertTrue(qs.undo_last_setting())
        self.assertEqual(qs.state.display_scale, 1.0)

        qs.set_wifi(False)
        self.assertFalse(qs.state.wifi_enabled)
        qs.set_bluetooth(True, "AirPods")
        self.assertTrue(qs.state.bluetooth_enabled)
        self.assertEqual(qs.state.bluetooth_device, "AirPods")
        qs.set_volume(45, muted=True)
        self.assertEqual(qs.state.volume_pct, 45)
        self.assertTrue(qs.state.muted)
        qs.set_brightness(60)
        self.assertEqual(qs.state.brightness_pct, 60)
        qs.set_keyboard_layout("fr")
        self.assertEqual(qs.state.keyboard_layout, "fr")
        qs.set_default_browser("chromium")
        self.assertEqual(qs.state.default_browser, "chromium")

    def test_file_browser_breadcrumbs_hints_and_search(self) -> None:
        fb = FileBrowserModel(home_dir=self.fake_home)
        dl = fb.resolve_named_folder("Downloads")
        (dl / "Setup.exe").write_bytes(b"MZ")
        (dl / "invoice_december.pdf").write_bytes(b"%PDF-1.4")

        fb.navigate_named("Downloads")
        crumbs = [c[0] for c in fb.breadcrumbs()]
        self.assertEqual(crumbs, ["Home", "Downloads"])

        entries = fb.list_entries()
        by_name = {e.name: e for e in entries}
        self.assertIn("Setup.exe", by_name)
        self.assertIn("no Wine setup needed", by_name["Setup.exe"].hint)
        self.assertEqual(by_name["invoice_december.pdf"].icon_path.name, FILE_ICONS["pdf"])

        hits = fb.search_user_files("invoice")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0].name, "invoice_december.pdf")

        fb.go_back()
        self.assertEqual(fb.current_dir, self.fake_home)

    def test_app_launcher_windows_notifications_and_transitions(self) -> None:
        apps_dir = Path(self._tmp.name) / "apps"
        apps_dir.mkdir()
        (apps_dir / "firefox.desktop").write_text(
            "[Desktop Entry]\nName=Firefox\nExec=firefox %u\nCategories=Network;WebBrowser;\n",
            encoding="utf-8",
        )
        idx = AppLauncherIndex(app_dirs=[apps_dir])
        self.assertTrue(any(a.name == "Firefox" for a in idx.search("fire", category="Internet")))
        self.assertTrue(any(a.name == "Files" for a in idx.search("", category="System")))

        ws = WindowSwitcherBackend()
        ws.register_internal("w2", "Firefox", "firefox", focused=True)
        self.assertGreaterEqual(len(ws.list_windows()), 2)
        self.assertTrue(ws.focus_window("sios:files"))
        self.assertTrue(ws.close_window("w2"))

        nc = NotificationCenter()
        nc.push("Update", "Ready")
        self.assertEqual(nc.unread_count(), 1)
        nc.mark_all_read()
        self.assertEqual(nc.unread_count(), 0)
        nc.dnd_enabled = True
        self.assertTrue(nc.dnd_enabled)

        # Comfort-scaled transitions & multilingual manual triggers
        self.assertEqual(transition_duration_ms(ComfortMotion.FULL), 220)
        self.assertEqual(transition_duration_ms(ComfortMotion.REDUCED), 100)
        self.assertEqual(transition_duration_ms(ComfortMotion.MINIMAL), 0)

        ctrl = UIController()
        self.assertEqual(ctrl.submit_prompt("mode manuel"), "manual")
        self.assertEqual(ctrl.screen, UIScreen.MANUAL)
        ctrl.go_home()
        self.assertEqual(ctrl.submit_prompt("ручной режим"), "manual")
        self.assertEqual(ctrl.screen, UIScreen.MANUAL)

        # Help query detection in EN/FR/RU
        self.assertTrue(is_help_search_query("how do i change display scale"))
        self.assertTrue(is_help_search_query("comment connecter mon casque bluetooth"))
        self.assertTrue(is_help_search_query("как изменить браузер по умолчанию"))
        self.assertFalse(is_help_search_query("firefox"))


class TestStruggleScenariosAndFalsePositives(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._old_home = os.environ.get("SIOS_HOME")
        os.environ["SIOS_HOME"] = str(Path(self._tmp.name) / ".sios")
        self.log_path = Path(self._tmp.name) / "helper_log.jsonl"
        self.profile_path = Path(self._tmp.name) / "helper_profile.json"
        self.fake_home = Path(self._tmp.name) / "home"
        self.fake_home.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        if self._old_home is None:
            os.environ.pop("SIOS_HOME", None)
        else:
            os.environ["SIOS_HOME"] = self._old_home
        self._tmp.cleanup()

    # --- 5 TRUE-POSITIVE SCRIPTED STRUGGLE SCENARIOS ---

    def test_scenario_1_hunting_display_scaling(self) -> None:
        det = StruggleDetector(log_path=self.log_path)
        qs = QuickSettingsBackend(dry_run=True)
        flow = HelpFlowSession(det, lang="en")
        screen = FocusedWindow(title="Display Settings", app_id="sios-settings", a11y_labels=["Scale 100%", "Resolution"])

        offers = []
        for i, panel in enumerate(("appearance", "fonts", "accessibility", "display_scale")):
            dec = det.observe(StruggleEvent("settings_wandering", panel, "100% too small", timestamp=100.0 + i * 5))
            if dec.should_offer and dec.offer:
                offers.append(dec.offer)
        # Triggers exactly once
        self.assertEqual(len(offers), 1)
        t1 = flow.start_offer(offers[0], screen_context=screen)
        self.assertEqual(t1.prompt, "Do you want some help?")
        t2 = flow.handle_user_reply("yes", dry_run=True, quick_settings=qs)
        self.assertEqual(t2.state, HelpFlowState.CONFIRMING)
        self.assertIn("display scaling", t2.prompt.lower())
        self.assertIn("is this what you wanted to do?", t2.prompt)

        progress_steps: list[float] = []
        t3 = flow.handle_user_reply(
            "yes",
            dry_run=True,
            quick_settings=qs,
            progress_cb=lambda f, _m: progress_steps.append(f),
        )
        self.assertEqual(t3.state, HelpFlowState.DONE)
        self.assertTrue(t3.result and t3.result.ok)
        self.assertEqual(qs.state.display_scale, 1.25)
        self.assertTrue(progress_steps and progress_steps[-1] == 1.0)

        ok_undo, _ = flow.undo_last()
        self.assertTrue(ok_undo)
        self.assertEqual(qs.state.display_scale, 1.0)

    def test_scenario_2_failing_to_open_exe(self) -> None:
        det = StruggleDetector(log_path=self.log_path)
        flow = HelpFlowSession(det, lang="en")
        exe_path = self.fake_home / "Downloads" / "NotepadPlusPlus.exe"
        exe_path.parent.mkdir(parents=True, exist_ok=True)
        exe_path.write_bytes(b"MZ")

        dec = det.observe(StruggleEvent("app_launch_failed", str(exe_path), "exit 127", exit_code=127, timestamp=200.0))
        self.assertTrue(dec.should_offer and dec.offer is not None)
        # Cooldown prevents immediate second trigger
        dec2 = det.observe(StruggleEvent("app_launch_failed", str(exe_path), "exit 127", exit_code=127, timestamp=210.0))
        self.assertFalse(dec2.should_offer)

        flow.start_offer(dec.offer)
        t2 = flow.accept_offer()
        self.assertIn("NotepadPlusPlus.exe", t2.prompt)
        t3 = flow.handle_user_reply("yes", dry_run=True)
        self.assertTrue(t3.result and t3.result.ok)
        self.assertEqual(t3.result.action_kind, "open_anything")
        ok_undo, _ = flow.undo_last()
        self.assertTrue(ok_undo)

    def test_scenario_3_connecting_bluetooth_headphones(self) -> None:
        det = StruggleDetector(log_path=self.log_path)
        qs = QuickSettingsBackend(dry_run=True)
        flow = HelpFlowSession(det, lang="en")
        screen = FocusedWindow(title="Bluetooth Devices", app_id="blueman", a11y_labels=["Sony WH-1000XM5", "Pairing failed"])

        d1 = det.observe(StruggleEvent("dialog_loop", "Bluetooth Pairing", "headphones not connected", timestamp=300.0))
        d2 = det.observe(StruggleEvent("dialog_loop", "Bluetooth Pairing", "headphones not connected", timestamp=315.0))
        self.assertFalse(d1.should_offer)
        self.assertTrue(d2.should_offer and d2.offer is not None)

        flow.start_offer(d2.offer, screen_context=screen)
        t2 = flow.accept_offer()
        self.assertIn("bluetooth", t2.prompt.lower())
        t3 = flow.handle_user_reply("yes", dry_run=True, quick_settings=qs)
        self.assertTrue(t3.result and t3.result.ok)
        self.assertTrue(qs.state.bluetooth_enabled)

        ok_undo, _ = flow.undo_last()
        self.assertTrue(ok_undo)
        self.assertFalse(qs.state.bluetooth_enabled)

    def test_scenario_4_cant_find_downloaded_file(self) -> None:
        det = StruggleDetector(log_path=self.log_path)
        fb = FileBrowserModel(home_dir=self.fake_home)
        dl = fb.resolve_named_folder("Downloads")
        (dl / "invoice_december.pdf").write_bytes(b"%PDF-1.4")
        flow = HelpFlowSession(det, lang="en")

        d1 = det.observe(StruggleEvent("failed_search", "invoce_dec", "0 results", timestamp=400.0))
        d2 = det.observe(StruggleEvent("failed_search", "invoice_december", "0 results", timestamp=410.0))
        self.assertFalse(d1.should_offer)
        self.assertTrue(d2.should_offer and d2.offer is not None)

        flow.start_offer(d2.offer)
        t2 = flow.accept_offer()
        self.assertIn("invoice_december", t2.prompt.lower())
        t3 = flow.handle_user_reply("yes", dry_run=True, file_browser=fb)
        self.assertTrue(t3.result and t3.result.ok)
        self.assertEqual(fb.current_dir, dl)

        ok_undo, _ = flow.undo_last()
        self.assertTrue(ok_undo)
        self.assertEqual(fb.current_dir, self.fake_home)

    def test_scenario_5_change_default_browser(self) -> None:
        det = StruggleDetector(log_path=self.log_path)
        qs = QuickSettingsBackend(dry_run=True)
        flow = HelpFlowSession(det, lang="en")

        dec = det.observe(
            StruggleEvent("help_query_in_search", "how do i change my default browser to chromium", timestamp=500.0)
        )
        self.assertTrue(dec.should_offer and dec.offer is not None)
        flow.start_offer(dec.offer)
        t2 = flow.accept_offer()
        self.assertIn("chromium", t2.prompt.lower())
        t3 = flow.handle_user_reply("yes", dry_run=True, quick_settings=qs)
        self.assertTrue(t3.result and t3.result.ok)
        self.assertEqual(qs.state.default_browser, "chromium")

        ok_undo, _ = flow.undo_last()
        self.assertTrue(ok_undo)
        self.assertEqual(qs.state.default_browser, "firefox-esr")

    # --- ADDITIONAL HEURISTICS, MULTILINGUAL, ALTERNATIVES & PER-USER LEARNING ---

    def test_multilingual_fr_ru_and_alternatives_voice_text(self) -> None:
        det = StruggleDetector(log_path=self.log_path)
        dec = det.observe(StruggleEvent("help_query_in_search", "comment changer le navigateur", timestamp=600.0))
        self.assertTrue(dec.should_offer and dec.offer is not None)

        flow_fr = HelpFlowSession(det, lang="fr")
        t1 = flow_fr.start_offer(dec.offer)
        self.assertEqual(t1.prompt, "Tu veux un coup de main ?")
        t2 = flow_fr.handle_user_reply("oui", via_voice=True, dry_run=True)
        self.assertEqual(t2.state, HelpFlowState.CONFIRMING)
        self.assertIn("c'est bien ce que tu voulais faire ?", t2.prompt)

        # User says "non" -> 2 alternatives offered
        t3 = flow_fr.handle_user_reply("non", via_voice=True, dry_run=True)
        self.assertEqual(t3.state, HelpFlowState.ALTERNATIVES)
        self.assertEqual(len(t3.alternatives), 2)

        # User picks option 2 by voice/text
        t4 = flow_fr.handle_user_reply("2", via_voice=True, dry_run=True)
        self.assertEqual(t4.state, HelpFlowState.DONE)

        # Russian copy check
        self.assertEqual(helper_copy("ru")["offer"], "Нужна помощь?")
        self.assertIn("это то, что ты хотел сделать?", helper_copy("ru")["confirm"])

    def test_per_user_learning_raises_threshold_after_decline(self) -> None:
        profile = UserHelperProfile()
        det = StruggleDetector(
            settings=HelperSettings(cooldown_s=0.0, backoff_base_s=1.0),
            log_path=self.log_path,
            profile=profile,
            profile_path=self.profile_path,
        )
        # Default failed_search_threshold is 2
        det.observe(StruggleEvent("failed_search", "q1", timestamp=10.0))
        d2 = det.observe(StruggleEvent("failed_search", "q2", timestamp=12.0))
        self.assertTrue(d2.should_offer and d2.offer is not None)

        # User declines -> profile raises failed_search threshold from 2 to 3
        det.record_no_thanks(d2.offer, now=12.0)
        self.assertEqual(profile.effective_threshold("failed_search", 2), 3)

        # After backoff expires, 2 failed searches are no longer enough
        det2 = StruggleDetector(
            settings=HelperSettings(cooldown_s=0.0),
            log_path=self.log_path,
            profile=profile,
        )
        self.assertFalse(det2.observe(StruggleEvent("failed_search", "a", timestamp=200.0)).should_offer)
        self.assertFalse(det2.observe(StruggleEvent("failed_search", "b", timestamp=205.0)).should_offer)
        self.assertTrue(det2.observe(StruggleEvent("failed_search", "c", timestamp=210.0)).should_offer)

    def test_additional_heuristics_and_opt_in_ocr(self) -> None:
        det = StruggleDetector(settings=HelperSettings(cooldown_s=0.0), log_path=self.log_path)
        # Undo loop (4x in 30s)
        for i in range(3):
            self.assertFalse(det.observe(StruggleEvent("undo_loop", "editor", timestamp=10.0 + i)).should_offer)
        self.assertTrue(det.observe(StruggleEvent("undo_loop", "editor", timestamp=15.0)).should_offer)

        # Opt-in OCR is strictly disabled by default
        self.assertEqual(read_ocr_labels(enabled=False, image_bytes=b"fake"), [])

    # --- FALSE-POSITIVE TESTS (HELPER MUST STAY QUIET) ---

    def test_false_positives_normal_usage_stays_quiet(self) -> None:
        det = StruggleDetector(log_path=self.log_path)
        # Normal single search, 2 clicks, 2 settings visits, 2 undos, normal idle without friction
        self.assertFalse(det.observe(StruggleEvent("failed_search", "typo", timestamp=10.0)).should_offer)
        self.assertFalse(det.observe(StruggleEvent("failed_click", "btn", timestamp=20.0)).should_offer)
        self.assertFalse(det.observe(StruggleEvent("failed_click", "btn", timestamp=25.0)).should_offer)
        self.assertFalse(det.observe(StruggleEvent("settings_wandering", "wifi", timestamp=30.0)).should_offer)
        self.assertFalse(det.observe(StruggleEvent("settings_wandering", "sound", timestamp=35.0)).should_offer)
        self.assertFalse(det.observe(StruggleEvent("undo_loop", "doc", timestamp=40.0)).should_offer)
        self.assertFalse(det.observe(StruggleEvent("undo_loop", "doc", timestamp=42.0)).should_offer)
        self.assertFalse(det.observe(StruggleEvent("idle_stuck", "reader", "reading pdf", timestamp=90.0, idle_s=120.0)).should_offer)

    def test_false_positives_gaming_typing_calls_fullscreen_dnd(self) -> None:
        det = StruggleDetector(log_path=self.log_path)
        ev = StruggleEvent("app_launch_failed", "game.exe", "exit 1", exit_code=1, timestamp=100.0)
        for ctx, expected_reason in (
            (SuppressionContext(game_running=True), "suppressed:game_running"),
            (SuppressionContext(typing_active=True), "suppressed:typing_active"),
            (SuppressionContext(call_active=True), "suppressed:call_active"),
            (SuppressionContext(fullscreen=True), "suppressed:fullscreen"),
            (SuppressionContext(dnd_enabled=True), "suppressed:dnd_enabled"),
        ):
            dec = det.observe(ev, context=ctx)
            self.assertFalse(dec.should_offer, f"should stay quiet for {expected_reason}")
            self.assertEqual(dec.reason, expected_reason)


if __name__ == "__main__":
    unittest.main()
