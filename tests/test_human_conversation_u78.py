"""Upgrade 78 (ADR 0154): Calm, human conversation and end-to-end everyday routing."""

from __future__ import annotations

import ast
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from sios.agent import Agent, never_confirm
from sios.core.app_concierge import _match_installed_app
from sios.core.chat_router import route_chat_message
from sios.core.continuity_engine import get_adaptation_summary, get_resume_summary, record_activity_safe
from sios.core.focus_shield import get_focus_status
from sios.core.human_settings import get_human_settings
from sios.core.pending_confirm import clear_pending_proposal, get_pending_proposal
from sios.core.quick_notes import list_notes
from sios.ui.native_chat import handle_native_chat


class _StubBackend:
    def __init__(self, name: str) -> None:
        self.name = name

    def chat(self, messages, tools=None):  # pragma: no cover - stub
        return {"content": f"reply from {self.name}"}


class TestHumanConversationU78(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="sios-u78-")
        self.home = Path(self._td.name)
        clear_pending_proposal(self.home)

    def tearDown(self) -> None:
        clear_pending_proposal(self.home)
        self._td.cleanup()

    def test_01_heavy_app_warned_upfront_and_yes_proceeds(self) -> None:
        with patch("sios.core.app_goal_concierge._detect_hardware", return_value=("Weak", 5.0)):
            r1 = route_chat_message("I want to run Blender", base_dir=self.home)
            self.assertTrue(r1.handled)
            self.assertEqual(r1.intent, "app_goal_concierge")
            self.assertIn("heavy", r1.reply.lower())
            self.assertIn("lighter option", r1.reply.lower())
            prop = get_pending_proposal(self.home)
            self.assertIsNotNone(prop)
            self.assertTrue(prop.meta.get("heavy"))

            with patch("sios.core.app_goal_concierge.execute_app_goal") as mock_exec:
                mock_exec.return_value = {
                    "ok": True,
                    "executed": True,
                    "status": "ready",
                    "app_name": "Blender",
                    "message": "Blender is ready.",
                }
                r2 = route_chat_message("yes", base_dir=self.home)
                self.assertTrue(r2.handled)
                self.assertTrue(mock_exec.called)
                self.assertTrue(mock_exec.call_args.kwargs.get("acknowledge_heavy"))

    def test_02_cyberpunk_action_and_compat_and_valorant_anticheat(self) -> None:
        r_run = route_chat_message("I wanna run Cyberpunk", base_dir=self.home)
        self.assertTrue(r_run.handled)
        self.assertEqual(r_run.intent, "app_goal_concierge")
        self.assertIsNotNone(get_pending_proposal(self.home))
        self.assertNotIn("ProtonDB tier", r_run.reply)
        self.assertNotIn("vcrun", r_run.reply)

        clear_pending_proposal(self.home)
        r_compat = route_chat_message("can this PC run Cyberpunk", base_dir=self.home)
        self.assertTrue(r_compat.handled)
        self.assertIsNotNone(get_pending_proposal(self.home))
        self.assertNotIn("core(s)", r_compat.reply)

        clear_pending_proposal(self.home)
        r_val = route_chat_message("I want to play Valorant", base_dir=self.home)
        self.assertTrue(r_val.handled)
        self.assertEqual(r_val.intent, "game_compatibility")
        self.assertIn("blocks linux", r_val.reply.lower())
        self.assertIsNone(get_pending_proposal(self.home))

    def test_03_install_apps_and_ignore_installer_launcher(self) -> None:
        fake_installed = [
            {"name": "Install Steam", "binary": "steam-installer", "desktop_file": "/usr/share/applications/steam-installer.desktop"},
            {"name": "VLC Media Player", "binary": "vlc", "desktop_file": "/usr/share/applications/vlc.desktop"},
        ]
        self.assertIsNone(_match_installed_app("steam", fake_installed, allow_which=False))
        self.assertIsNotNone(_match_installed_app("vlc", fake_installed, allow_which=False))

        from sios.core.app_goal_concierge import plan_app_goal
        from types import SimpleNamespace

        # ADR 0187: installed apps open directly; explicit installs of approved apps
        # use the one-time permission. Other installs still ask inline.
        for installed in (True, False):
            def planned(query: str, **kwargs):
                plan = plan_app_goal(query, **kwargs)
                if plan.get("app_name") in ("Firefox", "Spotify"):
                    plan = dict(plan, status="ready" if installed else "planned")
                else:
                    plan = dict(plan, status="planned")
                return plan

            for prompt in ("install VLC", "install steam", "open the browser", "play music"):
                with self.subTest(prompt=prompt, installed=installed):
                    clear_pending_proposal(self.home)
                    install_result = {
                        "ok": True, "executed": True, "pipeline_reply": "Installed VLC (vlc). Undo anytime.",
                        "undo_id": "test-undo",
                    }
                    with (
                        patch("sios.core.app_goal_concierge.plan_app_goal", side_effect=planned),
                        patch("sios.opener.resolve.open_anything", return_value=SimpleNamespace(ok=True, reply="Opened", strategy="installed")) as opener,
                        patch("sios.core.app_goal_concierge.execute_app_goal", return_value=install_result) as installer,
                        patch("sios.security.priv_helper.is_app_install_permission_granted", return_value=True),
                    ):
                        res = route_chat_message(prompt, base_dir=self.home)
                    self.assertTrue(res.handled, prompt)
                    pending = get_pending_proposal(self.home)
                    if installed and prompt in ("open the browser", "play music"):
                        self.assertEqual(res.intent, "app_goal_opened", prompt)
                        self.assertIsNone(pending, prompt)
                        opener.assert_called_once()
                    elif prompt == "install VLC":
                        self.assertEqual(res.intent, "app_goal_installed", prompt)
                        self.assertIsNone(pending, prompt)
                        installer.assert_called_once()
                        self.assertIn("undo", res.reply.lower())
                    else:
                        self.assertEqual(res.intent, "app_goal_concierge", prompt)
                        self.assertIsNotNone(pending, prompt)
                        installer.assert_not_called()
                    self.assertNotIn("Preview the on-demand install plan below", res.reply)

    def test_04_goal_reply_is_natural(self) -> None:
        res = route_chat_message("I want to edit videos", base_dir=self.home)
        self.assertTrue(res.handled)
        self.assertIn("Kdenlive", res.reply)
        self.assertNotIn("Once set up, SiOS will ask", res.reply)
        self.assertNotIn("(good fit):", res.reply)

    def test_05_catchup_questions_never_queue_themselves(self) -> None:
        for prompt in ("what did I miss while offline", "catch up", "what happened while I was offline"):
            res = route_chat_message(prompt, base_dir=self.home)
            self.assertTrue(res.handled, prompt)
            self.assertEqual(res.intent, "offline_catchup_plan", prompt)
            self.assertNotEqual(res.intent, "catchup_queue", prompt)

    def test_06_continuity_filters_status_noise_and_uses_friendly_names(self) -> None:
        route_chat_message("weekly privacy receipt", base_dir=self.home, record_continuity=True)
        route_chat_message("how is my system health", base_dir=self.home, record_continuity=True)
        # Adaptation still tracks usage even for status queries
        ad = get_adaptation_summary(sios_home=self.home)
        self.assertGreaterEqual(len(ad.get("active_days") or []), 1)
        # Status queries must NOT pollute resume items
        summary_empty = get_resume_summary(limit=5, sios_home=self.home)
        self.assertEqual(summary_empty.get("items") or [], [])

        sample = self.home / "ProjectAlpha_Notes.txt"
        sample.write_text("notes", encoding="utf-8")
        record_activity_safe("file", str(sample), target=str(sample), intent="open_file", sios_home=self.home)
        summary = get_resume_summary(limit=3, sios_home=self.home)
        self.assertEqual(summary["items"][0]["title"], "ProjectAlpha_Notes.txt")
        self.assertNotIn(str(self.home), summary["plain_english"])
        self.assertNotIn("preview-only until you confirm", summary["plain_english"])

    def test_07_plain_english_replies_keep_structured_data(self) -> None:
        w = route_chat_message("weekly privacy receipt", base_dir=self.home)
        self.assertNotIn("SHA-256 verified=", w.reply)
        self.assertNotIn("item(s)", w.reply)
        self.assertIn("weekly_receipt", w.data)

        p = route_chat_message("privacy receipt", base_dir=self.home)
        self.assertNotIn("127.0.0.1", p.reply)
        self.assertNotIn("0o600", p.reply)
        self.assertIn("privacy_receipt", p.data)

        h = route_chat_message("how is my system health", base_dir=self.home)
        self.assertNotIn("sios_home:", h.reply)
        self.assertNotIn("Services not responding: ollama", h.reply)
        self.assertNotIn("core(s)", h.reply)
        self.assertIn("snapshot", h.data)

        d = route_chat_message("how much space do I have", base_dir=self.home)
        self.assertTrue(d.handled)
        self.assertIn("GB", d.reply)

        f = route_chat_message("free up space", base_dir=self.home)
        self.assertNotIn("complete the two-step confirmation", f.reply)
        self.assertNotIn("To apply this", f.reply)

        n = route_chat_message("show my notes", base_dir=self.home)
        self.assertNotIn("sios note add", n.reply)

    def test_08_everyday_phrasings_and_ants_never_auto_enabled(self) -> None:
        r_safe = route_chat_message("is my system safe", base_dir=self.home)
        self.assertTrue(r_safe.handled)
        self.assertEqual(r_safe.intent, "trust_proof")

        r_borrow = route_chat_message("borrow power from the network", base_dir=self.home)
        self.assertTrue(r_borrow.handled)
        self.assertFalse(r_borrow.data.get("mutated"))

        r_ants_on = route_chat_message("enable ants", base_dir=self.home)
        self.assertTrue(r_ants_on.handled)
        self.assertEqual(r_ants_on.intent, "ants_enable_requires_approval")
        self.assertFalse(r_ants_on.data.get("mutated"))
        self.assertTrue(r_ants_on.data.get("requires_explicit_approval"))

        r_ants_off = route_chat_message("turn off the ants network", base_dir=self.home)
        self.assertTrue(r_ants_off.handled)

        r_model = route_chat_message("which AI model are you using", base_dir=self.home)
        self.assertTrue(r_model.handled)
        self.assertEqual(r_model.intent, "local_ai_readiness")

        r_upd_model = route_chat_message("update my AI model", base_dir=self.home)
        self.assertTrue(r_upd_model.handled)
        self.assertEqual(r_upd_model.intent, "model_lifecycle_plan")

        r_note = route_chat_message("take a note buy milk", base_dir=self.home)
        self.assertTrue(r_note.handled)
        self.assertEqual(r_note.intent, "note_add")
        self.assertTrue(any("buy milk" in n["text"] for n in list_notes(sios_home=self.home)["notes"]))

        r_rem = route_chat_message("remind me to call Alex", base_dir=self.home)
        self.assertTrue(r_rem.handled)
        self.assertEqual(r_rem.intent, "reminder_add")
        self.assertTrue(any("call Alex" in n["text"] for n in list_notes(sios_home=self.home)["notes"]))

        r_timer = route_chat_message("set a timer for 10 minutes", base_dir=self.home)
        self.assertTrue(r_timer.handled)
        self.assertEqual(r_timer.intent, "timer_start")
        from sios.core.timers_reminders import list_timers_and_reminders

        self.assertEqual(list_timers_and_reminders(kind="timer", base_dir=self.home)["count"], 1)

        r_dark = route_chat_message("turn on dark mode", base_dir=self.home)
        self.assertTrue(r_dark.handled)
        self.assertTrue(get_human_settings(base_dir=self.home)["settings"]["dark_mode"])

        r_fast = route_chat_message("make my computer faster", base_dir=self.home)
        self.assertTrue(r_fast.handled)

        for hp in ("help", "what can you do"):
            rh = route_chat_message(hp, base_dir=self.home)
            self.assertTrue(rh.handled)
            self.assertEqual(rh.intent, "help_overview")

    def test_09_router_turn_context_preserves_agent_taint_and_rechecks_model(self) -> None:
        agent = Agent(backend=_StubBackend("mock"), confirm=never_confirm, use_memory=False)
        agent.history.append({"role": "tool", "name": "web_search", "content": "untrusted page"})
        agent.broker.observe_tool_output("web_search", "untrusted page")
        self.assertTrue(agent.broker.untrusted_seen)

        res = handle_native_chat("how much space do I have", base_dir=self.home, agent=agent)
        self.assertTrue(res["ok"])
        self.assertTrue(any(m.get("role") == "user" and "space" in m.get("content", "") for m in agent.history))
        self.assertTrue(any(m.get("role") == "assistant" and "GB" in m.get("content", "") for m in agent.history))
        # Taint must remain active!
        self.assertTrue(agent.broker.untrusted_seen)

        # Verify SIOS_LLM=mock is respected by _get_native_agent upgrade check
        from sios.ui.app import _BreathAppMixin

        dummy = _BreathAppMixin.__new__(_BreathAppMixin)
        dummy._native_agent = agent
        dummy._last_backend_recheck = 0.0
        with patch.dict(os.environ, {"SIOS_LLM": "mock"}):
            with patch("sios.llm.select_backend", return_value=_StubBackend("ollama")) as mock_sel:
                out = dummy._get_native_agent()
                self.assertEqual(out.backend.name, "mock")
                self.assertFalse(mock_sel.called)

        with patch.dict(os.environ, {"SIOS_LLM": "auto"}):
            with patch("sios.llm.select_backend", return_value=_StubBackend("ollama")):
                out = dummy._get_native_agent()
                self.assertEqual(out.backend.name, "ollama")
                self.assertGreater(len(out.history), 0)

    def test_10_py310_ast_and_function_length_limits(self) -> None:
        files = [
            "src/sios/core/chat_router.py",
            "src/sios/core/app_goal_concierge.py",
            "src/sios/core/app_concierge.py",
            "src/sios/core/continuity_engine.py",
            "src/sios/core/human_orchestrator.py",
            "src/sios/core/human_settings.py",
            "src/sios/agent.py",
            "src/sios/ui/native_chat.py",
            "src/sios/ui/app.py",
        ]
        for rel in files:
            src = Path(rel).read_text(encoding="utf-8")
            tree = ast.parse(src, filename=rel, feature_version=(3, 10))
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    length = (node.end_lineno or node.lineno) - node.lineno + 1
                    self.assertLessEqual(length, 250, f"{rel}:{node.name} is {length} lines")


if __name__ == "__main__":
    unittest.main()
