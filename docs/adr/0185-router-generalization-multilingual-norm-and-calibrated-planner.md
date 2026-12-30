# ADR 0185: Upgrade 109 — Multilingual Router Generalization, Text Normalization & Calibrated Planner Confidence

- **Status:** Accepted
- **Date:** 2026-12-30
- **Extends:** ADR 0170, ADR 0171, ADR 0181, ADR 0183, ADR 0184

## Context

Earlier upgrades achieved 100% on development sets they were tuned against, while never-seen held-out sets scored much lower (e.g., Upgrade 108 open-anything fresh-15: 40.0% rules, 66.7% `qwen2.5:1.5b`, 60.0% `qwen2.5:3b`). Users talk to SiOS naturally in English, French, and Russian with typos, casual phrasing, slang, and indirect requests.

## Decisions

### 1. Frozen unseen evaluation and separate dev split
- Committed `tests/bench/heldout_u109_unseen.json` (90 cases: 30 EN / 30 FR / 30 RU across everyday tasks, open anything, rewind/resume, apps, files/chains, settings/reminders/time, help/small talk, and safety/out-of-scope negatives, including typos, slang, and indirect phrasing) in `6aea425` before reading any router source code. It was never inspected for tuning and was scored exactly twice (baseline and final).
- Committed a separate 45-case development split `tests/bench/dev10_generalize.json` (15 EN / 15 FR / 15 RU) used for diagnosing general failure modes.
- Sealed held-out benchmarks (`heldout_manifest.json`, `heldout_sealed.json`) were not run.

### 2. Lightweight multilingual text normalization & typo tolerance (`src/sios/core/text_norm.py`)
- Pure-stdlib, `@lru_cache`-backed accent folding (French diacritics, Russian `ё -> е`) and conservative Damerau-Levenshtein correction against a curated OS-domain vocabulary.
- Never mutates file paths, filenames with extensions, URLs, numbers, or common non-domain stopwords (e.g., French `monte`, Russian `подскажи`).
- Upgraded `nlu_intent.py` normalization to preserve folded Latin and Cyrillic tokens instead of stripping all non-ASCII characters.

### 3. General multilingual concept & slot extraction
- **Everyday tasks (`everyday_tasks.py`):** typo-normalized parsing; power-saving profile checked before battery status; broader EN/FR/RU night-light, area-screenshot, Do Not Disturb, and app install/uninstall/update slot extraction (stripping filler nouns and supporting update-all).
- **Fast-path & chains (`multilingual_fastpath.py`):** added single-step idioms (`download and install`, `télécharge et installe`, `скачай и установи`), broader EN/FR/RU folder-display/open verbs, and reminder/move verb lemmas.
- **Open anything, Rewind/Resume, Local Time, and Help/Small Talk (`chat_router.py`, `everyday_calc.py`):** broadened file-action verb lemmas when a concrete filename extension is present (with rewind/delete guard), generalized concept-pair matching for rewind/resume, typo-tolerant natural local-time questions, and a low-priority multilingual greeting/thanks/capabilities handler.

### 4. Improved planner prompt & calibrated confidence (`src/sios/core/local_planner.py`)
- Updated `_COMPACT_PLANNER_SYSTEM_PROMPT` with concise EN/FR/RU few-shot examples (drawn only from generic/dev concepts) and explicit `{"s":[]}` rejection for unsafe, secret, and non-computer real-world requests.
- Added an out-of-scope physical-world precondition gate (`rejection_reason="out_of_scope"`) for commercial/physical requests (food delivery, banking transfers, travel/taxi booking) so models do not hallucinate bogus PC plans.
- Expanded `_ROUTER_CLAUSE_CUE_RE` for valid EN/FR/RU router domains and calibrated `router_step_unrecognized_clause` penalty (`-0.40`) so unrecognized single-step clauses fall below `LOW_CONFIDENCE_THRESHOLD` (0.65) and trigger escalation or the existing short two-choice clarify fallback.

## Verification

### Frozen unseen 90-case eval (`heldout_u109_unseen.json`, scored baseline & final only)
| Mode | Baseline | Final | Baseline p50 / max | Final p50 / max |
|---|---:|---:|---:|---:|
| rules | 48/90 (53.3%) | 81/90 (90.0%) | 2.6 / 181.8 ms | 3.3 / 413.4 ms |
| qwen2.5:1.5b | 76/90 (84.4%) | 81/90 (90.0%) | 351.6 / 6012.6 ms | 2.9 / 6063.0 ms |
| qwen2.5:3b | 72/90 (80.0%) | 83/90 (92.2%) | 579.5 / 5907.1 ms | 3.2 / 6016.6 ms |

### Dev split & regression suites (strict scorer, intent accuracy)
| Benchmark | Rules (Before -> After) | 1.5b (Before -> After) | 3b (Before -> After) |
|---|---|---|---|
| `dev10_generalize` (45) | 21/45 (46.7%) -> 41/45 (91.1%) | 37/45 (82.2%) -> 41/45 (91.1%) | 34/45 (75.6%) -> 41/45 (91.1%) |
| `dev9_fresh15_open_anything` (15) | 6/15 (40.0%) -> 11/15 (73.3%) | 10/15 (66.7%) -> 12/15 (80.0%) | 9/15 (60.0%) -> 13/15 (86.7%) |
| `dev9_open_anything` (25) | 25/25 -> 25/25 | 25/25 -> 25/25 | 25/25 -> 25/25 |
| `dev8_fresh15_rewind_resume` (15) | 15/15 -> 15/15 | 15/15 -> 15/15 | 15/15 -> 15/15 |
| `dev8_rewind_resume` (30) | 30/30 -> 30/30 | 30/30 -> 30/30 | 30/30 -> 30/30 |
| `dev7_everyday_blind` (36) | 24/36 -> 24/36 | 25/36 -> 25/36 | 25/36 -> 25/36 |
| `dev6_blind` (30) | 28/30 -> 28/30 | 28/30 -> 28/30 | 29/30 -> 28/30 (1 timeout) |
| `dev5_blind` (30) | 21/30 -> 21/30 | 26/30 -> 25/30 (1 timeout) | 28/30 -> 27/30 (1 timeout) |

- `import sios.cli`: 10.42 ms (budget <= 45 ms).
- No ISO/QEMU rebuild needed (boot and packaging untouched).

## Honest Limits
- Four `dev10_generalize` cases (brightness x3, uninstall libreoffice x1) routed accurately but returned honest missing-tool/not-installed messages on this headless container, which the strict scorer's `"I couldn't"` prefix check marks invalid.
- `dev5_blind` (1.5b/3b) and `dev6_blind` (3b) each had one 6.0 s planner timeout under CPU-only Ollama inference, causing a 1-case dip vs baseline; deterministic rules had zero regressions across all 7 prior suites.
- Out-of-scope physical-world detection covers common commercial/physical categories (food delivery, banking, travel/taxis) via a precondition gate plus prompt guidance, not an exhaustive world model.
