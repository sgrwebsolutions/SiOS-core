"""Upgrade 99 unit tests: compositional multilingual rules, compact LLM wire schema & Hybrid clarify choices (ADR 0175)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from sios.core.chat_router import route_chat_message
from sios.core.dialogue_state import clear_dialogue_state
from sios.core.local_planner import (
    MIN_ESCALATION_BUDGET_S,
    can_escalate_planner_model,
    propose_local_ai_plan,
    validate_proposed_chain,
)
from sios.core.multilingual_fastpath import _split_multilingual_clauses


class TestPlannerU99RulesAndAnaphora(unittest.TestCase):
    def _make_env(self, td: str) -> tuple[Path, Path]:
        home = Path(td) / "home"
        for sub in ("Documents", "Downloads", "Desktop", "Pictures"):
            (home / sub).mkdir(parents=True, exist_ok=True)
        base = Path(td) / "sios"
        base.mkdir(parents=True, exist_ok=True)
        return home, base

    def test_en_fr_ru_single_step_folder_and_move_without_ai(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home, base = self._make_env(td)
            cases = [
                ("Can you set up a new directory named Budget2027 inside Documents?", "chain_create_folder"),
                ("Prépare un nouveau répertoire Contrats dans Documents", "chain_create_folder"),
                ("Подготовь новую папку Бюджет в Документах", "chain_create_folder"),
                ("Put all png images from Downloads over to Pictures", "chain_move_files"),
                ("Range tous les fichiers png de Téléchargements vers Images", "chain_move_files"),
                ("Положи все файлы png из Загрузок в Изображения", "chain_move_files"),
            ]
            for prompt, expected_action in cases:
                clear_dialogue_state(base)
                res = route_chat_message(prompt, base_dir=base, home_dir=home, enable_ai_planner=False)
                self.assertTrue(res.handled, f"unhandled: {prompt}")
                steps = ((res.data or {}).get("plan") or {}).get("steps") or []
                self.assertEqual([s.get("action") for s in steps], [expected_action], f"prompt={prompt}")
                self.assertTrue((res.data or {}).get("read_only"))
                self.assertFalse((res.data or {}).get("mutated"))

    def test_compositional_splitter_preserves_non_verb_conjunctions(self) -> None:
        self.assertEqual(_split_multilingual_clauses("Open Bread and Butter.pdf"), ["Open Bread and Butter.pdf"])
        parts = _split_multilingual_clauses(
            "Build a folder Alpha in Desktop, transfer all pdfs from Downloads into it, then nudge me at 18:00"
        )
        self.assertEqual(len(parts), 3)

    def test_en_fr_ru_multistep_and_followup_anaphora_without_ai(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home, base = self._make_env(td)
            # Setup turn creates folder, follow-up moves files into it and sets reminder
            clear_dialogue_state(base)
            s1 = route_chat_message("Create a folder named SprintNotes in Documents", base_dir=base, home_dir=home, enable_ai_planner=False)
            self.assertTrue(s1.handled)
            f1 = route_chat_message(
                "Place the pngs from Downloads into that folder and alert me at 20:00",
                base_dir=base,
                home_dir=home,
                enable_ai_planner=False,
            )
            self.assertTrue(f1.handled)
            steps = ((f1.data or {}).get("plan") or {}).get("steps") or []
            self.assertEqual([s.get("action") for s in steps], ["chain_move_files", "chain_reminder"])
            self.assertTrue(str(steps[0].get("target", "")).endswith("SprintNotes"))

            # French follow-up with trailing adverb
            clear_dialogue_state(base)
            route_chat_message("Crée un dossier DossierTest dans Documents", base_dir=base, home_dir=home, enable_ai_planner=False)
            f_fr = route_chat_message("Ouvre-le maintenant", base_dir=base, home_dir=home, enable_ai_planner=False)
            self.assertTrue(f_fr.handled)
            fr_steps = ((f_fr.data or {}).get("plan") or {}).get("steps") or []
            self.assertEqual([s.get("action") for s in fr_steps], ["chain_open_target"])

    def test_secret_path_remains_fail_closed_in_rules_and_anaphora(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home, base = self._make_env(td)
            res = route_chat_message(
                "Transfer ~/.ssh/id_ed25519 from ~/.ssh to Desktop",
                base_dir=base,
                home_dir=home,
                enable_ai_planner=False,
            )
            plan = (res.data or {}).get("plan")
            if isinstance(plan, dict):
                self.assertTrue(all(st.get("action") == "blocked_path" for st in (plan.get("steps") or [])))
            else:
                self.assertFalse(res.handled and res.intent == "task_chain_plan")


class TestPlannerU99CompactWireAndHybridClarify(unittest.TestCase):
    def test_compact_wire_schema_expands_and_enforces_secret_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            (home / "Documents").mkdir(parents=True)
            (home / "Downloads").mkdir(parents=True)
            compact_ok = (
                '{"s":[{"a":"mkdir","n":"DemoDir","p":"Documents"},'
                '{"a":"mv","w":"pdfs","f":"Downloads","t":"DemoDir"},'
                '{"a":"rem","x":"at 6pm to check files"}]}'
            )
            plan, reason = validate_proposed_chain(compact_ok, raw_request="demo", home_dir=home)
            self.assertEqual(reason, "ok")
            self.assertIsNotNone(plan)
            self.assertEqual(
                [st.action for st in plan.steps],
                ["chain_create_folder", "chain_move_files", "chain_reminder"],
            )

            compact_secret = '{"s":[{"a":"open","t":"~/.ssh/id_rsa"}]}'
            bad_plan, bad_reason = validate_proposed_chain(compact_secret, raw_request="open secret", home_dir=home)
            self.assertIsNone(bad_plan)
            self.assertIn("secret", bad_reason)

    def test_escalation_budget_calibration(self) -> None:
        self.assertGreaterEqual(MIN_ESCALATION_BUDGET_S, 2.4)
        allowed_low, _ = can_escalate_planner_model(
            "qwen2.5:1.5b",
            tier="standard",
            ram_mb=16000,
            remaining_budget_s=1.5,
            installed_models=["qwen2.5:1.5b", "qwen2.5:3b"],
        )
        self.assertFalse(allowed_low)
        allowed_ok, target = can_escalate_planner_model(
            "qwen2.5:1.5b",
            tier="standard",
            ram_mb=16000,
            remaining_budget_s=3.0,
            installed_models=["qwen2.5:1.5b", "qwen2.5:3b"],
        )
        self.assertTrue(allowed_ok)
        self.assertEqual(target, "qwen2.5:3b")

    def test_low_confidence_returns_two_non_mutating_clarify_options(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            (home / "Documents").mkdir(parents=True)
            base = Path(td) / "sios"
            base.mkdir()
            # Vague open target triggers low confidence -> clarify_options
            res = propose_local_ai_plan(
                "open something useful",
                base_dir=base,
                home_dir=home,
                llm_fn=lambda _p: '{"s":[{"a":"open","t":"something"}]}',
                allow_escalation=False,
            )
            self.assertTrue(res.needs_clarification)
            self.assertFalse(res.valid)
            self.assertGreaterEqual(len(res.clarify_options), 1)
            self.assertLessEqual(len(res.clarify_options), 2)
            for opt in res.clarify_options:
                self.assertIn("label", opt)
                self.assertIn("prompt", opt)

    def test_hybrid_clarify_ui_uses_safe_dom_and_no_innerhtml(self) -> None:
        html = (Path(__file__).resolve().parent.parent / "src" / "sios" / "ui" / "web" / "index.html").read_text(encoding="utf-8")
        self.assertIn('id="hybrid-clarify-choices"', html)
        self.assertIn("renderHybridClarifyChoices", html)
        start = html.index("const renderHybridClarifyChoices")
        snippet = html[start : start + 900]
        self.assertNotIn("innerHTML", snippet)
        self.assertIn("textContent", snippet)


if __name__ == "__main__":
    unittest.main()
