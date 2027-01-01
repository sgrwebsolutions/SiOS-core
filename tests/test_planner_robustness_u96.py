"""Upgrade 96 (ADR 0172): Planner robustness, multi-step hijack guard, bounded latency & escalation."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import time
import unittest

from sios.core.chat_router import route_chat_message
from sios.core.local_planner import (
    LOW_CONFIDENCE_THRESHOLD,
    PLANNER_TIER_BUDGETS_S,
    can_escalate_planner_model,
    clear_planner_cache,
    planner_budget_for_tier,
    propose_local_ai_plan,
    score_plan_confidence,
    validate_proposed_chain,
)
from sios.core.multilingual_fastpath import is_multistep_request
from sios.core.pending_confirm import get_pending_proposal
from sios.ui.command_overlay import set_overlay_thinking, start_overlay_still_thinking_timer
from sios.ui.voice_overlay import VoiceOverlayController


class _FakeLabel:
    def __init__(self) -> None:
        self.text = ""
        self.visible = False

    def set_label(self, txt: str) -> None:
        self.text = txt

    def set_visible(self, vis: bool) -> None:
        self.visible = vis


class _FakeHandles:
    def __init__(self) -> None:
        self.voice_status_lbl = _FakeLabel()


class TestStructuralMultistepDetector(unittest.TestCase):
    def test_detects_en_fr_ru_sequencers_and_conjunctions(self) -> None:
        positives = [
            "create folder Receipts in Documents then move pdfs from Downloads there",
            "mute audio and also open calculator",
            "1. create folder Notes in Desktop 2. remind me at 4pm",
            "check disk space -> clean temporary files",
            "crée un dossier Factures dans Documents puis ouvre la calculatrice",
            "baisse la luminosité et active le mode sombre",
            "создай папку Отчеты в Документах, затем перенеси туда файлы",
            "выключи звук и напомни мне через час",
        ]
        for msg in positives:
            self.assertTrue(is_multistep_request(msg), f"Expected multi-step: {msg}")

    def test_does_not_misclassify_single_step_requests(self) -> None:
        negatives = [
            "mute audio",
            "turn on do not disturb",
            "copy and paste shortcut",
            "check disk space",
            "active le mode sombre",
            "ne pas déranger",
            "выключи звук",
            "не беспокоить",
        ]
        for msg in negatives:
            self.assertFalse(is_multistep_request(msg), f"Expected single-step: {msg}")


class TestMultistepHijackPrevention(unittest.TestCase):
    def setUp(self) -> None:
        clear_planner_cache()

    def test_multistep_with_recovery_keyword_routes_to_planner_not_file_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            (home / "Documents").mkdir(parents=True)
            base = Path(td) / "sios_home"
            base.mkdir(parents=True)

            stub_calls: list[str] = []

            def stub_llm(prompt: str) -> str:
                stub_calls.append(prompt)
                return json.dumps(
                    {
                        "steps": [
                            {"action": "chain_create_folder", "args": {"folder_name": "Recovered", "parent": "Documents"}},
                            {"action": "chain_reminder", "args": {"text": "review draft at 5pm"}},
                        ]
                    }
                )

            res = route_chat_message(
                "recover my deleted draft folder and then remind me to review it at 5pm",
                base_dir=base,
                home_dir=home,
                llm_planner_fn=stub_llm,
            )
            self.assertTrue(res.handled)
            self.assertEqual(res.intent, "local_ai_plan")
            self.assertGreaterEqual(len(stub_calls), 1)
            self.assertFalse((home / "Documents" / "Recovered").exists(), "Turn 1 must be non-mutating")
            self.assertIsNotNone(get_pending_proposal(base))


class TestBoundedLatencyAndStillThinking(unittest.TestCase):
    def setUp(self) -> None:
        clear_planner_cache()

    def test_tier_budgets_match_weak_and_standard(self) -> None:
        nano_b, _, _, _ = planner_budget_for_tier(tier="nano", ram_mb=1024)
        lite_b, _, _, _ = planner_budget_for_tier(tier="lite", ram_mb=4096)
        std_b, _, _, _ = planner_budget_for_tier(tier="standard", ram_mb=8192)
        self.assertEqual(nano_b, PLANNER_TIER_BUDGETS_S["nano"])
        self.assertEqual(lite_b, 4.0)
        self.assertEqual(std_b, 4.0)

    def test_timeout_returns_graceful_fallback_with_options_and_skips_repair(self) -> None:
        calls = 0

        def slow_stub(_prompt: str) -> str:
            nonlocal calls
            calls += 1
            time.sleep(1.0)
            return "{}"

        res = propose_local_ai_plan(
            "organize my project files and set a timer",
            llm_fn=slow_stub,
            timeout_s=0.25,
            use_cache=False,
        )
        self.assertFalse(res.valid)
        self.assertTrue(res.timed_out)
        self.assertEqual(res.rejection_reason, "timeout")
        self.assertEqual(calls, 1)
        self.assertIn("1.", res.fallback_reply)
        self.assertIn("2.", res.fallback_reply)
        self.assertIn("3.", res.fallback_reply)

    def test_repair_skipped_when_insufficient_budget_remains(self) -> None:
        calls = 0

        def malformed_slow_stub(_prompt: str) -> str:
            nonlocal calls
            calls += 1
            time.sleep(0.35)
            return "not valid json"

        res = propose_local_ai_plan(
            "create folder Drafts in Documents",
            llm_fn=malformed_slow_stub,
            timeout_s=0.5,
            use_cache=False,
            allow_escalation=False,
        )
        self.assertFalse(res.valid)
        self.assertEqual(calls, 1, "Repair-once must not run when remaining budget < MIN_REPAIR_BUDGET_S")

    def test_still_thinking_fires_on_slow_planner_and_overlay(self) -> None:
        notices: list[str] = []

        def slow_valid(_prompt: str) -> str:
            time.sleep(0.25)
            return json.dumps({"steps": [{"action": "chain_reminder", "args": {"text": "stretch in 10m"}}]})

        res = propose_local_ai_plan(
            "remind me to stretch in 10 minutes",
            llm_fn=slow_valid,
            timeout_s=2.0,
            use_cache=False,
            on_slow=notices.append,
            still_thinking_delay_s=0.08,
        )
        self.assertTrue(res.valid)
        self.assertEqual(notices, ["Still thinking…"])

        handles = _FakeHandles()
        set_overlay_thinking(handles, True)
        self.assertEqual(handles.voice_status_lbl.text, "Thinking…")
        cancel = start_overlay_still_thinking_timer(handles, delay_s=0.06)
        try:
            time.sleep(0.14)
            self.assertEqual(handles.voice_status_lbl.text, "Still thinking…")
        finally:
            cancel()
        set_overlay_thinking(handles, False)
        self.assertFalse(handles.voice_status_lbl.visible)

    def test_web_chat_contains_still_thinking_timer_and_early_cc_queue(self) -> None:
        idx = Path("src/sios/ui/web/index.html").read_text(encoding="utf-8")
        self.assertIn("Still thinking…", idx)
        self.assertIn("1200", idx)
        self.assertIn("__siosEarlyCcQueue", idx)
        self.assertNotIn('<script src="/web/control_center.js" defer></script>', idx)


class TestConfidenceEscalationAndClarify(unittest.TestCase):
    def setUp(self) -> None:
        clear_planner_cache()

    def test_confidence_flags_collapsed_multistep_and_unrequested_delete(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            plan_single, _ = validate_proposed_chain(
                {"steps": [{"action": "chain_reminder", "args": {"text": "at 6pm"}}]},
                raw_request="create folder Alpha in Documents and remind me at 6pm",
                home_dir=home,
            )
            assert plan_single is not None
            conf, reasons = score_plan_confidence(
                "create folder Alpha in Documents and remind me at 6pm",
                plan_single,
                is_multistep=True,
            )
            self.assertLess(conf, LOW_CONFIDENCE_THRESHOLD)
            self.assertIn("multistep_collapsed_to_single", reasons)

            plan_del, _ = validate_proposed_chain(
                {"steps": [{"action": "chain_delete_target", "args": {"target": "Documents"}}]},
                raw_request="organize my Documents folder",
                home_dir=home,
            )
            assert plan_del is not None
            conf_d, reasons_d = score_plan_confidence("organize my Documents folder", plan_del)
            self.assertLess(conf_d, LOW_CONFIDENCE_THRESHOLD)
            self.assertIn("unrequested_delete_step", reasons_d)

    def test_escalation_respects_tier_ram_and_budget(self) -> None:
        ok_std, target = can_escalate_planner_model(
            "qwen2.5:1.5b",
            tier="standard",
            ram_mb=8192,
            remaining_budget_s=3.5,
            installed_models=["qwen2.5:1.5b", "qwen2.5:3b"],
        )
        self.assertTrue(ok_std)
        self.assertEqual(target, "qwen2.5:3b")

        ok_low_ram, _ = can_escalate_planner_model(
            "qwen2.5:1.5b",
            tier="lite",
            ram_mb=4096,
            remaining_budget_s=3.5,
            installed_models=["qwen2.5:1.5b", "qwen2.5:3b"],
        )
        self.assertFalse(ok_low_ram)

        ok_low_budget, _ = can_escalate_planner_model(
            "qwen2.5:1.5b",
            tier="standard",
            ram_mb=8192,
            remaining_budget_s=1.0,
            installed_models=["qwen2.5:1.5b", "qwen2.5:3b"],
        )
        self.assertFalse(ok_low_budget)

        ok_already_3b, _ = can_escalate_planner_model(
            "qwen2.5:3b",
            tier="standard",
            ram_mb=8192,
            remaining_budget_s=4.0,
            installed_models=["qwen2.5:1.5b", "qwen2.5:3b"],
        )
        self.assertFalse(ok_already_3b)

    def test_low_confidence_escalates_when_allowed_otherwise_clarifies(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            (home / "Documents").mkdir(parents=True)
            base = Path(td) / "sios_home"
            base.mkdir(parents=True)

            def weak_stub(_prompt: str) -> str:
                # Collapses a 2-step request into 1 step -> low confidence
                return json.dumps({"steps": [{"action": "chain_reminder", "args": {"text": "at 7pm"}}]})

            def strong_stub(_prompt: str) -> str:
                return json.dumps(
                    {
                        "steps": [
                            {"action": "chain_create_folder", "args": {"folder_name": "Reports", "parent": "Documents"}},
                            {"action": "chain_reminder", "args": {"text": "at 7pm"}},
                        ]
                    }
                )

            # Allowed on standard tier + 8GB RAM -> escalates cleanly
            res_esc = propose_local_ai_plan(
                "create folder Reports in Documents and then remind me at 7pm",
                home_dir=home,
                llm_fn=weak_stub,
                escalation_llm_fn=strong_stub,
                tier="standard",
                ram_mb=8192,
                timeout_s=5.0,
                use_cache=False,
            )
            self.assertTrue(res_esc.valid)
            self.assertTrue(res_esc.escalated)
            self.assertEqual(len(res_esc.plan.steps), 2)

            # Blocked on weak 4GB tier -> asks ONE short clarifying question with options, non-mutating
            res_clar = route_chat_message(
                "tidy up my docs folder and also ping me at 7pm",
                base_dir=base,
                home_dir=home,
                llm_planner_fn=weak_stub,
            )
            self.assertTrue(res_clar.handled)
            self.assertEqual(res_clar.intent, "local_ai_plan_clarify")
            self.assertTrue(res_clar.data.get("needs_clarification"))
            self.assertIn("1.", res_clar.reply)
            self.assertIn("2.", res_clar.reply)
            self.assertIsNone(get_pending_proposal(base), "Clarify must not queue any mutation")

    def test_destructive_step_keeps_native_approval_and_secrets_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            (home / "Downloads").mkdir(parents=True)
            (home / "Downloads" / "old.tmp").write_text("x", encoding="utf-8")

            def del_stub(_prompt: str) -> str:
                return json.dumps({"steps": [{"action": "chain_delete_target", "args": {"target": str(home / "Downloads" / "old.tmp")}}]})

            res = propose_local_ai_plan(
                "delete Downloads/old.tmp",
                home_dir=home,
                llm_fn=del_stub,
                use_cache=False,
            )
            self.assertTrue(res.valid)
            assert res.plan is not None
            self.assertTrue(res.plan.requires_native_approval_steps)

            # Secret path must fail closed before LLM
            called = False

            def secret_stub(_prompt: str) -> str:
                nonlocal called
                called = True
                return "{}"

            sec = propose_local_ai_plan("open ~/.ssh/id_rsa", home_dir=home, llm_fn=secret_stub, use_cache=False)
            self.assertFalse(sec.valid)
            self.assertFalse(called)
            self.assertEqual(sec.rejection_reason, "unsafe_request")


class TestVoiceOverlayStillThinking(unittest.TestCase):
    def test_voice_overlay_shows_still_thinking_for_slow_route(self) -> None:
        seen: list[str] = []

        def slow_route(_txt: str, _ctx: object) -> dict[str, object]:
            time.sleep(0.05)
            return {"ok": True, "reply": "Done."}

        ctrl = VoiceOverlayController(
            route_fn=slow_route,
            on_state_change=lambda st: seen.append(st.indicator_text),
        )
        out = ctrl.submit_transcript("mute audio", speak_reply=False)
        self.assertTrue(out["ok"])
        self.assertIn("Thinking…", seen)



class TestNoTestModeBranchesInProduction(unittest.TestCase):
    def test_audit_s2_test_mode_env_branches_removed(self) -> None:
        checks = {
            "src/sios/comfort/enforce.py": ("SIOS_COMFORT_IN_TESTS", 'SIOS_LLM") == "mock"'),
            "src/sios/core/local_planner.py": ("PYTEST_CURRENT_TEST",),
            "src/sios/core/task_chain.py": ("PYTEST_CURRENT_TEST",),
            "src/sios/ui/live_setup_api.py": ("SIOS_TEST_LIVE_ISO",),
        }
        for rel, forbidden in checks.items():
            txt = Path(rel).read_text(encoding="utf-8")
            for tok in forbidden:
                self.assertNotIn(tok, txt, f"Test-mode branch {tok!r} still present in {rel}")


if __name__ == "__main__":
    unittest.main()
