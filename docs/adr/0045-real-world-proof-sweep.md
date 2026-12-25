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

- 6 real integration bugs across Voice STT, Games hardware-fit, Opener GPU probing, Hardware Autopilot PulseAudio execution, X11 focused-window detection, and Helper GoalEngine delegation were caught and fixed.
- All 9 major subsystems now have reproducible, zero-mock real-world proofs runnable with a single shell command per area.
