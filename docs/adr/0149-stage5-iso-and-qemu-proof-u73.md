# ADR 0149: Stage-5 Live ISO Rebuild & QEMU Install-to-Desktop Proof (Upgrade 73)

- **Status:** Accepted
- **Date:** 2026-12-28
- **Commit Built:** `164d1c4` (baking in Upgrades 59–72 + Audit 5)

## Context

Upgrades 71 and 72 added two major user-facing local capabilities to SiOS:
- **Upgrade 71 (ADR 0147):** Local Model Lifecycle & Zero-Loss Knowledge Transfer Engine (`sios model-fit`), selecting the right local AI tier for Ultra-Light/Weak/Standard/Strong hardware with guaranteed RAM headroom and exporting SHA-256 verified non-secret knowledge bundles.
- **Upgrade 72 (ADR 0148):** Optional Old-OS Import & Calm Migration Assistant (`sios migrate`), strictly skippable, read-only on Windows/macOS/Linux/external drives, with hard secret/credential/symlink exclusion and one-click undo.

To ensure the bootable Stage-5 Live ISO includes Upgrades 71–72 cleanly and boots, installs to disk, and verifies inside a real disk-only VM, we rebuilt the ISO from `164d1c4` using hardened `scripts/build_iso.sh` and extended `tools/e2e/qemu_iso_proof.py` with live VM probes for Upgrades 71–72.

## ISO Artifact Verification

- **ISO Path (local proof store, never committed):** `/workspace/sios-proof/sios-0.2.0-stage5-amd64.iso`
- **Exact Size:** `1,170,776,064` bytes (`1,116 MiB`, under the 2 GiB Stage-5 budget)
- **SHA-256:** `806e9ca07fac0b8d4274e93cc61a7ba5cd740bd8960b6a636f76bc0bc03541a3`
- **Build Duration:** `112.1s`
- **Mount Hygiene:** `grep '/tmp/sios-iso-work' /proc/mounts` returned `0` active mounts after build exit.

## Full Real QEMU Proof Results

Executed `tools/e2e/qemu_iso_proof.py` onto `/workspace/sios-proof/installed-u73.qcow2` (50G sparse) with screenshot capture at `/workspace/sios-proof/installed_desktop_u73.png` (`116,812` bytes) in `249.8s`:

- **Live ISO Phase:**
  - `live_nm_active: true`
  - `live_apt_ok: true`
  - `live_firewall_unauth_rejected: true`
  - `install_ok: true` (`install-disk --choice replace --target-disk /dev/vda --real`)
- **Installed Disk-Only Reboot Phase (ISO detached):**
  - `home_ownership_ok: true` (`/home/sios` is `sios:sios 700`)
  - `network_manager_active: true`
  - `live_marker_removed: true`
  - `install_disk_refused: true`
  - `desktop_started: true` (visual check confirmed Breath GTK4 Weak-mode welcome desktop: "Your PC: 2 cores, 2 GB. I'll run in Weak mode.", "Continue", "Wi-Fi: Ready")
  - `core_healthy: true`, `core_files_checked: 592`, `core_mismatches: 0`, `core_missing: 0`
  - `rewind_sources: 27`, `rewind_ok: true`
  - `chain_ok: true` (`40` capabilities), `apps_ready_ok: true`, `app_plan_vlc_ok: true`, `checkup_ok: true`
  - **Audit 5 Security & NLU:** `ssrf_localtest_blocked: true`, `secret_passwords_blocked: true`, `nlu_slow_laptop_ok: true`, `nlu_deleted_essay_ok: true`, `web_get_status: 200`, `web_get_no_token_leak: true`, `web_get_no_session_cookie: true`
  - **Upgrades 59–65:** `undo_ok: true`, `preflight_ok: true` (`7` pillars, `ready`), `mode_status_ok: true` (`hybrid`), `open_any_vlc_native_ok: true`, `human_error_ok: true`
  - **Upgrades 67–69:** `continuity_ok: true`, `catchup_ok: true`, `privacy_receipt_ok: true` (64-char SHA-256, `valid: true`), `app_goal_ok: true` (`Weak` / `heavy_for_this_pc`, on-demand Steam + Proton)
  - **Upgrades 71–72 (new in U73):**
    - `model_fit_ok: true` (`sios model-fit status --json` returned `ultra_light` tier, `offline_instant_nlu`, `glitch_free_guarantee: true`)
    - `model_bundle_ok: true` (`sios model-fit bundle --json` exported 64-char SHA-256 verified bundle with `secrets_excluded: true`)
    - `migrate_status_ok: true` (`sios migrate status --json` returned `optional: true`, `skippable: true`, `source_readonly: true`)

## Decision

Keep `tools/e2e/qemu_iso_proof.py` extended with Upgrades 71–72 probes alongside Audit 4, Audit 5, Upgrades 59–65, and Upgrades 67–69 probes, and guard this proof record with `tests/test_iso_u73_proof.py`.
