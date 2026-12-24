# ADR 0033 — Complete First-Boot Experience & QEMU UEFI VM Proof

- **Date:** 2026-12-24
- **Status:** Accepted

## Context

SiOS had individual building blocks for smart NTFS partitioning (ADR 0015), Breath evolved UI (ADR 0016 / 0019), offline voice (ADR 0017 / 0030), Hardware Autopilot (ADR 0025), optional old-OS file import (ADR 0027), and Ants P2P (ADR 0028 / 0031), but the complete first-boot journey — from the one-question installer through the friendly hardware scan and onboarding into the first chat prompt — was not yet unified or proven end to end in a virtual machine.

## Decisions

1. **Installer smart partitioning covers both NTFS and Linux ext4** (`src/sios/install/checks.py`, `planner.py`, `executor.py`):
   - Alongside mode detects and shrinks either Windows NTFS (`ntfsresize --no-action` then `ntfsresize`) or Linux ext4 (`e2fsck -f -p` + `resize2fs -P` safety check then `resize2fs`), shrinking GPT partitions in-place without ever deleting an existing partition.
   - macOS APFS partitions receive clear, honest guidance rather than risky auto-shrinking.
   - Dry-run plans are rendered in plain words (`format_plan_plain_words`), including actionable BitLocker and Windows Fast Startup guidance when blocked.
   - GRUB gets a calm minimal theme (`generate_grub_theme_txt`), `os-prober` + ESP + Linux-root fallback detection, and strictly shows only `"SiOS"` and `"Your old OS"` (alongside) or `"SiOS"` (replace).
   - Installer writes `/etc/sios/install-receipt.json` recording mode and old OS label so First Boot knows automatically whether to offer optional old-OS file import.

2. **Unified First-Boot Experience** (`src/sios/first_boot.py`, `ui/state.py`, `ui/app.py`, `cli.py`):
   - Hardware scan checks CPU, RAM, GPU, storage, audio outputs, microphones, and network interfaces, then selects comfort tier, local AI model, STT plan, TTS voice preset, and Hardware Autopilot driver plan.
   - Presented as a short friendly animated moment on the Breath evolved glass form (no raw technical dump).
   - Single-step onboarding covers: Language (EN/FR/RU) → Voice (Male voice 2 deep / Female voice 3 warm / Text only) → Improvement mode (Local default / Connected) → Ants (honest privacy summary, OFF by default) → Optional old-OS file import (offered once in alongside mode, copy-only, skipped in replace mode) → `"What do you want to do today?"`.
   - Completion persists `first_boot_onboarding_done: true` so subsequent boots go straight to chat.

3. **Real QEMU UEFI Secure Boot VM Proof** (`tests/vm/qemu_first_boot_proof.py`):
   - Proves on throwaway sparse virtual disks inside QEMU UEFI (OVMF):
     - Alongside NTFS (fake Windows with user files + `bootmgfw.efi`) — data SHA-256 preserved, Btrfs subvolumes + `install-clean` snapshot, boot menu strictly `["SiOS", "Your old OS"]`.
     - Alongside ext4 (fake Linux with user files) — real `e2fsck` + `resize2fs` + in-place GPT shrink, data SHA-256 preserved.
     - Replace — refused safely without `confirm_replace=True`; succeeds with confirmation; boot menu strictly `["SiOS"]`.
     - First-Boot CLI inside QEMU for both alongside and replace receipts.
     - Direct UEFI Secure Boot reboot (Microsoft keys, no CD-ROM) from the installed Alongside disk: verifies signed `shimx64.efi` → signed `grubx64.efi` → SiOS `grub.cfg` menu (`"SiOS"` + `"Your old OS"`) → Linux kernel mounting Btrfs `SiOS` rootfs.
   - First-Boot GTK4 glass UI screens verified internally under Xvfb.

## Consequences

- First-boot flow is reproducible in both headless QEMU serial and graphical GTK4 sessions without rebuilding or publishing a new ISO/USB release yet.
- Older Stage 5 live ISO does not bundle `e2fsprogs` (`resize2fs`), so when the VM proof runs against that ISO, real ext4 shrink is verified on a host loop device; future ISO builds should include `e2fsprogs`.
