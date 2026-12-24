# ADR 0021 — Model Scout & Evolving Local Brain

- **Status:** Accepted
- **Date:** 2026-12-24
- **Supersedes (extends):** ADR 0010 (static hardware-tier model choice)

## Context

Previously, `pick_model_for_hardware()` mapped RAM tiers to a fixed list of four Qwen 2.5 GGUF models. Over time, better open-weight local models appear frequently, and fixed lists go stale. At the same time, SiOS must never lag the PC, never perform silent network activity in local mode, never lose user knowledge on a model swap, and always allow instant rollback.

## Decision

Introduce `sios.brain` (Model Scout):

1. **Mode- and comfort-gated discovery (`sios.brain.catalog`)**:
   - In `local` mode, zero network requests occur; SiOS uses an Ed25519-signed, SHA-256-verified pinned fallback catalog (`src/sios/brain/fallback_catalog.json`).
   - In `connected` mode (on demand or on a schedule when the comfort budget allows background work), SiOS queries the Hugging Face GGUF API (filtered by a trusted publishers allowlist: Qwen, meta-llama, google, microsoft, mistralai, bartowski, unsloth, lmstudio-community, ggml-org) and the Ollama library.
   - Every candidate must include a verified SHA-256 digest (HF LFS oid or pinned hash). Unknown or non-permissive licences are rejected; community/gated licences are flagged for explicit user confirmation.

2. **Hardware-fit estimation (`sios.brain.fit`)**:
   - Estimates RAM, VRAM, and disk requirements per quantization (`Q4_K_M`, `Q5_K_M`, `Q8_0`, etc.) and context length, leaving app headroom and preferring full/partial GPU offload when VRAM allows.

3. **Private tryout harness (`sios.brain.tryout`)**:
   - Evaluates candidates on a local private eval set built from the user's past requests scrubbed with `sios.hive.scrub`, combined with a built-in SiOS task suite (multilingual EN/FR/RU intent parsing, tool-calling JSON validity, recipe composition validity, and plain-language EN/FR/RU replies).
   - Recommends switching only when the candidate beats the active brain by a configurable margin AND stays within the comfort budget, presenting a one-line offer (`switch_now / later / never_auto`).

4. **Safe swap, rollback, pinning, and retention GC (`sios.brain.manager`)**:
   - Keeps the previous brain and the bundled tiny fallback (`qwen2.5:0.5b`) on disk until the new brain survives N days (default 7) and disk headroom permits GC.
   - Supports one-command CLI (`sios brain status|scout|tryout|switch|rollback|pin|unpin`), chat rollback (`"go back to the old brain"`), and UI Settings drawer controls.

5. **Knowledge transfer & LoRA hook (`sios.brain.knowledge`)**:
   - User knowledge (preferences, facts, history, learned recipes) lives in SiOS memory, never in weights.
   - Embedding model changes trigger background semantic re-indexing under the comfort budget with atomic swap (old index stays live if deferred).
   - Learned recipes are re-validated in a sandbox dry-run after every swap.
   - A clean `LoRAAdapterHook` interface is reserved for optional future fine-tuning on strong GPUs (>= 12 GB VRAM), disabled by default.

6. **Ants anonymous fit scores (`sios.brain.ants`)**:
   - Opt-in `model_fit` packets share only `model_id`, `quant`, coarse `hw_class`/`hw_bucket`, `tokens_per_sec`, `eval_score`, and `fits` — never prompts or personal data — so peers can skip testing models known to perform poorly on their hardware class.

## Consequences

- SiOS's local AI evolves automatically as open models improve while remaining offline-safe, transparent, and instantly reversible.
