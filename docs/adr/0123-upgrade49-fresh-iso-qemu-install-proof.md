# ADR 0123: Upgrade 49 — Fresh Stage-5 Live ISO Build & Full QEMU Disk-Install Proof

- **Date:** 2026-12-27
- **Status:** Accepted & Verified
- **Base commit baked into ISO:** `787da8a` (Upgrades 1–48)

## Context

Upgrades 25–48 added substantial core, security, UI, and everyday-use subsystems (including the Unified Natural-Language Orchestrator in `human_orchestrator.py`, the 14-subsystem `rewind_hub.py`, the One-Ask App & Game Concierge in `app_concierge.py`, offline productivity tools, and the updated 562-file `protected_manifest.json`). To guarantee that a fresh user installing SiOS from scratch receives the full working system — not just passing host unit tests — we rebuilt the Stage-5 Debian 13 hybrid BIOS/UEFI/Secure-Boot Live ISO and proved the complete live-boot → authenticated disk-install → disk-only reboot → Breath GTK4 desktop pipeline inside QEMU.

## Fresh Stage-5 ISO Artifact

- **Output path (uncommitted, under `/workspace/sios-proof/`):** `/workspace/sios-proof/sios-0.2.0-stage5-amd64.iso`
- **Exact size:** `1,170,587,648` bytes (`1116 MiB`, well under the 2 GiB release asset ceiling)
- **SquashFS (`zstd -12`):** `1044.52 MiB` (`61.58%` of `1737.05 MiB` uncompressed, 20,162 files)
- **SHA-256:** `9a34966554c67a4b82c32ccabc8693b8b7a1e1c239f7e170ef0fae9958dd3532`
- **Pre-bundled offline AI fallback:** `qwen2.5:0.5b` verified against GGUF SHA-256 `74a4da8c9fdbcd15bd1f6d01d621410d31c6fc00986f5eb687824e7b93d7a9db`
- **USB Maker compatibility:** `tools/usb-maker` Go test suite (17/17 tests including SHA-256 parsing, Ed25519 signature verification, raw write/verify, and fuzz seeds) passes cleanly.

## Issues Found & Fixed During Proof

Running `tools/e2e/qemu_iso_proof.py` against the fresh ISO uncovered two real gaps in the automated proof harness that prevented reproducible end-to-end execution:

1. **Default virtual disk size too small:** `tools/e2e/qemu_iso_proof.py` defaulted `--disk-size` to `10G`, causing the real installer's safety floor (`40.5 GiB`) to abort cleanly (`Disk /dev/vda is too small (10.0 GiB). Need at least 40.5 GiB.`). Updated the default to `50G` (sparse `qcow2`, occupying only `~1.8 GiB` on host storage).
2. **Missing serial console kernel cmdline on installed disk:** `tools/e2e/qemu_iso_proof.py` invoked `install-disk` without `--extra-cmdline "console=tty0 console=ttyS0,115200n8"` and without `sync` before QEMU shutdown, so the installed OS booted cleanly on `tty1` without exposing `ttyS0` for headless verification. Added `--extra-cmdline "console=tty0 console=ttyS0,115200n8"`, `sync`, an optional `--disk` flag, desktop-render screenshot polling, and live Upgrade 47–48 feature checks inside the installed OS.

## Full QEMU End-to-End Proof Results

Executed via:
```bash
python3 tools/e2e/qemu_iso_proof.py \
  --iso /workspace/sios-proof/sios-0.2.0-stage5-amd64.iso \
  --disk /workspace/sios-proof/installed-u49.qcow2 \
  --screenshot /workspace/sios-proof/installed_desktop_u49.png \
  --keep-disk
```

### Phase 1–3: Live ISO Boot & Authenticated Disk Install
- **NetworkManager on Live ISO:** `active` (`live_nm_active: true`)
- **Live `sios-priv-helper apt-update`:** `APT_OK` (`live_apt_ok: true`)
- **Authenticated `sios-priv-helper install-disk --choice replace --target-disk /dev/vda --real`:** exited `0` (`install_ok: true`)

### Phase 4: Disk-Only Reboot (No ISO Attached) & Live Installed Verification
- **Home ownership:** `sios:sios 700 /home/sios` (`home_ownership_ok: true`)
- **NetworkManager on installed OS:** `active` (`network_manager_active: true`)
- **Live marker removed:** `/etc/sios-live-iso` absent (`live_marker_removed: true`)
- **Post-install `install-disk` refusal:** non-zero exit code (`install_disk_refused: true`)
- **Breath GTK4 desktop:** `labwc` / `sios ui` running (`desktop_started: true`); screendump `/workspace/sios-proof/installed_desktop_u49.png` (`116,812` bytes) visually verified showing the Breath orb, hardware profile banner (`"Your PC: 2 cores, 2 GB. I'll run in Weak mode."`), `Continue` button, and `Wi-Fi: Ready` badge.
- **`verify_protected_core()` on installed OS:** `healthy: true`, `562` files checked, `0` mismatches, `0` missing files.
- **Upgrade 47–48 live checks on installed OS:**
  - `sios chain --capabilities --json`: `ok: true`, `20` capabilities
  - `sios apps-ready --json`: `ok: true`, `3` ready apps detected
  - `sios app-plan "VLC" --json`: `ok: true`, `display_name: "VLC Media Player"`, `status: "install_plan"`
  - `sios checkup --json`: `ok: true`, `read_only: true`, `4` pillars
  - `sios.core.rewind_hub`: `14` valid rewind sources, `list_rewind_timeline().ok == True`

## Regression Guard

Added `tests/test_iso_packaging_u49.py` to verify that `scripts/build_iso.sh`'s `sios-priv-helper` stays in sync with `sios.security.priv_helper.ALLOWED_OPS`, that `PASSWORD_REQUIRED_OPS` never appear in `NOPASSWD` sudoers lines, and that `tools/e2e/qemu_iso_proof.py` preserves its 50G default, serial cmdline, feature probes, and Python 3.10 AST / 250-line function invariants.
