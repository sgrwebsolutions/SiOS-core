# ADR 0142 — Stage-5 ISO Rebuild & Real QEMU Install-to-Desktop Proof (Upgrades 59–65)

- **Status:** Accepted
- **Date:** 2026-12-28
- **Commit base built into ISO:** `24c136a` (Audit 5 remediation + Upgrades 59–65)
- **Builds on:** ADR 0099, ADR 0123, ADR 0133, ADR 0134, ADR 0135–0141

## Context

Upgrades 59–65 landed unified Undo-Everything pre-change snapshots, automatic file-change safety nets, `sios undo`, zero-jargon error translation (`human_errors.py`), zero-`sudo` real-hardware and dual-boot pre-flight checks (`sios preflight`), Talk/Hybrid/Manual mode switching (`sios mode`), the universal "Open Anything" concierge (`sios open-any`), and the Breath UI visual & interaction craft pass.

This ADR records a fresh Stage-5 Live ISO build from `24c136a` using the hardened `scripts/build_iso.sh` and a full end-to-end QEMU live-boot → disk install → disk-only reboot proof covering all Audit 4, Audit 5, and Upgrades 59–65 checks inside the installed VM.

## ISO Artifact (Off-Repo Proof Storage)

- **Path:** `/workspace/sios-proof/sios-0.2.0-stage5-amd64.iso` (not committed to git)
- **Size:** `1,170,710,528` bytes (`1,116 MiB`, well under the 2 GiB cap)
- **SHA-256:** `ec762bfd1107f9a0dfebe4b67ab0286b8d47dbf48d6710491dd6f44cd7336762`
- **Build duration:** `94.4 s`
- **Mount cleanup verification:** `grep '/tmp/sios-iso-work' /proc/mounts` returned zero active mounts after exit.

## Real QEMU Proof Results (`tools/e2e/qemu_iso_proof.py`)

Executed against a fresh 50 GiB sparse virtio disk (`/workspace/sios-proof/installed-u66.qcow2`, 2 vCPU, 2048 MiB RAM, KVM enabled) in `221.1 s` with overall verdict `ok: true`.

### Phase 1 — Live ISO Boot, Network, Firewall Auth & Disk Install
- `live_nm_active: true` (`NetworkManager` active with IPv4)
- `live_apt_ok: true` (`sios-priv-helper apt-update` succeeded)
- `live_firewall_unauth_rejected: true` (unauthenticated `kidnet-clear` and `kidnet-apply` rejected with non-zero exit)
- `install_ok: true` (authenticated `install-disk --choice replace --target-disk /dev/vda --real` succeeded)

### Phase 2 — Disk-Only Reboot (No ISO Attached) & Live VM Verification
- `home_ownership_ok: true` (`/home/sios` owned by `sios:sios`, mode `700`)
- `network_manager_active: true`
- `live_marker_removed: true` (`/etc/sios-live-iso` removed)
- `install_disk_refused: true` (`install-disk` refused on installed system)
- `desktop_started: true`
- **Visual proof:** `/workspace/sios-proof/installed_desktop_u66.png` (`116,812` bytes) visually confirmed the Breath GTK4 desktop booted cleanly on its own in Weak mode (`"Your PC: 2 cores, 2 GB. I'll run in Weak mode."` + `"Wi-Fi: Ready"`).
- **Protected core integrity:** `core_healthy: true`, `core_files_checked: 587`, `core_mismatches: 0`, `core_missing: 0`
- **Rewind & core CLI:** `rewind_sources: 22`, `rewind_ok: true`, `chain_ok: true` (`33` capabilities), `apps_ready_ok: true`, `app_plan_vlc_ok: true` (`install_plan`), `checkup_ok: true` (`4` pillars)
- **Audit 5 live security & NLU probes:**
  - `ssrf_localtest_blocked: true` (`http://localtest.me/` blocked)
  - `secret_passwords_blocked: true` (`~/Documents/passwords.txt` blocked)
  - `nlu_slow_laptop_ok: true` (`"why is my laptop so slow lately"` → `live_explainer`)
  - `nlu_deleted_essay_ok: true` (`"I deleted my essay by accident, get it back"` → `file_recovery`)
  - `web_get_status: 200`, `web_get_no_token_leak: true`, `web_get_no_session_cookie: true`
- **Upgrades 59–65 live VM probes:**
  - `undo_ok: true` (`sios undo --json` exits cleanly with valid JSON)
  - `preflight_ok: true` (`sios preflight --json` verdict `ready`, `7` pillars)
  - `mode_status_ok: true` (`sios mode status --json` returned `hybrid`)
  - `open_any_vlc_native_ok: true` (`sios open-any vlc-setup.exe --json` recommended `native` Linux route first)
  - `human_error_ok: true` (`human_errors.translate_error(FileNotFoundError("essay.txt"))` returned `code: file_not_found`, plain-English `"SiOS couldn't find that file or item."`, zero traceback)

## Decision

Keep `tools/e2e/qemu_iso_proof.py` extended with all Upgrades 59–65 probes alongside Audit 4 & Audit 5 probes, and guard this proof record with `tests/test_iso_u66_proof.py`.
