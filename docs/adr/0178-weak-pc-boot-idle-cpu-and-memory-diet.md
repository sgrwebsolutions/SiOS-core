# ADR 0178: Upgrade 102 — Weak-PC Boot, Idle CPU, and Memory Diet

**Status:** Accepted  
**Date:** 2026-12-30  
**Extends:** ADR 0055, ADR 0174, ADR 0175, ADR 0176, ADR 0177

## Context

SiOS must stay usable on weak PCs and stay responsive on stronger ones. Before this upgrade, a freshly built Stage-5 ISO from `c53b964` was installed and measured in QEMU TCG as a weak PC (2 GB, 2 vCPU) and a mid PC (4 GB, 4 vCPU). The baseline is recorded in `docs/perf/u102-baseline.md`.

The profile showed four concrete costs:

1. The Breath UI burned idle CPU: 39% of one core on the weak VM and 148% of one core on the mid VM.
2. A Python session supervisor stayed resident at about 32 MiB PSS.
3. `ollama.service` started at boot on the 2 GB VM and held about 45 MiB PSS.
4. zram and earlyoom were planned by the diet module but not installed on the ISO.

## Decision

- Lazy-load voice pipeline dependencies and Ants submodules so the desktop does not import them at startup.
- Create the push-to-talk recorder and speech synthesizer on first use.
- Slow non-critical idle polls on the weak tier, without skipping due timers.
- Decimate software glass frame loops and cap software animation at 2 FPS.
- Treat only a DRM render node as hardware GL. A display-only `card0` uses frames.
- Replace the resident Python session supervisor with a one-shot prepare step and a bash supervisor that still restarts the UI and falls back to TTY chat after repeated crashes.
- Install zram (zstd, half of RAM, capped at 4 GiB) and earlyoom. Rename the UI process to `sios-ui` so earlyoom can avoid it.
- Start Ollama at boot only when memory is at least 3 GiB. On smaller machines, the first local-AI backend selection creates a trigger file in a private runtime directory; a systemd path unit then starts the fixed system Ollama service. The model store remains owned by root, and application code does not use sudo.
- Write `/tmp/sios-session-ready` when the Breath window is presented.

Features stay available. They are loaded later on weak hardware.

## Measurements

See `docs/perf/u102-results.md`. VM numbers are not bare metal.

Weak idle CPU fell from 21.66% to 2.45%. Weak session PSS fell from 137.62 MiB to 114.40 MiB. Mid session PSS fell from 249.49 MiB to 128.97 MiB. Mid idle CPU fell from 38.13% to 14.97%.

An intermediate build regressed mid memory and CPU because `card0` was treated as a GPU. That was fixed before the final measurement.

## Consequences

- Weak PCs no longer keep Ollama resident. The first local-AI request pays Ollama startup time.
- Mid software animation is slower (2 FPS) on machines without a render node. Machines with a real render node keep the previous animation rate.
- earlyoom and zram are now present on the installed system.
- Boot-to-desktop improved only slightly. The large wins are idle CPU and memory.

## Invariants kept

Boot, TTY chat fallback, rollback/boot-safety recording, and fail-closed security checks remain. No sudo, `shell=True`, eval, or exec was added to `src`.
