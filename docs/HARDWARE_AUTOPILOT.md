# SiOS Hardware Autopilot

SiOS detects and repairs hardware issues automatically — silently fixing safe runtime problems at boot or hot-plug, and asking with plain-language explanations before installing proprietary drivers, kernel modules, or anything that needs a reboot.

## What It Diagnoses
- **PCI / USB / sysfs modaliases** & loaded kernel modules (`lspci -nnk`, `lsusb`, `lsmod`, `/sys/bus/*/devices/*/modalias`)
- **Missing firmware** from `dmesg` and `journalctl -k`
- **Wi-Fi**: `rfkill` soft/hard blocks, NetworkManager state & saved SSIDs, regulatory domain (`iw reg`), Intel / Broadcom / Realtek / Atheros / MediaTek firmware
- **Sound**: PipeWire service health, muted sinks, unintended HDMI or Dummy Output default sinks, Intel SOF firmware
- **GPU**: NVIDIA (`nouveau` → `nvidia-driver` + honest Secure Boot MOK enrollment guidance), AMD & Intel (Mesa/Vulkan), hybrid laptops (PRIME render offload), and honest VM no-GPU handling
- **Peripherals**: Generic modalias → package mapping for printers, Bluetooth, webcams, and scanners

## Safety & Offline-First
- **Offline cache first**: Installs from `/var/cache/apt/archives` when disconnected; if uncached, suggests plugging in a phone with USB tethering so SiOS can fetch the driver automatically.
- **Never breaks boot or chat**: Boot-critical driver changes require a verified GRUB fallback entry + snapshot, cannot touch protected core paths, and arm a reboot watchdog (`$SIOS_HOME/hw_watchdog/state.json`) that rolls back automatically if the next boot degrades.
- **Undoable**: Every fix records an undo entry in `sios.journal`.

## Chat & CLI
- Chat (EN/FR/RU): *"fix my sound"*, *"my wifi doesn't work"*, *"make games run on my GPU"*, *"fix my bluetooth"* (plus French & Russian equivalents).
- CLI: `sios drivers diagnose`, `sios drivers scan`, `sios drivers plan`, `sios drivers fix`, `sios drivers watchdog`.
