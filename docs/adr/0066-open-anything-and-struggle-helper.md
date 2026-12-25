# ADR 0066: Universal "Open Anything" (.dmg / Packages / Magic Bytes) & Screen-Aware Manual Mode Struggle Helper

- **Status:** Accepted
- **Date:** 2026-12-25
- **Extends:** ADR 0013, ADR 0039, ADR 0044, ADR 0065

## Context

Users switching to SiOS from macOS or Windows bring `.dmg` and `.pkg` installers, Windows `.exe`/`.msi` apps and games, Linux `.AppImage`/`.deb`/`.rpm`/`.flatpakref` packages, archives, and exotic or misnamed files. Showing a raw error dialog breaks the core SiOS promise. Likewise, when a user chooses Manual Mode and visibly struggles (repeated failed launches, error dialogs, settings wandering, or stalled commands), SiOS should gently offer 100% local assistance without nagging or leaking screen data.

## Decision

### 1. Universal "Open Anything" (`src/sios/opener/universal.py` + `src/sios/opener/ladder.py`)
- **macOS `.dmg`, `.pkg`, `.app`:** Real archive inspection via `7z l -slt` (skipping the archive header before `----------`) and selective `Contents/Info.plist` extraction inside a `0700` sandboxed tempdir, parsed with `plistlib` (XML & binary) with strict path-traversal rejection. Resolved in priority order: **(a) Native Linux equivalent** -> **(b) Web app / PWA fallback** -> **(c) Darling compatibility layer** (when installed) -> **(d) Clear guided fallback** with zero raw error dialogs.
- **Windows `.exe` / `.msi`:** Games route via Proton (ADR 0065); desktop apps route via isolated Wine prefixes with automatic `winetricks` recipes, sandboxed with `bwrap`, seccomp, and cgroups v2.
- **Linux packages & portables:** `.AppImage` supports FUSE-free `--appimage-extract-and-run` + `APPIMAGE_EXTRACT_AND_RUN=1` fallback; `.deb` inspected via `dpkg-deb`; `.rpm` inspected/extracted safely without touching system RPM DB; `.flatpakref` parsed via INI config.
- **Archives, Magic Bytes & Unknown Files:** Zip/tar archives enforce path-traversal and zip-bomb (entry count, uncompressed size, compression ratio) caps before extraction. Magic-byte detection flags extension mismatches (e.g. a PDF renamed `.xyz`). Unknown formats invoke `SelfImprovementLoop` (`propose_and_learn_recipe`) to synthesize and sandbox-test a safe Python viewer recipe, while `open_with(...)` manual override remains available.

### 2. Screen-Aware Manual Mode Struggle Helper (`src/sios/helper/` + `src/sios/privacy/receipt.py`)
- **Two-step gentle UX (EN / FR / RU):** On struggle detection, gently asks **"Do you want some help?"** / **"Tu veux un coup de main ?"** / **"Нужна помощь?"**. On yes, reads local window/a11y context (100% local, in-memory only, sensitive password/private text scrubbed), infers intent, and asks **"<X> — is this what you wanted to do?"**. On yes, executes the fix with an automatic **Rewind** checkpoint (`RewindStore.create_snapshot`) and increments a local-only integer assist counter (`$SIOS_HOME/helper/stats.json`, zero screen data stored).
- **Anti-annoyance & Privacy Boundaries:** Exponential dismiss backoff, per-task mute, and automatic suppression for fullscreen, games, active calls, typing, Do Not Disturb, **Privacy Mode** (`privacy_mode`), and **Family private boundaries** (`family_private_boundary`).
- **Weekly Privacy Receipt:** `build_weekly_receipt()` includes a signed `struggle_helper` section reporting `local_assists_count`, `screen_data_left_pc: false`, `in_memory_only: true`, `sensitive_windows_redacted: true`, and `cloud_egress_bytes: 0`.

## Verification
- Real E2E proof: `tools/open_anything_helper_e2e_proof.py`
- Unit tests: `tests/test_open_anything_and_helper.py`
- Chroot E2E: Scenario AI (`scenario_ai_open_anything_and_helper`) in `tools/e2e/harness.py`
