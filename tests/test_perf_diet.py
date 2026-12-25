"""Unit & CI performance-budget tests for Weak-PC Diet & Strong-PC Scaling (ADR 0055)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from sios.perf import (
    build_diet_plan,
    check_budgets,
    generate_systemd_diet_configs,
    measure_perf_snapshot,
)


class TestWeakPcPerfDiet(unittest.TestCase):
    def test_01_three_tier_scaling_weak_mid_strong(self) -> None:
        weak = build_diet_plan(ram_gb=2.0, cores=2, is_hdd=True, has_gpu=False)
        self.assertEqual(weak.tier, "weak")
        self.assertEqual(weak.gtk_renderer, "cairo")
        self.assertEqual(weak.ui_style, "glass_lite")
        self.assertTrue(weak.auto_offer_borrow_power)
        self.assertFalse(weak.prewarm_enabled)
        self.assertFalse(weak.background_services["voice_wake_word"])
        self.assertEqual(weak.io_scheduler, "mq-deadline")
        self.assertEqual(weak.zram_percent, 50)

        mid = build_diet_plan(ram_gb=4.0, cores=4, is_hdd=False, has_gpu=False)
        self.assertEqual(mid.tier, "mid")
        self.assertEqual(mid.ui_style, "glass_standard")

        strong = build_diet_plan(ram_gb=16.0, cores=8, is_hdd=False, has_gpu=True)
        self.assertEqual(strong.tier, "strong")
        self.assertTrue(strong.gpu_offload)
        self.assertTrue(strong.prewarm_enabled)
        self.assertEqual(strong.ui_style, "glass_full")
        self.assertEqual(strong.parallel_workers, 8)

    def test_02_systemd_zram_hdd_earlyoom_config_generation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            plan = build_diet_plan(ram_gb=2.0, cores=2, is_hdd=True, has_gpu=False)
            files = generate_systemd_diet_configs(plan, Path(td))
            names = {f.name for f in files}
            self.assertIn("zram-generator.conf", names)
            self.assertIn("99-sios-diet.conf", names)
            self.assertIn("60-sios-hdd-scheduler.rules", names)
            self.assertIn("earlyoom.conf", names)
            self.assertIn("sios-helper.socket", names)
            self.assertIn("sios-ui", (Path(td) / "earlyoom.conf").read_text(encoding="utf-8"))

    def test_03_ci_perf_budgets_enforced(self) -> None:
        plan = build_diet_plan(ram_gb=2.0, cores=2, is_hdd=True, has_gpu=False)
        snap = measure_perf_snapshot(ram_gb=2.0, cores=2)
        ok, fails = check_budgets(snap, plan)
        self.assertTrue(ok, f"Perf budget regression: {fails} (snap={snap})")


if __name__ == "__main__":
    unittest.main()
