# ADR 0063: End-to-End Proof of the SiOS Self-Improvement Loop

- **Status:** Accepted
- **Date:** 2026-12-25
- **Related:** ADR 0016 (Protected Core), ADR 0019 (TUF Signed Updates), ADR 0021 (Ants Scrubbing), ADR 0041 (Real Self-Improvement Loop), ADR 0044 (Rewind), ADR 0046 (Privacy Receipt), ADR 0052 (Seccomp-BPF)

## Context

ADR 0041 implemented the Observe -> Propose -> Sandbox-Test -> Measure -> Apply/Reject -> Log engine, but several critical end-to-end invariants still needed live proof and hardening:
1. Goal-engine scripts run inside `sios.goals.sandbox.run_script_in_sandbox` needed real **seccomp-BPF** enforcement wired into Bubblewrap (`--seccomp <fd>` + `--cap-drop ALL --unshare-pid --unshare-ipc --unshare-uts --new-session`).
2. The loop needed live proof on **real, non-pre-coded goals** using the local model (`qwen2.5:3b` via Ollama) — hitting a real capability gap, writing and adapting Python recipes from sandbox diagnostics, testing in isolation, measuring across `N=3` trials, and applying safely.
3. Boot and chat unbreakability needed both hard-block protection AND a live post-apply **boot + chat canary** with automatic revert.
4. Self-improvement outcomes needed to be directly queryable in plain language through chat (`"what did you improve this week?"` in EN/FR/RU), reflected in the signed **Weekly Privacy Receipt**, and backed by **Rewind** checkpoints.
5. **Local vs Connected mode** needed verified **TUF Ed25519 signed-update checks** on upstream pulls and an **opt-in scrubbed, signed contribution bundle** path.

## Decision

1. **Seccomp-BPF in Goal Sandbox (`src/sios/goals/sandbox.py`):**
   - Wired `open_seccomp_bpf_temp(wine_compat=False)` into `run_script_in_sandbox` when using Bubblewrap, setting `SandboxResult.seccomp_enabled = True`. Verified live that `ptrace` inside the sandbox returns `-1` with `errno = 1 (EPERM)`.
2. **Local-LLM Proposal & Feedback Adaptation (`src/sios/self_improve/llm_propose.py`):**
   - Added a lazy-imported module (zero impact on `sios.cli` startup budget) that records a `goal_failure` telemetry event, asks local `qwen2.5:3b` to write a self-contained Python recipe, feeds back actual sandbox `stdout`, `stderr` tail, and verifier diagnostics on retries (with retry temperature schedule `0.05 -> 0.25 -> 0.45` to prevent small-model self-anchoring stalls), and commits learned recipes to `$SIOS_HOME/recipes/learned/<slug>.json` through `SelfImprovementLoop.evaluate_and_apply`.
3. **Boot & Chat Canary + Rewind (`src/sios/self_improve/apply.py`):**
   - Upgraded `watchdog_health_check` to assert protected-core guard integrity (`/boot/grub/grub.cfg`, `src/sios/agent.py`) and run a live chat canary (`Agent(backend=MockLLM()).handle("what did you improve this week?")`). Any failure triggers automatic byte-for-byte revert (`auto_rolled_back`).
   - Recorded a `RewindStore` snapshot (`trigger="self_improve"`) on every successful apply and fixed a latent `NameError` in `rollback_last_improvement()`.
   - Fixed a temp-directory leak in `src/sios/self_improve/sandbox_test.py`.
4. **Chat Journal & Privacy Receipt (`src/sios/self_improve/journal.py`, `src/sios/privacy/receipt.py`):**
   - Extended EN/FR/RU chat triggers for time-window questions (`"what did you improve this week?"`, `"qu'as-tu amélioré cette semaine"`, `"что ты улучшил на этой неделе"`).
   - Added `self_improvement` counts, Ants sharing status, and local-only redaction proof to the signed Weekly Privacy Receipt payload.
5. **Local vs Connected Mode + Signed Updates (`src/sios/modes.py`):**
   - Local mode remains default and refuses remote pulls.
   - Connected mode `pull_improvements(..., tuf_verifier=..., tuf_bundle=..., require_signed=True)` enforces Ed25519 threshold TUF verification (rejecting missing or tampered bundles) without auto-applying.
   - `contribute_improvements()` requires `mode == "connected"` and `allow_contribute == True`, scrubs applied journal entries with `sios.ants.scrub`, signs the bundle with `Signer`, and stages it locally under `$SIOS_HOME/improve/contributions/`.

## Live Proof Results (`tools/self_improve_e2e_proof.py` with `qwen2.5:3b`)

- **Total wall time:** 146.58s (CPU-only Ollama, stopped immediately after run).
- **Seccomp verification:** `bwrap` + `seccomp_enabled=True`, `ptrace` returned `-1 / EPERM (1)`.
- **3/3 non-pre-coded goals (`gap_confirmed=True`) learned and applied (`N=3` sandbox trials each):**
  1. `markdown_word_stats`: adapted across 3 attempts (36.19s, 23 lines) -> applied + Rewind checkpoint.
  2. `csv_dedup_sort`: adapted across 2 attempts (39.01s, 32 lines) -> applied + Rewind checkpoint.
  3. `log_error_summary`: adapted across 3 attempts (71.22s, 25 lines) -> applied + Rewind checkpoint.
- **Safety & lifecycle gates:**
  - Regression proposal (`0.90 -> 0.40`): **rejected**, live config untouched.
  - Protected-core attacks (`/boot/grub/grub.cfg`, `src/sios/agent.py`): **hard-blocked**.
  - Post-apply health-gate failure: **auto_rolled_back**, file restored byte-for-byte.
  - Manual rollback after applied change turned out bad: **rolled_back**, `300 -> 60` restored.
  - Chat journal, signed Privacy Receipt (14 events logged), Rewind (4 checkpoints), Local pull refusal, Connected TUF unsigned/tampered rejection + signed acceptance, and opt-in contribution bundle: **all verified**.

## Caveats & Consequences

- Small local models (`qwen2.5:3b` Q4 on CPU) frequently need 2–3 feedback attempts on multi-step text/data tasks (~12–30s per attempt on CPU), so verifier diagnostics and retry temperature scheduling are essential to avoid loop stalls.
- Automated unit tests (`tests/test_self_improve_e2e.py`) and E2E Scenario AF (`tools/e2e/harness.py`) use a deterministic mock LLM so CI and minimal chroot runs stay fast (<1s) without requiring an Ollama daemon, while `tools/self_improve_e2e_proof.py` remains runnable on demand against real local Ollama.
