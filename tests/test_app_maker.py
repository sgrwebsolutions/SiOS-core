"""Unit tests for SiOS Ask for an App, Get an App (ADR 0047)."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from sios import journal
from sios.apps import (
    AppMaker,
    AppPermissions,
    SUPPORTED_TEMPLATES,
    discover_apps,
    verify_app_in_sandbox,
)
from sios.apps.cli import cmd_apps
from sios.cli import build_parser
from sios.goals.engine import GoalEngine
from sios.goals.system import SimulatedGoalSystem, make_profile
from sios.helper.detector import HelperOffer
from sios.helper.planner import guess_intent


class AppMakerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sios-appmaker-test-")
        self.tmp = Path(self._tmp.name)
        self.old_home = os.environ.get("SIOS_HOME")
        os.environ["SIOS_HOME"] = str(self.tmp / "sios_home")
        (self.tmp / "sios_home").mkdir()
        self.maker = AppMaker()

    def tearDown(self) -> None:
        if self.old_home is None:
            os.environ.pop("SIOS_HOME", None)
        else:
            os.environ["SIOS_HOME"] = self.old_home
        self._tmp.cleanup()

    def test_01_proven_app_discovery_first(self) -> None:
        disc = discover_apps("I need something to cut my videos")
        self.assertGreaterEqual(len(disc.proven_apps), 1)
        names = [a.name for a in disc.proven_apps]
        self.assertTrue("LosslessCut" in names or "Kdenlive" in names, names)
        self.assertFalse(disc.recommend_custom_build)

        # Custom micro-app recommends custom build
        disc_t = discover_apps("a timer that beeps every 25 min")
        self.assertTrue(disc_t.recommend_custom_build)
        self.assertEqual(disc_t.suggested_template, "timer")

    def test_02_build_and_sandbox_verify_all_7_templates_offline(self) -> None:
        prompts = {
            "timer": "a timer that beeps every 25 min",
            "converter": "convert these HEIC photos to JPG",
            "tracker": "track my fuel expenses",
            "viewer": "an app to read PDFs aloud",
            "recorder": "quick voice memo recorder",
            "file_batch": "batch rename files in Downloads",
            "dashboard": "personal status dashboard",
        }
        for expected_tmpl, prompt in prompts.items():
            ok, spec, ver = self.maker.build_app(prompt, use_llm=False)
            self.assertTrue(ok, f"{expected_tmpl} failed: {ver.error}")
            self.assertEqual(spec.template, expected_tmpl)
            self.assertTrue(spec.sandbox_verified)
            self.assertTrue((self.maker.app_dir(spec.id) / "app.py").is_file())
            self.assertTrue((self.maker.app_dir(spec.id) / "icon.svg").is_file())
            ok_run, out = self.maker.run_app(spec.id, smoke=True)
            self.assertTrue(ok_run, out)
            self.assertTrue(json.loads(out)["ok"])
        self.assertEqual(len(self.maker.list_apps()), len(SUPPORTED_TEMPLATES))

    def test_03_static_safety_blocks_dangerous_code(self) -> None:
        bad_code = "import os\nos.system('rm -rf /')\n"
        ver = verify_app_in_sandbox(bad_code, "import unittest\n", AppPermissions())
        self.assertFalse(ver.ok)
        self.assertFalse(ver.safety_ok)

    def test_04_iterative_edit_versioning_and_rollback(self) -> None:
        ok, spec, _ = self.maker.build_app("track my fuel expenses", use_llm=False)
        self.assertTrue(ok)
        self.assertEqual(spec.version, 1)
        self.assertEqual(spec.accent_color, "coral")

        ok_e, spec2, ver2, _ = self.maker.edit_app(spec.id, "change color to green and add column station", use_llm=False)
        self.assertTrue(ok_e, ver2.error if ver2 else "")
        self.assertEqual(spec2.version, 2)
        self.assertEqual(spec2.accent_color, "green")
        self.assertIn("station", spec2.params["fields"])

        ok_rb, _ = self.maker.rollback_app(spec.id, version=1)
        self.assertTrue(ok_rb)
        restored = self.maker.get_app(spec.id)
        self.assertEqual(restored.version, 1)
        self.assertEqual(restored.accent_color, "coral")

    def test_05_remove_and_undo(self) -> None:
        ok, spec, _ = self.maker.build_app("a timer that beeps every 15 min", use_llm=False)
        self.assertTrue(ok)
        ok_rm, _ = self.maker.remove_app(spec.id)
        self.assertTrue(ok_rm)
        self.assertIsNone(self.maker.get_app(spec.id))

        # Undo via SiOS journal brings the app back
        msg = journal.undo_last()
        self.assertIn("Undone", msg)
        self.assertIsNotNone(self.maker.get_app(spec.id))

    def test_06_ants_signed_sharing_consent_and_sandbox_import(self) -> None:
        ok, spec, _ = self.maker.build_app("a timer that beeps every 10 min", use_llm=False)
        self.assertTrue(ok)

        # Refused without explicit consent
        ok_no, _ = self.maker.share_app_to_ants(spec.id, allow_share=False)
        self.assertFalse(ok_no)

        # Allowed with explicit consent -> signed bundle
        ok_sh, bundle = self.maker.share_app_to_ants(spec.id, allow_share=True)
        self.assertTrue(ok_sh)
        self.assertTrue(isinstance(bundle, dict) and bundle.get("signature"))

        # Tampered bundle is rejected
        tampered = dict(bundle)
        tampered["app_py"] = bundle["app_py"] + "\n# tampered\n"
        ok_t, msg_t = self.maker.import_shared_app(tampered)
        self.assertFalse(ok_t)
        self.assertIn("mismatch", msg_t.lower())

        # Valid bundle imports cleanly into a second machine's AppMaker after local sandbox verification
        maker2 = AppMaker(root=self.tmp / "peer_apps")
        ok_imp, msg_imp = maker2.import_shared_app(bundle)
        self.assertTrue(ok_imp, msg_imp)
        self.assertIsNotNone(maker2.get_app(spec.id))

    def test_07_goal_engine_helper_and_cli_en_fr_ru(self) -> None:
        sim = SimulatedGoalSystem(make_profile("fresh_desktop"), persist=False)
        ge = GoalEngine(sim)
        for phrase in (
            "I need something to cut my videos",
            "a timer that beeps every 25 min",
            "track my fuel expenses",
            "an app to read PDFs aloud",
            "fais-moi un minuteur de 15 minutes",
            "сделай мне трекер расходов на топливо",
        ):
            plan = ge.resolve(phrase)
            self.assertEqual(plan.intent.goal_id, "app_maker", phrase)
            res = ge.execute(plan, confirm=lambda _m: True)
            self.assertTrue(res.ok, f"{phrase}: {res.summary}")

        # Helper offer on failed search for a missing tool
        offer = HelperOffer(
            offer_id="h-app-1",
            task_key="pomodoro_timer",
            event_kind="failed_search",
            target="pomodoro timer",
            reason="failed_search",
            detail="0 results",
        )
        primary, alts = guess_intent(offer)
        all_g = [primary] + list(alts)
        self.assertTrue(any(g.target == "app_maker_helper" for g in all_g))

        # CLI end-to-end
        parser = build_parser()
        for argv in (
            ["apps", "find", "cut my videos", "--json"],
            ["apps", "make", "a timer that beeps every 20 min", "--offline", "--json"],
            ["apps", "list", "--json"],
        ):
            self.assertEqual(cmd_apps(parser.parse_args(argv)), 0, argv)



    def test_08_deterministic_classifier_guard_vetoes_small_model(self) -> None:
        from unittest.mock import patch
        from sios.apps.maker import propose_spec

        # Small model misclassifies "an app to read PDFs aloud" as "recorder" -> guard vetoes to "viewer"
        with patch("sios.apps.maker._try_llm_spec", return_value={
            "template": "recorder",
            "name": "PDFReader",
            "description": "Reads PDFs aloud.",
            "accent_color": "purple",
            "params": {"read_aloud": True},
        }):
            spec = propose_spec("an app to read PDFs aloud", use_llm=True)
            self.assertEqual(spec.template, "viewer")
            self.assertEqual(spec.name, "PDFReader")

        # Small model misclassifies "convert HEIC photos to JPG" as "tracker" -> guard vetoes to "converter"
        with patch("sios.apps.maker._try_llm_spec", return_value={
            "template": "tracker",
            "name": "PhotoConv",
            "description": "Converts HEIC to JPG.",
        }):
            spec2 = propose_spec("convert these HEIC photos to JPG", use_llm=True)
            self.assertEqual(spec2.template, "converter")

        # Ambiguous prompt (no strong deterministic cue) -> LLM's valid template choice is respected
        with patch("sios.apps.maker._try_llm_spec", return_value={
            "template": "dashboard",
            "name": "DailyPulse",
            "description": "Shows daily summary cards.",
        }):
            spec3 = propose_spec("something nice for my morning routine", use_llm=True)
            self.assertEqual(spec3.template, "dashboard")


if __name__ == "__main__":
    unittest.main()
