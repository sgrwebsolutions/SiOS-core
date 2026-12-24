# SiOS Bootable USB Installer & USB Maker

Installing SiOS is designed to be as simple as plugging in a USB stick and answering **one question**.

## The 4-step journey (and where each piece comes from)

SiOS runs **zero custom servers** — every piece comes from a well-known, verifiable public source:

| Step | What happens | Where it comes from | Integrity check |
| --- | --- | --- | --- |
| **1. Make the USB** | Download **SiOS USB Maker** (Windows, macOS, or Linux), plug in a USB stick, pick it, click **Make SiOS USB**. | **GitHub Releases** (both the USB Maker app and the ~792 MB SiOS ISO) | Verified against the release's `.sha256` file before writing, plus full read-back SHA-256 verification after writing to USB. |
| **2. Boot & Install** | Restart from the USB stick. Answer **one question**: *Install alongside your current OS* or *Replace everything with SiOS only*. | **The USB stick itself** (works 100% offline — includes Debian 13 base, SiOS, and a tiny offline AI fallback `qwen2.5:0.5b`). | Signed Debian `shimx64.efi` + `grubx64.efi` for UEFI Secure Boot; Legacy BIOS El Torito/isohybrid for older PCs. |
| **3. First Start** | SiOS checks your CPU, RAM, GPU, and storage, and picks the right AI model for your hardware. | **Hugging Face** (official open-weight GGUF models, e.g. Qwen 2.5 1.5B / 3B / 7B). Offline? Keeps working with the bundled `qwen2.5:0.5b` and upgrades later. | Pinned SHA-256 manifest in `src/sios/models_manifest.json` — a tampered model is rejected. |
| **4. Everyday Use** | Install apps, run Windows `.exe` files, update SiOS, or share/receive recipes. | **Debian / Flathub** (apps & Wine on demand), **GitHub** (SiOS updates in connected mode), **Ants mirrors** (optional recipes, off by default). | Debian package signatures, git/mirror hash-chain verification, and sandboxed scoreboard gates. |

## SiOS USB Maker (`tools/usb-maker/`)

SiOS USB Maker is a single, zero-dependency app built in Go for Windows, macOS, and Linux:

- **Only shows removable USB drives** — your internal SSD/HDD is never listed and the writer refuses any non-USB device.
- **One click in a local web UI** (or scriptable CLI with `--list` / `--write`).
- **Automatic download & SHA-256 verification** from GitHub Releases (supports a token while the repo is private, or a local `.iso` file).
- **One system permission prompt** when writing raw sectors (Windows UAC, macOS Touch ID / password, Linux `pkexec` / `sudo`).
- **Full read-back verification**: after `fsync`, reads the written bytes back from the USB stick and confirms the SHA-256 matches before saying *"Done! Plug it into any PC and restart."*

### Building the cross-platform binaries

```bash
cd tools/usb-maker
./build.sh /workspace/sios-iso/usb-maker
```

Produces single binaries for `linux/amd64`, `linux/arm64`, `windows/amd64`, `darwin/amd64` (Intel Mac), and `darwin/arm64` (Apple Silicon Mac).

## Smart "Alongside" Partitioning & Safety Checks

When you choose **Install alongside your current OS**, SiOS handles disk repartitioning automatically on the spot — no third-party partition tool needed:

1. **Pre-checks before touching a single byte:**
   - **Disk space**: ensures enough room for SiOS and leaves comfortable free space for your existing OS.
   - **SMART disk health**: warns/stops on failing disks.
   - **AC power check**: warns if on low battery.
   - **Windows BitLocker**: detects BitLocker headers and stops unless you confirm you have your recovery key.
   - **Windows Fast Startup / Hibernation**: detects dirty/hibernated NTFS (`hiberfil.sys`) and stops with clear instructions to do a full Windows shutdown first.
2. **Only shrink, never delete:**
   - Runs `ntfsresize --no-action` (dry run) first. If anything looks wrong, aborts with zero disk changes.
   - Shrinks the NTFS filesystem, then shrinks the GPT partition entry **in place** (`sfdisk --no-act` + `sfdisk -N`, or `parted ---pretend-input-tty` without `-s`), preserving the partition's start sector and GPT unique GUID.
3. **Reuses your existing EFI System Partition (ESP):**
   - Keeps `/EFI/Microsoft/Boot/bootmgfw.efi` untouched.
   - Installs Debian's Microsoft-signed `shimx64.efi` + `grubx64.efi` so **Secure Boot stays enabled**.
4. **Simple 2-entry boot menu:**
   - After installation, the boot menu shows **only**:
     - `SiOS`
     - `Your old OS`
5. **Btrfs snapshots for instant rollback:**
   - SiOS installs onto Btrfs with `@`, `@home`, and `@snapshots` subvolumes and immediately creates an `install-clean` snapshot. Any broken update or self-improvement can roll back in seconds (`sios snapshots rollback`).

## Building the SiOS ISO

```bash
sudo ./scripts/build_iso.sh
```

Produces `/workspace/sios-iso/sios-0.1.0-amd64.iso` (~792 MB, well under GitHub's 2 GB release asset cap) plus `.sha256`.

## Hardware compatibility & honest limits

- **Works on:** x86_64 PCs (UEFI Secure Boot, standard UEFI, and Legacy BIOS) and older Intel Macs.
- **Apple Silicon (M-series Macs):** SiOS USB Maker runs natively on M-series Macs so you can create a USB stick for another PC, but M-series Macs cannot natively boot standard Linux x86_64 USB sticks. A VM option for M-series Macs is planned later.
- **OS "unknown developer" warnings:** Windows SmartScreen and macOS Gatekeeper will show a first-open warning until Apple Developer / Windows Authenticode code-signing certificates are purchased for public release.
- **Testing scope:** Linux ISO build, UEFI Secure Boot boot, Legacy BIOS boot, offline AI chat, `replace` + Btrfs rollback, safety aborts (low space, Fast Startup, BitLocker), `alongside` install with Windows file & `bootmgfw.efi` SHA-256 verification, and Linux USB Maker loop-device write + QEMU USB boot were all tested end-to-end. Windows and macOS USB Maker binaries were cross-compiled and syntax/type-checked, but not yet run on physical Windows or macOS hardware.

## First-Boot Experience & VM Proof (ADR 0033)

- **Smart Alongside Partitioning:** shrinks Windows **NTFS** (`ntfsresize --no-action` dry-run first) or Linux **ext4** (`e2fsck` + `resize2fs -P` safety check) in place without deleting existing partitions, and shows a plain-English dry-run plan before writing anything.
- **Boot Menu:** minimal SiOS GRUB theme with strictly **`SiOS`** and **`Your old OS`** (or **`SiOS`** only in Replace mode), booted via signed Debian `shimx64.efi` + `grubx64.efi` for UEFI Secure Boot.
- **First Boot:** friendly glass-form hardware scan (CPU, RAM, GPU, storage, sound, mic, network, comfort tier, AI model, STT/TTS, Hardware Autopilot) followed by Language → Voice (Male voice 2 / Female voice 3 / Text only) → Local vs Connected → Ants (honest opt-in, OFF by default) → Optional one-time old-OS file import → **"What do you want to do today?"**.
- **VM Proof:** `python3 tests/vm/qemu_first_boot_proof.py` proves alongside (NTFS + ext4), replace, first-boot onboarding, and direct UEFI Secure Boot reboot on throwaway virtual disks (cleaned up automatically).
