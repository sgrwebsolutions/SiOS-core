# ADR 0187: Jarvis Conversation Mode, Act-First-Offer-Undo & Scoped App Install Permission (Upgrade 111)

- **Status:** Accepted
- **Date:** 2026-12-30

## Context
Beta walkthrough review revealed two major UX friction points that broke the "talk to your PC like a human" vision:
1. **Voice felt like push-to-talk dictation instead of a live conversation:** Weak-tier PCs were locked to push-to-talk with a `0 s` follow-up window, and mid/strong tiers closed after `5–6 s`, forcing repeated clicks between turns.
2. **Double-action confirmation popups on reversible actions:** Everyday reversible requests — opening an already-installed app, running a downloaded `.exe` in a sandbox, rewinding the last change, resuming a session, or starting Focus Shield — asked for confirmation (and sometimes a second modal or per-install password for Wine), making SiOS feel like conventional Linux with extra dialogs.

## Decision

### 1. Call-Style Conversation Mode (All Hardware Tiers)
- One tap on the mic (or `"Hey SiOS"` when enabled) starts a live `VoicePipeline` conversation session (`ListeningState.CONVERSATION_ACTIVE`) that stays open across turns with VAD endpointing, spoken replies, and barge-in.
- Sessions end naturally when the user says `bye` / `thanks` / `stop` (EN/FR/RU), taps the mic again, or after `conversation_silence_timeout_s` (default `45.0 s`, configurable `5–300 s`).
- Works on **all hardware tiers**, including `weak` (using the lighter STT plan). Hold-to-talk remains available as an optional setting (`hold_to_talk_only`).
- Idle VAD CPU budgets (`<= 2.0%` weak, `<= 3.5%` mid, `<= 5.0%` strong) remain unchanged; session-active CPU may be higher while conversing.
- Game/call suppression (`suppress_in_games_calls`) is respected, the mic indicator stays visible whenever listening, and first run asks once in plain language for mic consent (`mic_consent_granted`).

### 2. Act First, Offer Undo (Reversible Actions)
- Reversible actions execute immediately with **no confirmation popup** and reply with a brief undo offer (`"Done — say 'undo' if that's not what you wanted"`), backed by Rewind:
  - Opening folders, files, and already-installed apps
  - Volume, brightness, Wi-Fi/Bluetooth, quick settings, window operations
  - Rewind / undo itself (`execute_rewind_hub_undo_immediate`)
  - Session resume (`pick up where I left off`) and Focus Shield
  - Running a downloaded `.exe` / `.msi` / `.AppImage` in its bubblewrap + per-app Wine prefix sandbox (anti-cheat and kernel-driver honesty messages stay intact)

### 3. Inline Voice/Text Confirmation for Real Risk Only (EN / FR / RU)
- Confirmation is reserved for **real risk**: permanent deletion, disk/partition operations, sending data off the device (Ants/Borrow Power/sharing), payments, disabling privacy/safety, and system-wide changes Rewind cannot undo (reboot/shutdown, OS migration, password changes).
- Users can answer inline by voice or text (`"yes"` / `"no"` in EN/FR/RU via `pending_confirm.classify_confirmation_reply` and `VoiceConfirmationGate`) without needing to click a modal button (optional button stays).

### 4. Scoped One-Time App Install Permission (Security Trade-Off)
- First run offers a single plain-language permission: **"Let SiOS install and set up apps for me"** (`allow_auto_app_installs`, default ON, revocable anytime in Control Center).
- **Implementation:** Added a dedicated, narrowly scoped `app-install` operation in `/usr/local/libexec/sios-priv-helper`, a dedicated polkit action `org.sios.priv-helper.app-install` + rule `/etc/polkit-1/rules.d/49-sios-app-install.rules` (local active `sios` session only), and a narrow sudoers rule for `app-install *`.
- **Chat installs:** An explicit request such as "install VLC" installs an allowlisted app immediately when this permission is enabled, and offers undo. Heavy apps, low disk space, apps outside the allowlist, and revoked permission keep the inline question. The passwordless polkit action is restricted to the helper's `app-install` argument.
- **Fail-closed guarantees & trade-off:**
  - `app-install` strictly enforces a curated package allowlist (`APP_INSTALL_ALLOWLIST`: Wine + curated desktop apps) and checks that the revocation sentinel `~/.sios/app_install_permission_revoked` does **not** exist. Any non-allowlisted package or revoked permission fails closed and falls back to password-required `apt-install`.
  - All genuinely privileged operations (`install-disk`, `set-sios-password`, `apt-install`, `kidnet-clear`, `kidnet-apply`), the protected core manifest, and `NativeApprovalVerifier` remain untouched, password-required, and fail-closed.
  - **Trade-off:** A compromised local process running as `sios` could install a package from the curated desktop/Wine allowlist without a password while the permission is enabled, but cannot install arbitrary packages, touch disks/partitions, change passwords, disable firewall rules, or modify protected core files. Users who prefer per-install passwords can revoke the permission in one toggle in Control Center.

## Consequences
- Talking to SiOS feels like a continuous voice call rather than click-to-dictate.
- Common demo and everyday flows (open Downloads, adjust volume, open `portable-clock.exe`, rewind last change) complete with zero confirmation popups.
- Real security boundaries (protected core, fail-closed `is_secret_path`, `NativeApprovalVerifier`, password-gated disk/firewall/arbitrary-package ops) remain intact.
