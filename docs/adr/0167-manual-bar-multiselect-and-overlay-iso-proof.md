# ADR 0167: Upgrade 91 — Responsive Manual Bar, Files Multi-Select, Bounded Local-AI Chain Fallback & Stage-5 ISO Proof

- **Status:** Accepted
- **Date:** 2026-12-28
- **Supersedes / Builds on:** ADR 0166 (Upgrade 90 — Omnipresent assistant overlay, local context & task chaining)

## Context

Upgrade 90 introduced the omnipresent "Ask SiOS..." command overlay (`Ctrl+Space` / `Super+Space`), local context awareness, and multi-step task chaining. Rough edges remained:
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
- Under `pytest` / unittest discovery the automatic local-model call is skipped unless a stub factory is injected, so tests never require ollama. `SIOS_CHAIN_AI_FALLBACK=0` disables the fallback.

### 4. Stage-5 ISO Rebuild & QEMU Proof (`tools/e2e/qemu_iso_proof.py`)
- Rebuilt `/workspace/sios-proof/sios-0.2.0-stage5-amd64.iso` after commit `a6b7466`.
  - Exact size: **1186729984 bytes** (1131 MiB).
  - SHA-256: `f65256cb3752d5738bae2f96c7b141290f59f2f9bd43ae45da8bf81a3e23f2ee`.
- Extended the installed-system feature probe with `u90_u91_overlay_ok`:
  - labwc `rc.xml` contains the `W-space` bind to `sios ui --summon` (`u90_labwc_bind_ok`).
  - Chained request `"make a folder ProjectAlpha in Documents and remind me at 6pm"` returns `task_chain_plan` with 2 steps and does not create the folder (`u90_chain_non_mutating_ok`).
  - `compute_manual_bar_layout(1024)` is `compact` with `More`, and `compute_manual_bar_layout(800)` is `narrow`, both keeping the orb, mode switcher, and back-to-chat always visible (`u91_manual_bar_layout_ok`).
  - After the installed desktop is up, `sios ui --summon` returns 0 and the framebuffer screenshot shows the "Ask SiOS" overlay open over Talk home (`u90_overlay_summon_ok`).
- Fresh QEMU live install, then disk reboot onto `/workspace/sios-proof/installed-u91.qcow2`: overall `ok: true`. Install succeeded, installed desktop started, protected core healthy (601 files, 0 mismatches, 0 missing). `u90_u91_overlay_ok: true`.
- VM framebuffer is **1280x800**. The overlay screenshot (`installed_overlay_u91.png`, 128933 bytes, not committed) shows the overlay card with "Ask SiOS", the Talk badge, the input, Mic, Ask, and Esc.
- Honest limits:
  - The installed VM runs at 1280x800, so the Manual-bar overflow case (1024x768 / 800x600) was not photographed inside the guest. The guest probe checks the layout function at those widths. The visual fit at 1024x768 was checked earlier under Xvfb (`manual_u91_1024.png`), where the switcher, back-to-chat orb, and Ask orb stayed visible and lower-priority items moved into More.
  - The summon was issued while the Breath desktop itself was the focused surface. This proof does not show the overlay raising above a different focused Wayland application. Wayland clients generally cannot force-raise themselves over another focused app; labwc keybinding delivery of Super+Space was confirmed only by the presence of the bind in `rc.xml`, not by injecting the key.
  - No QEMU processes remained after the proof.

## Verification
- Phase 1 commit: `a6b7466`.
- Targeted tests: `tests/test_manual_bar_multiselect_u91.py` + `tests/test_omnipresent_assistant_u90.py` (21/21 passing).
- Full `scripts/test.sh`: 1339 tests; failures were the 2 known CI-workflow checks, 2 headless-Chrome flakes that passed when re-run standalone, and 1 voice language check (`test_real_en_fr_ru_audio_through_wake_stt_goal_and_privacy`) that still failed standalone (expected French, got English on "Hey SiOS, play the music."). That voice check is outside this upgrade's UI/chain changes.
- Go USB maker tests: passing. E2E: 41/41. `import sios.cli`: about 9 ms.
- Headless Xvfb screenshots inspected at `1024x768`: `manual_u91_1024.png` and `files_multiselect_u91.png` (not committed).
