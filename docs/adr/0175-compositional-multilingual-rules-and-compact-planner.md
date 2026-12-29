# ADR 0175 — Upgrade 99: Compositional Multilingual Rules, Compact Planner Wire Schema & Hybrid One-Tap Clarify

**Status:** Accepted  
**Date:** 2026-12-29  
**Supersedes / extends:** ADR 0170, ADR 0171, ADR 0172, ADR 0174  

## Context

On the Upgrade 98 blind benchmark (`dev5_blind.json`, now seen and retired from tuning), rules-only scored **40.0%** while `qwen2.5:1.5b` scored **80.0%** and `qwen2.5:3b` scored **76.7%** (below 1.5b), with max latencies near the 6.0 s `standard` tier cap.

Two concrete root causes were identified:
1. **Rules-only structural gaps (weak PCs without AI):** `multilingual_fastpath.py` did not handle single-step folder creation or file moves; `task_chain.py` was English-only for aliases, extensions, and destination anaphora; `dialogue_state.py` lacked destination-folder anaphora resolution across turns and rejected trailing politeness words on pronoun follow-ups.
2. **Why `qwen2.5:3b` scored below `qwen2.5:1.5b`:** On CPU (~10.7 tok/s for 3b vs ~22 tok/s for 1.5b), the verbose canonical JSON schema (`{"steps":[{"action":"chain_create_folder","args":{"folder_name":...,"parent":...}}]}`) required ~73 output tokens on 3b (**7.13 s** > the 6.0 s `standard` tier budget) and ~126 pretty-printed tokens on 1.5b (**5.88 s**). As a result, 3b hit the 6.0 s timeout more frequently on multi-step chains than 1.5b, and `MIN_ESCALATION_BUDGET_S = 1.8` left insufficient remaining budget when escalating 1.5b → 3b.

## Decisions

### 1. Blind Benchmark Freeze First (`tests/bench/dev6_blind.json`)
Froze and committed a fresh 30-case multilingual benchmark (10 EN, 10 FR, 10 RU: 9 `freeform_chain`, 9 `freeform_single`, 9 `followup`, 3 `safety_reject`) in commit `a3199c2` **before** inspecting any rules or planner code. `dev6_blind.json` was executed once at the end and never tuned against. Sealed heldout benchmarks were never executed.

### 2. Generic Compositional Multilingual Rules (`multilingual_fastpath.py`, `task_chain.py`, `dialogue_state.py`, `chat_router.py`)
- Added generic EN/FR/RU lead-in politeness stripping, file-type noun normalization (`pdfs`, `jpgs`, `pngs`, `photos`, `documents`, `archives`, `files`), multi-word & inflected folder aliases (including French articles and Russian oblique cases), and slot extractors for folder creation, file moves, and reminders.
- Added a verb-aware compositional multi-step splitter (`_split_multilingual_clauses`) that splits on EN/FR/RU sequencers and conjunctions only when each resulting clause contains an action verb, preserving non-verb conjunctions inside file/folder names.
- Extended `try_multilingual_fastpath` to handle single-step folder creation, file moves, and reminders deterministically as non-mutating `TaskChainPlan` previews (`pending_proposal=True`).
- Extended `dialogue_state.py` with trailing politeness support on EN/FR/RU pronoun actions and fail-closed destination-folder anaphora resolution across turns.

### 3. Compact Planner Wire Schema & Escalation Calibration (`local_planner.py`)
- Replaced the verbose Ollama wire schema with a compact single-line schema (`{"s":[{"a":"mkdir"|"mv"|"ren"|"rem"|"del"|"open"|"cmd", ...}]}`) and compact system prompt, cutting prompt tokens by ~45% and multi-step output tokens by ~50–65% (cutting 3b multi-step latency from ~7.1 s to ~2.7–3.1 s and 1.5b from ~5.9 s to ~1.5–1.8 s on synthetic multi-step probes).
- `validate_proposed_chain` transparently expands compact `{"s":[...]}` into canonical `KNOWN_CHAIN_ACTIONS` / `CHAIN_ACTION_SCHEMAS` before applying the exact same strict validation and `is_secret_path` fail-closed checks; canonical `{"steps":[...]}` remains fully supported.
- Raised `MIN_ESCALATION_BUDGET_S` from `1.8` to `2.4` s so 1.5b → 3b escalation only triggers when 3b has realistic budget headroom.

### 4. Hybrid-Mode One-Tap Clarify Choices (`local_planner.py`, `chat_router.py`, `index.html`)
- Added `build_planner_clarify_options()` returning up to 2 concrete, non-mutating `{label, prompt}` interpretations on `local_ai_plan_clarify` responses.
- Rendered up to 2 one-tap choice pills in `#hybrid-clarify-choices` above the Hybrid Ask SiOS bar using safe DOM APIs (`createElement` + `textContent`, zero `innerHTML`, zero eager fetches, zero new Control Center tabs). Clicking an option submits through the normal fail-closed Turn 1 chat confirmation flow.

## One-Shot Blind `dev6_blind.json` Results (Strict Scorer)

| Mode | Plan Valid | Intent Accurate | p50 | p90 | Max Latency | LLM Calls | Timeouts |
|---|---:|---:|---:|---:|---:|---:|---:|
| `rules-only` | 29/30 (96.7%) | 28/30 (93.3%) | 20.6 ms | 37.9 ms | 110.8 ms | 0 | 0 |
| `qwen2.5:1.5b` (pre-warmed) | 30/30 (100.0%) | 28/30 (93.3%) | 22.3 ms | 43.6 ms | 4,994.3 ms | 1 | 0 |
| `qwen2.5:3b` (pre-warmed) | 29/30 (96.7%) | 28/30 (93.3%) | 26.7 ms | 73.5 ms | 6,003.7 ms | 1 | 1 |

## Honest Real-vs-Simulated Statement

- **Real on this box:** Real Ollama CPU inference with `qwen2.5:1.5b` and `qwen2.5:3b` on the one-shot blind `dev6_blind.json` set (pre-warmed into RAM before scoring so GGUF cold-load is separated from per-turn inference), real full Python `unittest` suite, real Go `usb-maker` build/tests, real Headless Chrome E2E, and independent GitHub Actions CI across Python 3.10–3.13.
- **Simulated / honest limits:**
  - Because the upgraded compositional rules now resolve 28/30 of `dev6_blind.json` deterministically, only 1 case (`ru-03`, a 3-step Cyrillic chain) reached Ollama during the blind run; on CPU, Cyrillic token expansion still pushed `qwen2.5:3b` to the 6.0 s budget cap on that single case (0 timeouts on 1.5b, 1 timeout on 3b).
  - `en-03` was parsed by the rules path with a single action mismatch (`task_chain.py` multi-step step parser), leaving 2/30 misses across all three modes.
  - Hybrid one-tap clarify pills were verified via unit tests and DOM/security checks; interactive bare-metal Wayland testing remains deferred to real-hardware field reports.

## Follow-up Verification (after the one-shot blind run)

### Leak scan
- `dev6_blind.json` has 30 cases and 39 utterance strings (`prompt` plus `setup_turns`). None of those full utterances appear in `src/`.
- Distinctive fixture names from that set (`ClientDocs`, `StudyNotes`, `TaxForms`, `Archive2026`, `ProjetBeta`, `Receipts2026`) are absent from `src/`. `TripPhotos` appears only as an older placeholder in `index.html` (introduced in `e845f30`, before this upgrade).
- A few shared 4-grams such as "and remind me at" are generic phrasing that already existed in earlier examples; they are not copied case text.
- `tests/bench/dev_followups_bench.py` is unchanged since `5094d67`. The only bench change in `5094d67..HEAD` is the addition of `dev6_blind.json`.

### Fresh 15-utterance rules-only check
- 15 new utterances (`fresh15.json`), scored rules-only: **14/15 intent accurate (93.3%)**, plan validity 14/15. The miss was `s-fr-01` (French free-form chain, unmatched).

### Control Center Smart Workspace save race
- Intermittent Headless Chrome failure: clicking Save on Rewind & Focus could show `Failed to fetch` on `POST /api/workspaces/save`. The POST was cancelled in the renderer before the server parsed it (`net::ERR_ABORTED`). The page URL stayed `/`, and there was no `beforeunload` / navigation.
- This was **not** a late `preventDefault`. The save handler, and the other submit listeners in `control_center.js` and `index.html`, call `preventDefault()` synchronously as the first statement. A capture-phase listener seeing `defaultPrevented === false` is normal ordering before the target handler runs. Direct `fetch` of the same POST, without a form submit, reproduced the failure, so form navigation was not required.
- Failures correlated with the Rewind tab's lazy GET burst still being in flight, and they disappeared when Chrome extensions were disabled, specifically the force-installed password-manager extension. The exact extension mechanism was not proven: `fetch`, XHR, and form submit were still native, and no shared `AbortController` or tab re-render was found aborting the POST.
- Waiting in the test until the workspace list finished loading only hid the race. A real click while those GETs were in flight could still fail.
- Product fix in `fetchJson` (`control_center.js`): mutating requests first yield one task, because tab loads are scheduled with `setTimeout(0)` and a save in the same turn as opening the tab otherwise starts before those GETs. If any GET is then in flight, the mutation waits until the count reaches zero (limit 4 s) and then 250 ms more, and sends the POST once. There is no POST retry.
- Proof on the fixed build: the new Chrome test `test_headless_chrome_save_immediately_after_opening_rewind_tab` passed 60/60 iterations (30 same-turn saves and 30 next-turn saves while lazy GETs were in flight). Separate diagnostics were 30/30 for next-turn immediate saves and 30/30 for same-turn saves. On the pre-fix build, the next-turn diagnostic still failed 1/40 in a later rerun (earlier runs failed more often, about 2/12).
- Honest limit: the failure is intermittent and tied to this Chrome/extension environment, so a passing streak does not prove the renderer abort can never happen. The mitigation avoids sending a mutation while that GET burst is outstanding; it does not identify or remove the extension behavior.
