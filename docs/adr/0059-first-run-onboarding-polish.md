# ADR 0059 — First-Run Onboarding Polish

- **Status:** Accepted
- **Date:** 2026-12-25
- **Extends:** ADR 0033 (First-Boot Experience), ADR 0027 (Old-OS import), ADR 0055 (Weak-PC diet), ADR 0057 (Voice)

## Context
First boot already scanned hardware and asked language, voice, improvement mode, Ants, and optional old-OS import. It did not resume after a power cut, did not auto-detect language, had no voice preview, no Wi-Fi step, no redo command, and finished without the ready chips.

## Decision
1. Keep the existing defaults: Local mode, Ants off, male voice, import not now.
2. Show a brief scan sentence from the existing perf tiers: "Your PC: 8 cores, 16 GB. I'll run in Strong mode."
3. Language is preselected from the locale (EN/FR/RU) and can be changed or skipped.
4. Voice pick offers male M5 and the female blend, each with a short preview, plus text only.
5. Wi-Fi is offered only when the PC is offline and a wireless interface exists. It is skippable.
6. Connection choice is "Local only" vs "Connected". Ants stays a separate opt-in, off by default, with a "How you can verify this" link to the weekly privacy receipt.
7. Old-OS import stays optional and alongside-only, with a size and time estimate when the old files can be measured.
8. The end screen asks "What do you want to do today?" with 3 chips chosen by perf tier, plus a one-line hands-free tip. Wake word stays off until the user enables it.
9. Progress is written atomically to `first_boot_progress.json` after each step and restored on the next start. `sios redo-setup` and the chat phrase "redo setup" restart onboarding.
10. Every step can be skipped with its default, answered by voice, or used with the keyboard (Tab and Escape). Large text is available with `SIOS_LARGE_TEXT=1`. Buttons and titles carry screen-reader labels.
11. Weak-tier screens use the glass_lite class.

## Consequences
- Defaults flow on this box: 0.037 s, process max RSS about 35 MB, well under 90 s.
- The GTK shell under Xvfb measured about 271 MB PSS on home and about 406 MB PSS on the ready screen. That includes software rendering and is above the 140 MB GTK PSS budget in ADR 0055.
