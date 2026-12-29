# ADR 0135: Friend-Ready Undo-Everything, Natural Speech Breadth & Weak-PC Responsiveness Polish (Upgrade 59)

- **Status:** Accepted
- **Date:** 2026-12-28

## Context
Audit 5 confirmed that SiOS's strongest differentiator for ordinary, non-technical users on older or weaker PCs is **safe, plain-English undo for everything** combined with **fast, zero-cloud, zero-jargon local help**. Instead of adding utility bloat, Upgrade 59 doubles down on:
1. Recovering not only XDG Trash deletions, but also **overwritten, edited, moved, or renamed files** and **recent OS/settings/lockdown changes** through one unified, non-clobbering preview-and-confirm flow.
2. Expanding offline natural-language understanding (`nlu_intent.py`) to handle 40+ realistic casual phrasings, typos, and everyday speech at < 1 ms median latency.
3. Locking in weak-PC responsiveness budgets for CLI startup, NLU classification, orchestrator planning, and Rewind Hub timeline loading.
4. Validating five end-to-end non-technical user journeys — including the zero-root Linux app installer/uninstaller (where E2E testing caught and fixed an unescaped `$@` expansion bug in `scripts/install_linux_app.sh`).

## Decision
1. **Unified 'Undo Anything' File & OS Recovery (`src/sios/core/file_recovery.py`, `rewind_hub.py`, `human_orchestrator.py`):**
   - Added bounded, private pre-change file snapshots under `SIOS_HOME/file_snapshots/` (`0o700` directory, `0o600` index and blobs; capped at 10 MiB/file, 40 snapshots, and 64 MiB total so weak-PC SSDs never bloat).
   - Strictly enforces `is_secret_path()` on snapshot creation, listing, and recovery so secret files (e.g. `~/Documents/passwords.txt`, `.env`, `*.pem`) are never snapshotted or leaked.
   - Restores are strictly non-clobbering: restoring an overwritten file first saves a `pre_restore_safety` snapshot of the current version (or falls back to `*_restored_N.*`), making even undo itself undoable.
   - Registered `file_snapshots` as the 21st source in `rewind_hub.py` and unified general undo requests (`"undo what I just did"`, `"revert my last change"`, `"put everything back how it was"`) to preview the most recent reversible file or OS change with a single-use `confirm_token`.
2. **Broad Offline NLU Accuracy (`src/sios/core/nlu_intent.py`, `chat_router.py`):**
   - Added cached fuzzy typo matching (`@lru_cache`), short typo normalization, and expanded synonym families covering overwritten-file recovery, general undo, casual network/performance complaints, comfort/readability requests, app/game launching, backup, self-repair, and `"switch to normal desktop mode"`.
   - Verified 43/43 on the author-written unit-test NLU prompt set offline at < 1 ms median latency (unit-test coverage, not a blind generalization benchmark).
3. **Linux App Launcher Fix (`scripts/install_linux_app.sh`):**
   - Escaped `$@` and `PYTHONPATH` fallback inside the installer heredoc so `sios-app` forwards arguments cleanly to `python3 -m sios web`.
4. **5-Journey Non-Technical Friend E2E & Weak-PC Budgets (`tests/test_friend_usability_e2e.py`):**
   - Added automated isolated-HOME E2E tests covering all 5 friend journeys plus regression guards for CLI import, NLU, orchestrator planning, and Rewind Hub timeline latency budgets.

## Consequences
- Ordinary users can ask in everyday language (even with typos) to recover deleted or overwritten files, undo OS changes, diagnose slowness, plan apps/games, prove privacy, toggle & undo offline lockdown, or try SiOS as a reversible Linux app.
- All security invariants remain intact: zero `sudo`, zero `shell=True`, 100% offline, preview-first single-use confirmation tokens, and protected core manifest verified healthy.
