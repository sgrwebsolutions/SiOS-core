"""Unit tests for SiOS Model Scout & Evolving Brain (ADR 0021).

All HTTP discovery calls are mocked; no real network traffic or large downloads occur.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from sios.brain.ants import ModelFitReport, check_model_fit_packet, pull_peer_fit_scores, share_model_fit_score
from sios.brain.catalog import (
    ModelCandidate,
    classify_license,
    discover_candidates,
    load_fallback_catalog,
    verify_fallback_catalog,
)
from sios.brain.fit import estimate_hardware_fit, hardware_class_and_bucket, rank_candidates_for_hardware
from sios.brain.knowledge import (
    DisabledLoRAHook,
    load_memory_index,
    reindex_memory_background,
    revalidate_learned_recipes,
)
from sios.brain.manager import (
    brain_status,
    garbage_collect_models,
    load_brain_state,
    pin_model,
    rollback_model,
    save_brain_state,
    scout_models,
    set_auto_switch_policy,
    switch_model,
    tryout_candidate,
    unpin_model,
)
from sios.brain.tryout import build_private_eval_set, evaluate_model, should_switch
from sios.goals.composer import save_learned_recipe
from sios.goals.schema import CapabilityRecipe
from sios.hardware import GpuInfo, HardwareProfile
from sios.hive import settings as hive_settings
from sios.llm import LLMResponse, ToolCall
from sios.memory import log_task, remember
from sios.modes import set_mode


def _hw(ram_gb: int = 16, cores: int = 8, vram_gb: int = 0, disk_free_gb: float = 80.0) -> HardwareProfile:
    gpus = [GpuInfo(name="RTX 4070", vendor="nvidia", memory_mb=vram_gb * 1024)] if vram_gb > 0 else []
    return HardwareProfile(
        hostname="testbox",
        os_name="Debian",
        os_version="13",
        kernel="6.12",
        arch="x86_64",
        cpu_model="Test CPU",
        cpu_cores=cores,
        cpu_threads=cores * 2,
        ram_mb=ram_gb * 1024,
        ram_available_mb=int(ram_gb * 1024 * 0.8),
        gpus=gpus,
        storage_total_gb=256.0,
        storage_free_gb=disk_free_gb,
    )


class _SmartFakeBackend:
    name = "fake-strong"

    def complete(self, messages, tools):
        p = messages[-1]["content"]
        if "Play Bohemian Rhapsody" in p:
            return LLMResponse(text='{"goal_id": "play_music"}', backend=self.name)
        if "Pas de son" in p:
            return LLMResponse(text='{"goal_id": "fix_sound"}', backend=self.name)
        if "Киберпанк" in p:
            return LLMResponse(text='{"goal_id": "play_game"}', backend=self.name)
        if "hardware_info" in p:
            return LLMResponse(
                text='{"reply": "Checking hardware.", "tool_calls": [{"name": "hardware_info", "arguments": {}}]}',
                tool_calls=[ToolCall("hardware_info", {})],
                backend=self.name,
            )
        if "undo_last" in p:
            return LLMResponse(
                text='{"reply": "Undoing last action.", "tool_calls": [{"name": "undo_last", "arguments": {}}]}',
                tool_calls=[ToolCall("undo_last", {})],
                backend=self.name,
            )
        if "pdf_viewer" in p:
            rec = {
                "id": "custom.pdf-viewer",
                "capability": "pdf_viewer",
                "title": "Install Evince PDF viewer",
                "working_text": "Installing Evince...",
                "action": "apt_install",
                "params": {"packages": ["evince"]},
            }
            return LLMResponse(text=json.dumps(rec), backend=self.name)
        if "français" in p:
            return LLMResponse(text="La commande annuler permet de revenir sur le dernier changement.", backend=self.name)
        if "русском" in p:
            return LLMResponse(text="Отмена безопасно возвращает последнее изменение в системе.", backend=self.name)
        return LLMResponse(text="SiOS undo safely reverses the last change it made on your PC.", backend=self.name)


class _WeakFakeBackend:
    name = "fake-weak"

    def complete(self, messages, tools):
        return LLMResponse(text="ok", backend=self.name)


class ModelScoutTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.mkdtemp(prefix="sios-brain-test-")
        self._old_home = os.environ.get("SIOS_HOME")
        os.environ["SIOS_HOME"] = self._tmp

    def tearDown(self) -> None:
        if self._old_home is None:
            os.environ.pop("SIOS_HOME", None)
        else:
            os.environ["SIOS_HOME"] = self._old_home
        shutil.rmtree(self._tmp, ignore_errors=True)

    # 1. Signed fallback catalog + tamper detection
    def test_signed_fallback_catalog_and_tamper_detection(self) -> None:
        ok, msg = verify_fallback_catalog()
        self.assertTrue(ok, msg)
        cands = load_fallback_catalog()
        self.assertGreaterEqual(len(cands), 4)
        self.assertTrue(all(len(c.sha256) == 64 for c in cands))

        # Tamper copy -> must fail verification
        bad_path = Path(self._tmp) / "tampered.json"
        raw = json.loads((Path(__file__).resolve().parents[1] / "src/sios/brain/fallback_catalog.json").read_text())
        raw["models"][0]["name"] = "Evil Model"
        bad_path.write_text(json.dumps(raw), encoding="utf-8")
        ok2, _ = verify_fallback_catalog(bad_path)
        self.assertFalse(ok2)

    # 2. Local mode blocks network; Connected mode queries mocked HF + Ollama & filters licences/publishers
    def test_discovery_mode_and_mocked_sources(self) -> None:
        set_mode("local")
        called = {"n": 0}

        def _fake_http(url: str):
            called["n"] += 1
            if "huggingface.co/api/models?" in url:
                return [
                    {
                        "id": "Qwen/Qwen3-4B-Instruct-GGUF",
                        "tags": ["gguf", "text-generation", "license:apache-2.0"],
                        "downloads": 500000,
                        "likes": 900,
                        "lastModified": "2026-12-20",
                    },
                    {
                        "id": "untrusted-user/Sketchy-7B-Instruct-GGUF",
                        "tags": ["gguf", "license:mit"],
                        "downloads": 999999,
                    },
                    {
                        "id": "mistralai/NonComm-7B-Instruct-GGUF",
                        "tags": ["gguf", "license:cc-by-nc-4.0"],
                        "downloads": 400000,
                    },
                    {
                        "id": "meta-llama/Llama-3.2-3B-Instruct-GGUF",
                        "tags": ["gguf", "license:llama3.2"],
                        "downloads": 800000,
                    },
                ]
            if "Qwen3-4B-Instruct-GGUF/tree/main" in url:
                return [
                    {
                        "path": "qwen3-4b-instruct-q4_k_m.gguf",
                        "size": 2600000000,
                        "lfs": {"oid": "a" * 64, "size": 2600000000},
                    }
                ]
            if "Llama-3.2-3B-Instruct-GGUF/tree/main" in url:
                return [
                    {
                        "path": "llama-3.2-3b-instruct-q5_k_m.gguf",
                        "size": 2300000000,
                        "lfs": {"oid": "b" * 64, "size": 2300000000},
                    }
                ]
            if "ollama.com/api/tags" in url:
                return {
                    "models": [
                        {
                            "name": "phi4:3.8b-q4_k_m",
                            "publisher": "microsoft",
                            "license": "mit",
                            "digest": "sha256:" + "c" * 64,
                            "size": 2400000000,
                            "params_b": 3.8,
                        }
                    ]
                }
            return []

        # Local mode: zero network calls
        res_local = discover_candidates(http_get=_fake_http)
        self.assertFalse(res_local.network_used)
        self.assertEqual(called["n"], 0)

        # Connected mode + comfort busy on scheduled -> deferred, zero network calls
        set_mode("connected")
        res_def = discover_candidates(scheduled=True, http_get=_fake_http, comfort_allows=lambda: False)
        self.assertTrue(res_def.deferred_comfort)
        self.assertFalse(res_def.network_used)
        self.assertEqual(called["n"], 0)

        # Connected mode + comfort ok -> queries HF & Ollama, rejects untrusted & NC licences, flags llama3.2
        res_conn = discover_candidates(scheduled=True, http_get=_fake_http, comfort_allows=lambda: True)
        self.assertTrue(res_conn.network_used)
        ids = {c.id for c in res_conn.candidates}
        self.assertIn("hf:Qwen/Qwen3-4B-Instruct-GGUF:q4_k_m", ids)
        self.assertIn("hf:meta-llama/Llama-3.2-3B-Instruct-GGUF:q5_k_m", ids)
        self.assertIn("ollama:phi4:3.8b-q4_k_m", ids)
        self.assertFalse(any("Sketchy" in i for i in ids))
        self.assertFalse(any("NonComm" in i for i in ids))
        llama = next(c for c in res_conn.candidates if "Llama-3.2" in c.id)
        self.assertEqual(llama.license_status, "flag_for_user")
        self.assertEqual(classify_license("unknown"), "rejected")

    # 3. Hardware fit estimator across weak / mid / strong GPU & quantizations
    def test_hardware_fit_estimation(self) -> None:
        cands = load_fallback_catalog()
        c7b = next(c for c in cands if c.id == "qwen2.5:7b")
        c05b = next(c for c in cands if c.id == "qwen2.5:0.5b")

        # Weak PC (4 GB RAM, no GPU): 7B must not fit, 0.5B must fit
        fit_weak_7b = estimate_hardware_fit(c7b, _hw(ram_gb=4, cores=2, vram_gb=0))
        self.assertFalse(fit_weak_7b.fits)
        fit_weak_05b = estimate_hardware_fit(c05b, _hw(ram_gb=4, cores=2, vram_gb=0))
        self.assertTrue(fit_weak_05b.fits)
        self.assertEqual(fit_weak_05b.gpu_offload, "cpu_only")

        # Strong GPU PC (32 GB RAM, 12 GB VRAM): 7B fits with full GPU offload
        fit_gpu_7b = estimate_hardware_fit(c7b, _hw(ram_gb=32, cores=12, vram_gb=12))
        self.assertTrue(fit_gpu_7b.fits)
        self.assertEqual(fit_gpu_7b.gpu_offload, "full")

        # Low disk blocks candidate
        fit_low_disk = estimate_hardware_fit(c7b, _hw(ram_gb=32, cores=12, vram_gb=12, disk_free_gb=2.0))
        self.assertFalse(fit_low_disk.fits)

    # 4. Tryout harness + scrubbed private eval set + switch decision margin & pinning
    def test_tryout_harness_and_switch_decision(self) -> None:
        log_task("Send email to alex@example.com about /home/alex/secret.txt", "Done", [])
        priv = build_private_eval_set()
        self.assertEqual(len(priv), 1)
        self.assertNotIn("alex@example.com", priv[0]["prompt"])
        self.assertNotIn("/home/alex", priv[0]["prompt"])

        cand = load_fallback_catalog()[2]  # qwen2.5:3b
        hw = _hw(ram_gb=16, cores=8)
        m_weak = evaluate_model("qwen2.5:0.5b", _WeakFakeBackend(), hw=hw)
        m_strong = evaluate_model(cand.id, _SmartFakeBackend(), candidate=cand, hw=hw)
        self.assertGreater(m_strong.quality_score, 85.0)
        self.assertGreater(m_strong.quality_score, m_weak.quality_score + 20.0)
        self.assertTrue(m_strong.within_comfort_budget)

        dec = should_switch(m_weak, m_strong, cand, min_margin=5.0)
        self.assertTrue(dec.should_switch)
        self.assertEqual(dec.choices, ["switch_now", "later", "never_auto"])

        # Margin too small -> do not switch
        dec_small = should_switch(m_strong, m_strong, cand, min_margin=5.0)
        self.assertFalse(dec_small.should_switch)

        # Pinned -> never switch
        dec_pin = should_switch(m_weak, m_strong, cand, pinned_model="qwen2.5:0.5b")
        self.assertFalse(dec_pin.should_switch)

        # never_auto policy -> do not auto-switch
        dec_never = should_switch(m_weak, m_strong, cand, auto_policy="never_auto")
        self.assertFalse(dec_never.should_switch)

    # 5. Safe swap, rollback, pinning, retention GC, knowledge transfer & LoRA hook
    def test_switch_rollback_gc_and_knowledge_transfer(self) -> None:
        remember("I prefer dark mode and French replies", key="language")
        rec = CapabilityRecipe(
            id="custom.test-learned",
            capability="custom_cap",
            title="Install evince",
            working_text="Installing...",
            action="apt_install",
            params={"packages": ["evince"]},
            risk_level="confirm",
        )
        save_learned_recipe(rec)

        # Switch to qwen2.5:3b with new embedding model
        sw = switch_model("qwen2.5:3b", embedding_model="sios-embed-v2", comfort_allows=lambda: True)
        self.assertEqual(sw["status"], "switched")
        self.assertTrue(sw["knowledge_preserved"])
        self.assertEqual(sw["reindex"]["status"], "completed")
        self.assertIn("custom.test-learned", sw["recipe_revalidation"]["passed"])
        self.assertEqual(load_memory_index()["embedding_model"], "sios-embed-v2")

        # Comfort-deferred reindex keeps old index untouched!
        r_def = reindex_memory_background("sios-embed-v3", comfort_allows=lambda: False)
        self.assertEqual(r_def.status, "deferred_comfort")
        self.assertTrue(r_def.old_index_preserved)
        self.assertEqual(load_memory_index()["embedding_model"], "sios-embed-v2")

        # Pin blocks switch; unpin allows
        pin_model("qwen2.5:3b")
        self.assertEqual(switch_model("qwen2.5:1.5b")["status"], "blocked_pinned")
        unpin_model()

        # Rollback returns to qwen2.5:0.5b
        rb = rollback_model()
        self.assertEqual(rb["status"], "rolled_back")
        self.assertEqual(rb["active_model"], "qwen2.5:0.5b")

        # Retention GC keeps previous model before N days, removes after N days
        switch_model("qwen2.5:3b")
        gc_early = garbage_collect_models(now=datetime.now() + timedelta(days=2), free_disk_gb=20.0)
        self.assertFalse(gc_early["survived_retention"])
        self.assertIn("qwen2.5:0.5b", gc_early["kept"])  # fallback never removed

        # Add a non-fallback old model and age activation past 7 days
        st = load_brain_state()
        st["previous_model"] = "qwen2.5:1.5b"
        st["installed_models"]["qwen2.5:1.5b"] = {"id": "qwen2.5:1.5b", "path": "", "fallback": False}
        save_brain_state(st)
        gc_late = garbage_collect_models(now=datetime.now() + timedelta(days=10), free_disk_gb=20.0)
        self.assertTrue(gc_late["survived_retention"])
        self.assertIn("qwen2.5:1.5b", gc_late["removed"])
        self.assertIn("qwen2.5:0.5b", gc_late["kept"])  # fallback preserved

        # LoRA hook is disabled by default
        lora = DisabledLoRAHook()
        self.assertFalse(lora.enabled)
        ok_lora, _ = lora.is_eligible(_hw(ram_gb=32, vram_gb=16))
        self.assertFalse(ok_lora)

    # 6. Ants anonymous model_fit sharing & peer score skipping
    def test_ants_model_fit_sharing_and_skipping(self) -> None:
        set_mode("connected")
        hive_settings.set_level("full")
        log_dir = Path(self._tmp) / "ants_log"
        hw = _hw(ram_gb=16, cores=8, vram_gb=0)
        hw_class, bucket = hardware_class_and_bucket(hw)

        # Share 2 poor fit reports for qwen2.5:3b on this hardware bucket
        for _ in range(2):
            rep = ModelFitReport(
                model_id="qwen2.5:3b",
                quant="Q4_K_M",
                hw_class=hw_class,
                hw_bucket=bucket,
                tokens_per_sec=1.5,
                eval_score=22.0,
                fits=False,
            )
            res = share_model_fit_score(rep, log_dir=log_dir)
            self.assertEqual(res["status"], "shared")
            ok_pkt, _ = check_model_fit_packet(res["packet"])
            self.assertTrue(ok_pkt)

        peers = pull_peer_fit_scores(bucket, hw_class=hw_class, log_dir=log_dir)
        self.assertIn("qwen2.5:3b", peers)
        self.assertEqual(peers["qwen2.5:3b"]["samples"], 2)

        # Ranking with Ants peer scores must skip qwen2.5:3b!
        ranked = rank_candidates_for_hardware(load_fallback_catalog(), hw, ants_scores=peers)
        ranked_ids = [c.id for c, _ in ranked]
        self.assertNotIn("qwen2.5:3b", ranked_ids)

        # End-to-end scout + tryout orchestration
        sc = scout_models(hw=hw, ants_log_dir=log_dir)
        self.assertEqual(sc["peer_scores_used"], 1)
        tr = tryout_candidate("qwen2.5:1.5b", backend=_SmartFakeBackend(), hw=hw, share_to_ants=True, ants_log_dir=log_dir)
        self.assertEqual(tr["status"], "ok")
        self.assertEqual(tr["ants"]["status"], "shared")
        self.assertIsNotNone(brain_status(hw)["active_model"])


if __name__ == "__main__":
    unittest.main()
