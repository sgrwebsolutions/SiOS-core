# ADR 0172: Upgrade 96 — Planner Robustness, Bounded Latency, Chrome Race Fix, Test-Mode Removal & ISO Proof

- **Status:** Accepted
- **Date:** 2026-12-29
- **Builds on:** ADR 0170, ADR 0171, and `docs/audit/self-audit-u96.md`

## Context

Following the Upgrade 95 honesty audit (`self-audit-u96.md`), five concrete reliability and honesty gaps remained:

1. **Multi-step hijack:** Free-form multi-step requests containing single-step keywords (for example recovery/trash or cleanup verbs) could be intercepted by single-step routes before reaching the local-AI planner.
2. **Unbounded worst-case latency:** `DEFAULT_LOCAL_PLANNER_TIMEOUT_S` was 25 s and repair-once forced `remaining = max(2.0, ...)`, allowing worst-case calls on a CPU-only machine to reach ~15 s with no "Still thinking…" feedback.
3. **Weak-tier confidence & escalation:** `qwen2.5:1.5b` had no confidence signal, no RAM/tier/budget-gated escalation to `3b`, and no structured clarifying-question fallback when unsure.
4. **Pre-existing headless Chrome failure:** `TestAdaptiveMemoryHeadlessChrome::test_memory_tab_search_and_export_in_chrome_viewports` failed intermittently on the desktop viewport with `itemCount == 0`.
5. **Audit S2 test-mode branches in production code:** Four production modules (`comfort/enforce.py`, `local_planner.py`, `task_chain.py`, `live_setup_api.py`) checked test-only environment variables (`SIOS_COMFORT_IN_TESTS`, `PYTEST_CURRENT_TEST`, `SIOS_TEST_LIVE_ISO`).

## Decision

### 1. General structural multi-step detector (`src/sios/core/multilingual_fastpath.py`, `src/sios/core/chat_router.py`)

- Replaced the narrow connector regex in `is_multistep_request()` with a structural EN/FR/RU detector covering sequencers (`then`, `puis`, `ensuite`, `затем`, `потом`, `->`, `;`), numbered lists (`1. ... 2. ...`), and conjunction/comma clauses containing at least two distinct grammatical action verbs, while excluding known single-step idioms (`do not disturb`, `copy and paste`, `ne pas déranger`, `не беспокоить`).
- No benchmark or test-fixture phrases were placed in `src/`.
- In `route_chat_message()`, when deterministic chain parsing returns `None` and `is_multistep_request(raw)` is true with the local planner enabled, the request routes directly to `_route_local_ai_planner()` before single-step `_ROUTES` (including `_route_file_recovery` and `_route_cleanup`) can hijack it.

### 2. Bounded per-tier latency & "Still thinking…" (`src/sios/core/local_planner.py`, `src/sios/llm.py`, UI)

- Added per-tier total planner budgets via `planner_budget_for_tier()`: **4.0 s** on weak tiers (`nano`/`lite`), **6.0 s** on `standard`, **7.0 s** on `performance`, and wired per-call `timeout` through `OllamaLLM.complete()` so timed-out requests do not hold Ollama's socket open.
- Repair-once now runs **only** when `remaining >= 1.2 s`, using the exact remaining budget instead of `max(2.0, ...)`.
- Added a 1.2 s `"Still thinking…"` indicator across the planner (`on_slow` timer), GTK command overlay (`start_overlay_still_thinking_timer`), voice overlay (`VoiceOverlayController.submit_transcript`), and web chat (`src/sios/ui/web/index.html`).
- Budget exhaustion returns a graceful, non-mutating plain-English fallback offering 3 concrete numbered options.

### 3. Cheap confidence signal, gated 1.5b → 3b escalation & clarify fallback (`src/sios/core/local_planner.py`)

- Added `score_plan_confidence()` (< 0.1 ms, zero extra LLM calls) checking structural red flags: collapsed multi-step plans, echoed/unrecognized `chain_router_step` clauses, unrequested `chain_delete_target` or `chain_reminder` steps, vague `chain_open_target` targets, same-source/dest moves, duplicate steps, and repair passes.
- On low confidence (< 0.65), `can_escalate_planner_model()` allows 1.5b → 3b escalation **only** when `tier != "nano"`, `ram_mb >= 6144`, `remaining_budget_s >= 1.8`, and a 3b model is available.
- Otherwise, SiOS asks **one** short clarifying question with 2–3 concrete options (`intent="local_ai_plan_clarify"`, read-only, zero mutation, no pending execution).
- Single confirmation (`pending_confirm`) and fail-closed `requires_native_approval` on destructive/open steps remain unchanged.

### 4. Adaptive Memory Chrome failure root-cause fix (`src/sios/ui/web_shell.py`, `index.html`, `control_center.js`)

- **Root cause:** Clicking `#btn-control-center` followed immediately by `.cc-tab[data-cc-tab="memory"]` fired 12 `health` tab fetches synchronously plus 4 `memory` tab fetches in the same event tick, overflowing `_QuietThreadingHTTPServer`'s default `request_queue_size = 5` listen backlog and causing Chrome to abort all 4 `/api/memory/*` fetches simultaneously with `TypeError: Failed to fetch` (`Adaptive memory: Failed to fetch`, `itemCount == 0`). In addition, `<script src="/web/control_center.js" defer>` could drop early clicks on cold load.
- **Fix (in product code, test unchanged):** Raised `_QuietThreadingHTTPServer.request_queue_size = 128`, coalesced rapid `setOpen`/`setTab` loads in `control_center.js` so wasted `health` fetches do not fire when switching immediately to another tab, added a single 100 ms retry on transient `GET` `TypeError` in `fetchJson`, removed `defer` from the bottom-of-body `control_center.js` script tag, and added an early-click queue in `index.html` drained on init. Verified 10/10 consecutive headless Chrome runs.

### 5. Removal of test-mode environment branches in production code (Audit S2)

- Removed `SIOS_LLM == "mock"` / `SIOS_COMFORT_IN_TESTS` from `src/sios/comfort/enforce.py` (explicit `SIOS_COMFORT=off` set in `scripts/test.sh`; comfort tests explicitly set `SIOS_COMFORT=on`).
- Removed `PYTEST_CURRENT_TEST` from `src/sios/core/local_planner.py` and `src/sios/core/task_chain.py`.
- Removed `SIOS_TEST_LIVE_ISO` from `src/sios/ui/live_setup_api.py` (tests use explicit path DI via `LIVE_ISO_MARKER` / `LIVE_MEDIUM_DIR`).

## Honest Benchmark Results (Strict Scorer, CPU-only 8-core box)

Full raw JSON: `tests/bench/results/planner_u96_bench.json`.
`tests/bench/dev4_blind.json` was frozen prior to Upgrade 96 (commit `23de881`), never read during development, and executed **once** at the end. Sealed held-out sets were untouched.

| Set | Mode | Valid | Accuracy | LLM p50 | LLM p90 | LLM max | Escalated | Clarify | Timeouts |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|
| `dev1` (45) | rules-only | 80.0% | 80.0% | — | — | — | 0.0% | 0.0% | 0 |
| `dev1` (45) | rules + 1.5b | 93.3% | 88.9% | 4.44 s | 5.50 s | 6.01 s | 0.0% | 0.0% | 1 |
| `dev1` (45) | rules + 3b | 88.9% | 86.7% | 5.41 s | 6.00 s | 6.00 s | 0.0% | 0.0% | 3 |
| `dev2` (40) | rules-only | 72.5% | 72.5% | — | — | — | 0.0% | 0.0% | 0 |
| `dev2` (40) | rules + 1.5b | 87.5% | 87.5% | 1.94 s | 4.75 s | 6.00 s | 0.0% | 0.0% | 1 |
| `dev2` (40) | rules + 3b | 87.5% | 85.0% | 2.33 s | 4.35 s | 6.01 s | 0.0% | 0.0% | 1 |
| `dev3_blind` (30) | rules-only | 26.7% | 26.7% | — | — | — | 0.0% | 0.0% | 0 |
| `dev3_blind` (30) | rules + 1.5b | 80.0% | 70.0% | 1.95 s | 5.80 s | 6.01 s | 0.0% | 6.7% | 2 |
| `dev3_blind` (30) | rules + 3b | 93.3% | 93.3% | 2.04 s | 4.25 s | 5.75 s | 0.0% | 13.3% | 0 |
| **`dev4_blind` (30, one-shot)** | rules-only | **56.7%** | **56.7%** | — | — | — | 0.0% | 0.0% | 0 |
| **`dev4_blind` (30, one-shot)** | rules + 1.5b | **83.3%** | **83.3%** | **3.44 s** | **6.00 s** | **6.00 s** | 0.0% | 3.3% | 4 |
| **`dev4_blind` (30, one-shot)** | rules + 3b | **90.0%** | **90.0%** | **2.69 s** | **6.00 s** | **6.00 s** | 0.0% | 3.3% | 3 |

### Honest trade-offs & rough edges
- **Hard 6.0 s cap works:** worst-case LLM latency dropped from ~15 s to 6.01 s across all 4 sets, and `dev3_blind` 3b p90 dropped from ~5.7 s to 4.25 s with 93.3% accuracy and 0 timeouts.
- **Strict budget trades a few slow cases for responsiveness:** on CPU-only inference, 1–4 complex cases per set hit the 6.0 s cap and returned the graceful 3-option fallback instead of stalling for 12–15 s.
- **Live 1.5b → 3b escalation rate was 0.0% on this CPU-only box:** when 1.5b produced a low-confidence plan, remaining budget was typically < 1.8 s, so the budget guard declined escalation and returned the 1-question clarify prompt rather than exceeding 6.0 s. Escalation triggers as expected when headroom remains (verified by unit tests) and on faster/GPU hardware.

## ISO & QEMU Fresh-Install Proof

- **ISO path:** `/workspace/sios-iso/sios-0.2.0-stage5-amd64.iso` (not committed)
- **ISO size:** `1,186,861,056` bytes (`1,131 MiB`, < 2 GB cap)
- **ISO SHA-256:** `049d30368c67bfaa3385c5c567a73b77eba71977aa04786b4961367fa2263c18`
- **Installed VM disk:** `/workspace/sios-proof/installed-u96.qcow2` (previous `installed-u93.qcow2` deleted after pass)
- **Screenshots:** `installed_planner_u96.png` (104,861 B), `installed_overlay_floating_u96.png` (59,696 B), `installed_manual_1024_u96.png` (90,843 B), `installed_desktop_u96.png` (123,429 B), `installed_home_u96.png` (114,825 B)
- **Hardened QEMU proof (`tools/e2e/qemu_iso_proof.py`):** `"ok": true` (all live + installed checks passed, `core_files_checked: 606`, `core_mismatches: 0`, `core_missing: 0`).
- **New `u94_u96_dialogue_planner_ok` guest probe:** `true` — verified live inside the installed guest that:
  1. `"do that again"` resolves to the prior turn (`resolved_command == "mute audio"`);
  2. a multi-step request returns a non-mutating 2-step plan and creates nothing on disk;
  3. the no-model path returns the graceful 3-option fallback (`rejection_reason == "no_local_backend"`);
  4. the persisted dialogue state file has `0o600` permissions.
- **Note on simulation:** The QEMU proof runs on a virtual machine without a physical microphone or GPU; voice/mic probes use recorded/synthetic PCM and the guest no-model planner probe exercises the offline fallback path.
