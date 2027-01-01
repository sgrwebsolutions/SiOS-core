# ADR 0204: Everyday Understanding Generalization (Upgrade 132)

- **Status:** Accepted
- **Date:** 2027-01-01
- **Supersedes / Extends:** ADR 0203 (Upgrade 131)

## Context

Upgrade 131 introduced `src/sios/core/everyday_smart.py` and raised unseen first-sight
everyday-request understanding from 4/20 to 13/20 (mock) and 11/20 (real `qwen2.5:1.5b`)
on `heldout4`. However, `heldout4` and real-model runs exposed seven systematic
generalization gaps:

1. Standard folder listing failed on Desktop and Russian/French folder phrasing because
   `multilingual_fastpath` wrapped `show me` / `покажи` into a bogus 1-step `task_chain_plan`.
2. Converting spreadsheets or documents to PDF only handled `.txt/.md/.docx/.odt/.rtf`
   via exact name search and fell through to app search on requests like
   `"I need the budget spreadsheet as a pdf"`.
3. Relative settings changes (brighter/darker, louder/quieter, bigger/smaller text)
   were incomplete across directions and languages, and single-intent comma phrases
   could trip the multi-step detector.
4. Network slowness (`"the internet is really slow today"`) was hijacked by
   `system_health` / `live_explainer` instead of running a real network probe.
5. `"undo that"` after a settings change (e.g. dark mode) hit `dialogue_state.py`'s
   `preview_rewind_action` before Rewind Hub's `execute_rewind_hub_undo_immediate`,
   changing nothing despite `human_settings_history.json` being recorded.
6. Typo-heavy file searches (`"weres my buget spreadsheet"`) fell through to
   `file_recovery_preview` because filename matching was not edit-distance tolerant.
7. In `chat_router.py`, `_route_local_ai_planner` ran *before* `everyday_smart`, so
   with a real local model (`qwen2.5:1.5b`), the planner pre-empted confident
   deterministic everyday matches with wrong or slow plans.

## Decision

1. **Structured multilingual intent vocabulary (`src/sios/core/everyday_vocab.py`):**
   Replace ad-hoc per-phrase regex growth with compact EN/FR/RU synonym tables for
   standard folders, relative settings (brightness, volume, text size, dark mode),
   network trouble, disk space, undo, and PDF conversion, plus general Levenshtein /
   `SequenceMatcher` fuzzy file search across standard user folders.
2. **Deterministic everyday routing before the local AI planner:**
   In `chat_router.py`, run `_everyday_or` before `_route_local_ai_planner` so
   confident deterministic matches always win and the local model only runs when
   nothing confident matched.
3. **Real network diagnostics, honest PDF conversion, and Rewind Hub undo:**
   - Network trouble skips `_route_health` and `live_explainer` and runs
     `troubleshooter.probe_network()`.
   - Document-to-PDF converts `.txt/.md/.csv` with pure Python, uses `soffice` /
     `libreoffice` when installed, and otherwise reports honestly that the Office
     add-on (LibreOffice) is needed.
   - `dialogue_state.py`, `conversation_context.py`, and `everyday_smart.py` invoke
     `execute_rewind_hub_undo_immediate` before falling back to snapshot previews.
4. **Frozen unseen evaluation (`heldout5`):**
   Freeze a fresh 30-request unseen set (`tests/bench/everyday_requests_u132_heldout5.json`:
   16 EN, 5 FR, 5 RU, 4 safety) before touching product code, score baseline and final
   once with mock and `qwen2.5:1.5b`, and never tune on `heldout5`.

## Consequences

- First-sight generalization on frozen `heldout5` rose from **17/30 -> 28/30** (mock)
  and **14/30 -> 28/30** (real `qwen2.5:1.5b`), eliminating real-planner pre-emptions.
- Latency stays within budget (`import sios.cli` ~21.5 ms <= 45 ms; cold first chat
  reply ~118 ms).
- All modules remain Python 3.10 AST-clean, zero unused imports, functions <= 250 lines,
  with `protected_manifest.json` updated in-place.
