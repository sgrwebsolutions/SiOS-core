# ADR 0015: Bootable USB installer, smart partitioning, and SiOS USB Maker

- **Status:** Accepted and implemented
- **Date:** 2026-12-24

## Context

Users need to install SiOS on any x86_64 PC (weak or strong, UEFI Secure Boot or Legacy BIOS) without learning Rufus, Etcher, partition tables, or BIOS settings. On boot, SiOS must ask only one question (*Install alongside your current OS* or *Replace everything with SiOS only*), protect an existing Windows installation, keep the ISO under GitHub's 2 GB release asset limit, and run zero custom hosting infrastructure.

## Decisions

1. **Hybrid Debian 13 minbase ISO (~792 MB) with bundled tiny offline AI:**
   - Built via `debootstrap --variant=minbase` + `live-boot` + `squashfs` (zstd) + Ollama CPU/Vulkan runtime + pre-imported `qwen2.5:0.5b` (~400 MB) so SiOS can talk offline immediately.
   - Full hardware-matched AI models (`qwen2.5:1.5b`, `3b`, `7b`) are fetched on first boot from Hugging Face using a pinned SHA-256 manifest (`src/sios/models_manifest.json`).
   - Hybrid boot: Debian signed `shimx64.efi` + `gcdx64.efi.signed` for UEFI Secure Boot, plus `grub-mkimage -O i386-pc-eltorito` (with `SIOS_LIVE` label-search early config and without double-prepending `cdboot.img`) for Legacy BIOS CD-ROM and USB isohybrid boot.

2. **Smart in-place partitioning & Btrfs snapshot root:**
   - Pre-checks run before any write: disk space, SMART health, AC power, BitLocker header detection, and NTFS Fast Startup/hibernation detection.
   - In `alongside` mode: `ntfsresize --no-action` dry-run first, then real NTFS shrink, then **in-place** GPT partition shrink via `sfdisk --no-act` + `sfdisk -N` (or `parted ---pretend-input-tty` without `-s` + `Yes` on stdin), preserving the partition's start sector and GPT unique GUID and never deleting any existing partition.
   - Reuses the existing ESP, preserves `EFI/Microsoft/Boot/bootmgfw.efi`, generates a clean 2-entry GRUB menu (`"SiOS"` and `"Your old OS"`), and installs SiOS on Btrfs (`@`, `@home`, `@snapshots`) with an initial `install-clean` snapshot.

3. **SiOS USB Maker as a pure-Go single binary (local web UI + CLI):**
   - Instead of forking C++/Qt Raspberry Pi Imager (heavy cross-platform C++ buildchains and GUI packaging) or Electron (100+ MB bundle), we built `tools/usb-maker/` in pure Go (zero external dependencies, ~7 MB static binaries).
   - Cross-compiles cleanly from Linux to `linux/amd64`, `linux/arm64`, `windows/amd64`, `darwin/amd64`, and `darwin/arm64`.
   - Strictly enumerates only removable USB drives (`lsblk` USB+removable, `diskutil list external physical`, PowerShell `Get-Disk | Where BusType -eq USB`), downloads ISO + `.sha256` from GitHub Releases (or uses a local ISO), verifies SHA-256 before writing, requests one OS elevation prompt (`pkexec`/`sudo`, `osascript`, UAC `RunAs`), raw-writes + `fsync`s, and verifies the full read-back SHA-256.

## Consequences

- **Zero servers required:** GitHub Releases hosts the USB Maker and ISO (< 2 GB), Hugging Face hosts pinned AI models, Debian/Flathub host apps.
- **M-series Macs** can run the USB Maker to build a stick for another PC, but cannot natively boot x86_64 Linux USBs (VM option deferred).
- **Code signing** for Windows SmartScreen and macOS Gatekeeper is deferred until public release; unsigned test binaries work with one-time user override.
