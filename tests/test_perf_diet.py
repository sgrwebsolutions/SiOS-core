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


    def test_04_u102_ui_app_lazy_imports_no_ants_brain_goals_stt(self) -> None:
        """Upgrade 102 regression budget: importing sios.ui.app must not eagerly load heavy subsystems."""
        import json
        import os
        import subprocess
        import sys

        code = (
            "import json, sys, time; "
            "t0=time.monotonic(); import sios.ui.app; dt=(time.monotonic()-t0)*1000; "
            "mods=sorted(m for m in sys.modules if m.startswith('sios.')); "
            "forbidden=[m for m in sys.modules if m.startswith(("
            "'sios.ants','sios.brain','sios.goals','sios.voice.stt','sios.voice.tts','sios.voice.pipeline','cryptography'"
            "))]; "
            "print(json.dumps({'ms':round(dt,2),'sios_count':len(mods),'forbidden':forbidden}))"
        )
        out = subprocess.check_output([sys.executable, "-c", code], text=True, env=dict(os.environ)).strip()
        d = json.loads(out)
        self.assertEqual(d["forbidden"], [], f"sios.ui.app eagerly imported forbidden heavy modules: {d['forbidden']}")
        self.assertLessEqual(d["sios_count"], 30, f"Too many eager sios.* modules on ui.app import: {d['sios_count']}")

    def test_05_u102_ants_package_lazy_import(self) -> None:
        """Upgrade 102 regression budget: importing sios.ants does not eagerly load signing/node/quorum."""
        import json
        import os
        import subprocess
        import sys

        code = (
            "import json, sys; import sios.ants; "
            "loaded=sorted(m for m in sys.modules if m.startswith('sios.ants.')); "
            "print(json.dumps({'loaded':loaded,'tiers':list(sios.ants.TIERS)}))"
        )
        out = subprocess.check_output([sys.executable, "-c", code], text=True, env=dict(os.environ)).strip()
        d = json.loads(out)
        self.assertEqual(d["loaded"], [], f"sios.ants eagerly loaded submodules: {d['loaded']}")
        self.assertEqual(d["tiers"], ["weak", "mid", "strong"])

    def test_06_u102_session_launcher_and_iso_diet_configs(self) -> None:
        """Upgrade 102: session launcher uses one-shot --prepare-session and ISO enables zram, earlyoom & conditional ollama."""
        root = Path(__file__).resolve().parents[1]
        sess_sh = (root / "scripts" / "sios-session").read_text(encoding="utf-8")
        self.assertIn("--prepare-session", sess_sh)
        self.assertNotIn("exec python3 -m sios ui --session", sess_sh)

        iso_sh = (root / "scripts" / "build_iso.sh").read_text(encoding="utf-8")
        self.assertIn("systemd-zram-generator", iso_sh)
        self.assertIn("earlyoom", iso_sh)
        self.assertIn("/etc/systemd/zram-generator.conf", iso_sh)
        self.assertIn("/etc/sysctl.d/99-sios-diet.conf", iso_sh)
        self.assertIn("/etc/default/earlyoom", iso_sh)
        self.assertIn("ConditionMemory=>=3072M", iso_sh)
        self.assertIn("sios-ollama-autostart.service", iso_sh)


    def test_07_u102_card_only_dri_is_not_gpu(self) -> None:
        """A display-only card node must not select the GL glass renderer."""
        from sios.ui.glassform import hardware_gl_available

        with tempfile.TemporaryDirectory() as td:
            dri = Path(td)
            (dri / "card0").write_text("", encoding="utf-8")
            self.assertFalse(hardware_gl_available(str(dri)))
            (dri / "renderD128").write_text("", encoding="utf-8")
            self.assertTrue(hardware_gl_available(str(dri)))

    def test_08_u102_cli_import_budget(self) -> None:
        import os
        import subprocess
        import sys

        code = "import time; t=time.monotonic(); import sios.cli; print((time.monotonic()-t)*1000)"
        samples = []
        for _ in range(3):
            out = subprocess.check_output([sys.executable, "-c", code], text=True, env=dict(os.environ)).strip()
            samples.append(float(out))
        self.assertLessEqual(min(samples), 45.0, f"import sios.cli too slow: {samples}")


    def test_09_u102_ui_import_starts_no_threads_or_processes(self) -> None:
        import json
        import os
        import subprocess
        import sys

        code = (
            "import json, os, subprocess, threading; "
            "before=len(threading.enumerate()); "
            "import sios.ui.app, sios.ui.session; "
            "print(json.dumps({'extra_threads':len(threading.enumerate())-before,"
            "'os_threads':len(os.listdir('/proc/self/task'))}))"
        )
        env = dict(os.environ)
        env["SIOS_ONBOARD_TIER"] = "weak"
        env["SIOS_LLM"] = "mock"
        out = subprocess.check_output([sys.executable, "-c", code], text=True, env=env).strip()
        d = json.loads(out)
        self.assertEqual(d["extra_threads"], 0, d)
        self.assertLessEqual(d["os_threads"], 2, d)

    def test_10_u102_ollama_on_demand_keeps_model_store_root_owned(self) -> None:
        import os
        import tempfile
        from unittest import mock

        from sios import llm

        root = Path(__file__).resolve().parents[1]
        iso_sh = (root / "scripts" / "build_iso.sh").read_text(encoding="utf-8")
        self.assertNotIn('chown -R sios:sios /var/lib/ollama', iso_sh)
        self.assertIn("sios-ollama-ondemand.path", iso_sh)
        self.assertIn("ExecStart=/usr/bin/systemctl start --no-block ollama.service", iso_sh)
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"SIOS_LLM": "mock"}):
            self.assertFalse(llm._maybe_start_local_ollama("http://127.0.0.1:11434"))
        with mock.patch.dict(os.environ, {"SIOS_LLM": "auto"}):
            self.assertFalse(llm._maybe_start_local_ollama("https://example.com"))
            if not os.path.isdir("/run/sios-ollama"):
                with mock.patch("subprocess.Popen") as popen:
                    self.assertFalse(llm._maybe_start_local_ollama("http://127.0.0.1:11434"))
                    popen.assert_not_called()



if __name__ == "__main__":
    unittest.main()
