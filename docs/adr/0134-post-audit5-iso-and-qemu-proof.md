# ADR 0134: Post-Audit-5 Stage-5 Live ISO Build & Full QEMU Install-to-Desktop Proof

- **Date:** 2026-12-28
- **Status:** Accepted & Verified
- **Source Commit:** `7a5039e` (Upgrade 58 + complete Audit 5 remediation, ADR 0133)

## Context

After completing Upgrade 58 (ADR 0132) and full Audit 5 remediation (ADR 0133 — out-of-band GTK4 approval dialogs, unauthenticated web token/cookie hardening, authenticated firewall operations, hardened `scripts/build_iso.sh` mount cleanup, SSRF DNS-rebinding & sensitive-filename guards, semantic NLU & deleted-file undo, clean-machine tests, and reversible Linux app mode), a fresh Stage-5 Live ISO must be built with the newly hardened `scripts/build_iso.sh` and proven end-to-end in real QEMU: boot live ISO, install onto an empty disk, reboot disk-only with no ISO attached, visually confirm the Breath GTK4 desktop, and verify all Audit 5 security and NLU invariants live inside the installed OS.

## Build Artifact Verification

Built via `sudo SIOS_ISO_OUT_DIR=/workspace/sios-proof SIOS_ISO_NAME=sios-0.2.0-stage5-amd64.iso bash scripts/build_iso.sh` from commit `7a5039e`:

- **ISO Path:** `/workspace/sios-proof/sios-0.2.0-stage5-amd64.iso` (kept out of git)
- **ISO Size:** `1,170,669,568` bytes (`1,116 MiB`, well under the 2 GiB release asset limit)
- **ISO SHA-256:** `0cb71a5d5731a839a5300274005b79e3e806286e0de4fc98d221347119666817`
- **Post-build Mount Hygiene:** `grep '/tmp/sios-iso-work' /proc/mounts` returned zero leftover mounts (`NONE`).

## Full Real QEMU Proof (`tools/e2e/qemu_iso_proof.py`)

Executed against a fresh 50 GiB sparse qcow2 disk (`/workspace/sios-proof/installed-audit5.qcow2`, `1,929,510,912` bytes allocated after install) with screendump capture (`/workspace/sios-proof/installed_desktop_audit5.png`, `116,812` bytes):

### Phase 1–3: Live ISO Boot, Network, Firewall Auth & Disk Install
- **Live `NetworkManager`:** `active` (`live_nm_active: true`)
- **Live `sios-priv-helper apt-update`:** `APT_OK` (`live_apt_ok: true`)
- **Live unauthenticated firewall rejection:** both `sudo -n /usr/local/libexec/sios-priv-helper kidnet-clear` and `kidnet-apply /dev/null` rejected without password (`live_firewall_unauth_rejected: true`)
- **Authenticated disk install:** `sios-priv-helper install-disk --choice replace --target-disk /dev/vda --real` exited `0` (`install_ok: true`)

### Phase 4: Disk-Only Reboot (No ISO Attached) & Live Installed Verification
- **Home ownership:** `sios:sios 700 /home/sios` (`home_ownership_ok: true`)
- **NetworkManager on installed OS:** `active` (`network_manager_active: true`)
- **Live marker removed:** `/etc/sios-live-iso` absent (`live_marker_removed: true`)
- **Post-install `install-disk` refusal:** non-zero exit code (`install_disk_refused: true`)
- **Breath GTK4 desktop:** `labwc` / `sios ui` running (`desktop_started: true`); screendump `/workspace/sios-proof/installed_desktop_audit5.png` (`116,812` bytes) visually verified showing the Breath orb, hardware profile banner (`"Your PC: 2 cores, 2 GB. I'll run in Weak mode."`), `"A quick look at this PC. You can skip any step."` pill, `Continue` button, and `Wi-Fi: Ready` badge.
- **`verify_protected_core()` on installed OS:** `healthy: true`, `583` files checked, `0` mismatches, `0` missing files.
- **Core CLI & Rewind Hub checks on installed OS:**
  - `sios.core.rewind_hub`: `20` valid rewind sources, `list_rewind_timeline().ok == True`
  - `sios chain --capabilities --json`: `ok: true`, `30` capabilities
  - `sios apps-ready --json`: `ok: true`
  - `sios app-plan "VLC" --json`: `ok: true`, `display_name: "VLC Media Player"`, `status: "install_plan"`
  - `sios checkup --json`: `ok: true`, `read_only: true`, `4` pillars
- **Audit 5 Live Security & NLU Verification inside Installed Disk-Only VM:**
  1. **SSRF DNS-rebinding guard:** `validate_safe_url("http://localtest.me/")` blocked (`"Blocked local/internal SSRF target: localtest.me"`).
  2. **Sensitive filename guard:** `is_secret_path("~/Documents/passwords.txt")` blocked (`"Blocked sensitive credential filename: passwords.txt"`).
  3. **Natural-language understanding:**
     - `match_clause("why is my laptop so slow lately")` -> `"live_explainer"` (`nlu_slow_laptop_ok: true`)
     - `match_clause("I deleted my essay by accident, get it back")` -> `"file_recovery"` (`nlu_deleted_essay_ok: true`)
  4. **Unauthenticated Web Shell `GET /`:** HTTP `200`, zero `session_token` or `sios-token` leakage in HTML (`web_get_no_token_leak: true`), and no `sios_session=` cookie set (`web_get_no_session_cookie: true`).

## Regression Guard

- Extended `tools/e2e/qemu_iso_proof.py` with live unauthenticated firewall rejection and installed-VM Audit 5 security/NLU probes, while updating the `rewind_sources` check to `>= 14` (currently `20`).
- Added `tests/test_iso_audit5_proof.py` to verify Python 3.10 AST compatibility, 250-line function ceiling, Audit 5 live probe markers in `tools/e2e/qemu_iso_proof.py`, and ADR 0134 proof completeness.
