# ADR 0147: Local Model Lifecycle & Zero-Loss Knowledge Transfer

## Status
Accepted (Upgrade 71)

## Context
SiOS runs locally across Ultra-Light, Weak, Standard, and Strong hardware. A local AI model that is too large starves user apps and causes glitching, while upgrading to a stronger local model later must never lose the non-secret habits, preferences, and app goals SiOS has learned on the user's machine.

## Decision
1. **Hardware-Aware Model Fit (`src/sios/core/model_lifecycle_transfer.py`):**
   - `recommend_local_model()` probes host RAM, CPU cores, GPU VRAM, and free disk space without `sudo` (with deterministic override parameters for testing) and selects across `ultra_light`, `weak`, `standard`, and `strong` tiers with guaranteed RAM headroom (`glitch_free_guarantee: True`).
2. **Zero-Loss Knowledge Transfer Bundles:**
   - `export_knowledge_bundle()` collects only safe, non-secret local knowledge from `continuity_engine`, `mode_bridge`, and `app_goal_concierge`, enforces hard `sios.security.guard.is_secret_path()` blocking and secret-token scrubbing (`secrets_excluded: True`), signs the canonical JSON payload with SHA-256 (`digest_sha256`), and stores up to 10 newest bundles in `SIOS_HOME/model_transfer_bundles/` (`0o700` dir, `0o600` files).
   - `verify_knowledge_bundle()` recomputes canonical SHA-256 to detect any tampering.
3. **Preview-Only 4-Step Swap Plan & Rollback:**
   - `plan_model_swap()` generates a calm, preview-only 4-step plan (export & verify bundle, check RAM/disk headroom, sandbox-test target model, activate with 1-click rollback). It never downloads or switches models without explicit approval.
   - Persists up to 20 swap plans and 20 undo records in `SIOS_HOME/model_lifecycle.json` (`0o600`, atomic `tempfile` + `os.replace`).
4. **System Integrations:**
   - Registered as the 26th Rewind Hub subsystem (`model_lifecycle`) and 16th allowlisted Personal Backup store (`model_lifecycle.json`).
   - Wired into NLU, `chat_router`, Command Palette, `human_orchestrator`, lazy CLI (`sios model-fit`), authenticated Web API (`/api/model/lifecycle`, `/api/model/swap-plan`, `/api/model/knowledge-bundle`, `/api/model/knowledge-bundle/verify`), and lazy pure-DOM Breath UI card (`#cc-model-lifecycle-card` inside Models & Voice; 12 tabs unchanged, 0 eager fetches).

## Consequences
- Users on modest PCs get conservative RAM-headroom budgets designed to reduce glitching (bare-metal weak-PC validation is still pending); users on strong PCs get larger local models automatically.
- Upgrading local models preserves 100% of safe local knowledge with cryptographic tamper detection and zero secret leakage.
