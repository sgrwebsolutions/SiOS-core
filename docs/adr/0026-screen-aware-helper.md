# ADR 0026 — Screen-Aware "Need a hand?" Helper (Wayland wlr-foreign-toplevel, X11, AT-SPI)

- **Status:** Accepted
- **Date:** 2026-12-24
- **Stage:** 7

## Context
ADR 0018 built the local struggle detector and anti-annoyance suppression rules, but it relied on explicit events rather than seeing which app or error dialog the user is currently looking at.

## Decision
1. **Screen observer (`src/sios/helper/screen.py`):**
   - Reads focused window `app_id` and `title` under labwc/Wayland via `wlr-foreign-toplevel` (`lswt` / `wlrctl`), with an X11 fallback (`xdotool` / `xprop`).
   - Optionally reads short visible dialog/label text from the focused window via AT-SPI (`pyatspi`) when available, skipping password roles.
2. **Strict privacy invariants:**
   - Everything stays 100% local in a short in-memory rolling window (max 20 snapshots, 120 s expiry). Nothing is ever written to disk or sent over the network.
   - Sensitive titles/labels (passwords, 2FA, banking, incognito) are immediately redacted.
   - Instant off switch (`ScreenObserver.set_enabled(False)` clears the in-memory window immediately).
   - Preserves ADR 0018 suppression during fullscreen, games, and calls.
3. **Intent inference & calm UX:**
   - Matches concrete struggles (Wine/DLL errors, muted/broken audio settings, missing printers, unopenable `.dmg`/`.AppImage`/`.apk`, terminal command errors, settings wandering) and produces `"Need a hand?"` -> `"<intent>, is this what you wanted to do?"` with a concrete, undoable Goal Engine plan.

## Consequences
- When the user gets stuck in Manual Mode, SiOS accurately guesses what they were trying to accomplish and offers a one-click reversible plan, while keeping screen context ephemeral, private, and completely optional.
