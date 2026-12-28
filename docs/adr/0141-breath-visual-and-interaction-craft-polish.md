# ADR 0141: Breath Visual & Interaction Craft Pass

- **Date:** 2026-12-28
- **Status:** Accepted
- **Upgrade:** 65

## Context

With core safety, undo-everything, natural-language understanding, zero-jargon errors, hardware pre-flight, Talk/Hybrid/Manual switching, and Open Anything in place, the highest-leverage improvement for everyday non-technical users is pure visual and interaction craft on the central Breath surface — zero new utility bloat, faster keyboard-first ergonomics, calmer accessibility defaults, and zero-overflow responsiveness on both modern (`1280×800`) and older weak (`1024×768`) laptops.

## Decision

1. **One-Tap 3-Starter Chips (`#breath-starter-chips` in `src/sios/ui/web/index.html`):**
   - Placed directly beneath the central `"What do you want to do today?"` glass bar as purely static HTML/CSS (0 eager fetches on initial page load):
     1. `"Get a deleted file back"` -> prefills & submits `"I deleted a file by accident, help me get it back"`
     2. `"Why is my PC slow?"` -> prefills & submits `"Why is my laptop so slow lately?"`
     3. `"Open an app or .exe/.dmg"` -> prefills & submits `"How do I open a Windows .exe or app?"`
   - Preserves the original glossy, multi-lobed iridescent Breath glass orb (`/assets/glass/home.png`) untouched.
2. **Keyboard-First Fluid Shortcuts (`src/sios/ui/web/control_center.js`):**
   - Guarded by `isEditableTarget()` so typing inside `<input>`, `<textarea>`, `<select>`, or `[contenteditable]` is never hijacked:
     - `/` immediately focuses the central Breath ask input (or Hybrid floating bar when in Hybrid mode).
     - `Ctrl+K` / `⌘K` toggles the Ask Anything Command Palette (existing behavior preserved).
     - `Ctrl+Z` / `⌘Z` (outside text inputs) opens the **"Undo last change"** preview modal cleanly.
     - `Esc` closes any open confirm dialog, Undo modal, Command Palette, or Control Center drawer in priority order and restores focus smoothly.
3. **Accessible Contrast, Motion & Weak-PC Smoothness (`index.html`, `control_center.css`, `control_center.js`):**
   - Crisp WCAG AA `:focus-visible` outlines across buttons, starter chips, pills, tabs, and inputs.
   - Added `@media (prefers-reduced-motion: reduce)` and unified `weak_pc_still` / `reduced-motion` / `sios-reduced-motion` comfort classes to disable decorative animations and heavy blur for zero-jank performance on 2-core / 2 GB laptops.
   - Added responsive `@media (max-width: 1120px)` polish guaranteeing zero horizontal overflow (`scrollWidth <= innerWidth`) at both `1280×800` and `1024×768`.
4. **Headless Chrome Verification (`tests/test_breath_craft_polish.py`):**
   - Authenticated via Audit 5 `BreathShellServer.launch_url()`, verified at both `1280×800` and `1024×768` with zero console/page errors, zero horizontal overflow, zero eager Control Center fetches, 12 tabs unchanged, starter chip click flow, and `/` + `Ctrl+K` + `Ctrl+Z` + `Esc` keyboard flows.

## Consequences

- First-time users immediately see three plain-English actions right below the central bar without extra visual clutter, keyboard users can navigate Breath effortlessly without a mouse, and weak laptops stay completely smooth and overflow-free.
