# ADR 0036 — Real Model Lifecycle, Cross-Family Knowledge Transfer & Regression Watchdog

- **Status:** Accepted
- **Date:** 2026-12-24
- **Extends:** ADR 0021 (Model Scout & Evolving Local Brain), ADR 0029 (Self-Improvement Loop), ADR 0035 (Held-Out Goal Benchmark)

## Context

ADR 0021 introduced `sios.brain` (catalog discovery, hardware fit, tryout harness, safe swap/rollback, and knowledge re-indexing), but its verification relied mostly on mock LLM backends. To guarantee that a SiOS installation can evolve its local AI brain over years without ever losing learned user knowledge or regressing in quality, we needed end-to-end proof on real local models across multiple model families, a model-agnostic knowledge transfer verification gate, and an automatic post-switch regression watchdog.

## Decision

1. **Per-model-family prompt adapters (`sios.brain.adapters`).**
   - `detect_model_family()` identifies `qwen`, `llama`, `gemma`, `phi`, `mistral`, `smollm`, and `generic`.
   - `get_prompt_adapter()` provides family-specific system framing, JSON strictness hints, tool-calling style, stop tokens, and `clean_model_output()` normalization (stripping markdown fences such as Llama 3.2's ```json blocks and `<think>` tags).
   - Wired directly into `OllamaLLM.complete()` and `tryout.evaluate_model()`, and `select_backend()` honors `brain_state.json`'s active/pinned model when `SIOS_LLM_MODEL` is not set.

2. **Model-agnostic knowledge layer & transfer verification (`sios.brain.knowledge`).**
   - All persistent user knowledge lives outside model weights under `$SIOS_HOME`:
     - User preferences & facts (`memory.json`)
     - Goal & chat history (`history.jsonl`)
     - Learned skills/recipes (`learned_goal_recipes.json`)
     - Self-improvement journal (`improve/journal.jsonl`)
     - Re-buildable semantic index (`memory_index.json`, with cosine + token-overlap `search_memory_index()`)
   - `switch_model()` snapshots `collect_knowledge_inventory()` (counts + SHA-256 digests of all 5 stores) before switching, atomically rebuilds the semantic index when requested or when the embedding model changes, re-validates every learned recipe via sandbox dry-run, and runs `verify_knowledge_transfer()` to prove zero store loss.
   - `build_knowledge_context()` formats preferences, recalled facts, and learned skills into a model-agnostic system context injected via `adapt_messages()`.

3. **Real-model tryout on held-out TUNING split (`sios.brain.tryout`).**
   - `build_tuning_eval_set()` draws a deterministic stratified sample strictly from `tests/bench/heldout_tuning.json` (verified by SHA-256 manifest; **never** touches `heldout_sealed.json`).
   - `evaluate_ollama_model()` evaluates a real local Ollama model on built-in SiOS tasks + user scrubbed history + the tuning sample, measures actual tokens/sec, TTFT, LLM median latency, and loaded RAM via Ollama `/api/ps`, enforces RAM and latency comfort ceilings, and always unloads the model (`keep_alive: 0`) afterwards.
   - `should_switch()` recommends switching only when the candidate beats the current brain by `>= min_margin` (+5 pts default) within the comfort budget; otherwise keeps the current brain.

4. **Post-switch regression watchdog, rollback & pinning (`sios.brain.manager`).**
   - `check_post_switch_regression()` (CLI: `sios brain watchdog`) reads `sios.self_improve.observe.TelemetryStore` events recorded after `activated_at` and/or follow-up tryout metrics.
   - If post-switch failures (`goal_failure`, `app_crash`, `comfort_breach`) reach `>= 3` or quality drops `>= 10` pts below the previous model's baseline, SiOS automatically rolls back to `previous_model` (respecting pinned models unless `force_on_crash=True`) and records the rollback in the journal.

5. **Mode discipline, bandwidth comfort & EN/FR/RU chat.**
   - Local mode performs zero network requests and uses the Ed25519-signed `fallback_catalog.json`.
   - Connected-mode scheduled scouting respects both CPU/RAM comfort and metered bandwidth comfort, and applies Ants peer fit scores as ranking hints (boosting proven models, skipping models peers flag as broken/slow on the same hardware bucket).
   - Natural chat commands work in English, French, and Russian: status ("which AI are you using?" / "quelle IA utilises-tu ?" / "какой ИИ ты используешь?"), upgrade ("upgrade your brain" / "mets à jour ton cerveau" / "обнови свой мозг"), rollback ("go back to the previous model" / "reviens au modèle précédent" / "вернись к предыдущей модели"), and pin/unpin.

## Real-Model Measurements (8-core CPU box, 15 GB RAM, no GPU)

Evaluated sequentially (one model loaded at a time, unloaded immediately after) via `tests/bench/model_lifecycle_proof.py`:

| Model | Family | Observed RAM | Speed (tok/s) | LLM Median Latency | TTFT | Tryout Score | Full 84-Goal Tuning Split |
|---|---|---:|---:|---:|---:|---:|---:|
| `qwen2.5:0.5b` | qwen | 413 MB | 94.6 | 305 ms | 89 ms | 80.7 / 100 | 81 / 84 (96.4%) |
| `llama3.2:1b` | llama | 1183 MB | 44.2 | 947 ms | 82 ms | 72.3 / 100 | — (12/12 sample) |
| `qwen2.5:1.5b` | qwen | 1326 MB | 36.4 | 840 ms | 144 ms | 100.0 / 100 | — (12/12 sample) |
| `qwen2.5:3b` | qwen | 2343 MB | 19.0 | 1104 ms | 270 ms | 100.0 / 100 | 84 / 84 (100.0%) |

- **Switch gate:** `qwen2.5:0.5b -> qwen2.5:3b` recommended **switch** (+19.3 pts within comfort budget); `qwen2.5:3b -> qwen2.5:0.5b` (-19.3 pts) and `qwen2.5:3b -> llama3.2:1b` (-27.7 pts) both **kept current**.
- **Cross-family knowledge transfer (`qwen2.5:0.5b -> qwen2.5:3b -> llama3.2:1b`):** All 5 store SHA-256 digests preserved (100%), semantic index atomically rebuilt per model, learned recipe `learned_qr_reader` passed sandbox dry-run, and both `qwen2.5:3b` and `llama3.2:1b` accurately recalled user name and occupation from the injected model-agnostic knowledge context.
- **Watchdog & pinning:** 3 post-switch `goal_failure` telemetry signals triggered automatic rollback from `llama3.2:1b` back to `qwen2.5:3b`; pinning blocked switching until unpinned.

## Caveats

- GPU offload paths (`full` / `partial`) were verified against simulated GPU hardware fixtures because this build box has no physical GPU.
- Semantic indexing currently uses a fast offline local trigram/token projection; swapping in a dedicated neural embedding model reuses the same atomic background re-indexing pipeline.
- Real-world download interruption/resumption over slow or metered links awaits real-PC testing.
