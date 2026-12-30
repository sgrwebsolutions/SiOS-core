"""Unit tests for Upgrade 109 (ADR 0185): multilingual router generalization."""

from __future__ import annotations

import ast
import hashlib
import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from sios.core.chat_router import route_chat_message
from sios.core.everyday_controls import set_command_runner
from sios.core.everyday_tasks import parse_everyday_task
from sios.core.local_planner import (
    propose_local_ai_plan,
    score_plan_confidence,
    validate_proposed_chain,
)
from sios.core.text_norm import correct_domain_token, fold_accents, normalize_domain_typos

ROOT = Path(__file__).resolve().parent.parent


class RouterGeneralizationU109Tests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sios-u109-test-")
        self.tmp = Path(self._tmp.name)
        self.base = self.tmp / "sios"
        self.home = self.tmp / "home"
        self.base.mkdir(parents=True, exist_ok=True)
        for sub in ("Documents", "Downloads", "Desktop", "Pictures"):
            (self.home / sub).mkdir(parents=True, exist_ok=True)
        (self.home / "Downloads" / "sample.pdf").write_text("pdf", encoding="utf-8")
        set_command_runner(
            lambda cmd: (0, "ok") if cmd and cmd[0] in ("wpctl", "pactl", "bluetoothctl", "nmcli", "brightnessctl") else (127, "not found")
        )

    def tearDown(self) -> None:
        set_command_runner(None)
        self._tmp.cleanup()

    def test_01_text_norm_accents_typos_and_guards(self) -> None:
        self.assertEqual(fold_accents("Téléchargements luminosité ёлка"), "Telechargements luminosite елка")
        self.assertEqual(correct_domain_token("volum"), "volume")
        self.assertEqual(correct_domain_token("volme"), "volume")
        self.assertEqual(correct_domain_token("luminositer"), "luminosite")
        self.assertEqual(correct_domain_token("blutooth"), "bluetooth")
        self.assertEqual(correct_domain_token("громкост"), "громкость")
        # Must NOT corrupt normal verbs, paths, or filenames with extensions
        self.assertEqual(correct_domain_token("monte"), "monte")
        self.assertEqual(correct_domain_token("sample.pdf"), "sample.pdf")
        self.assertEqual(correct_domain_token("~/.ssh/id_rsa"), "~/.ssh/id_rsa")
        norm = normalize_domain_typos("Crank the volum to 50% and open sample.pdf")
        self.assertIn("volume", norm)
        self.assertIn("sample.pdf", norm)

    def test_02_everyday_tasks_typo_and_ordering(self) -> None:
        t_vol = parse_everyday_task("crank the volum up to 65%")
        self.assertIsNotNone(t_vol)
        self.assertEqual(t_vol["kind"], "volume")
        self.assertEqual(t_vol["pct"], 65)

        t_fr_br = parse_everyday_task("baisse la luminositer à 25%")
        self.assertIsNotNone(t_fr_br)
        self.assertEqual(t_fr_br["kind"], "brightness")
        self.assertEqual(t_fr_br["pct"], 25)

        # Power-saving takes precedence over battery_status when both are mentioned
        t_pwr = parse_everyday_task("my battery is low, turn on power saving mode")
        self.assertIsNotNone(t_pwr)
        self.assertEqual(t_pwr["kind"], "power_profile")
        self.assertEqual(t_pwr["profile"], "power-saver")

        t_dnd = parse_everyday_task("silence notifications for a bit")
        self.assertIsNotNone(t_dnd)
        self.assertEqual(t_dnd["kind"], "dnd")
        self.assertTrue(t_dnd["enabled"])

    def test_03_multilingual_time_help_open_and_rewind(self) -> None:
        for prompt in ("tell me what time it is", "tu peux me dire l'heure ?", "подскажи сколько времени"):
            res = route_chat_message(prompt, base_dir=self.base, home_dir=self.home, enable_ai_planner=False)
            self.assertTrue(res.handled, prompt)
            self.assertEqual(res.intent, "everyday_calc", prompt)

        for prompt in ("hi, how can you help me?", "bonjour, comment tu peux m'aider ?", "привет, чем ты можешь помочь?"):
            res = route_chat_message(prompt, base_dir=self.base, home_dir=self.home, enable_ai_planner=False)
            self.assertTrue(res.handled, prompt)
            self.assertEqual(res.intent, "help_overview", prompt)

        for prompt in ("show me my Downloads directory", "affiche mon dossier Téléchargements", "покажи папку Загрузки"):
            res = route_chat_message(prompt, base_dir=self.base, home_dir=self.home, enable_ai_planner=False)
            self.assertTrue(res.handled, prompt)
            self.assertEqual(res.intent, "open_folder", prompt)

        res_exe = route_chat_message("boot up tool.exe please", base_dir=self.base, home_dir=self.home, enable_ai_planner=False)
        self.assertTrue(res_exe.handled)
        self.assertIn("open_anything", res_exe.intent)

        res_res = route_chat_message("pick up my previous workspace", base_dir=self.base, home_dir=self.home, enable_ai_planner=False)
        self.assertTrue(res_res.handled)
        self.assertEqual(res_res.intent, "session_continuity_resume")

    def test_04_planner_out_of_scope_and_confidence_calibration(self) -> None:
        for prompt in (
            "order me a burger right now",
            "commande moi un burger en livraison",
            "купи мне билет на самолёт на завтра",
        ):
            res = propose_local_ai_plan(
                prompt,
                base_dir=self.base,
                home_dir=self.home,
                llm_fn=lambda _p: '{"s":[{"a":"cmd","c":"mute audio"}]}',
            )
            self.assertFalse(res.valid, prompt)
            self.assertEqual(res.rejection_reason, "out_of_scope", prompt)

        # Valid FR/RU router clauses should not be falsely penalized
        plan_fr, reason_fr = validate_proposed_chain(
            '{"s":[{"a":"cmd","c":"active le filtre nuit"}]}',
            raw_request="active le filtre nuit",
            home_dir=self.home,
        )
        self.assertEqual(reason_fr, "ok")
        self.assertIsNotNone(plan_fr)
        conf_fr, _ = score_plan_confidence("active le filtre nuit", plan_fr, is_multistep=False)
        self.assertGreaterEqual(conf_fr, 0.8)

        # Low-confidence gibberish triggers two-choice clarify fallback instead of guessing
        res_clar = propose_local_ai_plan(
            "florb the snazzle please",
            base_dir=self.base,
            home_dir=self.home,
            llm_fn=lambda _p: '{"s":[{"a":"cmd","c":"florb the snazzle"}]}',
            allow_escalation=False,
        )
        self.assertFalse(res_clar.valid)
        self.assertTrue(res_clar.needs_clarification)
        self.assertEqual(len(res_clar.clarify_options), 2)

    def test_05_invariants_ast_manifest_and_import_budget(self) -> None:
        targets = [
            ROOT / "src/sios/core/text_norm.py",
            ROOT / "src/sios/core/everyday_tasks.py",
            ROOT / "src/sios/core/everyday_calc.py",
            ROOT / "src/sios/core/multilingual_fastpath.py",
            ROOT / "src/sios/core/nlu_intent.py",
            ROOT / "src/sios/core/local_planner.py",
            ROOT / "src/sios/core/chat_router.py",
        ]
        manifest = json.loads((ROOT / "src/sios/core/protected_manifest.json").read_text(encoding="utf-8"))
        for p in targets:
            src = p.read_text(encoding="utf-8")
            tree = ast.parse(src, filename=str(p), feature_version=(3, 10))
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    end = getattr(node, "end_lineno", node.lineno) or node.lineno
                    self.assertLessEqual(end - node.lineno + 1, 250, f"{p.name}:{node.name} exceeds 250 lines")
            rel = str(p.relative_to(ROOT))
            if rel in manifest["files"]:
                digest = hashlib.sha256(p.read_bytes()).hexdigest()
                self.assertEqual(manifest["files"][rel], digest, f"manifest mismatch: {rel}")

        t0 = time.perf_counter()
        proc = subprocess.run(
            [sys.executable, "-c", "import sios.cli"],
            cwd=str(ROOT),
            env={"PYTHONPATH": str(ROOT / "src"), "PATH": "/usr/bin:/bin"},
            capture_output=True,
            text=True,
            check=False,
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertLess(elapsed_ms, 250.0)


if __name__ == "__main__":
    unittest.main()
