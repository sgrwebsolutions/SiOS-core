# ADR 0052: Week-One Learning ("Like a Pet")

- **Status:** Accepted
- **Date:** 2026-12-25

## Context
SiOS has no versions; it adapts quietly to its owner like a pet so that after one week of ordinary use it anticipates routines, resolves personal phrasing ("the usual", "my thesis stuff"), pre-warms usual tools on capable hardware, and stays invisible and lean on weak PCs—without ever feeling creepy, making destructive autonomous changes, or leaking personal data off the machine.

## Decision
Add a 100% local-only personal adaptation layer (`src/sios/personal/`, stored in `$SIOS_HOME/personal/` and listed in `PrivacyLedger.LOCAL_ONLY_GUARANTEES`):
1. **Day-by-day arc:** Day 1 observes quietly; Days 3–5 offer one-word shortcuts for recurring multi-app/file routines and App Maker mini-apps for repetitive manual tasks (`>= 3x`); Day 7+ surfaces 2–3 personalised one-tap glass bar suggestions with explicit `"Because you usually..."` explanations.
2. **Safety & reversibility:** Hard-blocks destructive patterns from learning or autopilot; every adaptation is logged in a reversible journal; habit confidence decays with a 7-day half-life; two refusals suppress a suggestion; one-tap `Don't learn this`, `sios me forget|pause|reset`, and `What do you know about me?` give full control.
3. **Hardware-aware pre-warm:** Strong PCs (`>= 6 GB RAM`) invisibly pre-warm high-confidence routine apps before typical use; weak PCs (`< 6 GB RAM`) stay strictly lean (`prewarm=[]`).
4. **Integrations:** Goal Engine (EN/FR/RU), Breath evolved GTK4 glass bar card (`--demo-screen me`), Resume (named sessions feed routines), App Maker offers, Self-Improvement candidate export, Privacy Receipt, and `sios me`.

## Verification
- Unit tests: `tests/test_personal.py` (4/4)
- 7-day 3-persona real proof + GTK4 Xvfb: `tests/real/16_week_one_real.sh`
- Tuning bench: `tests/bench/week_one_tuning.json` (8/8)
- Clean-chroot E2E Scenario X (`tools/e2e/harness.py`)
