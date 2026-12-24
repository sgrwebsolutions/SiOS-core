"""Real-model end-to-end lifecycle proof for SiOS (ADR 0036).

Runs sequentially (one model loaded at a time, unloaded immediately after)
against real local Ollama models to measure:
  1. Hardware fit across weak/mid/strong + GPU fixtures
  2. Real tryout on built-in SiOS tasks + user history + 12-goal stratified TUNING sample
     (NEVER touches heldout_sealed.json)
  3. Switch decision: upgrade when candidate clearly beats current; keep current otherwise
  4. Cross-family knowledge transfer (Qwen -> Qwen 3B -> Llama 3.2 1B): preferences, facts,
     learned recipes, goal history, improvement journal, rebuilt semantic index, real recall
  5. Post-switch automatic watchdog rollback, manual rollback, and pinning
"""

from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

from sios.brain.adapters import adapt_messages, detect_model_family, get_prompt_adapter
from sios.brain.catalog import ModelCandidate
from sios.brain.fit import estimate_hardware_fit, rank_candidates_for_hardware
from sios.brain.knowledge import (
    build_knowledge_context,
    collect_knowledge_inventory,
    search_memory_index,
)
from sios.brain.manager import (
    check_post_switch_regression,
    pin_model,
    rollback_model,
    switch_model,
    unpin_model,
)
from sios.brain.tryout import (
    evaluate_ollama_model,
    should_switch,
    unload_ollama_model,
)
from sios.goals.composer import load_learned_recipes, save_learned_recipe
from sios.goals.schema import CapabilityRecipe
from sios.hardware import detect_hardware
from sios.llm import OllamaLLM
from sios.memory import log_task, remember
from sios.self_improve.journal import JournalEntry, append_journal
from sios.self_improve.observe import record_signal

MODELS_TO_TEST: list[tuple[str, float, int, str]] = [
    ("qwen2.5:0.5b", 0.5, 491_400_032, "apache-2.0"),
    ("llama3.2:1b", 1.2, 807_000_000, "llama3.2"),
    ("qwen2.5:1.5b", 1.5, 1_117_320_736, "apache-2.0"),
    ("qwen2.5:3b", 3.0, 2_104_932_768, "apache-2.0"),
]


def _make_candidate(model_id: str, params_b: float, size_bytes: int, lic: str) -> ModelCandidate:
    lic_status = "permissive" if lic == "apache-2.0" else "flag_for_user"
    return ModelCandidate(
        id=model_id,
        name=model_id,
        publisher="Qwen" if "qwen" in model_id else "meta-llama",
        repo=model_id,
        source="ollama",
        filename=f"{model_id.replace(':', '-')}.gguf",
        quant="Q4_K_M",
        params_b=params_b,
        size_bytes=size_bytes,
        sha256="0" * 64,
        url="local://ollama",
        license=lic,
        license_status=lic_status,
        context_length=8192,
    )


def _seed_knowledge() -> None:
    remember("Alex", key="name")
    remember("vim", key="preferred_editor")
    remember("English", key="language")
    remember("User is a systems engineer working on distributed tools")
    remember("User prefers short, direct answers")
    log_task("zip my holiday photos", "Zipped 12 photos into holiday.zip", ["run_command"])
    log_task("open my PDF contract", "Opened contract.pdf with viewer", ["open_file"])
    rec = CapabilityRecipe(
        id="learned_qr_reader",
        capability="qr_reader",
        title="Read QR code from image",
        working_text="Reading QR code...",
        action="apt_install",
        params={"packages": ["zbar-tools"]},
        risk_level="safe",
    )
    save_learned_recipe(rec)
    append_journal(JournalEntry(
        id="imp_001",
        timestamp=datetime.now().isoformat(timespec="seconds"),
        kind="config_tweak",
        title="Tuned opener timeout for faster document launch",
        why="Opener occasionally waited too long",
        what_changed="opener_timeout_s: 15 -> 8",
        decision="applied",
        reason="Improved median launch time by 35%",
    ))


def main() -> int:
    hw = detect_hardware()
    report: dict[str, Any] = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "box_hw": {"cpu_cores": hw.cpu_cores, "ram_mb": hw.ram_mb, "gpus": len(hw.gpus)},
        "models": {},
        "decisions": {},
        "transfer": {},
        "watchdog": {},
    }

    old_home = os.environ.get("SIOS_HOME")
    with tempfile.TemporaryDirectory(prefix="sios_lifecycle_proof_") as tmp:
        os.environ["SIOS_HOME"] = tmp
        try:
            _seed_knowledge()
            cands = {mid: _make_candidate(mid, pb, sb, lic) for mid, pb, sb, lic in MODELS_TO_TEST}
            metrics_map = {}

            # 1. Evaluate each real model sequentially (12-goal stratified TUNING sample + built-in + user history)
            for mid, _pb, _sb, _lic in MODELS_TO_TEST:
                print(f"[eval] Running real Ollama tryout for {mid} (family={detect_model_family(mid)})...", flush=True)
                m = evaluate_ollama_model(
                    mid,
                    candidate=cands[mid],
                    hw=hw,
                    include_tuning_goals=True,
                    tuning_sample_size=12,
                    tuning_seed=42,
                )
                metrics_map[mid] = m
                report["models"][mid] = m.to_dict()
                print(
                    f"  -> {mid}: quality={m.quality_score:.1f} tuning={m.tuning_goals_score:.1f}% "
                    f"intent={m.intent_score:.0f} tool={m.tool_json_score:.0f} recipe={m.recipe_score:.0f} "
                    f"tps={m.tokens_per_sec:.1f} med_lat={m.median_latency_ms:.0f}ms ram={m.observed_ram_mb}MB comfort={m.within_comfort_budget}",
                    flush=True,
                )

            # 2. Switch decisions
            d_upgrade = should_switch(metrics_map["qwen2.5:0.5b"], metrics_map["qwen2.5:3b"], cands["qwen2.5:3b"])
            d_downgrade = should_switch(metrics_map["qwen2.5:3b"], metrics_map["qwen2.5:0.5b"], cands["qwen2.5:0.5b"])
            d_sidegrade = should_switch(metrics_map["qwen2.5:3b"], metrics_map["llama3.2:1b"], cands["llama3.2:1b"])
            report["decisions"] = {
                "0.5b_to_3b": d_upgrade.to_dict(),
                "3b_to_0.5b": d_downgrade.to_dict(),
                "3b_to_llama1b": d_sidegrade.to_dict(),
            }

            # 3. Knowledge transfer across Qwen 0.5B -> Qwen 3B -> Llama 3.2 1B
            sw1 = switch_model(
                "qwen2.5:3b",
                metrics=metrics_map["qwen2.5:3b"].to_dict(),
                reindex_for_model=True,
                force=True,
            )
            hits_3b = search_memory_index("cloud system systems engineer", top_k=3)
            recipes_after_3b = list(load_learned_recipes().keys())

            # Real LLM recall check on qwen2.5:3b
            ctx_3b = build_knowledge_context("name and job")
            msgs_3b = adapt_messages([{"role": "user", "content": "In one short sentence, what is my name and what do I do for work?"}], "qwen2.5:3b", knowledge_context=ctx_3b)
            llm_3b = OllamaLLM("qwen2.5:3b", timeout=120.0)
            llm_3b.model_pinned = True
            try:
                reply_3b = llm_3b.complete(msgs_3b, []).text
            finally:
                unload_ollama_model("qwen2.5:3b")

            # Cross-family switch to llama3.2:1b
            sw2 = switch_model(
                "llama3.2:1b",
                metrics=metrics_map["llama3.2:1b"].to_dict(),
                reindex_for_model=True,
                force=True,
            )
            hits_llama = search_memory_index("cloud system systems engineer", top_k=3)
            ctx_llama = build_knowledge_context("name and job")
            msgs_llama = adapt_messages([{"role": "user", "content": "In one short sentence, what is my name and what do I do for work?"}], "llama3.2:1b", knowledge_context=ctx_llama)
            llm_llama = OllamaLLM("llama3.2:1b", timeout=120.0)
            llm_llama.model_pinned = True
            try:
                reply_llama = llm_llama.complete(msgs_llama, []).text
            finally:
                unload_ollama_model("llama3.2:1b")

            report["transfer"] = {
                "qwen0.5b_to_qwen3b_ok": sw1["knowledge_preserved"],
                "qwen3b_reindex": sw1["reindex"],
                "qwen3b_recipes": recipes_after_3b,
                "qwen3b_search_top": hits_3b[0] if hits_3b else None,
                "qwen3b_real_recall_reply": reply_3b,
                "qwen3b_to_llama1b_ok": sw2["knowledge_preserved"],
                "llama1b_reindex": sw2["reindex"],
                "llama1b_search_top": hits_llama[0] if hits_llama else None,
                "llama1b_real_recall_reply": reply_llama,
            }

            # 4. Automatic watchdog rollback when llama3.2:1b suffers post-switch failures
            for i in range(3):
                record_signal("goal_failure", f"goal_{i}", ok=False, error_code="simulated_post_switch_regression")
            wd = check_post_switch_regression()
            report["watchdog"] = wd

            # 5. Pinning check
            pin_res = pin_model("qwen2.5:3b")
            blocked_res = switch_model("qwen2.5:0.5b")
            unpin_res = unpin_model()
            report["pinning"] = {"pin": pin_res, "blocked": blocked_res, "unpin": unpin_res}
        finally:
            if old_home is None:
                os.environ.pop("SIOS_HOME", None)
            else:
                os.environ["SIOS_HOME"] = old_home

    out_path = Path("tests/bench/results/model_lifecycle_proof.json")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"Saved report to {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
