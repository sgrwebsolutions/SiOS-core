# SiOS Full Honesty Self-Audit (Pre-Upgrade 96)

**Date:** 2026-12-29  
**Audited commit:** `23de8818ddfa43b3a4a07b7a773db251edb700f2` (`github/main`)  
**Scope:** End-to-end evidence-based audit of `src/sios/`, `tests/`, `tests/bench/`, `tools/e2e/`, `scripts/test.sh`, `README.md`, and `docs/adr/0100`–`0171`.  
**Constraint respected:** `tests/bench/heldout_manifest.json` and `tests/bench/heldout_sealed.json` were read **only** for static phrase-leakage grepping and were never executed. `tests/bench/dev4_blind.json` was neither modified nor executed.

---

## Executive Summary

- **Confirmed findings:** 8
- **Suspicious findings:** 5
- **Clean checks:** 4
- **Mutation spot-check score (Phase A baseline):** **12 / 15 caught (80.0%)**, **3 / 15 survived** (`M10`, `M12`, `M15`).

The core security boundaries (`is_secret_path`, `validate_safe_url`, `NativeApprovalVerifier`, `NativeConfirmBridge`, `verify_protected_core`, `verify_privacy_receipt`, `pending_confirm`, `local_planner` allowlist, `dialogue_state` `0o600` permissions) are genuinely enforced and caught by the test suite when mutated. Sealed and blind benchmark sets (`heldout_sealed.json`, `heldout_manifest.json`, `dev3_blind.json`, `dev4_blind.json`) show **zero exact phrase leakage** into production routing code.

However, the audit uncovered real weaknesses:
1. Tuning-fixture phrases (including overly specific domain terms) leaked into `src/sios/goals/intents.py`.
2. `tools/e2e/qemu_iso_proof.py` has a substring bug (`"active" in v_out` matches `"inactive"`), a config-grep-only fallback for `u93_floating_overlay_ok`, a swallowed PIL exception in the 1024×768 Manual probe, and a `desktop_started` check that passes on `labwc` alone.
3. Three targeted mutations survived their test suites (`chat_router._route_ants_and_network`, `VoiceOverlayController.on_screen_lock`, and Ants `verify_privacy_proof_bundle` Merkle root verification).
4. Several ADRs (`0135`, `0138`, `0147`) overstate evidence (e.g., calling author-written unit-test phrases "100% routing accuracy" or claiming "guaranteed RAM headroom and zero glitching" without real weak-PC hardware tests), and `README.md` lacks an explicit "What is simulated vs. real" section.

---

## Check 1: Bench & Test-Phrase Leakage

### Confirmed
- **C1. Tuning-fixture phrase leakage in `src/sios/goals/intents.py:148-334`:**
  - Exact phrases from `tests/bench/*_tuning.json` (`week_one_tuning.json`, `offline_tuning.json`, `privacy_tuning.json`, `resume_tuning.json`, `power_tuning.json`, `hw_autopilot_tuning.json`) appear verbatim in regexes in `src/sios/goals/intents.py` (lines `148-151`, `172-176`, `205-208`, `237`, `262-264`, `333-334`).
  - In particular, lines `205-208` and `262` include overly specific domain phrases copied from tuning fixtures rather than general offline/profile intent patterns.

### Suspicious
- **S1. Few-shot prompt structural overlap in `src/sios/core/local_planner.py:143-146`:**
  - Line `143` uses `"U: Create folder ProjectAlpha in Documents, move PDFs from Downloads there, remind me at 6pm"`, which shares the exact 3-step template (create folder in Documents + move PDFs from Downloads + set reminder) present in multiple items across `dev_followups.json`, `dev2_generalization.json`, `dev3_blind.json`, and `dev4_blind.json`.
- **S2. Test-mode environment branches in production code:**
  - `src/sios/comfort/enforce.py:34`: disables comfort enforcement when `SIOS_LLM=mock` unless `SIOS_COMFORT_IN_TESTS` is set.
  - `src/sios/ui/live_setup_api.py:57`: `SIOS_TEST_LIVE_ISO` overrides live-ISO detection.
  - `src/sios/core/local_planner.py:592` and `src/sios/core/task_chain.py:309`: skip local AI calls when `PYTEST_CURRENT_TEST` is set (note `scripts/test.sh` uses `unittest`, not `pytest`).

### Clean
- **CL1. Sealed and blind benchmarks are clean:** 0 exact phrase matches from `heldout_sealed.json`, `heldout_manifest.json`, `dev3_blind.json`, or `dev4_blind.json` in `src/sios/goals/intents.py`, `src/sios/core/nlu_intent.py`, `src/sios/core/multilingual_fastpath.py`, `src/sios/core/chat_router.py`, or `src/sios/core/local_planner.py`.

---

## Check 2: Lenient Scorers, Weak Assertions & Mutation Spot-Checks

### Static AST Audit (`tests/**/test_*.py`, 177 files)
- **0** unconditional `@unittest.skip` decorators.
- **75** conditional skips (`skipTest` / `@unittest.skipUnless`), mostly guarding headless Chrome or GTK4. On this box both `/usr/bin/google-chrome` and GTK4 are installed, so those tests run.
- **6** `test_*` methods have no direct `self.assert*` in their top-level body: 3 delegate to assertion-bearing helpers (`tests/test_breath_craft_polish.py:281,284`, `tests/test_hw_autopilot_v2.py:211`) and 3 validate syntax via `ast.parse()` (`tests/test_importer_and_comfort_shell.py:240`, `tests/test_personal_and_trust_shell.py:272`, `tests/test_quick_settings_and_journal_shell.py:251`).
- **21** `try/except: pass` blocks inside tests are cleanup/teardown guards (e.g., closing HTTP servers).

### Mutation Spot-Checks (run in isolated `/tmp/sios-mut`, 15 mutants, 0 skipped)

| ID | Target & Mutation | Owning Test Suite | Result |
|----|-------------------|-------------------|--------|
| M01 | `src/sios/security/guard.py` `is_secret_path -> False` | `test_security*.py`, `test_audit4_attacks.py` | **CAUGHT** |
| M02 | `src/sios/ui/approval_dialog.py` `NativeApprovalVerifier.verify -> True` | `test_audit4_attacks.py`, `test_native_chat*.py` | **CAUGHT** |
| M03 | `src/sios/ui/native_chat.py` `NativeConfirmBridge.confirm -> True` | `test_native_conversation_u77.py` | **CAUGHT** (timeout/hang) |
| M04 | `src/sios/core/offline_catchup_receipt.py` `verify_privacy_receipt -> valid=True` | `test_offline_catchup_receipt.py`, `test_privacy_receipt_and_import.py` | **CAUGHT** |
| M05 | `src/sios/ants/verify_privacy.py` skip Ed25519 signature check | `test_ants_hive_blockchain.py` | **CAUGHT** |
| M06 | `src/sios/ui/perf_recovery_api.py` `verify_protected_core -> always ok` | `test_perf_recovery.py`, `test_audit4_attacks.py` | **CAUGHT** |
| M07 | `src/sios/core/local_planner.py` `_validate_step_args -> ok` | `test_followups_planner_u94.py`, `test_planner_u95.py` | **CAUGHT** |
| M08 | `src/sios/core/multilingual_fastpath.py` `try_multilingual_fastpath -> None` | `test_planner_u95.py` | **CAUGHT** |
| M09 | `src/sios/core/dialogue_state.py` `0o600 -> 0o644` | `test_followups_planner_u94.py`, `test_planner_u95.py` | **CAUGHT** |
| M10 | `src/sios/core/chat_router.py` `_route_ants_and_network -> None` | `test_chat_router.py` | **SURVIVED** |
| M11 | `src/sios/journal.py` `undo_last -> no-op` | `test_toolkit.py` | **CAUGHT** |
| M12 | `src/sios/ui/voice_overlay.py` `on_screen_lock -> no-op` | `test_followups_planner_u94.py` | **SURVIVED** |
| M13 | `src/sios/security/guard.py` `validate_safe_url -> True` | `test_security*.py`, `test_audit4_attacks.py` | **CAUGHT** |
| M14 | `src/sios/core/pending_confirm.py` skip approval check | `test_chat_router.py`, `test_web_confirmation_flow.py`, `test_audit4_attacks.py` | **CAUGHT** |
| M15 | `src/sios/ants/verify_privacy.py` skip `merkle_root_mismatch` | `test_ants_hive_blockchain.py` | **SURVIVED** |

### Confirmed (Surviving Mutants)
- **C5 (M10):** `src/sios/core/chat_router.py:1097` (`_route_ants_and_network`) is not exercised by `tests/test_chat_router.py`.
- **C6 (M12):** `src/sios/ui/voice_overlay.py:571` (`VoiceOverlayController.on_screen_lock`) is not directly exercised by `tests/test_followups_planner_u94.py`.
- **C7 (M15):** `src/sios/ants/verify_privacy.py:224+` Merkle root verification is not exercised by `tests/test_ants_hive_blockchain.py:126-164` because the test bundle contains 0 outbound payloads and only tampers a header field caught by Ed25519 signature verification.

---

## Check 3: Mocked-Away Reality

### Suspicious
- **S3. Stubbed voice/wake probes in QEMU guest (`tools/e2e/qemu_iso_proof.py:191-211`):** `u92_ptt_ok` and `u93_live_wake_ok` stub `stt_fn`, `route_fn`, `speak_fn`, and `spotter_fn`, and feed a synthetic 440Hz sine wave via Python stdout because QEMU has no physical microphone.
- **S4. 3 of 41 E2E scenarios use simulate/dry-run (`tools/e2e/harness.py:1203, 1470, 2282`):** `scenario_ah_proton_games`, `scenario_t_resume_session`, and `scenario_ai_open_anything_and_helper` use simulated/dry-run paths inside the minimal headless Debian chroot.
- **S5. Unit-test mocks across subsystems:** 6 voice test files inject stub STT/spotter callables, 23 test files pass synthetic `HardwareProfile(ram_gb=..., vram_gb=...)`, and 13 test files use `simulate=True`/`dry_run=True`. These are appropriate for deterministic unit tests, but must never be reported as real-hardware or real-microphone proof.

---

## Check 4: QEMU/ISO & E2E Probes

### Confirmed
- **C2. `network_manager_active` substring bug (`tools/e2e/qemu_iso_proof.py:846`):** `"active" in v_out` evaluates to `True` even when `systemctl is-active NetworkManager` outputs `inactive`, because `"active"` is a substring of `"inactive"`.
- **C3. Trivial config-grep fallback for overlay probes (`tools/e2e/qemu_iso_proof.py:827-829`):** Without `--overlay-over-app-screenshot`, `u93_floating_overlay_ok` falls back to `u93_rc_floating_ok` (substring check in `rc.xml`), and `u92_voice_overlay_ok` falls back to `u92_voice_overlay_core_ok` (stubbed callbacks).
- **C4. Swallowed PIL exception & loose `desktop_started` (`tools/e2e/qemu_iso_proof.py:711-718, 766`):** `_capture_manual_1024_in_guest` swallows `except Exception: pass` when checking PNG dimensions; `desktop_started` checks `"labwc" in ps_out or "sios ui" in ps_out`, which passes even if `sios ui` failed to start.

---

## Check 5: ADR & README Claims Audit

### Confirmed
- **C8. Overstated claims in ADRs and missing reality disclosure in `README.md`:**
  - `docs/adr/0135-friend-ready-undo-nlu-and-weak-pc-polish.md:21`: claims *"Verified 43/43 (100%) routing accuracy offline at < 1 ms median latency"* without clarifying that those 43 prompts are author-written unit-test cases, not a blind benchmark.
  - `docs/adr/0138-real-hardware-and-dual-boot-preflight.md:7`: claims *"Everything in SiOS is thoroughly proven in QEMU and automated tests"*, which overstates what virtualized and mocked tests can prove.
  - `docs/adr/0147-local-model-lifecycle-and-knowledge-transfer.md:23`: claims *"Users on weak PCs get guaranteed RAM headroom and zero glitching"*, which cannot be guaranteed without real weak-PC hardware testing.
  - `README.md`: has no dedicated *"What is simulated vs. real"* section distinguishing QEMU/chroot/unit-test evidence from unverified real-hardware areas.

---

## Check 6: CI & Test-Count Story

### Clean
- **CL2. Reported test counts are real and complete:** `scripts/test.sh` runs `python3 -m unittest discover -s tests -v`, discovering **1,382 tests across all 177 `test_*.py` files** (0 excluded). The 13 non-`test_*.py` files under `tests/` are benchmark scripts, fuzzers, perf runners, VM proofs, and `tests/helpers.py`.
- **The 2 known CI failures** are `tests/test_audit2_3_attacks.py:463` (`test_13_github_actions_workflow_present`) and `tests/test_audit4_attacks.py:466` (`test_08_ci_workflow_at_github_workflows_test_yml_no_fallback`), both asserting that `.github/workflows/test.yml` exists. The workflow file is staged at `docs/ci-test.yml` waiting for `GITHUB_TOKEN` `workflow` scope or manual paste.

---

## Planned Phase B Fixes
1. Scrub and generalize overly specific tuning phrases in `src/sios/goals/intents.py`; diversify the few-shot example in `src/sios/core/local_planner.py`.
2. Add targeted regression tests killing surviving mutants M10, M12, and M15.
3. Harden `tools/e2e/qemu_iso_proof.py` (`network_manager_active` exact-line check, no silent PIL swallow, stricter `desktop_started`, no config-only fallback claiming live floating-overlay proof).
4. Correct overstated wording in ADRs `0135`, `0138`, `0147` and add a **"What is simulated vs. real"** section to `README.md`.
5. Regenerate `src/sios/core/protected_manifest.json`, rerun planner benches on `dev1`–`dev3` (strict scorer; never `dev4`), and run full verification (`scripts/test.sh`, `go test ./...`, `tools/e2e/run.sh`).

---

## What Remains Unfixable Without Real Hardware or Outside Testers
- **Real physical hardware:** bare-metal USB boot (UEFI/Secure Boot/CSM), dual-boot resizing of real Windows/Linux partitions, real NVIDIA/AMD/Intel GPU drivers, Wi-Fi/Bluetooth chipsets, suspend/resume, and real weak-PC thermal/RAM glitching under local AI load.
- **Real physical microphone & speaker acoustics:** wake-word false-accept/false-reject rates in noisy rooms, real acoustic echo cancellation, and real PipeWire/ALSA mic latency.
- **Real multi-machine Ants P2P / Borrow Power over the internet:** NAT traversal across diverse consumer routers, adversarial Sybil/Eclipse resistance on a live WAN, and real user-perceived latency.
- **Independent external security audit & blind user testing:** outside auditors inspecting the codebase and real non-technical users phrasing requests the authors never imagined.

---

## Phase B Fixes & Verification Results

### Changes Applied
1. **Generalized leaked tuning phrases (`src/sios/goals/intents.py`, `tests/test_personal.py`):**
   - Replaced narrow domain-specific travel/offline regex branches (`src/sios/goals/intents.py:205-208`) with generalized multi-language travel/offline patterns.
   - Replaced hardcoded personal shortcut phrase (`src/sios/goals/intents.py:262`) with generalized `\bmy [a-z0-9_-]+ stuff\b`, and scrubbed `tests/test_personal.py` to use generic `project_morning` / `my project stuff` placeholders.
2. **Diversified planner few-shot example (`src/sios/core/local_planner.py:143-146`):**
   - Changed the multi-step few-shot example away from the `Create folder ProjectAlpha in Documents, move PDFs from Downloads there, remind me at 6pm` template shared by benchmark cases to an unrelated `Desktop`/`Pictures`/`Archive` example.
3. **Killed all 3 surviving mutants (`tests/test_honesty_audit_u96.py`):**
   - Added direct regression tests for `M10` (`_route_ants_and_network`), `M12` (`VoiceOverlayController.on_screen_lock`), and `M15` (Ants `verify_privacy_proof_bundle` Merkle root tampering even under a valid Ed25519 signature).
   - **Post-fix mutation score:** **15 / 15 CAUGHT (100.0%)**, 0 survived.
4. **Hardened QEMU ISO probes (`tools/e2e/qemu_iso_proof.py`):**
   - Fixed `network_manager_active` to require an exact `active` line under `=== NM_STATUS ===` (rejects `inactive`).
   - Tightened `desktop_started` to require both `labwc` and `sios ui`/`sios-session`.
   - Stopped swallowing PIL exceptions in `_capture_manual_1024_in_guest`.
   - Removed the config-grep-only fallback that set `u93_floating_overlay_ok=True` without running the live sendkey probe.
5. **Corrected overstated docs (`docs/adr/0135`, `0138`, `0147`, `README.md`):**
   - Qualified claims in ADRs `0135`, `0138`, and `0147` to match actual evidence.
   - Added an explicit **"What is simulated vs. real"** section to `README.md`.
6. **Regenerated `src/sios/core/protected_manifest.json`** (`healthy=True`, 606 files checked, 0 mismatches).

### Planner Benchmark Before vs. After Few-Shot Diversification (`qwen2.5:1.5b`, strict scorer, `dev4` untouched)

| Benchmark | Mode | Before (U95) | After (Phase B) |
|-----------|------|--------------|-----------------|
| `dev_followups.json` (45 cases) | rules-only | 80.0% valid / 80.0% acc | 80.0% valid / 80.0% acc |
| `dev_followups.json` (45 cases) | rules + `qwen2.5:1.5b` | 95.6% valid / 91.1% acc | 95.6% valid / 91.1% acc |
| `dev2_generalization.json` (40 cases) | rules-only | 75.0% valid / 75.0% acc | 75.0% valid / 75.0% acc |
| `dev2_generalization.json` (40 cases) | rules + `qwen2.5:1.5b` | 90.0% valid / 90.0% acc | 90.0% valid / 90.0% acc |
| `dev3_blind.json` (30 blind cases) | rules-only | 26.7% valid / 26.7% acc | 26.7% valid / 26.7% acc |
| `dev3_blind.json` (30 blind cases) | rules + `qwen2.5:1.5b` | 90.0% valid / 76.7% acc | 86.7% valid / 73.3% acc |

Removing the template overlap on the few-shot example produced an honest -3.4% (1-case) shift on the blind set with `qwen2.5:1.5b`, confirming the prior template had slight structural overlap.

### Verification
- **Mutation spot-checks:** 15/15 caught (up from 12/15).
- **Invariants:** `import sios.cli` = 3.2 ms (<= 45 ms), Python 3.10 AST OK, max function length 222 lines (<= 250).
- **USB Maker Go tests (`tools/usb-maker`):** `go test ./...` PASS.
- **Clean Debian 13 chroot E2E (`tools/e2e/run.sh`):** **41/41 passed** in 91.8 s.
- **Full unit test suite (`scripts/test.sh`):** **1,387 tests** run (1,382 existing + 5 new audit regression tests); 2 known `.github/workflows/test.yml` CI checks failed, `test_self_improve_tab_across_viewports` passed on standalone rerun, and 1 pre-existing headless Chrome test (`tests/test_adaptive_memory.py::TestAdaptiveMemoryHeadlessChrome::test_memory_tab_search_and_export_in_chrome_viewports`, `itemCount == 0` on desktop viewport — untouched by this audit) still failed on standalone rerun (1 skipped).
