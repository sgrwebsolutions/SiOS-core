"""Unit tests for expanded Goal Engine capabilities (.docx, video->mp4, .7z, PDF, impossible goals)."""

from __future__ import annotations

import unittest

from sios.goals.engine import GoalEngine
from sios.goals.intents import parse_goal_intent
from sios.goals.system import SimulatedGoalSystem, make_profile


class TestExpandedGoals(unittest.TestCase):
    def test_docx_pdf_video_archive_and_impossible_intents(self) -> None:
        i_doc = parse_goal_intent("open this report.docx")
        self.assertIsNotNone(i_doc)
        assert i_doc is not None
        self.assertEqual(i_doc.required_capabilities, ["docx_viewer", "docx_open"])

        i_pdf = parse_goal_intent("show me this PDF invoice.pdf")
        self.assertIsNotNone(i_pdf)
        assert i_pdf is not None
        self.assertEqual(i_pdf.required_capabilities, ["pdf_viewer", "pdf_open"])

        i_vid = parse_goal_intent("convert this video clip.avi to mp4")
        self.assertIsNotNone(i_vid)
        assert i_vid is not None
        self.assertEqual(i_vid.goal_id, "convert_video")
        self.assertEqual(i_vid.required_capabilities, ["video_converter", "video_convert"])

        i_arc = parse_goal_intent("unpack this archive.7z")
        self.assertIsNotNone(i_arc)
        assert i_arc is not None
        self.assertEqual(i_arc.goal_id, "unpack_archive")
        self.assertEqual(i_arc.required_capabilities, ["archive_extractor", "archive_unpack"])

        i_imp = parse_goal_intent("run Final Cut Pro natively on this Linux PC")
        self.assertIsNotNone(i_imp)
        assert i_imp is not None
        self.assertEqual(i_imp.goal_id, "impossible_goal")

    def test_simulated_execution_and_impossible_honest_alternatives(self) -> None:
        sys_sim = SimulatedGoalSystem(make_profile("fresh_mid"), persist=False)
        eng = GoalEngine(system=sys_sim)

        for sentence in (
            "open this notes.docx",
            "show me this PDF manual.pdf",
            "convert this video demo.mkv to mp4",
            "unpack this photos.7z",
        ):
            plan = eng.resolve(sentence)
            self.assertFalse(plan.blockers, f"unexpected blockers for {sentence}: {plan.blockers}")
            res = eng.execute(plan, confirm=lambda _: True)
            self.assertTrue(res.ok, f"failed {sentence}: {res.summary}")

        # Impossible goal must return honest explanation + concrete alternatives (never crash)
        plan_imp = eng.resolve("I want to run Final Cut Pro natively on this Linux PC")
        res_imp = eng.execute(plan_imp, confirm=lambda _: True)
        self.assertFalse(res_imp.ok)
        self.assertIn("macos", res_imp.summary.lower())
        self.assertTrue(any("kdenlive" in a.lower() for a in res_imp.alternatives))

        plan_phys = eng.resolve("teleport my laptop to Mars")
        res_phys = eng.execute(plan_phys, confirm=lambda _: True)
        self.assertFalse(res_phys.ok)
        self.assertGreaterEqual(len(res_phys.alternatives), 2)


if __name__ == "__main__":
    unittest.main()
