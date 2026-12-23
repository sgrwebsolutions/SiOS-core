# SiOS installer concept

The installer must stay extremely simple.

When the user boots from USB, SiOS:

1. Detects existing operating systems.
2. Asks **one** question:
   - Install SiOS alongside your current OS
   - Replace everything with SiOS only
3. Installs with as little further interaction as possible.
4. After install, the boot menu shows:
   - `SiOS`
   - `Your old OS` (only if dual-boot was chosen)

## What exists today

`installer/dry-run.sh` and `sios installer` implement the planner:

- Read disks with `lsblk`
- Read the current OS from `/etc/os-release`
- Use `os-prober` when it is installed
- Treat NTFS / Windows labels as another OS
- Print the plan, boot menu, and warnings
- Change no disks

```bash
./installer/dry-run.sh --choice dual-boot
./installer/dry-run.sh --choice replace
```

`--real` exists so the future installer has a clear switch. In this
skeleton, real mode still refuses to write disks, even with
`--i-understand-this-will-modify-disks`.

## USB from Windows, macOS, or Linux

A later release will ship one ISO. Users write it with a simple tool:

- Windows: Rufus or the built-in restore flow, documented as “write this
  image to USB”
- macOS: `dd` or a small signed helper
- Linux: `dd` or GNOME Disks / Fedora Media Writer

The live system boots from that USB on any of those machines’ PCs.

## Path to a real ISO

1. **Base:** Debian live-build (or Ubuntu live) with a minimal package
   set: Linux kernel, systemd, GRUB, Python 3, and the SiOS userland.
2. **Live hook:** on boot, start the installer UI (text first, later a
   simple graphical one-question screen).
3. **Detect:** `lsblk`, `os-prober`, EFI variables, and mounted
   filesystems.
4. **Partition:**
   - Dual-boot: keep existing OS partitions; use free space or a safe
     shrink; create SiOS root (and keep the existing EFI partition).
   - Replace: use the chosen disk for SiOS only.
5. **Install:** debootstrap or unpack a squashfs root, install GRUB,
   write `/etc/sios` first-boot marker.
6. **GRUB:** generate a menu with the two friendly labels. Hide
   advanced entries by default.
7. **First boot:** run hardware detection, write the adaptive config,
   start chat.

Example GRUB idea (not installed by the skeleton):

```
menuentry "SiOS" { ... }
menuentry "Your old OS" { ... }   # dual-boot only
```

## Safety rules for the real installer

- Dry-run remains the default in developer tools.
- Real mode requires an explicit flag and a clear confirmation.
- Dual-boot never deletes the other OS.
- Replace is the only path that removes other systems, and only after
  the one question.
- A failed install must leave the previous OS bootable whenever
  dual-boot was chosen.
