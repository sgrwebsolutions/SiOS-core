# ADR 0039: Open Anything Hardened (.exe, .dmg, Odd Formats)

- **Status:** Accepted
- **Date:** 2026-12-25
- **Builds on:** ADR 0024 (Any App From a Double-Click), ADR 0038 (Hardware Autopilot v2)

## Context
SiOS must open virtually any file a user double-clicks or drops in — a Windows `.exe` one day, a macOS `.dmg` the next, or an uncommon format like `.epub`, `.stl`, `.heic`, `.psd`, `.iso`, or an unknown binary blob — without blindly trusting file extensions or exposing the user's home folder and network to untrusted executables or malicious archives.

## Decision
1. **Deep magic-byte & format identification (`src/sios/opener/detect.py`):**
   - Magic bytes (plus optional `libmagic` fallback) always beat extensions; contradictions are flagged as `mislabeled`.
   - Deep PE inspection detects 32/64-bit/ARM64, GUI/console, `.NET` CLR headers, installer families (NSIS, Inno Setup, MSI, InstallShield), and Authenticode Certificate Table presence + publisher CN.
   - Identifies `.lnk`, `.bat`/`.cmd`/`.ps1`/`.vbs`, `.AppImage`, `.flatpakref`, `.deb`, `.rpm`, `.snap`, `.dmg`/`.pkg`/`.app` (including `Info.plist` bundle inspection), `.apk`, `.jar`, `.iso`/`.img`/`.qcow2`, fonts, eBooks, CAD/3D, RAW photos, `.heic`, `.psd`/`.xcf`, `.torrent`, `.ics`/`.vcf`, subtitles, and unknown binary blobs (with safe 128-byte hexdump preview).
2. **Hardening & Safety Gate (`src/sios/opener/security.py`):**
   - Wired into `hardened_open()`, `Opener.open()`, and `double_click_open()`.
   - Refuses zip bombs (ratio > 100x, uncompressed > 2 GB, nesting depth > 3), ZipSlip path-traversal archives (`..`, absolute paths, drive letters, escaping symlinks), polyglots (image/PDF + embedded PE/ZIP/script), mislabeled executables (PE disguised as `.pdf`/`.png`), double-extension tricks (`.pdf.exe`), and obvious dropper heuristics in `.lnk`/`.bat`/`.ps1`/`.vbs`.
   - Untrusted Windows programs run inside `bwrap` (real `$HOME` hidden via tmpfs, only the chosen folder and app Wine prefix bind-mounted; `--unshare-net` for unknown/unsigned publishers unless approved) and `systemd-run --user --scope` cgroups v2 limits (`MemoryMax`, `CPUQuota`).
3. **Program Decision Ladder & Self-Written Recipes (`src/sios/opener/ladder.py`):**
   - Order: **native Linux package / Flatpak** -> **official web app** -> **sandboxed Wine** (per-app prefix, auto `winetricks`, DXVK auto-enabled when Hardware Autopilot detects a Vulkan-capable GPU) -> **Proton for games** -> **Bottles-like isolated prefix** -> **honest VM fallback suggestion**.
   - Crash/timeout detection automatically advances to the next rung with a plain-English explanation.
   - macOS `.dmg`/`.pkg`/`.app` bundles are inspected safely and honestly explained (macOS binaries cannot run natively on Linux) with immediate Linux/web/Windows-via-Wine equivalents.
   - Verified recipes are saved locally and shared via Ants **only if Ants is explicitly opted in**.
   - Manual `open_with()` override, power-user `inspect_wine_prefix()`, and full journal undo (`undo_hardened_open()` removing created prefixes) remain first-class.

## Verification
- Fixture corpus in `tests/test_opener_hardened.py` covering synthetic PE32/PE64/.NET/Authenticode/NSIS/Inno/MSI/InstallShield stubs, `.dmg`/`.app`, mislabeled files, zip bombs, ZipSlip archives, nested archives, polyglots, malicious `.lnk`/`.bat`/`.ps1`, all odd formats, unknown hexdump, full ladder + fallback, Ants opt-in gating, manual override, and undo.
- Tuning-only benchmark goals added in `tests/bench/opener_hardened_tuning.json` (sealed held-out split untouched).
