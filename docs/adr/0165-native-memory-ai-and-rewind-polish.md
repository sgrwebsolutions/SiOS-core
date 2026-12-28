# ADR 0165: Native Breath Memory, AI Readiness & Rewind Anything Polish (Upgrade 89)

## Status
Accepted — 2026-12-28

## Context
Users clicking **"Open Memory"** or **"Open AI Models"** pills from Breath chat were previously routed out of the native GTK4 desktop into the web Control Center, while the native **Rewind Anything** view displayed raw snapshot IDs/ISO timestamps, lacked theme overrides for Dark/Warm/High-Contrast modes, always returned to Home on **Back**, and executed destructive restores directly on click without fail-closed confirmation.

## Decision
1. **Native Memory ("What SiOS remembers") in Breath Settings (`src/sios/ui/app.py`)**
   - Added `_append_memory_settings_section(body)` backed by `AdaptiveMemoryStore` (lazy-imported).
   - Displays a plain-English local-only count summary, a **"View"** / **"Hide"** inline list of remembered items formatted with zero raw internal IDs or JSON, a 1-click **"Forget"** button per item, and a **"Clear all"** button with explicit inline confirmation (**"Yes, forget everything"** / **"Cancel"**) gated by fail-closed `_verify_destructive_native` (`NativeConfirmBridge` / `NativeApprovalVerifier(allow_tty_fallback=False)`).
   - Updated `_on_open_suggested_tab` so **"Open Memory"** opens the native Settings drawer focused and expanded on Memory instead of launching the web shell.

2. **Native AI Assistant Readiness in Breath Settings (`src/sios/ui/app.py`)**
   - Extracted `_append_ai_settings_section(body)` with an off-thread **"Check readiness"** button using `sios.brain.manager.brain_status()` and `sios.core.local_ai_advisor.assess_local_ai_readiness()` to report plain-English hardware tier, active local model, and whether a more capable local model fits this PC without freezing the UI.
   - Updated `_on_open_suggested_tab` so **"Open AI Models"** opens the native Settings drawer focused on the AI assistant section.

3. **Native Rewind Anything Polish (`src/sios/ui/rewind_view.py`, `src/sios/ui/app.py`)**
   - Sanitized all primary labels, timestamps, scopes, and status messages into plain English (no raw snapshot IDs or technical slugs).
   - Gated **"Rewind to this point"** and **"Undo last rewind"** behind explicit inline confirmation and fail-closed `NativeApprovalVerifier` verification; preview remains strictly read-only.
   - Added cohesive Rewind theme overlays across Default, Dark, Warm (Light/Dark), and High-Contrast modes, with a responsive layout verified at both 1280x800 and 1024x768.
   - Tracked `_rewind_return_view` (`home` / `manual` / `hybrid`) so **"← Back"** returns to the exact view the user came from.

## Verification
- `tests/test_native_memory_rewind_u89.py` (live GTK4 headless tests for Memory Forget / fail-closed Clear all, off-thread AI readiness, native pill routing, and fail-closed Rewind restore + Back navigation).
- Xvfb GTK4 visual proofs verified at 1280x800 and 1024x768.
- Full `scripts/test.sh`, Go USB maker tests, E2E 41/41, protected manifest regeneration, AST/length/import checks.
