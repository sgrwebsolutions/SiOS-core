# ADR 0045: Real-World Proof Sweep & CI-Safe `tests/real/` Harness

- **Status:** Accepted
- **Date:** 2026-12-25

## Context

Unit tests with simulated executors and mocked audio/network/UI backends achieved high pass rates while still hiding integration defects that only surface against live OS primitives (PulseAudio, real UDP/netns sockets, Xvfb/GTK4, `ntfsresize`, Ollama). The Wine proof (ADR 0044) already uncovered 6 real sandbox bugs; we extended the same discipline across all 9 major SiOS subsystems.

## Decision

1. Add one self-contained, executable real-world proof script per major subsystem under `tests/real/01_voice_real.sh` through `tests/real/09_first_boot_ntfs_real.sh`.
2. Every script under `tests/real/` implements explicit **skip-if-missing** guards (exiting `0` with `SKIP:` when host-only prerequisites such as PulseAudio, Xvfb, Ollama, `supertuxkart`, or `ntfsresize` are absent) so CI remains green while full-box runs execute every real path without mocks.
3. Every real bug uncovered during the sweep is fixed directly in `src/sios/` and locked down with a permanent unit regression test in `tests/test_real_proof_regressions.py`.
4. Real measurements, timings, and honest hardware limitations are recorded in `docs/REAL_WORLD_PROOFS.md`.

## Consequences

- 12 real bugs were caught and fixed: Voice STT, Games hardware-fit, Opener GPU probing, Hardware Autopilot PulseAudio execution, X11 focused-window detection, Helper GoalEngine delegation, an accidental truncation of `opener/ladder.py` in commit 38b14e7, AT-SPI labels never read without pyatspi, "make text bigger" not mapped to display scaling, `sios undo` unable to undo quick settings, display scale not applied to the shell, and failed clicks not observed in the real shell.
- Area 8 drives the real GTK4 SiOS shell with xdotool and reads the real AT-SPI tree.
- Area 9 runs the SiOS alongside installer on a real NTFS disk image on the host (smart shrink, file integrity) and the full QEMU UEFI first-boot proof. The host kernel lacks btrfs/vfat, so the host install stops after the shrink; the full install and GRUB menu are proven in QEMU.
- All 9 major subsystems now have reproducible, zero-mock real-world proofs runnable with a single shell command per area.
