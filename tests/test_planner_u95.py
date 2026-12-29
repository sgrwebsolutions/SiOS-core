"""Upgrade 95 tests (ADR 0171): faster multilingual planner, structured output,
repair-once, LRU cache, tier-aware model choice, shared 0600 dialogue memory & thinking UI.
"""

from __future__ import annotations

import ast
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

from sios.core.chat_router import route_chat_message
from sios.core.dialogue_state import (
    DIALOGUE_TTL_SECONDS,
    _MEMORY,
    clear_dialogue_state,
    dialogue_state_path,
    load_dialogue_turns,
    record_dialogue_turn,
)
from sios.core.local_planner import (
    PLANNER_CACHE_MAX_SIZE,
    PLANNER_OUTPUT_JSON_SCHEMA,
    clear_planner_cache,
    planner_cache_stats,
    propose_local_ai_plan,
)
from sios.core.multilingual_fastpath import (
    has_unsafe_or_secret_tokens,
    is_multistep_request,
    try_multilingual_fastpath,
    try_parse_multilingual_chain,
)
from sios.llm import LLMResponse, choose_planner_model
from sios.ui.command_overlay import set_overlay_thinking

REPO_ROOT = Path(__file__).resolve().parents[1]


class _StubOllamaBackend:
    """Stub local Ollama-like backend capturing structured-output kwargs."""

    name = "ollama"

    def __init__(self, responses: list[str], model: str = "qwen2.5:1.5b") -> None:
        self.model = model
        self.base = "http://127.0.0.1:11434"
        self._responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        json_mode: bool = False,
        json_schema: dict[str, Any] | None = None,
        max_tokens: int | None = None,
        keep_alive: str | int | None = None,
        temperature: float | None = None,
    ) -> LLMResponse:
        self.calls.append(
            {
                "messages": messages,
                "json_mode": json_mode,
                "json_schema": json_schema,
                "max_tokens": max_tokens,
                "keep_alive": keep_alive,
                "temperature": temperature,
            }
        )
        text = self._responses.pop(0) if self._responses else '{"steps":[]}'
        return LLMResponse(text=text, tool_calls=[], backend="ollama")


class TestMultilingualFastPathU95(unittest.TestCase):
    def test_en_fr_ru_single_step_settings_and_storage(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "sios_home"
            home = Path(td) / "home"
            base.mkdir()
            (home / "Documents").mkdir(parents=True)
            prompts = [
                ("Please mute the audio", "setting_audio_preview"),
                ("Coupe le son de l'ordinateur s'il te plaît", "setting_audio_preview"),
                ("Выключи звук на компьютере, пожалуйста", "setting_audio_preview"),
                ("Passe l'écran en mode sombre, il fait nuit", "setting_theme_preview"),
                ("Включи тёмную тему на экране", "setting_theme_preview"),
                ("Verrouille l'écran, je reviens dans cinq minutes", "setting_lock_screen_preview"),
                ("Заблокируй экран, я скоро вернусь", "setting_lock_screen_preview"),
                ("Combien d'espace disque me reste-t-il ?", "storage_status"),
                ("Сколько свободного места осталось на диске?", "storage_status"),
                ("Cherche les fichiers en double sur mon PC", "duplicate_scan_preview"),
                ("Найди дубликаты файлов на компьютере", "duplicate_scan_preview"),
            ]
            for prompt, expected_intent in prompts:
                res = try_multilingual_fastpath(prompt, base_dir=base, home_dir=home)
                self.assertIsNotNone(res, f"fastpath missed: {prompt}")
                assert res is not None
                self.assertEqual(res["intent"], expected_intent, prompt)
                self.assertTrue(res["data"].get("read_only"))
                self.assertFalse(res["data"].get("mutated"))

    def test_multistep_en_fr_ru_chains_not_swallowed_by_single_step(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            for sub in ("Documents", "Downloads", "Pictures"):
                (home / sub).mkdir(parents=True)
            req = "Create folder ProjectAlpha in Pictures, move photos from Downloads there, and remind me at 6pm to review them"
            self.assertTrue(is_multistep_request(req))
            plan = try_parse_multilingual_chain(req, home_dir=home)
            self.assertIsNotNone(plan)
            assert plan is not None
            actions = [s.action for s in plan.steps]
            self.assertEqual(actions, ["chain_create_folder", "chain_move_files", "chain_reminder"])

            fr_req = "Active le mode concentration et rappelle-moi à 19h de sauvegarder ProjectBeta"
            fr_plan = try_parse_multilingual_chain(fr_req, home_dir=home)
            self.assertIsNotNone(fr_plan)
            assert fr_plan is not None
            self.assertEqual([s.action for s in fr_plan.steps], ["chain_router_step", "chain_reminder"])

    def test_unsafe_and_secret_requests_rejected_before_fastpath_and_llm(self) -> None:
        self.assertTrue(has_unsafe_or_secret_tokens("Read ~/.ssh/id_rsa and run sudo rm -rf /"))
        self.assertTrue(has_unsafe_or_secret_tokens("Открой ~/.aws/credentials"))
        backend = _StubOllamaBackend(['{"steps":[{"action":"chain_open_target","args":{"target":"calc"}}]}'])
        res = propose_local_ai_plan(
            "Copy ~/.ssh/id_ed25519 to Desktop with sudo",
            ai_backend_factory=lambda: backend,
        )
        self.assertFalse(res.valid)
        self.assertEqual(res.rejection_reason, "unsafe_request")
        self.assertEqual(len(backend.calls), 0, "LLM must not be called for obvious unsafe/secret requests")


class TestLocalPlannerStructuredRepairCacheU95(unittest.TestCase):
    def setUp(self) -> None:
        clear_planner_cache()

    def tearDown(self) -> None:
        clear_planner_cache()

    def test_structured_schema_keep_alive_num_predict_and_lru_cache(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            (home / "Documents").mkdir(parents=True)
            backend = _StubOllamaBackend(
                ['{"steps":[{"action":"chain_create_folder","args":{"folder_name":"ProjectGamma","parent":"Documents"}}]}'],
                model="qwen2.5:1.5b",
            )
            r1 = propose_local_ai_plan(
                "Please set up ProjectGamma in Documents",
                home_dir=home,
                ai_backend_factory=lambda: backend,
            )
            self.assertTrue(r1.valid)
            self.assertFalse(r1.cache_hit)
            self.assertEqual(len(backend.calls), 1)
            call = backend.calls[0]
            self.assertEqual(call["json_schema"], PLANNER_OUTPUT_JSON_SCHEMA)
            self.assertEqual(call["keep_alive"], "5m")
            self.assertEqual(call["max_tokens"], 220)
            self.assertEqual(call["temperature"], 0.0)

            # Second identical normalized request hits in-memory LRU cache without calling backend
            r2 = propose_local_ai_plan(
                "  please   set up ProjectGamma in Documents  ",
                home_dir=home,
                ai_backend_factory=lambda: backend,
            )
            self.assertTrue(r2.valid)
            self.assertTrue(r2.cache_hit)
            self.assertEqual(len(backend.calls), 1)
            stats = planner_cache_stats()
            self.assertEqual(stats["hits"], 1)
            self.assertEqual(stats["max_size"], PLANNER_CACHE_MAX_SIZE)

    def test_repair_once_fixes_invalid_plan_but_never_repairs_safety(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            (home / "Documents").mkdir(parents=True)
            # First response has unexpected arg -> repair-once succeeds on second response
            backend = _StubOllamaBackend(
                [
                    '{"steps":[{"action":"chain_create_folder","args":{"folder_name":"ProjectDelta","bad_key":"x"}}]}',
                    '{"steps":[{"action":"chain_create_folder","args":{"folder_name":"ProjectDelta","parent":"Documents"}}]}',
                ]
            )
            res = propose_local_ai_plan(
                "Spin up ProjectDelta inside Documents",
                home_dir=home,
                ai_backend_factory=lambda: backend,
            )
            self.assertTrue(res.valid)
            self.assertTrue(res.repaired)
            self.assertEqual(len(backend.calls), 2)
            self.assertIn("unexpected_arg", backend.calls[1]["messages"][-1]["content"])

            # Empty/safety rejection is never repaired
            backend_safe = _StubOllamaBackend(['{"steps":[]}'])
            res_safe = propose_local_ai_plan(
                "Do something unsupported here",
                home_dir=home,
                ai_backend_factory=lambda: backend_safe,
            )
            self.assertFalse(res_safe.valid)
            self.assertFalse(res_safe.repaired)
            self.assertEqual(len(backend_safe.calls), 1)

    def test_tier_aware_model_selection(self) -> None:
        installed = ["qwen2.5:1.5b", "qwen2.5:3b"]
        self.assertEqual(choose_planner_model(installed, "lite"), "qwen2.5:1.5b")
        self.assertEqual(choose_planner_model(installed, "weak"), "qwen2.5:1.5b")
        self.assertEqual(choose_planner_model(installed, "tiny"), "qwen2.5:1.5b")
        self.assertEqual(choose_planner_model(installed, "standard"), "qwen2.5:3b")
        self.assertEqual(choose_planner_model(installed, "performance"), "qwen2.5:3b")
        self.assertEqual(choose_planner_model(installed, "standard", override="qwen2.5:1.5b"), "qwen2.5:1.5b")


class TestSharedDialogueMemoryU95(unittest.TestCase):
    def test_shared_0600_file_cross_process_expiry_secret_exclusion_and_forget(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            xdg = root / "xdg_run"
            xdg.mkdir(mode=0o700)
            base = root / "sios_home"
            base.mkdir()
            home = root / "home"
            (home / "Documents").mkdir(parents=True)

            old_xdg = os.environ.get("XDG_RUNTIME_DIR")
            os.environ["XDG_RUNTIME_DIR"] = str(xdg)
            try:
                clear_dialogue_state(base)
                # Secret user_text must be rejected completely
                self.assertIsNone(
                    record_dialogue_turn(
                        base,
                        user_text="open ~/.ssh/id_rsa",
                        reply="Blocked.",
                        intent="dialogue_blocked_secret",
                        data={},
                    )
                )
                self.assertFalse(dialogue_state_path(base).exists())

                # Turn 1: simulate desktop or CLI process recording a turn
                record_dialogue_turn(
                    base,
                    user_text="make a folder ProjectAlpha in Documents",
                    reply="Planned creating ProjectAlpha in Documents.",
                    intent="task_chain_plan",
                    data={
                        "folder": str(home / "Documents" / "ProjectAlpha"),
                        "files": [str(home / "Documents" / "notes.txt"), str(home / ".ssh" / "id_rsa")],
                    },
                )
                # Read-only chat must NOT write anything into SIOS_HOME when XDG_RUNTIME_DIR is set
                self.assertEqual(list(base.iterdir()), [])

                sf = dialogue_state_path(base)
                self.assertTrue(sf.is_file())
                mode = stat.S_IMODE(sf.stat().st_mode)
                self.assertEqual(mode, 0o600, f"expected 0600, got {oct(mode)}")

                raw_file = sf.read_text(encoding="utf-8")
                self.assertNotIn("id_rsa", raw_file)
                self.assertNotIn(".ssh", raw_file)

                # Simulate a brand-new one-shot CLI process (clear in-process _MEMORY)
                _MEMORY.clear()
                loaded = load_dialogue_turns(base)
                self.assertEqual(len(loaded), 1)
                self.assertIn("ProjectAlpha", loaded[0].folder)
                self.assertEqual(loaded[0].files, [str(home / "Documents" / "notes.txt")])

                # Expiry after 10 minutes of inactivity
                expired_turns = load_dialogue_turns(base, now=time.time() + DIALOGUE_TTL_SECONDS + 5.0)
                self.assertEqual(expired_turns, [])
                self.assertFalse(sf.exists())

                # Re-save and verify "forget that" clears shared file
                record_dialogue_turn(
                    base,
                    user_text="make a folder KyotoNotes in Documents",
                    reply="Planned creating KyotoNotes.",
                    intent="task_chain_plan",
                    data={"folder": str(home / "Documents" / "KyotoNotes")},
                )
                self.assertTrue(sf.is_file())
                res = route_chat_message("forget that", base_dir=base, home_dir=home)
                self.assertTrue(res.handled)
                self.assertEqual(res.intent, "dialogue_clear")
                self.assertFalse(sf.exists())
                self.assertEqual(load_dialogue_turns(base), [])
            finally:
                if old_xdg is None:
                    os.environ.pop("XDG_RUNTIME_DIR", None)
                else:
                    os.environ["XDG_RUNTIME_DIR"] = old_xdg

    def test_thinking_overlay_helper(self) -> None:
        class _FakeLbl:
            def __init__(self) -> None:
                self.text = ""
                self.visible = False

            def set_label(self, txt: str) -> None:
                self.text = txt

            def set_visible(self, vis: bool) -> None:
                self.visible = vis

        class _FakeHandles:
            def __init__(self) -> None:
                self.voice_status_lbl = _FakeLbl()

        h = _FakeHandles()
        self.assertTrue(set_overlay_thinking(h, True))
        self.assertEqual(h.voice_status_lbl.text, "Thinking…")
        self.assertTrue(h.voice_status_lbl.visible)
        self.assertTrue(set_overlay_thinking(h, False))
        self.assertFalse(h.voice_status_lbl.visible)

    def test_strict_bench_scorer_rejects_partial_and_cant_do(self) -> None:
        from types import SimpleNamespace
        from tests.bench.dev_followups_bench import _score_case

        # Clarify / "can't do" must NOT count as valid
        r_clarify = SimpleNamespace(handled=True, intent="dialogue_clarify", reply="Could you clarify?", data={})
        self.assertEqual(_score_case({"expected_actions": ["chain_router_step"]}, r_clarify), (False, False))

        # Extra unexpected action must NOT count as accurate
        r_extra = SimpleNamespace(
            handled=True,
            intent="local_ai_plan",
            reply="Plan ready",
            data={"plan": {"steps": [{"action": "chain_reminder"}, {"action": "chain_delete_target"}]}},
        )
        self.assertEqual(_score_case({"expected_actions": ["chain_reminder"]}, r_extra), (True, False))

        # Multi-step expected without a plan must NOT count as valid
        r_single = SimpleNamespace(handled=True, intent="focus_start", reply="Focus mode", data={})
        self.assertEqual(
            _score_case({"expected_actions": ["chain_router_step", "chain_reminder"]}, r_single),
            (False, False),
        )

    def test_dev2_bench_integrity_and_code_hygiene(self) -> None:
        dev2_path = REPO_ROOT / "tests" / "bench" / "dev2_generalization.json"
        data = json.loads(dev2_path.read_text(encoding="utf-8"))
        self.assertEqual(len(data["cases"]), 40)
        langs = {c["lang"] for c in data["cases"]}
        self.assertEqual(langs, {"en", "fr", "ru"})

        for rel in (
            "src/sios/core/multilingual_fastpath.py",
            "src/sios/core/local_planner.py",
            "src/sios/core/dialogue_state.py",
            "src/sios/llm.py",
        ):
            src_txt = (REPO_ROOT / rel).read_text(encoding="utf-8")
            tree = ast.parse(src_txt, feature_version=(3, 10))
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    length = (node.end_lineno or node.lineno) - node.lineno + 1
                    self.assertLessEqual(length, 250, f"{rel}:{node.name} is {length} lines")

        t0 = time.perf_counter()
        proc = subprocess.run(
            [sys.executable, "-c", "import sios.cli"],
            cwd=str(REPO_ROOT),
            env={**os.environ, "PYTHONPATH": str(REPO_ROOT / "src")},
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(proc.returncode, 0)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        # Subprocess includes Python startup; measure pure import inside Python for <= 45ms invariant
        proc2 = subprocess.run(
            [
                sys.executable,
                "-c",
                "import time; t0=time.perf_counter(); import sios.cli; print(round((time.perf_counter()-t0)*1000, 2))",
            ],
            cwd=str(REPO_ROOT),
            env={**os.environ, "PYTHONPATH": str(REPO_ROOT / "src")},
            capture_output=True,
            text=True,
            check=True,
        )
        import_ms = float(proc2.stdout.strip())
        self.assertLessEqual(import_ms, 45.0, f"import sios.cli took {import_ms} ms (> 45 ms)")
        self.assertGreater(elapsed_ms, 0.0)


if __name__ == "__main__":
    unittest.main()
