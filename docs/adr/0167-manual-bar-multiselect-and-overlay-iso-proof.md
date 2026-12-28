# ADR 0167: Upgrade 91 — Responsive Manual Bar, Files Multi-Select, Bounded Local-AI Chain Fallback & Stage-5 ISO Proof

- **Status:** Accepted
- **Date:** 2026-12-28
- **Supersedes / Builds on:** ADR 0166 (Upgrade 90 — Omnipresent assistant overlay, local context & task chaining)

## Context

Upgrade 90 introduced the omnipresent "Ask SiOS..." command overlay (`Ctrl+Space` / `Super+Space`), local context awareness, and multi-step task chaining. Three rough edges remained:
1. At `1024x768` (and `800x600`), the Manual mode top bar overflowed horizontally and clipped the `Talk | Hybrid | Manual` switcher and the back-to-chat orb.
2. The native Breath Files view only tracked a single opened file rather than real multi-selection for deictic overlay commands ("rename these...", "move these to ProjectAlpha", "what are these?").
3. The task-chain splitter had a hook for an LLM splitter but no built-in bounded, timeout-protected local-AI fallback validated against `KNOWN_CHAIN_ACTIONS`.
4. The Stage-5 bootable ISO had not yet been rebuilt and verified in QEMU with Upgrade 90/91's overlay, labwc `W-space` bind, and responsive Manual bar.

## Decision

### 1. Responsive Manual Top Bar (`src/sios/ui/app.py`)
- Added `compute_manual_bar_layout(width)` with three layout tiers:
  - `full` (`width >= 1160`, e.g. `1280x800`): all navigation/action items inline, `More` button hidden.
  - `compact` (`940 <= width < 1160`, e.g. `1024x768`): keeps `Files`, `Apps`, compact `Search...`, `More`, `✦ Ask`, `Talk | Hybrid | Manual`, and back-to-chat visible; collapses `Windows`, `Terminal`, `Quick Settings`, `Alerts`, `Settings` into the `More` popover.
  - `narrow` (`width < 940`, e.g. `800x600`): keeps `Files`, `More`, `✦ Ask`, `Talk | Hybrid | Manual`, and back-to-chat visible; collapses `Search...` and all secondary tools into the `More` popover.
- Hooked `apply_manual_bar_layout()` to window width changes, Manual screen entry, and widget map events. Styled `.sios-manual-more-popover` across Default, Dark, Warm, and High-Contrast themes.

### 2. Native Files View Multi-Select & Context Actions (`src/sios/ui/app.py`, `src/sios/core/assistant_context.py`, `src/sios/core/pending_confirm.py`)
- Added `Ctrl+click` toggle selection, `Shift+click` contiguous range selection, a visible `Select` toggle mode showing per-tile checkboxes, and a compact `"N selected"` bar with `✦ Ask SiOS` and `Clear`. Double-click open continues to work in all modes.
- Hardened `set_selected_files()` to filter every path through `is_secret_path()` before storing it (while preserving `suppressed_secret_count` reporting).
- Extended `assistant_context.py` and `pending_confirm.py` so `"what are these?"` summarizes all selected non-secret files (read-only) and `"move these to <folder>"` previews non-mutating moves on Turn 1 and executes with an undoable Action Journal entry on `"yes"` (`context_move_execute`).

### 3. Bounded Local-AI Split Fallback (`src/sios/core/task_chain.py`)
- Kept the deterministic splitter as the default; the AI fallback is only invoked when deterministic splitting returns 1 clause on a potentially compound sentence (`_is_deterministic_unsure`) AND a local model backend (`ollama` / local stub, never `MockLLM` or remote APIs) is available.
- Wrapped the fallback in a daemon-thread timeout (`DEFAULT_AI_SPLIT_TIMEOUT_S = 2.5`) and strict output validation (`_validate_ai_split_output`) against `KNOWN_CHAIN_ACTIONS` and `_looks_like_action_clause`. Any timeout, malformed JSON, or unknown action falls back cleanly to treating the input as a single request.

### 4. Stage-5 ISO Rebuild & QEMU Proof (`tools/e2e/qemu_iso_proof.py`)
- Pending Phase 2 build & QEMU install-to-disk verification (to be recorded upon completion).

## Verification
- Targeted tests: `tests/test_manual_bar_multiselect_u91.py` + `tests/test_omnipresent_assistant_u90.py` (21/21 passing).
- Headless Xvfb screenshots inspected at `1024x768`: `/workspace/sios-proof/manual_u91_1024.png` and `/workspace/sios-proof/files_multiselect_u91.png`.
