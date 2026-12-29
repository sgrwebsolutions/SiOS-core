"""Upgrade 98 unit tests: planner weak-tier accuracy, pronoun anchors & multi-step idioms (ADR 0174)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from sios.core.chat_router import route_chat_message
from sios.core.local_planner import validate_proposed_chain
from sios.core.multilingual_fastpath import is_multistep_request


class TestPlannerU98GenericFixes(unittest.TestCase):
    def test_french_open_folder_not_hijacked_as_pronoun(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            (home / "Documents").mkdir(parents=True)
            base = Path(td) / "sios"
            base.mkdir()
            res = route_chat_message(
                "Ouvre le dossier Documents",
                base_dir=base,
                home_dir=home,
                enable_ai_planner=False,
            )
            self.assertTrue(res.handled)
            self.assertNotEqual(res.intent, "dialogue_clarify")
            plan = (res.data or {}).get("plan") or {}
            steps = plan.get("steps") or []
            self.assertEqual([s.get("action") for s in steps], ["chain_open_target"])
            self.assertEqual(steps[0].get("target"), "Documents")

    def test_dnd_idiom_with_conjunction_is_multistep(self) -> None:
        self.assertFalse(is_multistep_request("Turn on do not disturb"))
        self.assertFalse(is_multistep_request("Active le mode ne pas déranger"))
        self.assertFalse(is_multistep_request("Включи режим не беспокоить"))
        self.assertTrue(is_multistep_request("Enable do not disturb and set a reminder for 5pm"))
        self.assertTrue(is_multistep_request("Active le mode ne pas déranger et programme un rappel à 18h"))
        self.assertTrue(is_multistep_request("Включи режим не беспокоить и поставь напоминание на 17:00"))

    def test_move_files_normalizes_generic_file_categories(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            (home / "Downloads").mkdir(parents=True)
            (home / "Documents").mkdir(parents=True)
            plan, reason = validate_proposed_chain(
                {
                    "steps": [
                        {
                            "action": "chain_move_files",
                            "args": {"what": "archive zips", "src": "Downloads", "dst": "Documents"},
                        }
                    ]
                },
                raw_request="Put all my archive zips from Downloads into Documents",
                home_dir=home,
            )
            self.assertEqual(reason, "ok")
            self.assertIsNotNone(plan)
            self.assertEqual(plan.steps[0].action, "chain_move_files")

    def test_unicode_folder_name_preserved_safely(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            (home / "Documents").mkdir(parents=True)
            plan, reason = validate_proposed_chain(
                {
                    "steps": [
                        {
                            "action": "chain_create_folder",
                            "args": {"folder_name": "Отчеты", "parent": "Документах"},
                        }
                    ]
                },
                raw_request="Создай папку Отчеты в Документах",
                home_dir=home,
            )
            self.assertEqual(reason, "ok")
            self.assertIsNotNone(plan)
            self.assertEqual(plan.steps[0].action, "chain_create_folder")


if __name__ == "__main__":
    unittest.main()
