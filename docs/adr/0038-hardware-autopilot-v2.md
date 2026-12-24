# ADR 0038 — Hardware Autopilot v2 (Deep Inventory, Offline-First Fix Recipes, Reboot Watchdog & Proactive Boot/Hot-Plug)

- **Status:** Accepted
- **Date:** 2026-12-24
- **Extends:** ADR 0025 (Hardware Autopilot), ADR 0020 (Goal Engine)

## Context
SiOS's core promise is that a user should never hit a dead end when hardware doesn't work out of the box ("my wifi doesn't work", "fix my sound", "make games run on my GPU"). Stage 7 introduced a Debian firmware/driver scanner (`probe.py` / `planner.py`), but real PCs also need runtime diagnosis (rfkill, NetworkManager, regulatory domain, PipeWire sinks/mute, Vulkan/OpenGL, Secure Boot, hybrid GPUs, VMs), offline-first fixes, proactive boot/hot-plug handling, and a post-boot rollback watchdog so driver updates can never break boot or chat.

## Decision
1. **Deep hardware inventory & diagnosis (`src/sios/hw_autopilot/inventory.py`)**:
   - Inspects PCI/USB IDs and sysfs modaliases, loaded kernel modules (`lsmod`), missing firmware from `dmesg` + `journalctl -k`, `rfkill`, NetworkManager state & saved SSIDs, `iw reg`, PipeWire/ALSA sinks & mute state, GPU vendor/driver/Vulkan/OpenGL, Secure Boot (`mokutil`), and local `/var/cache/apt/archives`.
   - Classifies every `HardwareIssue` by risk (`safe_auto` vs `ask_user`), reboot/boot-critical flags, and plain-language EN/FR/RU explanations.
   - Maps printers, Bluetooth adapters, webcams, and Wi-Fi chips via a generic `MODALIAS_PACKAGE_MAP`.
2. **Structured fix recipes (`src/sios/hw_autopilot/recipes.py`) — `plan -> apply -> verify -> journal undo`**:
   - **Wi-Fi**: `wifi.rfkill_unblock`, `wifi.install_firmware` (Intel/Broadcom/Realtek/Atheros/MediaTek), `wifi.reconnect_known`, `wifi.set_regdom`. Uses local APT cache first when offline, and suggests phone USB tethering when offline and packages are uncached.
   - **Sound**: `sound.unmute`, `sound.select_default_sink` (HDMI/Dummy -> Built-in Speakers or Bluetooth Headphones), `sound.restart_pipewire`, `sound.install_sof_firmware`.
   - **GPU**: `gpu.install_nvidia` (emits honest Secure Boot MOK enrollment guidance when Secure Boot is enabled), `gpu.install_mesa_vulkan` (AMD/Intel), `gpu.configure_hybrid_offload` (PRIME render offload for hybrid laptops), `gpu.vm_honest_note` (never installs proprietary drivers on VMs with no physical GPU).
   - **Peripherals**: `peripheral.modalias_install` for printers, Bluetooth, and webcams.
   - Every applied recipe re-diagnoses to verify success and records a full `sios.journal` undo entry.
3. **Staged driver changes & reboot watchdog (`src/sios/hw_autopilot/watchdog.py`)**:
   - Boot-critical changes enforce `sios.protected.is_core_path` and `check_boot_safety()` (GRUB fallback entry + rollback snapshot), persist `$SIOS_HOME/hw_watchdog/state.json`, and automatically roll back to the previous driver & kernel cmdline if post-boot health verification fails.
4. **Proactive boot/hot-plug & Goal Engine integration (`monitor.py`, `goals/intents.py`, `goals/registry.py`, `cli.py`)**:
   - `ProactiveHardwareAutopilot` runs silently at boot and on udev hot-plug events, auto-applying only `safe_auto` fixes, queuing risky/reboot changes for user approval, and taking 0 actions on healthy machines.
   - Goal Engine routes EN/FR/RU requests (`"fix my sound"`, `"my wifi doesn't work"`, `"make games run on my GPU"`, `"fix my bluetooth"`) to Hardware Autopilot capabilities.
   - `sios drivers` gains `diagnose`, `fix`, and `watchdog` subcommands.

## Consequences
- 15 fixture-based tests cover Intel/Broadcom/Realtek Wi-Fi, rfkill, muted/HDMI/SOF sound, NVIDIA with & without Secure Boot, AMD, Intel iGPU, hybrid laptop, VM no-GPU, udev hot-plug, offline cache + USB tethering, reboot watchdog rollback, healthy zero-action check, and a 12-case EN/FR/RU tuning benchmark.
- Frozen held-out sealed benchmark files remain completely untouched.
