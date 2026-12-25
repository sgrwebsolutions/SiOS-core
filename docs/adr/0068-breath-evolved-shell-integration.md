# ADR 0068: Breath Evolved Live Shell Integration & Visual/UX Polish

- **Status:** Accepted
- **Date:** 2026-12-25
- **Extends:** ADR 0016, ADR 0037, ADR 0063–0067

## Context

SiOS has accumulated rich subsystems across self-improvement, Model Scout, Proton Games, Universal Open Anything, Manual Mode Struggle Helper, Ants Hive Blockchain & Privacy Proof, peripherals, backups/Phone QR, family/accessibility, and all 6 signature features. These must be unified inside the live **Breath Evolved** shell with zero dead stubs, preserving the original glossy multi-lobed iridescent glass form, daylight-warm frosted glass bar, proper SVG folder icons in Manual Mode, and weak-PC performance budgets.

## Decision

1. **Live Breath Evolved Shell & Backend Bridge (`src/sios/ui/web_shell.py`, `src/sios/ui/web/index.html`):**
   - Serves the original pre-rendered glossy, multi-lobed, iridescent glass orb assets (`/assets/glass/home.png`, `ready.png`, `work_shell.png`) — no flat shapes, no mascots/ants.
   - Central glass bar localized in EN / FR / RU: **"What do you want to do today?"** / **"Que veux-tu faire aujourd'hui ?"** / **"Что ты хочешь сделать сегодня?"**.
   - Smooth Breath <-> Manual Mode switching (`"I wanna use the pc manually"` / `"Back to Breath"`) with proper SVG folder & desktop icons (`/assets/icons/folder-home.svg`, `folder-generic.svg`, `file-*.svg`, `icon-*.svg`).
   - Wired to live backend endpoints with zero dead stubs: Self-Improvement log & Rollback, Model Scout & Brain tier/upgrade, Proton Games & Readiness, Universal Open Anything, Manual Mode Struggle Helper toast (with Rewind checkpoint), Ants Hive status (strictly OFF by default, opt-in toggle + one-click Verify My Privacy), Peripherals, Encrypted Backup & Phone QR, Family/Guest switch, Accessibility toggles (Large Text, High Contrast, Reduced Motion, Glass-Lite), and all 6 signature features.
2. **Automated Headless-Chrome Visual, Layout & A11y Audit (`tools/breath_shell_audit.py`):**
   - Drives `/opt/google/chrome/chrome` over CDP across `1280x800`, `1920x1080`, and `1024x600` (weak netbook) viewports.
   - Enforces: 0 console errors, 0 uncaught exceptions, 0 failed network requests (caught & fixed `/favicon.ico` 404), 0 horizontal overflow, orb + 12/12 SVG Manual Mode icons loaded, EN/FR/RU prompts, Struggle Helper flow, and ARIA/a11y/keyboard controls.

## Verification
- Headless Chrome audit: `tools/breath_shell_audit.py`
- Unit tests: `tests/test_breath_shell_integration.py`
- Chroot E2E: Scenario AK (`scenario_ak_breath_shell_integration`) in `tools/e2e/harness.py`
