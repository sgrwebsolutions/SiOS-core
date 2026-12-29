# ADR 0138: Real-Hardware & Dual-Boot Pre-Flight Readiness Engine

- **Date:** 2026-12-28
- **Status:** Accepted

## Context
Core SiOS flows are verified in QEMU virtual machines, clean Debian chroots, and automated unit tests (bare-metal hardware remains untested), but the single biggest step toward everyday reliability on real laptops is giving anyone a calm, plain-English, zero-`sudo` readiness check before they try SiOS as a Linux app, dual-boot alongside Windows, or install it directly.

## Decision
1. **Real-Hardware & Dual-Boot Pre-Flight Engine (`src/sios/core/hardware_preflight.py`)**:
   - Strictly read-only, zero `sudo`, zero `shell=True`, fast (< 100 ms), with an injectable `probes=` seam for deterministic testing of real-laptop edge cases.
   - Evaluates **7 readiness pillars**:
     1. **Architecture & PC Compatibility**: Confirms 64-bit Intel/AMD (`x86_64`) and politely flags ARM / Apple Silicon (`arm64`/`aarch64`) as `not_supported`.
     2. **Firmware & Secure Boot**: Inspects `/sys/firmware/efi` and `/sys/firmware/efi/efivars/SecureBoot-*` with a calm 1-line BIOS/UEFI note if Secure Boot is enabled.
     3. **Windows, BitLocker & Dual-Boot Safety**: Inspects partition layout safely via read-only `lsblk -J` (zero `sudo`, never modifies partitions) to spot Windows NTFS, BitLocker, or LUKS.
     4. **Battery & Power Safety**: Reads `/sys/class/power_supply/*` and advises plugging in a charger if unplugged below 30%.
     5. **Storage Space**: Checks available disk space against clear thresholds for Linux App Mode (~2 GiB), Replace Mode (~16 GiB+), and Alongside Dual-Boot (~32 GiB+).
     6. **Wi-Fi, GPU, Audio & Bluetooth Readiness**: Inspects `/sys/class/net`, `/sys/class/drm`, PCI vendor IDs (`0x8086` Intel, `0x1002` AMD, `0x10de` NVIDIA, `0x14e4` Broadcom, `0x10ec` Realtek), `/proc/asound/cards`, and `/sys/class/bluetooth`, giving calm 1-line advice if NVIDIA or Broadcom is present.
     7. **Performance Tier & Mode Fit**: Summarizes CPU cores and RAM into Weak / Standard / Strong mode with zero hardware shaming.
   - Returns `{ok, verdict, plain_summary, recommended_install_mode, checks, notes, hardware}`.
2. **Surface Wiring (Lazy & Authenticated)**:
   - **CLI (`src/sios/cli.py`)**: Added lazy `sios preflight` / `sios preflight --json` keeping `import sios.cli` median ≤ 45 ms.
   - **Web API (`src/sios/ui/web_shell.py`)**: Added authenticated read-only `GET /api/hardware/preflight` (401/403 when unauthenticated).
   - **Breath UI (`src/sios/ui/web/index.html`, `control_center.js`)**: Added lazy `#cc-hardware-preflight-card` inside Health & Activity (12 Control Center tabs unchanged, 0 eager fetches on load, zero `innerHTML` with API data, fetches only when clicking `Run hardware check`).
   - **NLU, Chat Router, Human Orchestrator & Command Palette**: Wired natural phrases (`"will SiOS work on my laptop"`, `"can I dual boot with Windows"`, `"check my hardware before installing"`, `"is my PC ready for SiOS"`) and indexed `"Check laptop & dual-boot readiness"`.

## Verification
- `tests/test_hardware_preflight.py` covering live host pre-flight, mocked Apple Silicon, Windows + BitLocker + Secure Boot, low battery, tight disk, NVIDIA/Broadcom notes, Weak-PC zero-shaming, `GET /api/hardware/preflight` auth enforcement, `sios preflight --json` + `import sios.cli` ≤ 45 ms, NLU/chat/orchestrator/palette routing, AST/hygiene, protected manifest, and headless Chrome verification.
- Regenerated `src/sios/core/protected_manifest.json` (`verify_protected_core()` `healthy=True`, 0 mismatches/missing).
- Sequential verification: targeted tests, full unit suite (`bash scripts/test.sh`), Go USB Maker (`go test ./...`), and full E2E suite (`bash tools/e2e/run.sh`).
