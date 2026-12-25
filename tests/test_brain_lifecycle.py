"""End-to-end tests for SiOS real model lifecycle, adapters, knowledge transfer & watchdog (ADR 0036)."""

from __future__ import annotations

import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from sios.brain.adapters import (
    adapt_messages,
    clean_model_output,
    detect_model_family,
    get_prompt_adapter,
)
from sios.brain.catalog import ModelCandidate, load_fallback_catalog
from sios.brain.fit import estimate_hardware_fit, rank_candidates_for_hardware
from sios.brain.knowledge import (
    build_knowledge_context,
    collect_knowledge_inventory,
    search_memory_index,
)
from sios.brain.manager import (
    brain_status,
    check_post_switch_regression,
    pin_model,
    rollback_model,
    scout_models,
    switch_model,
    unpin_model,
)
from sios.brain.tryout import (
    TryoutMetrics,
    build_tuning_eval_set,
    should_switch,
)
from sios.goals.composer import load_learned_recipes, save_learned_recipe
from sios.goals.schema import CapabilityRecipe
from sios.hardware import GpuInfo, HardwareProfile
from sios.llm import MockLLM
from sios.memory import log_task, remember
from sios.modes import set_mode
from sios.self_improve.journal import JournalEntry, append_journal
from sios.self_improve.observe import record_signal
from sios.tools import tool_brain_control


def _hw(cores: int, ram_gb: int, disk_gb: int = 120, vram_gb: int = 0) -> HardwareProfile:
    gpus = [GpuInfo(name='Simulated GPU', vendor='nvidia', memory_mb=vram_gb * 1024)] if vram_gb > 0 else []
    return HardwareProfile(
        hostname="sim-pc",
        os_name="Linux",
        os_version="6.12",
        kernel="6.12.0",
        arch="x86_64",
        cpu_model="Simulated CPU",
        cpu_cores=cores,
        cpu_threads=cores * 2,
        ram_mb=ram_gb * 1024,
        ram_available_mb=int(ram_gb * 1024 * 0.75),
        storage_total_gb=float(disk_gb * 2),
        storage_free_gb=float(disk_gb),
        gpus=gpus,
    )


class TestBrainLifecycle(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix='sios_brain_lc_')
        self._old_home = os.environ.get("SIOS_HOME")
        os.environ["SIOS_HOME"] = self._tmp.name
        set_mode("local")

    def tearDown(self) -> None:
        if self._old_home is None:
            os.environ.pop("SIOS_HOME", None)
        else:
            os.environ["SIOS_HOME"] = self._old_home
        self._tmp.cleanup()

    def test_hardware_fit_weak_mid_strong_and_gpu(self) -> None:
        catalog = load_fallback_catalog()
        weak = _hw(cores=2, ram_gb=4, disk_gb=25)
        mid = _hw(cores=8, ram_gb=16, disk_gb=120)
        gpu_strong = _hw(cores=16, ram_gb=32, disk_gb=500, vram_gb=12)

        weak_ranked = rank_candidates_for_hardware(catalog, weak)
        mid_ranked = rank_candidates_for_hardware(catalog, mid)
        gpu_ranked = rank_candidates_for_hardware(catalog, gpu_strong)

        self.assertTrue(weak_ranked)
        self.assertEqual(weak_ranked[0][0].id, "qwen2.5:0.5b")
        # 7B must not fit on 4 GB weak PC
        self.assertNotIn("qwen2.5:7b", [c.id for c, _ in weak_ranked])

        # Mid 16 GB CPU fits 3B cleanly
        self.assertIn("qwen2.5:3b", [c.id for c, _ in mid_ranked])

        # Strong 12 GB VRAM GPU picks 7B with full GPU offload
        self.assertEqual(gpu_ranked[0][0].id, "qwen2.5:7b")
        self.assertEqual(gpu_ranked[0][1].gpu_offload, "full")
        self.assertGreater(gpu_ranked[0][1].estimated_tps, mid_ranked[0][1].estimated_tps)

    def test_ants_hints_boost_and_skip(self) -> None:
        catalog = load_fallback_catalog()
        mid = _hw(cores=8, ram_gb=16, disk_gb=120)
        bad_ants = {
            "qwen2.5:3b": {"samples": 5, "avg_eval_score": 25.0, "fit_rate": 0.2},
            "qwen2.5:1.5b": {"samples": 5, "avg_eval_score": 92.0, "fit_rate": 1.0},
        }
        ranked = rank_candidates_for_hardware(catalog, mid, ants_scores=bad_ants)
        ids = [c.id for c, _ in ranked]
        self.assertNotIn("qwen2.5:3b", ids)
        self.assertIn("qwen2.5:1.5b", ids)

    def test_prompt_adapters_across_families(self) -> None:
        self.assertEqual(detect_model_family("qwen2.5:3b"), "qwen")
        self.assertEqual(detect_model_family("llama3.2:1b"), "llama")
        self.assertEqual(detect_model_family("gemma2:2b"), "gemma")
        self.assertEqual(detect_model_family("phi3:mini"), "phi")
        self.assertEqual(detect_model_family("mistral:7b"), "mistral")
        self.assertEqual(detect_model_family("smollm2:1.7b"), "smollm")
        self.assertEqual(detect_model_family("custom-unknown"), "generic")

        # Strips Llama markdown fences and thinking tags cleanly
        fenced = "```json\n{\"goal_id\": \"play_music\"}\n```"
        cleaned = clean_model_output(fenced, "llama3.2:1b", json_mode=True)
        self.assertEqual(cleaned, '{"goal_id": "play_music"}')

        thought = "<think>reasoning</think>Sure! {\"ok\": true}"
        self.assertEqual(clean_model_output(thought, "qwen2.5:3b", json_mode=True), '{"ok": true}')

        msgs = adapt_messages(
            [{"role": "user", "content": "hi"}],
            "llama3.2:1b",
            json_mode=True,
            knowledge_context="User preferences: name=Alex",
        )
        self.assertEqual(msgs[0]["role"], "system")
        self.assertIn("Alex", msgs[0]["content"])
        self.assertEqual(get_prompt_adapter("llama3.2:1b").tool_style, "json_block")

    def test_tuning_eval_set_never_touches_sealed(self) -> None:
        cases = build_tuning_eval_set(sample_size=12, seed=42)
        self.assertEqual(len(cases), 12)
        self.assertTrue(all(c.split == "tuning" for c in cases))

    def test_should_switch_requires_margin_and_comfort(self) -> None:
        cand = load_fallback_catalog()[2]  # qwen2.5:3b
        cur = TryoutMetrics(
            model_id="qwen2.5:0.5b", quality_score=75.0, intent_score=60.0, tool_json_score=80.0,
            recipe_score=60.0, multilingual_score=100.0, user_tasks_score=100.0,
            tokens_per_sec=60.0, ttft_ms=80.0, peak_ram_mb=500, within_comfort_budget=True, passed=True,
        )
        better = TryoutMetrics(
            model_id="qwen2.5:3b", quality_score=95.0, intent_score=100.0, tool_json_score=100.0,
            recipe_score=100.0, multilingual_score=100.0, user_tasks_score=100.0,
            tokens_per_sec=19.0, ttft_ms=250.0, peak_ram_mb=2400, within_comfort_budget=True, passed=True,
        )
        tiny_gain = TryoutMetrics(
            model_id="qwen2.5:3b", quality_score=77.0, intent_score=70.0, tool_json_score=80.0,
            recipe_score=70.0, multilingual_score=100.0, user_tasks_score=100.0,
            tokens_per_sec=19.0, ttft_ms=250.0, peak_ram_mb=2400, within_comfort_budget=True, passed=True,
        )
        over_comfort = TryoutMetrics(
            model_id="qwen2.5:3b", quality_score=98.0, intent_score=100.0, tool_json_score=100.0,
            recipe_score=100.0, multilingual_score=100.0, user_tasks_score=100.0,
            tokens_per_sec=2.0, ttft_ms=5000.0, peak_ram_mb=14000, within_comfort_budget=False, passed=False,
        )
        self.assertTrue(should_switch(cur, better, cand).should_switch)
        self.assertFalse(should_switch(cur, tiny_gain, cand).should_switch)
        self.assertFalse(should_switch(cur, over_comfort, cand).should_switch)

    def test_model_agnostic_knowledge_transfer_and_search(self) -> None:
        remember("Alex", key="name")
        remember("vim", key="preferred_editor")
        remember("User is a systems engineer working on distributed tools")
        log_task("zip my holiday photos", "Zipped 12 photos", ["run_command"])
        save_learned_recipe(
            CapabilityRecipe(
                id="learned_qr_reader",
                capability="qr_reader",
                title="Read QR code from image",
                working_text="Reading QR code...",
                action="apt_install",
                params={"packages": ["zbar-tools"]},
                risk_level="safe",
            )
        )
        append_journal(
            JournalEntry(
                id="imp_test_1",
                timestamp=datetime.now().isoformat(timespec="seconds"),
                kind="config_tweak",
                title="Faster opener timeout",
                why="Opener waited too long",
                what_changed="opener_timeout_s: 15 -> 8",
                decision="applied",
                reason="35% faster",
            )
        )

        before = collect_knowledge_inventory()
        self.assertGreaterEqual(before.facts_count, 1)
        self.assertGreaterEqual(before.preferences_count, 2)
        self.assertEqual(before.learned_recipes_count, 1)
        self.assertEqual(before.improvement_journal_count, 1)

        sw = switch_model("llama3.2:1b", reindex_for_model=True, force=True)
        self.assertEqual(sw["status"], "switched")
        self.assertTrue(sw["knowledge_preserved"])
        self.assertTrue(sw["transfer_verification"]["ok"])
        self.assertEqual(sw["model_family"], "llama")
        self.assertEqual(sw["reindex"]["status"], "completed")
        self.assertEqual(sw["reindex"]["embedding_model"], "embed:llama3.2:1b")

        hits = search_memory_index("cloud systems systems engineer", top_k=3)
        self.assertTrue(hits)
        self.assertIn("distributed", hits[0]["text"])

        self.assertIn("learned_qr_reader", load_learned_recipes())
        ctx = build_knowledge_context("cloud systems")
        self.assertIn("Alex", ctx)
        self.assertIn("learned_qr_reader", ctx)

    def test_post_switch_watchdog_auto_rollback_and_pinning(self) -> None:
        switch_model("qwen2.5:3b", metrics={"model_id": "qwen2.5:3b", "quality_score": 95.0, "intent_score": 100.0, "tool_json_score": 100.0, "recipe_score": 100.0, "multilingual_score": 100.0, "user_tasks_score": 100.0, "tokens_per_sec": 19.0, "ttft_ms": 200.0, "peak_ram_mb": 2300, "within_comfort_budget": True, "passed": True}, force=True)
        switch_model("llama3.2:1b", force=True)

        # Healthy before failures
        self.assertEqual(check_post_switch_regression()["status"], "healthy")

        # Record 3 post-switch failures -> automatic rollback to qwen2.5:3b
        for i in range(3):
            record_signal("goal_failure", f"goal_{i}", ok=False, error_code="bad_json")
        wd = check_post_switch_regression()
        self.assertEqual(wd["status"], "auto_rolled_back")
        self.assertTrue(wd["rolled_back"])
        self.assertEqual(brain_status()["active_model"], "qwen2.5:3b")

        # Pinning blocks switch
        pin_model("qwen2.5:3b")
        self.assertEqual(switch_model("qwen2.5:0.5b")["status"], "blocked_pinned")
        unpin_model()
        self.assertEqual(switch_model("qwen2.5:0.5b")["status"], "switched")
        # Manual rollback restores qwen2.5:3b
        rb = rollback_model()
        self.assertEqual(rb["status"], "rolled_back")
        self.assertEqual(rb["active_model"], "qwen2.5:3b")

    def test_modes_and_multilingual_brain_chat(self) -> None:
        # Local mode: zero network
        set_mode("local")
        local_scout = scout_models()
        self.assertFalse(local_scout["network_used"])

        # Connected mode: scheduled scout defers on metered bandwidth
        set_mode("connected")
        deferred = scout_models(scheduled=True, bandwidth_allows=lambda: False)
        self.assertEqual(deferred["status"], "deferred_comfort")
        self.assertFalse(deferred["network_used"])
        set_mode("local")

        # Multilingual chat triggers (EN / FR / RU)
        mock = MockLLM()
        cases = [
            ("which AI are you using?", "status"),
            ("quelle IA utilises-tu ?", "status"),
            ("какой ИИ ты используешь?", "status"),
            ("upgrade your brain", "upgrade"),
            ("mets à jour ton cerveau", "upgrade"),
            ("обнови свой мозг", "upgrade"),
            ("go back to the previous model", "rollback"),
            ("reviens au modèle précédent", "rollback"),
            ("вернись к предыдущей модели", "rollback"),
        ]
        for prompt, expected_action in cases:
            resp = mock.complete([{"role": "user", "content": prompt}], [])
            self.assertTrue(resp.tool_calls, f'No tool call for: {prompt}')
            self.assertEqual(resp.tool_calls[0].name, "brain_control", f"Wrong tool for: {prompt}")
            self.assertEqual(resp.tool_calls[0].arguments.get("action"), expected_action, f"Wrong action for: {prompt}")

        out = tool_brain_control({"action": "upgrade"})
        self.assertTrue("upgrade" in out.lower() or "best fitting" in out.lower())


if __name__ == "__main__":
    unittest.main()
