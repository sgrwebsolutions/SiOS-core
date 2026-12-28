# ADR 0146 — Stage-5 ISO Rebuild & Real QEMU Install-to-Desktop Proof (Upgrades 67–69)

- **Status:** Accepted
- **Date:** 2026-12-28
- **Commit base built into ISO:** `31fef8e` (Audit 5 remediation + Upgrades 59–69)
- **Builds on:** ADR 0099, ADR 0123, ADR 0133, ADR 0134, ADR 0142, ADR 0143–0145

## Context

Upgrades 67–69 landed Living Continuity ("Pick up where you left off") with transparent 7-day local adaptation and one-click forget/reset (`sios resume`), the Offline Catch-Up Queue with preview-only catch-up planning (`sios catchup`) and a SHA-256 verifiable Weekly Privacy Receipt built strictly from real local data (`sios privacy-receipt`), and the Goal-to-Ready App & Game Concierge with live Weak/Standard/Strong hardware honesty and on-demand-only game store planning (`sios want`).

This ADR records a fresh Stage-5 Live ISO build from `31fef8e` using the hardened `scripts/build_iso.sh` and a full end-to-end QEMU live-boot → disk install → disk-only reboot proof covering all Audit 4, Audit 5, Upgrades 59–65, and Upgrades 67–69 checks inside the installed VM.

## ISO Artifact (Off-Repo Proof Storage)

- **Path:** `/workspace/sios-proof/sios-0.2.0-stage5-amd64.iso` (not committed to git)
- **Size:** `1,170,739,200` bytes (`1,116 MiB`, well under the 2 GiB cap)
- **SHA-256:** `4afa12c32ec0083d9e983a7f2109dc802c101eb52b2167b5f26d27089081a196`
- **Build duration:** `96.3 s`
- **Mount cleanup verification:** `grep '/tmp/sios-iso-work' /proc/mounts` returned zero active mounts after exit.

## Real QEMU Proof Results (`tools/e2e/qemu_iso_proof.py`)

Executed against a fresh 50 GiB sparse virtio disk (`/workspace/sios-proof/installed-u70.qcow2`, 2 vCPU, 2048 MiB RAM, KVM enabled) in `237.4 s` with overall verdict `ok: true`.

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
- **Visual proof:** `/workspace/sios-proof/installed_desktop_u70.png` (`116,812` bytes) visually confirmed the Breath GTK4 desktop booted cleanly on its own in Weak mode (`"Your PC: 2 cores, 2 GB. I'll run in Weak mode."` + `"A quick look at this PC. You can skip any step."` + `"Continue"` + `"Wi-Fi: Ready"`).
- **Protected core integrity:** `core_healthy: true`, `core_files_checked: 590`, `core_mismatches: 0`, `core_missing: 0`
- **Rewind & core CLI:** `rewind_sources: 25`, `rewind_ok: true`, `chain_ok: true` (`37` capabilities), `apps_ready_ok: true`, `app_plan_vlc_ok: true` (`install_plan`), `checkup_ok: true` (`4` pillars)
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
- **Upgrades 67–69 live VM probes:**
  - `continuity_ok: true` (`sios resume --json` returned valid JSON with `continuity.ok: true`)
  - `catchup_ok: true` (`sios catchup status --json` returned valid JSON with `preview_only: true`)
  - `privacy_receipt_ok: true` (`sios privacy-receipt --verify --json` returned 64-char SHA-256 digest with `valid: true`)
  - `app_goal_ok: true` (`sios want "play Cyberpunk" --json` returned hardware-honest `Weak` tier / `heavy_for_this_pc` guidance and on-demand Steam + Proton note)

## Decision

Keep `tools/e2e/qemu_iso_proof.py` extended with all Upgrades 67–69 probes alongside Audit 4, Audit 5, and Upgrades 59–65 probes, and guard this proof record with `tests/test_iso_u70_proof.py`.
