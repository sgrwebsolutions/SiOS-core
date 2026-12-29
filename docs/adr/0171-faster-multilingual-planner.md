# ADR 0171: Upgrade 95 — Faster Multilingual Planner, Structured Output & Shared Dialogue Memory

- **Status:** Accepted
- **Date:** 2026-12-29
- **Builds on:** ADR 0170 (conversational follow-ups, local-AI planner, screen-lock wake pause)

## Context

Upgrade 94 established conversational follow-ups and a strictly validated local-AI planner, but left three practical gaps on an 8-core CPU-only machine:

1. **Multilingual accuracy:** French and Russian settings, storage, and duplicate-scan requests frequently missed the deterministic router and were misclassified by the local model (66.7% intent accuracy, 88.9% plan validity on `dev_followups.json`).
2. **Latency & reliability:** Every prompt with a comma triggered `build_chain_plan`'s 2.5 s uncached LLM splitter even before the main planner ran, clogging Ollama's single slot. Free-form plans had no structured JSON schema or repair-once pass, and repeated identical requests re-invoked Ollama.
3. **Process-local dialogue state:** One-shot `sios chat --once` calls could not see recent turns from earlier CLI calls or the desktop app.

## Decision

### 1. Clean multilingual fast path (`src/sios/core/multilingual_fastpath.py`)

Added a standard EN/FR/RU fast path for textbook single-step commands (audio mute/volume, dark/light theme, brightness, lock screen, Wi-Fi/Bluetooth, Focus/DND, disk space, duplicate scan, reminders, and app launch excluding file extensions like `.dmg`/`.exe`) plus standard multi-step EN/FR/RU chains.

- Guards `_route_file_recovery` and `_route_semantic_fallback` so multi-step requests are not hijacked by single-step semantic matchers.
- Disables `build_chain_plan`'s redundant 2.5 s splitter (`enable_ai_fallback=False`) inside `route_chat_message`, delegating free-form requests directly to `propose_local_ai_plan`.
- Rejects obvious secret paths and unsafe shell tokens (`sudo`, `eval(`, `exec(`, `&&`, `$(`, `~/.ssh`, `~/.aws`, `~/.gnupg`, `/etc/shadow`, etc.) before chain building or LLM invocation when a local planner backend is active.

### 2. Structured output, repair-once, LRU cache & tier-aware sizing (`src/sios/llm.py`, `src/sios/core/local_planner.py`)

- **Ollama structured output:** `OllamaLLM.complete()` now accepts `json_schema`, `keep_alive`, and `temperature`, passing `PLANNER_OUTPUT_JSON_SCHEMA` in Ollama's `format` field with an automatic HTTP 400 fallback to `format: "json"`.
- **Compact few-shot prompt & token cap:** Shortened system prompt with exact per-action argument schemas and 4 generic EN/FR/RU few-shot examples; caps `num_predict` at 220 tokens and runs at `temperature=0.0`.
- **Repair-once:** Invalid plans (unknown action, unexpected/missing argument) get one bounded repair prompt quoting the exact rejection reason. Safety/secret/empty rejections are never repaired (fail-closed).
- **In-memory LRU cache:** Local, in-memory-only 64-entry `OrderedDict` cache keyed by normalized request, home dir, sanitized context signature, and model name. Never caches secret paths and never writes to disk.
- **Keep-alive & idle unload:** Active planner calls pass `keep_alive="5m"` to keep the model warm, with a daemon idle-unload timer (`unload_ollama_model` sending `keep_alive: 0`).
- **Tier-aware model selection:** `choose_planner_model()` selects `qwen2.5:1.5b` on weak/nano/lite/tiny tiers and `qwen2.5:3b` on standard/performance tiers.
- **Non-blocking "Thinking…" UI:** Both the desktop chat bar (`app.py`) and command overlay (`command_overlay.py` `set_overlay_thinking`) display `"Thinking…"` immediately while routing/planning runs on a background thread.

### 3. Shared short-term dialogue memory (`src/sios/core/dialogue_state.py`, `src/sios/cli.py`)

- Short-term dialogue turns (max 12) are shared between one-shot `sios chat --once` CLI calls and the desktop app via a private atomic file (mode `0600`, parent dir `0700`) in `$XDG_RUNTIME_DIR/sios/dialogue-<hash>.json` (falling back to `SIOS_HOME/runtime/dialogue_state.json`).
- Expires automatically after 10 minutes (`DIALOGUE_TTL_SECONDS = 600`) of inactivity and unlinks the file.
- Fail-closed against symlinks and foreign UIDs; secret paths are stripped before save and on load; turns mentioning secret tokens in user text are dropped completely.
- Cleared by `"forget that"` / `"clear conversation"` / mode switch. Read-only chat writes nothing else into `SIOS_HOME`.

## Leakage & Scorer Audit (Candid)

An audit of the initial Upgrade 95 draft caught two issues that were fixed before finalizing:

1. **Author-side phrase leakage:** Because `dev2_generalization.json` (frozen at `190115f`) was authored in the same session just before `multilingual_fastpath.py`, several bench idioms (`"sous verrou"`, `"dim"`, `"одинаковые файлы"`, `"give me a nudge"`, `"spin up"`, `"shift"`, `"sweep"`, `"darker look"`) leaked into the fast-path regexes, inflating rules-only to 100% on `dev2_generalization.json`. All bench-specific idioms were removed so only standard textbook EN/FR/RU commands stay in the fast path and colloquial phrasings go to the local LLM.
2. **Lenient scorer:** `_score_case` in `tests/bench/dev_followups_bench.py` previously allowed extra unexpected actions (`all(a in got_actions ...)`) and treated `dialogue_clarify` / error intents as valid on single-step cases. It was tightened to reject clarify/fallback/error/"can't do" replies, require exact action-type set match, and require a real multi-step plan for multi-step cases.
3. **Blind validation:** Created and froze a new 30-case EN/FR/RU set `tests/bench/dev3_blind.json` (commit `21dc255`) with slang, typos, and indirect phrasing, then ran it once with zero tuning afterwards. The sealed held-out subset (`tests/bench/heldout_manifest.json`) was never read or run.

## Benchmark Results (8-core CPU-only Linux box, strict scorer)

### 1. `tests/bench/dev_followups.json` (45 cases)

| Path | Validity | Intent Accuracy | Median | p90 | LLM calls | Model Median / p90 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| U94 baseline (rules only) | 48.9% (22/45) | 42.2% (19/45) | 1.85 ms | — | 0 | — |
| U94 baseline (3b) | 88.9% (40/45) | 66.7% (30/45) | 807.89 ms | — | 27 | 2585.68 ms / — |
| U95 rules only | 80.0% (36/45) | 80.0% (36/45) | 3.83 ms | 105.28 ms | 0 | — |
| U95 rules + `qwen2.5:1.5b` | 95.6% (43/45) | 91.1% (41/45) | 3.98 ms | 2958.44 ms | 7 | 3083.58 ms / 3478.39 ms |
| U95 rules + `qwen2.5:3b` | 95.6% (43/45) | 93.3% (42/45) | 5.16 ms | 3233.41 ms | 7 | 3408.80 ms / 4705.45 ms |

### 2. `tests/bench/dev2_generalization.json` (40 cases, frozen `190115f`, de-leaked rules)

| Path | Validity | Intent Accuracy | Median | p90 | LLM calls | Model Median / p90 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| U95 rules only | 75.0% (30/40) | 75.0% (30/40) | 4.05 ms | 38.63 ms | 0 | — |
| U95 rules + `qwen2.5:1.5b` | 90.0% (36/40) | 90.0% (36/40) | 4.25 ms | 1167.19 ms | 6 | 1794.65 ms / 3312.24 ms |
| U95 rules + `qwen2.5:3b` | 90.0% (36/40) | 87.5% (35/40) | 5.36 ms | 1591.92 ms | 6 | 1775.96 ms / 2962.10 ms |

### 3. `tests/bench/dev3_blind.json` (30 cases, frozen `21dc255`, slang/typos/colloquialisms, ZERO tuning)

| Path | Validity | Intent Accuracy | Median | p90 | LLM calls | Model Median / p90 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| U95 rules only | 26.7% (8/30) | 26.7% (8/30) | 2.09 ms | 30.01 ms | 0 | — |
| U95 rules + `qwen2.5:1.5b` | 90.0% (27/30) | 76.7% (23/30) | 926.58 ms | 2888.83 ms | 21 | 1553.94 ms / 3521.99 ms |
| U95 rules + `qwen2.5:3b` | 96.7% (29/30) | 93.3% (28/30) | 1668.93 ms | 5706.77 ms | 21 | 1972.53 ms / 10333.18 ms |

Raw benchmark data is stored in `tests/bench/results/planner_u95_bench.json`. Ollama was stopped after benchmarking.

## Verification

- `scripts/test.sh`: 1,382 tests, 1 skipped. Only the 2 known GitHub CI-workflow checks failed, plus 2 Chrome flakes (`test_self_improve_tab_across_viewports`, `test_memory_tab_search_and_export_in_chrome_viewports`) that passed standalone (2/2 in 6.92 s).
- `go test -count=1 ./...`: pass (0.08 s).
- `bash tools/e2e/run.sh`: 41/41 passed (92.59 s); `tests/e2e/results/latest.{json,md}` restored afterwards.
- `import sios.cli`: 8.52 ms (≤ 45 ms invariant).
- `src/sios/core/protected_manifest.json` regenerated after `src/sios/` edits.

## Honest Rough Edges

- On colloquial/slang prompts (`dev3_blind.json`), `qwen2.5:1.5b` is faster (1.55 s median model call vs 1.97 s for 3b) but drops to 76.7% intent accuracy vs 93.3% for `qwen2.5:3b`. Weak-tier hardware trades some colloquial accuracy for lower RAM and faster responses.
- A few colloquial multi-step chains without standard connectors (e.g. `b-en-06` with `"toss ... and bug me ... to back them up"`) can still be matched by single-step semantic intents like `file_recovery_preview`.
- Repair-once adds a second model round-trip when triggered, causing p90 tail latency spikes (~5–10 s on CPU) on hard Russian/French multi-step prompts (e.g. `b-ru-06` at 14.8 s).
- When `XDG_RUNTIME_DIR` is unset, shared dialogue state falls back to `SIOS_HOME/runtime/dialogue_state.json` (mode `0600`).
