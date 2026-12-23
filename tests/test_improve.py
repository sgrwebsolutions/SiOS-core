import os
import unittest
from pathlib import Path

from sios.improve import (
    core_still_intact,
    measure_workload,
    propose_breaking,
    propose_demo,
    read_log,
    rollback_last,
    run_improvement_cycle,
)
from sios.lab.workload import quality
from tests.helpers import copy_project, isolate_home


class ImproveLoopTests(unittest.TestCase):
    def setUp(self) -> None:
        isolate_home()
        self.root = copy_project()

    def tearDown(self) -> None:
        os.environ.pop("SIOS_ROOT", None)

    def test_demo_cycle_applies_then_rolls_back(self) -> None:
        before = measure_workload(self.root)
        self.assertEqual(before, 0.0)
        result = run_improvement_cycle(demo=True, root=self.root)
        self.assertTrue(result.accepted, result.summary())
        self.assertTrue(result.tests_passed)
        self.assertGreater(result.candidate_score, result.baseline_score)
        after = measure_workload(self.root)
        self.assertEqual(after, 1.0)
        self.assertTrue(core_still_intact(self.root))
        log = read_log()
        self.assertTrue(any(entry.get("event") == "apply" for entry in log))
        self.assertTrue(rollback_last())
        restored = measure_workload(self.root)
        self.assertEqual(restored, 0.0)
        log = read_log()
        self.assertTrue(any(entry.get("event") == "rollback" for entry in log))

    def test_breaking_change_is_rejected(self) -> None:
        before = (self.root / "src" / "sios" / "lab" / "workload.py").read_text(encoding="utf-8")
        result = run_improvement_cycle(proposal=propose_breaking(), demo=False, root=self.root)
        self.assertFalse(result.accepted)
        after = (self.root / "src" / "sios" / "lab" / "workload.py").read_text(encoding="utf-8")
        self.assertEqual(before, after)

    def test_core_patch_is_rejected(self) -> None:
        from sios.improve import Proposal

        proposal = Proposal(
            id="touch-core",
            description="must be rejected",
            files={"src/sios/cli.py": "# broken\n"},
        )
        result = run_improvement_cycle(proposal=proposal, demo=False, root=self.root)
        self.assertFalse(result.accepted)
        self.assertIn("allowlist", result.reason)
        self.assertTrue((self.root / "src" / "sios" / "cli.py").read_text(encoding="utf-8").startswith('"""'))

    def test_live_quality_starts_at_baseline(self) -> None:
        # The repository copy starts at the simple baseline.
        self.assertEqual(quality(), 0.0)


if __name__ == "__main__":
    unittest.main()
