# ADR 0064: Model Scout & Upgrades (Tiered LLM/STT/TTS, Resumable Downloads, Canary Rollback & Knowledge Transfer)

- **Status:** Accepted
- **Date:** 2026-12-25
- **Related:** ADR 0010 (Hardware Tiers), ADR 0021 (Model Scout), ADR 0036 (Model Lifecycle & Knowledge Transfer), ADR 0038 (Hardware Autopilot v2), ADR 0044 (Rewind), ADR 0046 (Privacy Receipt)

## Context

Earlier ADRs (0021, 0036, 0038) built LLM-only discovery, hardware fit scoring, and basic swapping. To make SiOS "fly on good hardware" without ever making a weak or unplugged PC suffer, the Model Scout & Upgrade system needed:
1. Unified hardware-to-model tiering across **Chat/LLM, STT (Whisper sizes), and TTS**, including disk and battery awareness.
2. Signed offline catalog + optional **Connected-mode online refresh with Ed25519 signature verification** (refused in Local mode).
3. **Sandboxed resumable downloads** (`Range` resume, SHA-256 verification, disk budget with rollback headroom, metered/battery pacing).
4. **Live post-switch chat + voice canaries** with automatic rollback on failure for both LLM and Whisper STT upgrades.
5. Complete **8-store knowledge transfer verification** (facts, preferences, history, learned recipes, improvement journal, skills, week-one learning, Rewind links) + Rewind upgrade checkpoints.
6. Natural-language chat control (`"which brain am I using?"`, `"upgrade my AI"`) and a signed **Weekly Privacy Receipt** `model_upgrades` section.

## Decision

1. **Unified Tier Mapper (`src/sios/brain/tiers.py`):**
   - `recommend_model_stack(hw, on_ac=..., battery_pct=..., free_disk_gb=...)` maps CPU, RAM, GPU/VRAM, free disk, and battery into 5 tiers (`nano`, `lite`, `standard`, `performance`, `workstation`) covering LLM (`qwen2.5:0.5b` -> `14b`), Whisper STT (`tiny` -> `large-v3-turbo`), and TTS (`espeak-ng` -> `piper-high`). Steps down heavy STT/LLM when unplugged below 25% battery or tight on disk.
2. **Signed Online Catalog Refresh (`src/sios/brain/catalog.py`):**
   - Added `sign_catalog`, `verify_signed_catalog`, and `refresh_online_catalog`: refuses network in Local mode, verifies Ed25519 signatures against trusted keys in Connected mode (rejecting tampered/unsigned envelopes), and caches verified catalogs locally.
3. **Sandboxed Resumable Downloader (`src/sios/brain/downloader.py`):**
   - `download_candidate_resumable` enforces metered-network and low-battery (<30% unplugged) pacing for background jobs, checks disk budget + 1.5 GB rollback headroom, downloads into a `0700` `.staging/` directory with HTTP `Range` resume, verifies SHA-256 (deleting corrupt `.part` files), and atomically promotes with `os.replace`.
4. **Canary-Protected Switching & Full Knowledge Transfer (`src/sios/brain/manager.py`, `knowledge.py`):**
   - `switch_model` runs live chat + voice canaries immediately after switching and auto-rolls back (`auto_rolled_back`) on failure; successful switches record a Rewind checkpoint and verify all 8 knowledge stores (adding `skills`, `week_one_learning`, and `rewind_links` digests).
   - Added `switch_stt_model` and `rollback_stt_model` for Whisper `tiny`/`base`/`small`/... with identical keep-previous + canary auto-rollback semantics (preserving prior `previous_stt_model` on failed canary).
5. **Chat & Privacy Receipt (`src/sios/llm.py`, `tools.py`, `privacy/receipt.py`):**
   - `"which brain am I using?"` reports active LLM, Whisper STT, TTS, hardware tier, and rollback target; `"upgrade my AI"` scouts and recommends the best fitting upgrade.
   - Weekly Privacy Receipt includes a verified `model_upgrades` summary (active stack, upgrade/rollback counts, `knowledge_kept_local: true`).

## Live Box Proof Results (`tools/model_scout_e2e_proof.py`)

- **Total wall time:** 33.75s (CPU-only Ollama, stopped immediately afterwards).
- **Real Ollama evaluation (non-held-out public tuning split only):**
  - `qwen2.5:1.5b`: quality **100.0**, **29.59 tok/s**, median latency **665.8 ms**, observed RAM **1326 MB**.
  - `qwen2.5:3b`: quality **100.0**, **14.25 tok/s**, median latency **1170.5 ms**, observed RAM **2343 MB**.
- **Real LLM switch (`1.5b -> 3b`):** applied with Rewind checkpoint and **8/8 knowledge stores preserved**; simulated chat canary failure triggered `auto_rolled_back` back to `qwen2.5:3b`.
- **Real Whisper STT switches (`/workspace/sios-models/stt`):** `tiny -> base -> small` all switched cleanly; voice canary failure auto-rolled back to `small`; manual rollback restored `base`.
- **Tiers, catalog, downloader, chat & receipt:** all verified.

## Caveats

- Larger GPU/workstation tiers (`7b`, `14b`, `medium`/`large-v3-turbo`) are tested with mocked hardware profiles on this CPU-only box.
- Unit tests (`tests/test_model_scout_upgrades.py`) and E2E Scenario AG run deterministically without Ollama; `tools/model_scout_e2e_proof.py` runs real Ollama + Whisper switching on demand.
