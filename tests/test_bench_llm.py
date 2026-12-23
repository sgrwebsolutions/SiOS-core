import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path

from sios.bench import BUILTIN_CASES, add_case, load_extra_cases, run_bench
from sios.improve import Proposal, run_improvement_cycle
from sios.llm import MockLLM, OllamaLLM, choose_ollama_model, select_backend
from tests.helpers import copy_project, isolate_home


class BackendSelectionTests(unittest.TestCase):
    def setUp(self) -> None:
        isolate_home()

    def test_tier_picks_model(self) -> None:
        installed = ["qwen2.5:1.5b", "qwen2.5:3b"]
        self.assertEqual(choose_ollama_model(installed, "small"), "qwen2.5:3b")
        self.assertEqual(choose_ollama_model(installed, "tiny"), "qwen2.5:1.5b")
        self.assertEqual(choose_ollama_model(installed, "medium"), "qwen2.5:3b")
        self.assertEqual(choose_ollama_model(["qwen2.5:1.5b"], "small"), "qwen2.5:1.5b")
        self.assertIsNone(choose_ollama_model([], "small"))
        self.assertIsNone(choose_ollama_model(installed, "small", override="missing:model"))

    def test_mock_forced_in_tests(self) -> None:
        self.assertIsInstance(select_backend(), MockLLM)

    def test_ollama_down_falls_back_to_mock(self) -> None:
        old = os.environ.get("SIOS_LLM_BASE_URL")
        os.environ["SIOS_LLM_BASE_URL"] = "http://127.0.0.1:9/v1"  # nothing listens here... port 9
        try:
            backend = select_backend("ollama")
            self.assertIsInstance(backend, MockLLM)
        finally:
            if old is None:
                os.environ.pop("SIOS_LLM_BASE_URL", None)
            else:
                os.environ["SIOS_LLM_BASE_URL"] = old

    def test_ollama_unreachable_mid_chat_falls_back(self) -> None:
        backend = OllamaLLM("qwen2.5:3b", base="http://127.0.0.1:9", timeout=2)
        resp = backend.complete([{"role": "user", "content": "Hello"}], [])
        self.assertIn("SiOS", resp.text)


class ScoreboardTests(unittest.TestCase):
    def setUp(self) -> None:
        isolate_home()

    def test_about_twenty_cases(self) -> None:
        self.assertGreaterEqual(len(BUILTIN_CASES), 20)
        self.assertEqual(len({c.id for c in BUILTIN_CASES}), len(BUILTIN_CASES))

    def test_mock_scoreboard_passes(self) -> None:
        report = run_bench("mock")
        failed = [r["id"] for r in report["results"] if not r["passed"]]
        self.assertEqual(failed, [], json.dumps([r for r in report["results"] if not r["passed"]])[:800])
        self.assertEqual(report["score"], 1.0)

    def test_add_case(self) -> None:
        cid = add_case("How much RAM do I have?", reply_contains=["GB"])
        self.assertIn(cid, [c.id for c in load_extra_cases()])
        report = run_bench("mock", only=[cid])
        self.assertEqual(report["total"], 1)
        self.assertTrue(report["results"][0]["passed"])


class ScoreboardGateTests(unittest.TestCase):
    def setUp(self) -> None:
        isolate_home()
        self.root = copy_project()

    def test_change_that_breaks_a_task_is_rejected(self) -> None:
        target = self.root / "src" / "sios" / "skills" / "helper.py"
        proposal = Proposal(
            id="break-organize",
            description="breaks organize",
            files={
                "src/sios/skills/__init__.py": (self.root / "src" / "sios" / "skills" / "__init__.py").read_text(),
            },
        )
        # Break organize_folder in the toolkit: tests still pass, scoreboard drops.
        toolkit = self.root / "src" / "sios" / "lab" / "noop.py"
        proposal = Proposal(
            id="lab-plus-broken-skill",
            description="allowed file, but we patch toolkit via skills import hook",
            files={"src/sios/lab/noop.py": "X = 1\n"},
        )
        del target, toolkit
        # Directly check the gate using a skills file that monkeypatches at import time is
        # not possible, so patch the toolkit file through a temporary allowlist extension.
        import sios.protected as protected

        original = protected.IMPROVE_ALLOWLIST
        protected.IMPROVE_ALLOWLIST = original + ("src/sios/toolkit.py",)
        try:
            src = (self.root / "src" / "sios" / "toolkit.py").read_text(encoding="utf-8")
            broken = src.replace('folder = root / category', 'folder = root / "Stuff"', 1)
            self.assertNotEqual(src, broken)
            result = run_improvement_cycle(
                proposal=Proposal(id="break-organize", description="x", files={"src/sios/toolkit.py": broken}),
                demo=False,
                root=self.root,
                require_improvement=False,
            )
        finally:
            protected.IMPROVE_ALLOWLIST = original
        self.assertFalse(result.accepted)
        self.assertIn("scoreboard", result.reason)
        self.assertEqual((self.root / "src" / "sios" / "toolkit.py").read_text(encoding="utf-8"), src)

    def test_demo_improvement_passes_scoreboard_gate(self) -> None:
        result = run_improvement_cycle(demo=True, root=self.root)
        self.assertTrue(result.accepted, result.reason)
        before = result.details["scoreboard_before"]
        after = result.details["scoreboard_after"]
        self.assertGreaterEqual(after["score"], before["score"])


if __name__ == "__main__":
    unittest.main()
