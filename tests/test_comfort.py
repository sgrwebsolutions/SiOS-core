"""No-lag mode tests with mocked sensors."""

from __future__ import annotations

import json
import os
import signal
import sys
import tempfile
import time
import unittest
from pathlib import Path

from sios.comfort import enforce, jobs
from sios.comfort.budget import compute, describe, get_mode, set_mode
from sios.comfort.placement import Accelerators, choose
from sios.comfort.sensors import Reading, Sensors
from sios.comfort.toolpick import pick, relevant_names


def reading(**kw) -> Reading:
    base = dict(cores=8, cpu_busy=0.05, load1=0.3, mem_total_mb=16000, mem_available_mb=12000, idle_seconds=600)
    base.update(kw)
    if "user_active" not in kw:
        base["user_active"] = base["idle_seconds"] is not None and base["idle_seconds"] < 30
    return Reading(**base)


class BudgetTests(unittest.TestCase):
    def test_idle_plugged_uses_most_but_keeps_headroom(self):
        b = compute(reading(), "balanced")
        self.assertEqual(b.reserved_cores, 2)
        self.assertEqual(b.ai_cores, 6)
        self.assertTrue(b.background_allowed)
        self.assertEqual(b.background_slots, 2)

    def test_never_touches_headroom(self):
        for mode in ("quiet", "balanced", "turbo"):
            for r in (reading(), reading(idle_seconds=1), reading(on_battery=True), reading(temperature_c=95)):
                b = compute(r, mode)
                self.assertLessEqual(b.ai_cores + b.reserved_cores, b.cores, (mode, r))
                self.assertGreaterEqual(b.ai_cores, 1)

    def test_user_active_scales_down(self):
        idle = compute(reading(), "balanced")
        active = compute(reading(idle_seconds=2), "balanced")
        self.assertLess(active.ai_cores, idle.ai_cores)
        self.assertFalse(active.background_allowed)
        self.assertIn("typing", describe(active))

    def test_hot_and_battery_scale_down(self):
        idle = compute(reading(), "balanced").ai_cores
        self.assertLess(compute(reading(temperature_c=85), "balanced").ai_cores, idle)
        self.assertLess(compute(reading(temperature_c=95), "balanced").ai_cores,
                        compute(reading(temperature_c=85), "balanced").ai_cores)
        self.assertLess(compute(reading(on_battery=True), "balanced").ai_cores, idle)
        self.assertFalse(compute(reading(temperature_c=88), "balanced").background_allowed)

    def test_modes_order(self):
        r = reading(idle_seconds=2)
        q = compute(r, "quiet").ai_cores
        b = compute(r, "balanced").ai_cores
        t = compute(r, "turbo").ai_cores
        self.assertLessEqual(q, b)
        self.assertLessEqual(b, t)
        self.assertGreater(compute(reading(), "turbo").ai_cores, compute(reading(), "quiet").ai_cores)

    def test_pressure_and_memory(self):
        b = compute(reading(psi_cpu=50), "balanced")
        self.assertLess(b.ai_cores, 6)
        self.assertFalse(b.background_allowed)
        m = compute(reading(mem_available_mb=1000), "balanced")
        self.assertTrue(m.memory_tight)
        self.assertFalse(m.background_allowed)

    def test_single_core_machine(self):
        b = compute(reading(cores=1, idle_seconds=1), "quiet")
        self.assertEqual(b.ai_cores, 1)

    def test_missing_sensors_are_fine(self):
        b = compute(Reading(cores=4), "balanced")
        self.assertGreaterEqual(b.ai_cores, 1)

    def test_mode_setting_persists(self):
        home = Path(tempfile.mkdtemp())
        old = os.environ.pop("SIOS_COMFORT", None)
        try:
            self.assertEqual(get_mode(home), "balanced")
            set_mode("quiet", home)
            self.assertEqual(get_mode(home), "quiet")
            with self.assertRaises(ValueError):
                set_mode("loud", home)
        finally:
            if old is not None:
                os.environ["SIOS_COMFORT"] = old


class SensorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.proc = self.tmp / "proc"
        self.sysfs = self.tmp / "sys"
        (self.proc / "pressure").mkdir(parents=True)
        (self.sysfs / "class" / "thermal" / "thermal_zone0").mkdir(parents=True)
        (self.sysfs / "class" / "power_supply" / "BAT0").mkdir(parents=True)

    def test_mock_sysfs_readings(self):
        (self.proc / "pressure" / "cpu").write_text("some avg10=12.50 avg60=1.00 avg300=0.00 total=1\n")
        (self.proc / "meminfo").write_text("MemTotal: 8000000 kB\nMemAvailable: 2000000 kB\nSwapTotal: 1000 kB\nSwapFree: 250 kB\n")
        (self.sysfs / "class" / "thermal" / "thermal_zone0" / "temp").write_text("83000\n")
        bat = self.sysfs / "class" / "power_supply" / "BAT0"
        bat.joinpath("type").write_text("Battery\n")
        bat.joinpath("status").write_text("Discharging\n")
        bat.joinpath("capacity").write_text("15\n")
        s = Sensors(str(self.proc), str(self.sysfs))
        self.assertEqual(s.psi("cpu"), 12.5)
        self.assertIsNone(s.psi("io"))
        total, avail, swap = s.memory()
        self.assertAlmostEqual(total, 7812.5)
        self.assertAlmostEqual(swap, 0.75)
        self.assertEqual(s.temperature(), 83.0)
        self.assertEqual(s.battery(), (True, 15.0))

    def test_no_sensors(self):
        s = Sensors(str(self.tmp / "none"), str(self.tmp / "none"))
        self.assertIsNone(s.temperature())
        self.assertEqual(s.battery(), (None, None))
        self.assertIsNone(s.psi("cpu"))

    def test_fake_env(self):
        fake = self.tmp / "fake.json"
        fake.write_text(json.dumps({"cores": 2, "idle_seconds": 3, "on_battery": True}))
        old = os.environ.get("SIOS_COMFORT_FAKE")
        os.environ["SIOS_COMFORT_FAKE"] = str(fake)
        try:
            r = Sensors().sample()
        finally:
            if old is None:
                os.environ.pop("SIOS_COMFORT_FAKE", None)
            else:
                os.environ["SIOS_COMFORT_FAKE"] = old
        self.assertEqual(r.cores, 2)
        self.assertTrue(r.user_active)
        self.assertTrue(r.on_battery)


class PlacementTests(unittest.TestCase):
    installed = ["qwen2.5:1.5b", "qwen2.5:3b"]

    def test_gpu_uses_gpu_layers(self):
        r = reading()
        b = compute(r)
        gpu = Accelerators(gpu="NVIDIA RTX", gpu_kind="discrete", vram_mb=8000)
        p = choose(r, b, self.installed, preferred="qwen2.5:3b", accel=gpu)
        self.assertEqual(p.num_gpu, 99)
        cpu = choose(r, b, self.installed, preferred="qwen2.5:3b", accel=Accelerators())
        self.assertEqual(cpu.num_gpu, 0)

    def test_small_gpu_partial_offload(self):
        r = reading()
        gpu = Accelerators(gpu="iGPU", gpu_kind="integrated", vram_mb=1000)
        p = choose(r, compute(r), self.installed, preferred="qwen2.5:3b", accel=gpu)
        self.assertTrue(0 < p.num_gpu < 99)

    def test_low_ram_downgrades_and_streams(self):
        r = reading(mem_total_mb=4000, mem_available_mb=2500)
        p = choose(r, compute(r), self.installed, preferred="qwen2.5:3b", tier="lite", accel=Accelerators())
        self.assertEqual(p.model, "qwen2.5:1.5b")
        self.assertTrue(p.use_mmap)
        self.assertLessEqual(p.num_ctx, 4096)

    def test_tight_memory_short_keep_alive(self):
        r = reading(mem_available_mb=1000)
        p = choose(r, compute(r), self.installed, preferred="qwen2.5:3b", accel=Accelerators())
        self.assertEqual(p.keep_alive, "1m")
        self.assertLessEqual(p.num_ctx, 2048)

    def test_threads_follow_budget(self):
        r = reading(idle_seconds=1)
        b = compute(r)
        p = choose(r, b, self.installed, preferred="qwen2.5:3b", accel=Accelerators())
        self.assertEqual(p.num_thread, b.ai_cores)

    def test_weak_hardware_one_job(self):
        r = reading(cores=2, mem_total_mb=4000, mem_available_mb=2500)
        self.assertLessEqual(compute(r).background_slots, 1)

    def test_fake_accelerator_env(self):
        from sios.comfort.placement import detect_accelerators

        old = os.environ.get("SIOS_ACCEL_FAKE")
        os.environ["SIOS_ACCEL_FAKE"] = json.dumps({"npu": "NPU"})
        try:
            self.assertEqual(detect_accelerators().npu, "NPU")
        finally:
            if old is None:
                os.environ.pop("SIOS_ACCEL_FAKE", None)
            else:
                os.environ["SIOS_ACCEL_FAKE"] = old


class ToolPickTests(unittest.TestCase):
    def test_picks_relevant_and_falls_back(self):
        from sios.tools import tool_catalog

        cat = tool_catalog()
        names = {t["name"] for t in cat}
        picked = relevant_names("list the files in Downloads", names)
        self.assertIn("list_dir", picked)
        self.assertLess(len(picked), len(names))
        self.assertIsNone(relevant_names("hello there", names))
        self.assertEqual(len(pick([{"role": "user", "content": "hello there"}], cat)), len(cat))
        self.assertIn("system_info", relevant_names("how much RAM do I have", names))
        self.assertIn("open_anything", relevant_names("open setup.exe", names))


class JobTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.old = {k: os.environ.get(k) for k in ("SIOS_HOME", "SIOS_COMFORT_IN_TESTS", "SIOS_COMFORT_FAKE", "SIOS_COMFORT")}
        os.environ["SIOS_HOME"] = str(self.tmp)
        os.environ["SIOS_COMFORT_IN_TESTS"] = "1"
        os.environ.pop("SIOS_COMFORT", None)
        self.fake = self.tmp / "fake.json"
        os.environ["SIOS_COMFORT_FAKE"] = str(self.fake)

    def tearDown(self):
        for k, v in self.old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def set_fake(self, **kw):
        data = dict(cores=8, mem_total_mb=16000, mem_available_mb=12000, idle_seconds=600)
        data.update(kw)
        self.fake.write_text(json.dumps(data))

    def test_deferred_when_user_active(self):
        self.set_fake(idle_seconds=1, user_active=True)
        res = jobs.run_background([sys.executable, "-c", "print('ran')"], "test job", max_wait=1.5, poll=0.3)
        self.assertEqual(res.status, "deferred")
        self.assertEqual(len(jobs.deferred()), 1)

    def test_runs_when_idle(self):
        self.set_fake()
        res = jobs.run_background([sys.executable, "-c", "print('ran')"], "test job", max_wait=2, poll=0.3)
        self.assertEqual(res.status, "done")
        self.assertIn("ran", res.stdout)

    def test_pauses_when_user_returns_and_resumes(self):
        import threading

        self.set_fake()
        marker = self.tmp / "count.txt"
        code = f"import time\nwhile True:\n    open({str(marker)!r}, 'a').write('x')\n    time.sleep(0.05)\n"

        def user_comes_back():
            time.sleep(1.5)
            self.set_fake(idle_seconds=0, user_active=True)
            time.sleep(2.0)
            self.set_fake()

        t = threading.Thread(target=user_comes_back)
        t.start()
        res = jobs.run_background([sys.executable, "-c", code], "loop", max_wait=2, poll=0.3, timeout=6)
        t.join()
        self.assertGreaterEqual(res.pauses, 1)
        self.assertGreater(res.paused_s, 0.5)

    def test_interactive_reply_blocks_background(self):
        self.set_fake()
        with enforce.interactive():
            ok, why = jobs.comfortable_for_background()
        self.assertFalse(ok)
        self.assertIn("reply", why)
        self.assertTrue(jobs.comfortable_for_background()[0])

    def test_background_prefix_lowers_priority(self):
        self.set_fake()
        prefix = enforce.background_prefix()
        self.assertTrue(any("nice" in p for p in prefix) or not prefix)


if __name__ == "__main__":
    unittest.main()
