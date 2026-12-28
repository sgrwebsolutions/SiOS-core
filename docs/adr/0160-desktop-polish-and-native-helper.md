# ADR 0160 — Breath Desktop Polish, Cohesive Hybrid Mode & Native Manual Mode Helper (Upgrade 84)

- **Status:** Accepted
- **Date:** 2026-12-28

## Context
SiOS already had a native GTK4 Breath desktop (`src/sios/ui/app.py`) and local struggle-detection/planning modules (`src/sios/helper/`), but several craft and wiring gaps remained:
1. The Manual Mode Helper only observed pointer presses in Manual mode (not Hybrid mode), did not check quiet hours or `is_secret_path()`, did not offer a snooze control ('Don\'t ask for a while'), and executed plans without passing `NativeConfirmBridge` confirmation or preserving the user's current mode with an undo option.
2. Hybrid mode was only a plain text strip below the Breath prompt bar rather than a cohesive desktop workspace with folder tiles, pinned/recent apps, and dock.
3. Mode switching lacked a consistent segmented `Talk | Hybrid | Manual` pill in the top header across modes, Manual mode's top bar was tight at 1024x768, subfolders inside folders used generic file icons instead of folder icons, and dark/warm/high-contrast CSS overlays missed several Talk/Hybrid/Manual surface classes.

## Decision
1. **Native Manual Mode Helper Safety & Flow (`src/sios/helper/detector.py`, `flow.py`, `planner.py`, `src/sios/ui/app.py`):**
   - Suppress secret paths via `is_secret_path()` in both `StruggleDetector.observe()` (without logging) and `HelpFlowSession.execute_selected()`.
   - Add `quiet_hours` to `SuppressionContext` and `snooze(duration_s)` to `StruggleDetector`.
   - Forward `NativeConfirmBridge.confirm` into `HelpFlowSession.execute_selected()` for both `open_anything` and Goal Engine execution so executable/package/privileged/destructive actions always fail closed when denied or no UI is available.
   - Wire struggle signals across both Manual and Hybrid modes: failed file opens, repeated unopened executable/archive clicks, rapid back-and-forth folder navigation, empty/help manual searches, and unresponsive clicks.
   - Present a calm frosted-glass helper nudge card anchored bottom-right with zero overlap against the clock, dock, or folder grid:
     - Step 1: "Do you want some help?" (`Yes` / `Not now` / `Don't ask for a while`)
     - Step 2: "<Plain-English proposed action> — is this what you wanted to do?" (`Yes, do it` / `No, something else` / `Don't ask for this`)
     - Step 3: Off-main-thread execution with scoped confirmation, mode preservation, and one-click `Undo`.
2. **Breath Desktop Craft Across Talk, Hybrid & Manual Modes (`src/sios/ui/app.py`, `src/sios/ui/icons.py`):**
   - Add a consistent segmented frosted-glass `Talk | Hybrid | Manual` mode pill in the top header of Home and Manual screens.
   - Build a cohesive Hybrid workspace panel combining quick folder tiles (proper SVG folder icons), pinned/recent app tiles, and the frosted-glass dock beneath the Breath prompt bar.
   - Compact Manual mode's top bar for crisp 1024x768 rendering, use `folder_icon_path()` for subdirectories and navigate into them cleanly, ellipsize long filenames with full tooltips, and complete Dark/Warm/High-Contrast CSS coverage across all three modes.
3. **Stage-5 ISO & Live QEMU Proof (`tools/e2e/qemu_iso_proof.py`):**
   - Rebuild the Stage-5 ISO and extend live VM probes to verify Upgrades 82-84 (opener zip-slip/secret-path/URL safety, adaptive memory remember/forget + hardware LLM profile, and Manual Mode Helper nudge/cooldown/quiet-hours/secret-path flow).

## Consequences
- Users in Manual and Hybrid modes get calm, privacy-respecting, non-nagging help that never auto-executes and always fails closed on risky actions.
- Talk, Hybrid, and Manual modes share consistent visual craft across 1280x800 and 1024x768 viewports and across Light, Dark, Warm, and High-Contrast themes.
