# ADR 0016 — "Breath evolved" Session UI Stack (labwc + GTK4 + Cairo)

- **Status:** Accepted
- **Date:** 2026-12-24
- **Stage:** 5

## Context
SiOS needs a distinctive, daylight-warm, frosted-glass chat/voice-first shell ("Breath evolved") that:
- looks like nothing from Linux, Windows, or macOS;
- runs smoothly on weak PCs (2–4 GB RAM, no GPU) AND accelerates on strong hardware;
- stays small enough for the live/install ISO to remain well under GitHub's 2 GB limit;
- hides the traditional desktop by default while seamlessly opening Manual Mode and normal Linux apps/terminals on request;
- never breaks the user's ability to talk to SiOS if the UI crashes.

## Alternatives Considered
1. **Electron / Chromium kiosk**: 300–500 MB idle RAM, >250 MB compressed ISO footprint, sluggish on 2–4 GB PCs. Rejected.
2. **cage + WebKitGTK 6.0**: ~200 MB RAM across 3 processes, fragile EGL/DMA-BUF software rendering in GPU-less QEMU, and single-window kiosk `cage` complicates launching normal desktop apps in Manual Mode. Rejected.
3. **labwc (Wayland compositor) + GTK4 + Cairo (Python PyGObject)**:
   - `labwc` is a tiny (~12 MB RSS) Wayland stacking compositor with rock-solid `WLR_RENDERER=pixman` software rendering on GPU-less machines AND hardware acceleration when a GPU is present, plus full window management when the user launches apps or `foot` terminal in Manual Mode.
   - Pure GTK4 + Cairo (`GSK_RENDERER=cairo` fallback on GPU-less PCs, `ngl`/`vulkan` on GPUs) uses ~45–65 MB idle RAM and adds <100 MB compressed to the ISO.
   - Cairo renders the coral→periwinkle glossy pebble light form, filling progress dome, and specular highlights directly, with a hard geometric invariant (`width / height >= 1.55`) enforced in code and tests.
   - Original SiOS SVG icons ship in `src/sios/ui/assets/icons/` (folders carry a shared rounded folder-tab mark; PDF and App/.exe icons have distinct silhouettes).

## Decision
Use **labwc + GTK4 + Cairo** (`src/sios/ui/`) launched by a crash-safe supervisor (`sios-session` / `sios.ui.session`). Animations scale with the SiOS comfort budget (`full` 30 fps → `reduced` 10 fps → `minimal` 0 fps idle). Theme tokens are structured in `THEMES` for a future dark/evening variant. If the UI crashes 3 times within 60 seconds or no display is available, `sios-session` automatically drops to plain TTY `sios chat`.

## Consequences
- Very low idle RAM and CPU, instant boot in QEMU UEFI without a GPU, and full compatibility with normal Linux/Wine apps in Manual Mode.
- Pure-Python state machine (`sios.ui.state`) and pebble geometry (`sios.ui.lightform`) are cleanly unit-tested without needing a live display.
