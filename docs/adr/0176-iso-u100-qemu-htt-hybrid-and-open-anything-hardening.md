# ADR 0176: Upgrade 100 — Stage-5 ISO Rebuild, Real QEMU Hold-to-Talk & Hybrid Clarify Proof, and Open Anything Hardening

**Status:** Accepted  
**Date:** 2026-12-29  
**Supersedes / extends:** ADR 0140, ADR 0158, ADR 0173, ADR 0174, ADR 0175  

## Context

Upgrades 98 and 99 added fail-closed global hold-to-talk (`GlobalHoldToTalkMonitor`), compositional multilingual rules, Hybrid two-choice clarification, and the Smart Workspace save-race fix, but the Stage-5 ISO on disk was still from Upgrade 97. In addition, real QEMU hardware-key testing was needed to prove global hold-to-talk end-to-end on a booted desktop, and the "Open Anything" pipeline still had generic gaps around broken/empty/HTML-404 downloads, app resolution ladder order, AppImage FUSE-free extraction, and unknown binary formats.

## Decisions

### 1. Open Anything Hardening (`detect.py`, `resolve.py`, `system.py`, `open_anything_concierge.py`)
- **Linux-native -> Flatpak -> Wine -> Web App -> Manual fallback:** Fixed `Opener._ladder()` for apps so `flatpak` is tried before `wine`.
- **Broken, empty, and HTML-404 downloads:** `sniff()` and `detect()` now detect 0-byte files (`broken_reason="empty"`), HTML/XML error pages saved with binary/installer extensions (`broken_reason="html_download"`), corrupt ZIP archives (`broken_reason="corrupt_archive"`), and invalid/corrupt headers on `.exe`, `.msi`, `.AppImage`, `.deb`, `.rpm`, `.pdf`, and tiny `.dmg` files (`broken_reason="corrupt_header"`).
- **Clear human messages + concrete next steps:** `Opener._broken_file_result()` and `Opener._fallback()` return plain-language explanations and an actionable `Next step:` (stored in `details["next_step"]`) instead of raw `apt-get` stderr, `BadZipFile`, or OS execution errors. For `.dmg` / `.pkg`, SiOS always explains honestly that macOS Mach-O binaries cannot run on Linux and suggests Linux (`.deb`, Flatpak, AppImage) or web alternatives.
- **AppImage FUSE-free extraction fix:** Added optional `cwd` to `RealSystem.run()` / `SimulatedSystem.run()` and passed `cwd=cache_dir` to `--appimage-extract` so extracted `squashfs-root/AppRun` lands in the intended cache directory rather than the caller's working directory.
- **Concierge health & next step:** `plan_open_anything()` now reports `file_health` (`"ok"` | `"empty"` | `"html_download"` | `"corrupt_header"` | `"not_on_disk"`) and `next_step` while keeping `is_secret_path()` fail-closed before any stat/read. No game stores are pre-installed.
- **Tests:** Added `tests/test_open_anything_u100.py` with fresh fake fixtures covering `.AppImage`, `.deb`, `.rpm`, `.exe`, `.msi`, `.dmg`, corrupt `.zip`, and unknown `.qzx` binary files, plus Python 3.10 AST and `import sios.cli <= 45 ms` checks.

### 2. Real-Session Global Hold-to-Talk Wiring (`app.py`, `build_iso.sh`)
- During initial QEMU `sendkey alt_r` testing, two real bugs were uncovered and fixed:
  1. `labwc`'s solo-modifier `Alt_R` keybind only fired on key release (never on press), and `sios` was not in the `input` group in `scripts/build_iso.sh`.
  2. `BreathApp._poll_summon_signal()` used a startup-cached `_voice_cfg` object instead of reloading `voice_settings.json`, so disabling global hold-to-talk in settings did not take effect until restart.
- **Fix:** Added `sios` to the `input` group in `scripts/build_iso.sh`, wired `GlobalHoldToTalkMonitor` (evdev target-keycode-only reader, zero keylogging, fail-closed on lock/suspend/disable) directly into `BreathApp`, reloaded `load_voice_settings()` on press/release events so disabling is immediately fail-closed, and recorded live `0600` runtime state in `$XDG_RUNTIME_DIR/sios-htt-state.json`.

### 3. Stage-5 ISO Rebuild & QEMU/KVM Proof (`tools/e2e/qemu_iso_proof.py`)
- **ISO:** `/workspace/sios-proof/sios-0.2.0-stage5-amd64.iso` — `1,186,897,920` bytes (`1,131 MiB`, `< 2 GB`)
- **ISO SHA-256:** `7e754b26a23c7372fef6772a3ae34496546659a7e0df0c3b0facc38bd343464a`
- **Installed disk:** `/workspace/sios-proof/installed-u100.qcow2` (old U97 ISO and `installed-u97.qcow2` removed only after all U100 QEMU probes passed)
- **Live ISO phase:** `live_nm_active=true`, `live_apt_ok=true`, `live_firewall_unauth_rejected=true`, `live_field_kit_ok=true`, `install_ok=true`.
- **Installed boot probes (all `true`, exit code `0`):**
  - `core_healthy=true` (`608` files checked, `0` mismatches, `0` missing)
  - **Hold-to-talk via real QEMU `sendkey alt_r` (`u100_global_htt_sendkey_ok=true`):**
    - Press & hold (`sendkey alt_r 3500`): Ask SiOS floating overlay visibly raised over `foot` (`held_vis=True`, light fraction `0.962`), `event="htt_press"`, `acted=True`, `htt_enabled=True`, `overlay_open=True`, `listening=True`.
    - Release: transitioned cleanly to `event="htt_release"`, `acted=True`, `listening=False`, `htt_state="idle"`.
    - Disabled in settings (`global_hold_to_talk_enabled=False`): `sendkey alt_r 600` produced `dis_vis=False` (light `0.0`), `htt_enabled=False`, `acted=False`, `overlay_open=False` (complete no-op).
  - **Hybrid two-choice clarify + execute (`u100_hybrid_clarify_ok=true`):** Switched to `hybrid` mode, ran an ambiguous request through `propose_local_ai_plan`, verified `needs_clarification=True` with `1..2` non-mutating `clarify_options` (`label` + `prompt`), executed option 0 through `route_chat_message`, asserted `handled=True` with a non-empty real reply, and verified safe DOM rendering (`#hybrid-clarify-choices`, zero `innerHTML`).
  - **Talk / Hybrid / Manual modes (`u100_modes_ok=true`, `u100_ui_transitions_ok=true`):** Verified `switch_mode` transitions `talk -> hybrid -> manual -> talk`, a real Talk-mode RAM query, and live GTK4 Breath UI screen transitions `manual -> home` via `/tmp/sios-ui-screen-done`.
  - **Open Anything hardening in guest (`u100_open_anything_ok=true`):** Verified 0-byte `.exe`, HTML-404 `.AppImage`, valid `.dmg` (honest macOS explanation), and unknown `.qzx` binary all return human-readable explanations with `Next step:`.

## Honest Real-vs-Simulated Statement

- **Real in this proof:** Full Debian 13 Stage-5 hybrid ISO build, real QEMU/KVM live boot, real `install-disk` onto a fresh qcow2 virtual disk, reboot from installed disk only, real Linux kernel `evdev` + `labwc` Wayland compositor + GTK4 Breath UI, real hardware `sendkey alt_r` key injection, real screenshot pixel verification, real `mode_bridge` / `chat_router` / `open_anything` execution.
- **Simulated / VM-bounded (not bare metal):** QEMU/KVM provides virtual GPU/NIC/disk and **no physical microphone** (`mic_available=False` in the VM, so hold-to-talk listening entered visual listening state and cancelled cleanly on release rather than capturing real room audio). The in-guest `u100_open_anything_ok` check used `SIOS_OPEN=simulate` with fresh fake fixture files, and `u100_hybrid_clarify_ok` used a stubbed ambiguous LLM response to trigger the real Hybrid clarify path deterministically. Bare-metal USB boot, physical microphone audio capture via RightAlt hold-to-talk, real GPU/Wi-Fi/Bluetooth drivers, and physical dual-boot partitioning still require testing on real PCs.
