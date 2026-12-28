# ADR 0156: Everyday PC Controls, Unified Settings & Real Timers/Reminders (Upgrade 80)

## Status
Accepted (2026-12-28)

## Context
SiOS already had underlying subsystems for human settings, Quick Settings, focus sessions, notes, model lifecycle transfer, and the web Control Center, but several everyday PC requests still ended in dead-end previews, silently ignored hardware failures, or stored settings without applying them on the native GTK4 desktop:

1. `human_settings.py` stored `text_size`, `dark_mode`, `warm_screen`, `high_contrast`, `quiet_mode`, `voice_muted`, and `voice_speed`, while the native GTK4 shell only read `quick_settings.display_scale`, separate `VoiceSettings`, and separate in-memory Notification DND state.
2. Everyday requests ("make text bigger", "mute your voice", volume, brightness, Wi-Fi on/off, screenshot, lock, sleep, restart, shut down) either hit a dead-end preview (`voice_comfort_preview`) or went unmatched.
3. `QuickSettingsBackend` called `nmcli`, `bluetoothctl`, `wpctl`, `brightnessctl`, and `setxkbmap`, ignored non-zero exit codes, and always reported `ok: True`.
4. "Set a timer for N minutes" hijacked Focus Shield and clamped durations to >= 5 minutes; "remind me to ..." only saved a passive note without firing alerts.
5. "Update my AI model" returned a preview-only message with no confirmation path.
6. The native `Open <Tab>` pill called `webbrowser.open("http://127.0.0.1:8787/#<tab>")` without a running web shell or single-use launch nonce.
7. The Settings drawer cycled Ants `off -> receive -> full` in one click with `confirm=True` and used technical labels ("Male (M5)", "Female (F3/F5)", "Brain:").
8. App open replies used raw lowercase IDs ("Opened steam.", "Opened gimp.").

## Decision
1. **Unify human settings across chat, Settings drawer, Quick Settings, VoiceSettings, Notifications DND, and Accessibility**:
   - `human_settings.py` syncs local comfort changes atomically into `config.json` (`quick_settings.display_scale`, `quick_settings.dnd_enabled`, `voice.enabled`, `voice.speed`) and `accessibility.json`.
   - `src/sios/ui/app.py` applies text scaling, dark mode, warm screen, high contrast, quiet mode (DND), and voice mute/speed immediately on startup, after every chat reply (before TTS), and on UI changes.
2. **Real, honest everyday PC controls (`src/sios/core/everyday_controls.py`)**:
   - Reversible controls (text size, volume via `wpctl`/`pactl`, brightness via `brightnessctl`, Wi-Fi on via `nmcli`, screenshot via `grim`/`gnome-screenshot`/`scrot`/`import`, lock via `loginctl`, mute voice, dark mode, warm screen, quiet mode) apply immediately without `sudo` or `shell=True`.
   - Disruptive controls (Wi-Fi off, sleep, restart, shut down) ask one clear yes/no via `pending_confirm` before executing.
   - Missing tools or hardware failures are reported in plain English without mutating state.
   - Add `wireplumber`, `pipewire-pulse`, `brightnessctl`, and `grim` to `scripts/build_iso.sh`.
3. **Honest Quick Settings (`src/sios/ui/manual.py`)**:
   - Check real command exit codes on non-dry-run calls, keep `QuickSettingsState` in sync with reality on failure, and surface plain-English status feedback in the Quick Settings drawer.
4. **Real persistent timers & reminders (`src/sios/core/timers_reminders.py`)**:
   - Persist timers (1s to 24h) and timed reminders (relative or clock time) in `SIOS_HOME/timers_reminders.json` (0o600).
   - Poll due items every second in the native GTK4 desktop to display a visible alert banner (with Dismiss), push to Notifications, and speak aloud when voice is enabled.
   - Save untimed reminders honestly as notes with clear guidance on setting a timed alert. Keep Focus Shield as its own feature.
5. **Actionable model swap**:
   - Turn "update/upgrade my AI model" into a real yes/no `pending_confirm` proposal that invokes `execute_model_swap(..., confirm=True)` with SHA-256 verified knowledge transfer, or honestly reports when already on the best model, pinned, or offline.
6. **Working `Open <Tab>` pill**:
   - Open native surfaces first (`files`, `apps`, `comfort`/`settings`, `rewind`); for Control Center tabs, start an on-demand `BreathWebShell` bound to `127.0.0.1:0` and open `launch_url() + "#" + tab` preserving single-use launch nonces.
7. **Human-friendly Settings drawer & informed Ants consent**:
   - Replace technical labels with plain human labels ("Calm Male", "Warm Female", "AI assistant:", "Switch back to previous AI").
   - Turning Ants off stays one click; enabling `receive` or `full` requires an explicit inline confirmation explaining what each mode shares.
8. **Proper app display names**:
   - Format known app names cleanly in `src/sios/opener/resolve.py` ("Opened Steam.", "Opened GIMP.").

## Security & Privacy Invariants
- Zero `sudo`, zero `shell=True`, zero `eval`/`exec`, zero external CDNs.
- High-risk/privileged actions remain excluded from `ALLOWED_CHAT_CONFIRM_ACTIONS` and continue to require the out-of-band native approval dialog or password-required privileged helper.
- Ants networking is never enabled without explicit informed user consent.
