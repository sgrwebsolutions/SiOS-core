# ADR 0173: Real-Hardware Field Kit & Safe-Mode Boot Entry (Upgrade 97)

- **Date:** 2026-12-29
- **Status:** Accepted

## Context
The Upgrade 96 honesty self-audit (`docs/audit/self-audit-u96.md`) established that while SiOS is verified on real runtimes in QEMU/KVM virtual machines, clean Debian 13 chroots, headless Chrome, and local Ollama benches, **bare-metal real hardware** remains unverified. Before the first real USB boot on physical PCs, SiOS needs:
1. A read-only, zero-network diagnostic field kit that runs from the live USB before anything is installed and explains every finding in plain English (green / yellow / red).
2. A privacy-scrubbed report export (Markdown + JSON, mode `0600`) that strips every host identifier before showing the exact preview to the user and saving locally.
3. A safe-mode graphics boot path (`nomodeset` + software rendering + minimal session) that respects the original two-choice boot menu rule and auto-offers safe graphics after two consecutive graphical start failures.

## Decision
1. **Real-Hardware Field Kit (`src/sios/core/field_kit.py`):**
   - Strictly read-only, zero network, zero `sudo`, zero `shell=True`, zero `eval`/`exec`.
   - Uses dependency injection (`FieldKitRoots`) for `/sys`, `/proc`, `/dev`, `/etc`, `/boot`, `dmesg`, environment, and command runner — zero test-mode branches in production code.
   - Evaluates 10 hardware pillars in plain English (`green`, `yellow`, `red`, plus `meaning`):
     1. Firmware (UEFI vs BIOS, Secure Boot state, signed shim/GRUB presence)
     2. CPU, RAM, and chosen local AI tier + expected model (honestly flagging VMs)
     3. GPU vendor, active driver (`nvidia`, `nouveau`, `amdgpu`, `i915`, `xe`, `virtio_gpu`, or software rendering), and Wayland hardware acceleration
     4. Wi-Fi & Ethernet chipset, loaded driver/firmware, and visible Wi-Fi network count (never storing raw SSIDs)
     5. Bluetooth adapter & firmware status
     6. Audio output & microphone presence, plus an optional 3-second in-memory mic level test gated on explicit Yes confirmation
     7. Battery & suspend/sleep support (report-only — never suspends)
     8. Disks, partitions, detected other OSes (Windows NTFS/BitLocker, Linux/LUKS), and alongside/replace room (strictly read-only)
     9. Keyboard, touchpad/pointer, display resolution & scaling
     10. Kernel `dmesg` missing-firmware errors (gracefully skips if restricted without `sudo`)
2. **Privacy-Scrubbed Field Report (`sios field-report`, Welcome UI, Chat):**
   - Strips MAC addresses, UUIDs/GUIDs, IPv4/IPv6 addresses, serial numbers, hostnames, usernames, and Wi-Fi SSIDs.
   - Shows the exact scrubbed Markdown/JSON preview before saving.
   - Saves atomically with mode `0600` to a writable USB partition if mounted, otherwise `~/Documents`. Refuses secret paths via `is_secret_path`. Sends nothing over the network.
   - Wired lazily into `sios field-report` (keeping `import sios.cli` <= 45 ms), chat (`"check this PC"`, `"is my PC ready?"`), authenticated web endpoints (`/api/field-kit/check`, `/api/field-kit/save`, `/api/field-kit/mic-test`), and the Welcome section (0 eager fetches, 12 Control Center tabs unchanged, zero `innerHTML` with API data).
3. **Safe-Mode Boot Entry Design Choice (`src/sios/install/grub.py`, `scripts/build_iso.sh`, `src/sios/core/boot_safety_sentinel.py`, `src/sios/ui/session.py`):**
   - **Chosen mechanism: GRUB `submenu` with `--hotkey=s`.** Top-level boot menu entries remain strictly `"SiOS"` and (in dual-boot) `"Your old OS"`, preserving the original uncluttered boot menu invariant (`parse_menu_entries()` parses top-level entries; `parse_all_menu_entries()` includes submenu entries).
   - Pressing `S` (or entering the Recovery & Safe Graphics submenu) boots `"SiOS (safe graphics)"` with `nomodeset sios.safe_graphics=1`, which forces `WLR_RENDERER=pixman`, `GSK_RENDERER=cairo`, `LIBGL_ALWAYS_SOFTWARE=1`, and `SIOS_MINIMAL_SESSION=1`.
   - **Auto-offer after 2 failures:** `boot_safety_sentinel.py` tracks `session_start_failures` in `boot_safety_sentinel.json` (mode `0600`). After 2 consecutive graphical session start failures, `safe_graphics_recommended` becomes `True`, `is_safe_graphics_requested()` activates safe graphics on next start, and GRUB honors `sios_offer_safe_graphics=1` in `grubenv`. A clean exit resets the counter.

## Verification
- `tests/test_field_kit_u97.py`: fixture `/sys`, `/proc`, and `dmesg` trees covering a weak old laptop, a modern NVIDIA desktop, an AMD laptop with BitLocker, a QEMU/KVM VM, and a missing Wi-Fi firmware case; full identifier scrubbing assertions; read-only disk assertions; confirmation-gated mic test; GRUB safe-graphics + 2-failure sentinel auto-offer; CLI/chat/Web API wiring; Python 3.10 AST & `import sios.cli` <= 45 ms.
- Full unit suite (`scripts/test.sh`), Go USB Maker (`go test ./...`), and E2E suite (`tools/e2e/run.sh`).
- Stage-5 ISO rebuild & QEMU/KVM proof onto `installed-u97.qcow2` with `u97_field_kit_ok` probe and `installed_fieldkit_u97.png` (honestly noted as virtual hardware until run on bare metal).

## ISO & QEMU Proof Results (2026-12-29)
- **ISO:** `sios-0.2.0-stage5-amd64.iso` — `1,186,885,632` bytes (`1,131 MiB`, `< 2 GB`)
- **ISO SHA-256:** `7f03ada9f3aa55b07ec1e37ac426fd8089e439d48b9f7ade0b8c57b3f62b098b`
- **Disk image:** `/workspace/sios-proof/installed-u97.qcow2` (old `installed-u96.qcow2` removed after proof passed)
- **Screenshot:** `/workspace/sios-proof/installed_fieldkit_u97.png` (123,429 bytes, verified internally)
- **Live-session probe (`live_field_kit_ok`):** `true` — field kit ran in live USB session, wrote scrubbed `.md` + `.json` (`0600`) with 0 MAC/UUID regex matches.
- **Installed-guest probe (`u97_field_kit_ok`):** `true` — 10-pillar read-only scan succeeded as non-root user (gracefully handling `0700` `/boot/efi`), wrote scrubbed `.md` + `.json` (`0600`) with 0 MAC/UUID matches, and verified `/boot/grub/grub.cfg` keeps top-level `["SiOS"]` while exposing `"SiOS (safe graphics)"` with `nomodeset sios.safe_graphics=1` and `--hotkey=s`.
- **Honesty note:** QEMU/KVM hardware is virtual (`is_virtual_machine=true`, virtual GPU/NIC, no physical battery/Wi-Fi/microphone). Bare-metal USB boot, real GPU/Wi-Fi/Bluetooth drivers, and physical dual-boot partition resizing still require running `sios field-report` on real PCs.
