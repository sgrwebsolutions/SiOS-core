"""Unit tests for Week-One Learning ("Like a Pet", ADR 0052)."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from sios.cli import build_parser
from sios.goals.intents import parse_goal_intent
from sios.personal import PersonalLearningEngine


class TestWeekOneLearning(unittest.TestCase):
    def test_01_day1_day3_day7_progression_and_explainability(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            eng = PersonalLearningEngine(Path(td))
            # Day 1: quiet observation, gentle intro only
            eng.observe_event(routine_key="project_morning", label="Project Morning", hour=9, day=1, apps=["libreoffice", "zotero"], files=["/home/u/project.docx"], lang="fr")
            d1 = eng.get_suggestions(current_day=1, hour=9)
            self.assertEqual(len(d1), 1)
            self.assertEqual(d1[0].kind, "gentle_intro")

            # Days 2-3: repeats morning thesis -> Day 3 offers 1-word shortcut
            eng.observe_event(routine_key="project_morning", label="Project Morning", hour=9, day=2, apps=["libreoffice", "zotero"], files=["/home/u/project.docx"], lang="fr")
            eng.observe_event(routine_key="project_morning", label="Project Morning", hour=9, day=3, apps=["libreoffice", "zotero"], files=["/home/u/project.docx"], lang="en")
            d3 = eng.get_suggestions(current_day=3, hour=9)
            self.assertTrue(any(s.kind == "shortcut_offer" and "one word" in s.title.lower() for s in d3), d3)

            # Days 4-7: add evening game + repetitive manual task -> Day 7 offers 2-3 personalized one-tap suggestions
            for day in range(4, 8):
                eng.observe_event(routine_key="project_morning", label="Project Morning", hour=9, day=day, apps=["libreoffice", "zotero"], files=["/home/u/project.docx"], manual_task_key="convert heic to jpg")
                eng.observe_event(routine_key="rok_evening", label="Rise of Kingdoms", hour=20, day=day, apps=["wine"], heavy=True)
            d7 = eng.get_suggestions(current_day=7, hour=9)
            self.assertGreaterEqual(len(d7), 2)
            self.assertLessEqual(len(d7), 3)
            self.assertTrue(all("because" in s.why.lower() for s in d7))
            self.assertTrue(any(s.kind == "app_maker_offer" for s in d7))

    def test_02_shortcuts_decay_refusals_forget_and_reset(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            eng = PersonalLearningEngine(Path(td))
            for d in (1, 2, 3):
                eng.observe_event(routine_key="project_morning", label="Project Morning", hour=9, day=d, apps=["libreoffice", "zotero"], files=["project.docx"])
                eng.observe_event(routine_key="old_habit", label="Old Habit", hour=9, day=d, apps=["gimp"])
            eng.bind_shortcut("my project stuff", "project_morning")
            res = eng.resolve_personal_phrase("open my project stuff", hour=9)
            self.assertIsNotNone(res)
            self.assertEqual(res["routine_key"], "project_morning")
            usual = eng.resolve_personal_phrase("the usual", hour=9)
            self.assertIsNotNone(usual)

            # Decay after 21 days unseen
            before = eng.profile().routines["old_habit"].confidence
            eng.apply_decay(current_day=24, half_life_days=7.0)
            after = eng.profile().routines["old_habit"].confidence
            self.assertLess(after, before * 0.3)

            # Two refusals suppress future suggestions
            eng.record_feedback("project_morning", accepted=False, day=4)
            eng.record_feedback("project_morning", accepted=False, day=5)
            self.assertFalse(any(s.key == "project_morning" for s in eng.get_suggestions(current_day=7, hour=9)))

            # Dont learn + reset
            eng.dont_learn("project_morning")
            self.assertFalse(eng.observe_event(routine_key="project_morning", label="Project Morning", hour=9, day=8))
            eng.reset()
            self.assertEqual(len(eng.profile().routines), 0)

    def test_03_safety_no_destructive_learning_and_weak_pc_lean(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            eng = PersonalLearningEngine(Path(td))
            self.assertFalse(eng.observe_event(routine_key="bad", label="Delete all photos", goal_prompt="delete all photos", hour=9, day=1))
            for d in (1, 2, 3, 4):
                eng.observe_event(routine_key="project_morning", label="Project Morning", hour=9, day=d, apps=["libreoffice", "zotero"])
            eng.record_feedback("project_morning", accepted=True, day=4)
            # Weak PC stays lean (no background pre-warming)
            pw_weak = eng.plan_prewarm(current_day=7, hour=9, local_ram_gb=4.0)
            self.assertTrue(pw_weak.lean_mode)
            self.assertEqual(pw_weak.items, [])
            # Strong PC invisibly pre-warms usual morning apps
            pw_strong = eng.plan_prewarm(current_day=7, hour=9, local_ram_gb=16.0)
            self.assertFalse(pw_strong.lean_mode)
            self.assertIn("libreoffice", pw_strong.items)
            # Self-improvement candidate exported
            self.assertGreaterEqual(len(eng.export_self_improve_candidates()), 1)

    def test_04_goals_en_fr_ru_and_cli(self) -> None:
        for text, expected_mode in [
            ("what do you know about me", "show"),
            ("the usual", "shortcut"),
            ("my project stuff", "shortcut"),
            ("qu'est-ce que tu sais sur moi", "show"),
            ("comme d'habitude", "shortcut"),
            ("что ты знаешь обо мне", "show"),
            ("как обычно", "shortcut"),
        ]:
            g = parse_goal_intent(text)
            self.assertIsNotNone(g, text)
            self.assertEqual(g.goal_id, "personal_me")
            self.assertEqual(g.params["mode"], expected_mode)

        with tempfile.TemporaryDirectory() as td:
            eng = PersonalLearningEngine(Path(td))
            eng.observe_event(routine_key="study", label="Study", hour=9, day=1, apps=["libreoffice"])
            p = build_parser()
            buf = io.StringIO()
            ns = p.parse_args(["me", "show", "--personal-dir", td, "--json"])
            with redirect_stdout(buf):
                rc = ns.func(ns)
            self.assertEqual(rc, 0)
            out = json.loads(buf.getvalue())
            self.assertTrue(out["local_only"])
            self.assertEqual(len(out["routines"]), 1)


if __name__ == "__main__":
    unittest.main()
