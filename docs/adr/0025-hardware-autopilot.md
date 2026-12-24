# ADR 0025 — Hardware Autopilot (Debian Driver/Firmware Detection & Boot-Safe Rollback)

- **Status:** Accepted
- **Date:** 2026-12-24
- **Stage:** 7

## Context
Users shouldn't have to hunt for Debian `non-free-firmware` packages, NVIDIA drivers, Intel SOF audio DSP firmware, IPP Everywhere printer setup, or SANE AirScan scanner packages. At the same time, installing GPU drivers or updating initramfs is the single easiest way to break Linux boot if done carelessly.

## Decision
1. **Multi-source hardware probe (`src/sios/hw_autopilot/probe.py`):**
   - Inspects `lspci -nnk`, `lsusb`, `dmesg` (`Direct firmware load for ... failed`), `lpinfo -v`, `scanimage -L`, and installed `dpkg` packages.
   - Maps gaps to Debian 13 packages: NVIDIA (`nvidia-driver`, `nvidia-vulkan-icd`), AMD (`firmware-amd-graphics`, `mesa-vulkan-drivers`), Intel GPU/Wi-Fi/SOF audio (`firmware-intel-graphics`, `firmware-iwlwifi`, `firmware-sof-signed`), Realtek/Atheros/Broadcom/MediaTek Wi-Fi & Bluetooth (`firmware-realtek`, `firmware-atheros`, `firmware-brcm80211`, `firmware-mediatek`, `bluez`), printers (`cups`, `cups-browsed`, `printer-driver-all`, `foomatic-db`), and scanners (`sane-airscan`, `sane-utils`).
2. **Goal Engine integration + strict boot-safety guard (`src/sios/hw_autopilot/planner.py`):**
   - Emits a standard `GoalPlan` with journaled `apt_repo_component` and `apt_install` steps.
   - **Never break boot:** Any change touching kernel modules, initramfs, or GPU drivers (`touches_boot_critical=True`) requires `check_boot_safety()` to confirm BOTH a verified fallback boot entry AND a snapshot/rollback path. If either is absent, boot-critical steps are refused cleanly rather than risking an unbootable system.
3. **CLI:** `sios drivers scan|plan|apply`.

## Consequences
- Missing drivers and firmware are found and planned automatically through the Goal Engine with full undo, and boot-critical GPU/kernel changes can never run without a rollback safety net.
