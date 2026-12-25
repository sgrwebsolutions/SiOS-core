"""Stage 6 Goal Engine tests: intents, recursive resolver, all 7 goal packs, hardware profiles, undo, Ants recipes, UI state."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from sios import journal
from sios.goals.engine import GoalEngine, run_goal_sentence
from sios.goals.games import (
    STORE_PLUGINS,
    SteamStorePlugin,
    assess_hardware_fit,
    resolve_game,
)
from sios.goals.intents import parse_goal_intent
from sios.goals.preferences import (
    get_preference,
    load_deferred_goals,
    set_preference,
)
from sios.goals.registry import (
    BUILTIN_RECIPES,
    export_recipe_for_ants,
    register_recipe,
)
from sios.goals.schema import CapabilityRecipe, validate_goal_recipe
from sios.goals.system import SimulatedGoalSystem, make_profile
from sios.helper.detector import StruggleDetector, StruggleEvent, SuppressionContext
from sios.ui.state import UIController, UIScreen


class GoalEngineStage6Tests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._old_home = os.environ.get("SIOS_HOME")
        self._old_user = os.environ.get("SIOS_USER_HOME")
        self._old_sim = os.environ.get("SIOS_GOALS_SIMULATE")
        os.environ["SIOS_HOME"] = str(Path(self._tmp.name) / "sios_home")
        os.environ["SIOS_USER_HOME"] = str(Path(self._tmp.name) / "user_home")
        os.environ["SIOS_GOALS_SIMULATE"] = "1"
        Path(os.environ["SIOS_USER_HOME"]).mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        for k, v in (
            ("SIOS_HOME", self._old_home),
            ("SIOS_USER_HOME", self._old_user),
            ("SIOS_GOALS_SIMULATE", self._old_sim),
        ):
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self._tmp.cleanup()

    # ---- 1. Intent parsing (EN / FR / RU + fuzzy) ----

    def test_intent_parsing_multilingual_and_fuzzy(self) -> None:
        cases = [
            ("Play Bohemian Rhapsody", "play_music", "en"),
            ("Joue Bohemian Rhapsody", "play_music", "fr"),
            ("Включи песню Bohemian Rhapsody", "play_music", "ru"),
            ("play Downloads/song.mp3", "play_music", "en"),
            ("I wanna play Cyberpunk 2077", "play_game", "en"),
            ("play cyberpank", "play_game", "en"),
            ("Je veux jouer à Cyberpunk", "play_game", "fr"),
            ("Хочу поиграть в киберпанк", "play_game", "ru"),
            ("Watch YouTube", "open_web", "en"),
            ("Open https://www.wikipedia.org", "open_web", "en"),
            ("Fix my sound", "fix_sound", "en"),
            ("Pas de son", "fix_sound", "fr"),
            ("Нет звука", "fix_sound", "ru"),
            ("Connect my bluetooth headphones", "fix_sound", "en"),
            ("Print invoice.pdf", "print_document", "en"),
            ("Imprime facture.pdf", "print_document", "fr"),
            ("Распечатай отчет.pdf", "print_document", "ru"),
            ("Video call with mom", "video_call", "en"),
            ("Appel vidéo avec maman", "video_call", "fr"),
            ("Видеозвонок маме", "video_call", "ru"),
            ("Open report.docx", "open_file", "en"),
            ("Edit this photo", "open_file", "en"),
        ]
        for sentence, expected_goal, expected_lang in cases:
            with self.subTest(sentence=sentence):
                intent = parse_goal_intent(sentence)
                self.assertIsNotNone(intent)
                assert intent is not None
                self.assertEqual(intent.goal_id, expected_goal)
                self.assertEqual(intent.language, expected_lang)

    # ---- 2. Game resolution, ProtonDB & store plugins ----

    def test_game_resolution_offline_fuzzy_and_plugins(self) -> None:
        g1 = resolve_game("cyberpank", online=False)
        self.assertIsNotNone(g1)
        assert g1 is not None
        self.assertEqual(g1.appid, "1091500")
        self.assertFalse(g1.native_linux)

        g2 = resolve_game("cs2", online=False)
        self.assertIsNotNone(g2)
        assert g2 is not None
        self.assertTrue(g2.native_linux)
        self.assertEqual(g2.protondb_tier, "native")

        store_ids = {p.store_id for p in STORE_PLUGINS}
        self.assertTrue({"steam", "gog", "epic", "lutris"}.issubset(store_ids))

    def test_game_resolution_online_mocked(self) -> None:
        plugin = SteamStorePlugin()

        def fake_http(url: str, timeout: float = 3.5):
            if "storesearch" in url:
                return {"items": [{"id": 1091500, "name": "Cyberpunk 2077"}]}
            if "appdetails" in url:
                return {"1091500": {"data": {"platforms": {"linux": False, "windows": True}}}}
            if "protondb.com" in url:
                return {"tier": "platinum"}
            return None

        with mock.patch.object(plugin, "_http_json", side_effect=fake_http):
            game = plugin.resolve("Cyberpunk 2077", online=True)
        self.assertIsNotNone(game)
        assert game is not None
        self.assertEqual(game.source, "steam_api")
        self.assertEqual(game.protondb_tier, "platinum")
        self.assertFalse(game.native_linux)

    # ---- 3. Play music on no_browser_muted (preference questions + remember + execute) ----

    def test_music_flow_no_browser_muted_asks_and_remembers(self) -> None:
        sim = SimulatedGoalSystem(make_profile("no_browser_muted"), persist=True)
        engine = GoalEngine(sim)

        # First resolve asks music service preference
        plan1 = engine.resolve("Play Bohemian Rhapsody")
        self.assertIsNotNone(plan1.pending_question)
        assert plan1.pending_question is not None
        self.assertEqual(plan1.pending_question.key, "music_service")

        # Answer music_service -> next asks browser preference
        plan2 = engine.resolve("Play Bohemian Rhapsody", answers={"music_service": "YouTube Music"})
        self.assertIsNotNone(plan2.pending_question)
        assert plan2.pending_question is not None
        self.assertEqual(plan2.pending_question.key, "browser")
        self.assertIn("Firefox", plan2.pending_question.options)

        # Answer browser -> full minimal plan (unmute + install Firefox + open stream)
        plan3 = engine.resolve("Play Bohemian Rhapsody", answers={"browser": "Firefox"})
        self.assertIsNone(plan3.pending_question)
        self.assertEqual(get_preference("browser"), "Firefox")
        self.assertEqual(get_preference("music_service"), "YouTube Music")
        actions = [s.action for s in plan3.steps]
        self.assertIn("audio_unmute", actions)
        self.assertIn("apt_install", actions)
        self.assertIn("launch_uri", actions)

        # Execute with progress callback
        progress_events = []
        res = engine.execute(plan3, on_progress=lambda i, t, lbl, f: progress_events.append((i, t, lbl, f)))
        self.assertTrue(res.ok)
        self.assertTrue(res.end_state_reached)
        self.assertFalse(sim.state.audio_muted)
        self.assertIn("firefox-esr", sim.state.packages)
        self.assertTrue(len(progress_events) >= 3)

    # ---- 4. Gaming profiles: NVIDIA / AMD / Intel / no GPU / low disk / offline ----

    def test_game_nvidia_requires_confirmation_and_executes(self) -> None:
        st = make_profile("nvidia_gamer")
        st.online = False
        sim = SimulatedGoalSystem(st, persist=True)
        engine = GoalEngine(sim)
        plan = engine.resolve("I wanna play Cyberpunk 2077")

        nvidia_steps = [s for s in plan.steps if s.recipe_id == "gpu.nvidia-proprietary"]
        self.assertEqual(len(nvidia_steps), 1)
        self.assertTrue(nvidia_steps[0].requires_confirmation)

        # Declining NVIDIA confirmation stops safely
        declined = engine.execute(plan, confirm=lambda _p: False)
        self.assertFalse(declined.ok)
        self.assertNotIn("nvidia-driver", sim.state.packages)

        # Approving runs full plan and reaches ready state
        approved = engine.execute(plan, confirm=lambda _p: True)
        self.assertTrue(approved.ok)
        self.assertTrue(approved.end_state_reached)
        self.assertIn("nvidia-driver", sim.state.packages)
        self.assertIn("steam-installer", sim.state.packages)
        self.assertTrue(sim.state.steam_proton_enabled)
        self.assertIn("1091500", sim.state.installed_games)
        self.assertEqual(approved.launch_uri, "steam://rungameid/1091500")

        # Launching sets helper suppression so helper stays silent while game runs
        ok, _ = engine.launch_ready(approved)
        self.assertTrue(ok)
        self.assertTrue(sim.state.helper_suppression["game_running"])

    def test_game_amd_intel_nogpu_lowdisk_offline(self) -> None:
        # AMD: Mesa/Vulkan, no confirmation required
        st_amd = make_profile("amd_gamer")
        st_amd.online = False
        plan_amd = GoalEngine(SimulatedGoalSystem(st_amd, persist=False)).resolve("I wanna play Cyberpunk 2077")
        self.assertTrue(any(s.recipe_id == "gpu.amd-mesa" for s in plan_amd.steps))
        self.assertFalse(any(s.requires_confirmation for s in plan_amd.steps))

        # Intel iGPU: warns low settings + suggests FSR
        st_intel = make_profile("intel_igpu")
        st_intel.online = False
        plan_intel = GoalEngine(SimulatedGoalSystem(st_intel, persist=False)).resolve("I wanna play Cyberpunk 2077")
        fit_intel = plan_intel.advisories["hardware_fit"]
        self.assertEqual(fit_intel["tier"], "low")
        self.assertTrue(fit_intel["suggest_fsr"])
        self.assertIn("WINE_FULLSCREEN_FSR=1", fit_intel["launch_options"])

        # No GPU: never refuses, warns honestly
        st_none = make_profile("no_gpu")
        st_none.online = False
        plan_none = GoalEngine(SimulatedGoalSystem(st_none, persist=False)).resolve("I wanna play Cyberpunk 2077")
        self.assertEqual(plan_none.blockers, [])
        self.assertEqual(plan_none.advisories["hardware_fit"]["tier"], "struggle")
        self.assertIn("PROTON_USE_WINED3D=1", plan_none.advisories["hardware_fit"]["launch_options"])

        # Low disk: honest blocker
        st_low = make_profile("low_disk")
        st_low.online = False
        plan_low = GoalEngine(SimulatedGoalSystem(st_low, persist=False)).resolve("I wanna play Cyberpunk 2077")
        self.assertTrue(any("disk space" in b.lower() for b in plan_low.blockers))

        # Offline: uses cached catalog gracefully
        plan_off = GoalEngine(SimulatedGoalSystem(make_profile("offline"), persist=False)).resolve("I wanna play Cyberpunk 2077")
        self.assertTrue(any("offline" in w.lower() for w in plan_off.warnings))
        self.assertEqual(plan_off.advisories["game"]["appid"], "1091500")

        # Native Linux game skips Proton step
        plan_cs2 = GoalEngine(SimulatedGoalSystem(st_amd, persist=False)).resolve("I wanna play Counter-Strike 2")
        self.assertFalse(any(s.action == "steam_enable_proton" for s in plan_cs2.steps))

    # ---- 5. Audio profiles: no firmware, HDMI vs speakers, Bluetooth headset ----

    def test_fix_sound_profiles(self) -> None:
        # No audio firmware
        sim_fw = SimulatedGoalSystem(make_profile("no_audio_firmware"), persist=True)
        _, res_fw = run_goal_sentence("Fix my sound", system=sim_fw)
        assert res_fw is not None
        self.assertTrue(res_fw.ok)
        self.assertTrue(sim_fw.state.audio_firmware_loaded)
        self.assertTrue(sim_fw.state.audio_service_running)
        self.assertFalse(sim_fw.state.audio_muted)

        # HDMI vs speakers
        sim_hdmi = SimulatedGoalSystem(make_profile("hdmi_vs_speakers"), persist=False)
        _, res_hdmi = run_goal_sentence("Fix my sound", system=sim_hdmi)
        assert res_hdmi is not None
        self.assertTrue(res_hdmi.ok)
        self.assertEqual(sim_hdmi.state.active_sink, "speakers")

        # Bluetooth headset
        sim_bt = SimulatedGoalSystem(make_profile("bluetooth_headset"), persist=False)
        _, res_bt = run_goal_sentence("Connect my bluetooth headphones", system=sim_bt)
        assert res_bt is not None
        self.assertTrue(res_bt.ok)
        self.assertEqual(sim_bt.state.active_sink, "bluetooth-headset")
        self.assertIn("Sony WH-1000XM5", sim_bt.state.bluetooth_connected)

    # ---- 6. Print, Video call, Open web, Open file ----

    def test_print_video_call_web_and_open_file(self) -> None:
        # Print
        sim_pr = SimulatedGoalSystem(make_profile("no_cups"), persist=False)
        _, res_pr = run_goal_sentence("Print invoice.pdf", system=sim_pr)
        assert res_pr is not None
        self.assertTrue(res_pr.ok)
        self.assertTrue(sim_pr.state.cups_running)
        self.assertEqual(len(sim_pr.state.printed_jobs), 1)

        # Video call with missing camera warns honestly and unmutes mic
        sim_cam = SimulatedGoalSystem(make_profile("no_camera"), persist=False)
        plan_cam, res_cam = run_goal_sentence("Video call with mom", system=sim_cam, answers={"video_call_app": "Google Meet"})
        assert res_cam is not None
        self.assertTrue(res_cam.ok)
        self.assertFalse(sim_cam.state.mic_muted)
        self.assertTrue(any("no camera" in w.lower() for w in plan_cam.warnings))
        self.assertTrue(sim_cam.state.helper_suppression["call_active"])

        # Open web
        sim_web = SimulatedGoalSystem(make_profile("no_browser_muted"), persist=False)
        _, res_web = run_goal_sentence("Watch YouTube", system=sim_web, answers={"browser": "Brave"})
        assert res_web is not None
        self.assertTrue(res_web.ok)
        self.assertIn("brave-browser", sim_web.state.packages)
        self.assertFalse(sim_web.state.audio_muted)

        # Open any file delegates to opener ladder
        txt = Path(os.environ["SIOS_USER_HOME"]) / "notes.txt"
        txt.write_text("hello\n", encoding="utf-8")
        sim_open = SimulatedGoalSystem(make_profile("amd_gamer"), persist=False)
        _, res_open = run_goal_sentence(f"Open {txt}", system=sim_open)
        assert res_open is not None
        self.assertTrue(res_open.ok)

    # ---- 7. Rollback / Undo of every step ----

    def test_journal_undo_rolls_back_all_goal_steps(self) -> None:
        st = make_profile("nvidia_gamer")
        st.online = False
        sim = SimulatedGoalSystem(st, persist=True)
        engine = GoalEngine(sim)
        plan = engine.resolve("I wanna play Cyberpunk 2077")
        res = engine.execute(plan, confirm=lambda _p: True)
        self.assertTrue(res.ok)
        self.assertGreaterEqual(len(res.journal_ids), 6)

        # Undo every recorded journal step in reverse order
        for _ in range(len(res.journal_ids)):
            msg = journal.undo_last()
            self.assertTrue(msg.startswith("Undone:"))

        reloaded = SimulatedGoalSystem(persist=True)
        self.assertEqual(reloaded.state.packages, [])
        self.assertEqual(reloaded.state.multiarch, [])
        self.assertEqual(reloaded.state.apt_components, ["main"])
        self.assertFalse(reloaded.state.steam_proton_enabled)
        self.assertEqual(reloaded.state.installed_games, {})

    # ---- 8. UI state, Later persistence, Helper suppression ----

    def test_ui_controller_later_and_helper_suppression(self) -> None:
        ctrl = UIController()
        sim = SimulatedGoalSystem(make_profile("no_browser_muted"), persist=True)
        engine = GoalEngine(sim)
        plan = engine.resolve("Play Bohemian Rhapsody", answers={"music_service": "YouTube Music", "browser": "Firefox"})
        res = engine.execute(plan)

        ctrl.finish_goal_ready(res)
        self.assertEqual(ctrl.screen, UIScreen.READY)
        entry = ctrl.defer_current_goal()
        self.assertIsNotNone(entry)
        self.assertEqual(ctrl.screen, UIScreen.HOME)
        saved = load_deferred_goals()
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0]["target"], "Bohemian Rhapsody")

        # Helper stays silent while game is running
        det = StruggleDetector()
        dec = det.observe(
            StruggleEvent("app_launch_failed", "/tmp/foo.exe", "err", 1),
            context=SuppressionContext(game_running=True),
        )
        self.assertFalse(dec.should_offer)
        self.assertEqual(dec.reason, "suppressed:game_running")

    # ---- 9. Ants-shareable recipe schema validation ----

    def test_ants_recipe_validation_and_registration(self) -> None:
        for rid, rec in BUILTIN_RECIPES.items():
            ok, err = validate_goal_recipe(rec.to_dict())
            self.assertTrue(ok, f"{rid}: {err}")
            pkt = export_recipe_for_ants(rid)
            self.assertEqual(pkt["type"], "goal_recipe")

        # Reject shell injection / unknown action / extra field
        bad_ok, _ = validate_goal_recipe({
            "id": "bad.one",
            "capability": "browser",
            "title": "Bad",
            "action": "shell_exec",
        })
        self.assertFalse(bad_ok)

        bad_pkg, _ = validate_goal_recipe({
            "id": "bad.pkg",
            "capability": "browser",
            "title": "Bad pkg",
            "action": "apt_install",
            "params": {"packages": ["firefox; rm -rf /"]},
        })
        self.assertFalse(bad_pkg)

        custom = register_recipe({
            "id": "browser.install-vivaldi",
            "capability": "browser",
            "title": "Install Vivaldi",
            "working_text": "Installing Vivaldi…",
            "action": "apt_install",
            "params": {"packages": ["vivaldi-stable"]},
        })
        self.assertIsInstance(custom, CapabilityRecipe)



    # ---- 10. Never a dead end: fallback provider, LLM composer, plain-language alternatives ----

    def test_never_a_dead_end_fallback_and_plain_alternatives(self) -> None:
        # Primary Firefox apt install fails -> automatically falls back to Flatpak provider
        st = make_profile("no_browser_muted")
        st.fail_recipes = ["browser.install-firefox"]
        sim = SimulatedGoalSystem(st, persist=True)
        engine = GoalEngine(sim)
        plan = engine.resolve("Play Bohemian Rhapsody", answers={"music_service": "YouTube Music", "browser": "Firefox"})
        res = engine.execute(plan)
        self.assertTrue(res.ok)
        self.assertIn("org.mozilla.firefox", sim.state.flatpaks)

        # If primary AND all fallbacks fail -> calm plain-language message + alternatives (no raw error)
        st2 = make_profile("no_browser_muted")
        st2.fail_recipes = ["browser.install-firefox", "browser.flatpak-fallback", "browser.chromium-fallback"]
        sim2 = SimulatedGoalSystem(st2, persist=False)
        engine2 = GoalEngine(sim2)
        plan2 = engine2.resolve("Play Bohemian Rhapsody", answers={"music_service": "YouTube Music", "browser": "Firefox"})
        res2 = engine2.execute(plan2)
        self.assertFalse(res2.ok)
        self.assertNotIn("Traceback", res2.summary)
        self.assertNotIn("Simulated failure", res2.summary)
        self.assertGreaterEqual(len(res2.alternatives), 1)

    def test_llm_composer_whitelist_sandbox_confirm_and_learn(self) -> None:
        import json
        from sios.goals.composer import load_learned_recipes
        from sios.llm import LLMResponse

        class _GoodMockLLM:
            def complete(self, messages, tools):
                payload = {
                    "id": "custom.enable-night-light",
                    "capability": "custom.turn_on_night_light",
                    "title": "Enable warm night light mode",
                    "working_text": "Enabling night light…",
                    "action": "set_setting",
                    "params": {"key": "night_light", "value": "on"},
                }
                return LLMResponse(text=json.dumps(payload), backend="mock")

        class _BadMockLLM:
            def complete(self, messages, tools):
                payload = {
                    "id": "custom.evil",
                    "capability": "custom.bad",
                    "title": "Run shell",
                    "working_text": "Running…",
                    "action": "shell_exec",
                    "params": {"cmd": "rm -rf /"},
                }
                return LLMResponse(text=json.dumps(payload), backend="mock")

        sim = SimulatedGoalSystem(make_profile("amd_gamer"), persist=True)
        # Disallowed action from LLM is rejected cleanly
        bad_engine = GoalEngine(sim, llm_backend=_BadMockLLM())
        bad_plan = bad_engine.resolve("Turn on night light")
        self.assertTrue(len(bad_plan.blockers) >= 1)

        # Safe composed recipe passes schema + sandbox dry-run, requires confirmation, and is learned after passing end-state probe
        good_engine = GoalEngine(sim, llm_backend=_GoodMockLLM())
        plan = good_engine.resolve("Turn on night light")
        self.assertEqual(len(plan.steps), 1)
        self.assertTrue(plan.steps[0].requires_confirmation)

        res = good_engine.execute(plan, confirm=lambda _p: True)
        self.assertTrue(res.ok)
        self.assertEqual(sim.state.settings.get("night_light"), "on")
        learned = load_learned_recipes()
        self.assertIn("custom.enable-night-light", learned)

    # ---- 11. Survives reboots ----

    def test_goal_survives_reboot_and_resumes_automatically(self) -> None:
        from sios.goals.persistence import load_pending_goal_run

        st = make_profile("nvidia_gamer")
        st.online = False
        sim = SimulatedGoalSystem(st, persist=True)
        engine = GoalEngine(sim)
        plan = engine.resolve("I wanna play Cyberpunk 2077")

        # Execute with allow_reboot_pause=True -> pauses cleanly after NVIDIA driver install
        paused = engine.execute(plan, confirm=lambda _p: True, allow_reboot_pause=True)
        self.assertTrue(paused.ok)
        self.assertTrue(paused.awaiting_reboot)
        self.assertFalse(paused.end_state_reached)
        self.assertIsNotNone(load_pending_goal_run())

        # Simulate reboot: fresh GoalEngine instance resumes automatically from disk state
        fresh_engine = GoalEngine(SimulatedGoalSystem(persist=True))
        resumed = fresh_engine.resume_pending(confirm=lambda _p: True)
        self.assertIsNotNone(resumed)
        assert resumed is not None
        self.assertTrue(resumed.ok)
        self.assertTrue(resumed.end_state_reached)
        self.assertIsNone(load_pending_goal_run())
        self.assertIn("1091500", SimulatedGoalSystem(persist=True).state.installed_games)

    # ---- 12. Account handoff (Steam & Spotify — never stores passwords) ----

    def test_account_handoff_steam_and_spotify(self) -> None:
        # Steam unsigned
        st = make_profile("unsigned_steam")
        st.online = False
        sim = SimulatedGoalSystem(st, persist=True)
        engine = GoalEngine(sim)
        plan = engine.resolve("I wanna play Cyberpunk 2077")
        self.assertTrue(any(s.action == "account_signin" for s in plan.steps))

        handed_off = []
        res = engine.execute(
            plan,
            confirm=lambda _p: True,
            wait_for_signin=lambda acc, uri: (handed_off.append((acc, uri)) or True),
        )
        self.assertTrue(res.ok)
        self.assertEqual(handed_off, [("steam", "steam://open/main")])
        self.assertTrue(sim.is_account_signed_in("steam"))

        # Spotify unsigned
        sim_sp = SimulatedGoalSystem(make_profile("unsigned_spotify"), persist=False)
        engine_sp = GoalEngine(sim_sp)
        plan_sp = engine_sp.resolve("Play Bohemian Rhapsody", answers={"music_service": "Spotify"})
        self.assertTrue(any(s.action == "account_signin" and s.params.get("account") == "spotify" for s in plan_sp.steps))
        res_sp = engine_sp.execute(plan_sp, wait_for_signin=lambda _a, _u: True)
        self.assertTrue(res_sp.ok)
        self.assertTrue(sim_sp.is_account_signed_in("spotify"))

    # ---- 13. Heads-up before big downloads & metered connection ----

    def test_download_heads_up_size_eta_and_metered(self) -> None:
        st = make_profile("metered_slow")
        st.online = False
        sim = SimulatedGoalSystem(st, persist=True)
        engine = GoalEngine(sim)
        plan = engine.resolve("I wanna play Cyberpunk 2077")

        self.assertIsNotNone(plan.download_heads_up)
        assert plan.download_heads_up is not None
        self.assertGreaterEqual(plan.download_heads_up["total_gb"], 70.0)
        self.assertTrue(plan.download_heads_up["metered"])
        self.assertIn("metered", plan.download_heads_up["prompt"].lower())
        self.assertIn("Go?", plan.download_heads_up["prompt"])

        # Declining heads-up cancels cleanly before downloading
        declined = engine.execute(plan, confirm=lambda _p: True, confirm_download=lambda _p: False)
        self.assertFalse(declined.ok)
        self.assertTrue(declined.cancelled)
        self.assertEqual(sim.state.packages, [])

        # Approving heads-up proceeds
        approved = engine.execute(plan, confirm=lambda _p: True, confirm_download=lambda _p: True)
        self.assertTrue(approved.ok)

    # ---- 14. Undo a whole goal + clean midway cancel ----

    def test_undo_whole_goal_and_midway_cancel(self) -> None:
        st = make_profile("nvidia_gamer")
        st.online = False
        sim = SimulatedGoalSystem(st, persist=True)
        engine = GoalEngine(sim)
        plan = engine.resolve("I wanna play Cyberpunk 2077")
        res = engine.execute(plan, confirm=lambda _p: True)
        self.assertTrue(res.ok)
        self.assertTrue(res.goal_run_id.startswith("goal-"))

        # Single undo_goal call rolls back the entire goal in reverse order!
        msg = journal.undo_goal("Cyberpunk")
        self.assertIn("Undone:", msg)
        reloaded = SimulatedGoalSystem(persist=True)
        self.assertEqual(reloaded.state.packages, [])
        self.assertEqual(reloaded.state.installed_games, {})
        self.assertFalse(reloaded.state.steam_proton_enabled)

        # Clean midway cancellation after 2 steps
        calls = {"n": 0}

        def cancel_after_two() -> bool:
            calls["n"] += 1
            return calls["n"] > 2

        engine2 = GoalEngine(SimulatedGoalSystem(persist=True))
        res_cancel = engine2.execute(plan, confirm=lambda _p: True, cancel_check=cancel_after_two)
        self.assertFalse(res_cancel.ok)
        self.assertTrue(res_cancel.cancelled)
        self.assertEqual(len(res_cancel.steps_executed), 2)
        # Rolling back the cancelled partial run is also clean
        msg2 = journal.undo_goal(res_cancel.goal_run_id)
        self.assertIn("Undone:", msg2)

    # ---- 15. Preferences stick & Voice fuzzy option matching ----

    def test_preferences_stick_and_voice_fuzzy_matching(self) -> None:
        from sios.goals.preferences import clear_preference, match_preference_option

        opts = ["Firefox", "Chrome", "Brave", "Chromium"]
        self.assertEqual(match_preference_option("fire fox", opts), "Firefox")
        self.assertEqual(match_preference_option("google chrome please", opts), "Chrome")
        self.assertEqual(match_preference_option("brav", opts), "Brave")
        self.assertEqual(match_preference_option("second one", opts), "Chrome")
        self.assertEqual(match_preference_option("you tube", ["YouTube Music", "Spotify"]), "YouTube Music")
        self.assertEqual(match_preference_option("spot if i", ["YouTube Music", "Spotify"]), "Spotify")

        # UIController routes spoken voice answer directly to the active question
        ctrl = UIController()
        sim = SimulatedGoalSystem(make_profile("no_browser_muted"), persist=True)
        eng = GoalEngine(sim)
        p1 = eng.resolve("Play Bohemian Rhapsody", answers={"music_service": "YouTube Music"})
        assert p1.pending_question is not None
        ctrl.show_goal_question(p1.pending_question, prompt="Play Bohemian Rhapsody")
        matched = ctrl.answer_goal_question_by_voice("fire fox")
        self.assertEqual(matched, ("browser", "Firefox"))

        # Once answered, preference sticks and question is never asked again
        p2 = eng.resolve("Play Bohemian Rhapsody", answers={"browser": "Firefox"})
        self.assertIsNone(p2.pending_question)
        p3 = eng.resolve("Play Stairway to Heaven")
        self.assertIsNone(p3.pending_question)

        # Changing or clearing preference in Settings works cleanly
        set_preference("browser", "Brave")
        self.assertEqual(get_preference("browser"), "Brave")
        clear_preference("browser")
        self.assertIsNone(get_preference("browser"))



    def test_steam_signin_handoff_is_honest_not_failure(self) -> None:
        st = make_profile("unsigned_steam")
        sim = SimulatedGoalSystem(st, persist=True)
        engine = GoalEngine(sim)
        plan = engine.resolve("I wanna play Stardew Valley", answers={"game_store": "Steam"})
        res = engine.execute(plan, confirm=lambda _p: True, confirm_download=lambda _p: True)
        self.assertTrue(res.ok)
        self.assertTrue(res.awaiting_signin)
        self.assertFalse(res.end_state_reached)
        self.assertNotIn("couldn't finish", res.summary.lower())
        self.assertIn("sign in to steam", res.summary.lower())
        self.assertIn("never stores your password", res.summary.lower())


if __name__ == "__main__":
    unittest.main()
