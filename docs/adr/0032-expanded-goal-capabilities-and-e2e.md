# ADR 0032: Expanded Goal Engine Capabilities & 12-Scenario Clean-Chroot E2E Proof

- **Status:** Accepted
- **Date:** 2026-12-24
- **Extends:** ADR 0020 (Goal Engine), ADR 0023 (Real Goal Executor & E2E)

## Context

To prove SiOS's core promise — "state a goal, resolve missing capabilities,
install what's needed, finish the job, never hit a dead end" — across everyday
file and media tasks, we expanded both the built-in Goal Engine capabilities
and the clean Debian 13 (trixie) chroot E2E harness.

## Decision

Added five new end-to-end capabilities and corresponding clean-chroot E2E
scenarios (Scenarios H–L in `tools/e2e/harness.py`):
- **Scenario H (`.docx` document):** resolves `docx_viewer` (`docx2txt`),
  installs on demand, opens and verifies document text.
- **Scenario I (video -> MP4):** resolves `video_converter` (`ffmpeg`), installs
  on demand, transcodes video to MP4, and verifies stream integrity with `ffprobe`.
- **Scenario J (`.7z` / `.rar` archive):** resolves `archive_extractor` (`7zip`),
  installs on demand, unpacks archive, and verifies extracted file bytes.
- **Scenario K (PDF viewing):** resolves `pdf_viewer` (`poppler-utils`), installs
  on demand, inspects pages/text, and verifies content.
- **Scenario L (impossible goal):** e.g. running macOS-only Final Cut Pro
  natively on Linux — never crashes or returns a bare error; returns a calm
  plain-language explanation plus concrete Linux alternatives (Kdenlive,
  DaVinci Resolve).

## Consequences

- Clean Debian 13 chroot E2E suite now proves **12/12** real scenarios in ~47s.
- All new capabilities work in both `RealGoalSystem` and `SimulatedGoalSystem`.
