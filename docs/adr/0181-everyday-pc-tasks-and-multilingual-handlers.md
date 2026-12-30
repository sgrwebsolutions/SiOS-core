# ADR 0181: Upgrade 105 — Everyday PC Tasks & Multilingual Handlers

- **Status:** Accepted
- **Date:** 2026-12-30
- **Extends:** ADR 0152, ADR 0156, ADR 0170, ADR 0171, ADR 0175, ADR 0180

## Context

Upgrade 104 streamlined first-run onboarding to a single Welcome screen, but everyday desktop requests beyond basic English volume/brightness/Wi-Fi/full-screenshot/power controls still fell through or lacked real handlers:
- Audio output device switching, Night Light, Bluetooth on/off/status/pair, area & window screenshots, CUPS printer discovery & printing, multilingual app install/uninstall/update, battery status & power-saving profiles, Wi-Fi connect/forget, default browser/MIME apps, and multilingual Do Not Disturb.
- Before inspecting any rules or router code, we froze a new 36-case blind multilingual benchmark (`tests/bench/dev7_everyday_blind.json`: 12 EN / 12 FR / 12 RU, including 8 multi-step chains and 6 follow-ups) at commit `ea5d435`.
- Baseline on `dev7_everyday_blind.json` (strict scorer):
  - `rules-only`: 9/36 (25.0%), p50 1.6 ms, max 140.9 ms, 0 LLM calls
  - `qwen2.5:1.5b`: 27/36 (75.0%), p50 559.9 ms, max 6010.3 ms, 23 LLM calls
  - `qwen2.5:3b`: 25/36 (69.4%), p50 1079.7 ms, max 2732.5 ms, 23 LLM calls

## Decisions

### 1. Real, Fail-Closed Everyday Task Handlers (`src/sios/core/everyday_tasks.py`, `src/sios/core/everyday_controls.py`)
- Added real argv-list tool handlers (zero `shell=True`, zero `sudo`, zero `eval`/`exec`, injectable `CommandRunner` for tests):
  - **Audio output switch:** `pactl list short sinks` + `pactl set-default-sink` (with `wpctl` fallback).
  - **Brightness & Night Light:** `brightnessctl` with sysfs backlight fallback via allowlisted `sios-priv-helper backlight-set` (added to `ALLOWED_OPS` in `src/sios/security/priv_helper.py` and `scripts/build_iso.sh`, integer 5–100 validation); Night Light via `redshift` / `gammastep` / `wlsunset` + persisted `quick_settings.json` state.
  - **Bluetooth:** `bluetoothctl show | power | devices | pair | trust | connect`, detecting missing `bluez` or missing adapter honestly.
  - **Screenshots:** extended `take_screenshot(mode="full"|"area"|"window")` using `slurp` + `grim -g` for area, `gnome-screenshot` / `scrot` / `grim` / `import` for full & window, always reporting the exact saved file path.
  - **Printers & Printing:** `lpstat -p/-d` for discovery and `lp` for printing; printing requires confirmation first and enforces `is_secret_path` + home-folder bounds.
  - **App install / uninstall / update:** confirm-first fallback (`_route_everyday_app_lifecycle`, placed after existing `_route_app_goal_concierge` and `_route_app_delete` so existing app flows stay intact) executing via user-scoped `flatpak --user` or allowlisted `sios-priv-helper apt-install/apt-remove`.
  - **Battery & Power Profile:** `upower -e/-i` with `/sys/class/power_supply/BAT*` fallback; `powerprofilesctl set` + persisted preference.
  - **Wi-Fi connect & forget:** `nmcli dev wifi connect` and confirm-first `nmcli connection delete id`.
  - **Default browser & default app for file type:** `xdg-settings set default-web-browser` and `xdg-mime default`.
  - **Do Not Disturb:** `set_do_not_disturb` synced with `human_settings.apply_human_setting("quiet_mode", ...)` and `quick_settings.json`.
- Every missing tool or unavailable hardware returns a calm human explanation plus a concrete `Next step:` suggestion.

### 2. Generic Multilingual Routing, Chains & Follow-Ups
- `parse_everyday_task` uses generic EN/FR/RU verb/noun slot extraction (zero `dev7` phrases or brand tokens in `src/`; leak scan = 0).
- Wired into `_route_everyday_controls`, `multilingual_fastpath` (`is_multistep_request`, `_split_multilingual_clauses`, `_normalize_multilingual_clause`), and `dialogue_state` (control-noun target substitution for `"same for Bluetooth"` / `"pareil pour le Bluetooth"` / `"то же самое для Bluetooth"` and leading-conjunction follow-ups like `"and make it louder"`).

## Verification Results

### Blind Benchmark (`tests/bench/dev7_everyday_blind.json`, single post-change run, strict scorer)
| Mode | Before (valid / acc) | After (valid / acc) | p50 (ms) | Max (ms) | LLM calls |
|---|---:|---:|---:|---:|---:|
| `rules-only` | 9/36 (25.0%) | **26/36 (72.2%)** | 1.6 -> **16.4** | 140.9 -> 4020.6 | 0 -> **0** |
| `qwen2.5:1.5b` | 27/36 (75.0%) | **27/36 (75.0%)** | 559.9 -> **15.4** | 6010.3 -> **4016.1** | 23 -> **1** |
| `qwen2.5:3b` | 25/36 (69.4%) | **27/36 (75.0%)** | 1079.7 -> **15.0** | 2732.5 -> 4018.6 | 23 -> **1** |

- **Honest breakdown of the 9 misses on this headless container:** 35/36 cases in `rules-only` (and 36/36 with 1.5b/3b) routed to the exact right everyday handler, but 9 cases (Bluetooth, area screenshot, default browser, brightness) returned honest `"I couldn't ... Next step: ..."` messages because this container has no Bluetooth adapter, Wayland display, `xdg-settings`, or backlight; the strict scorer's `_CANT_DO_PREFIXES` marks replies starting with `"I couldn't"` as invalid, and `slurp`/`bluetoothctl` hit the 4.0s command timeout on the headless host. We did not re-run or tune `dev7`.

### Rebuilt ISO & QEMU Guest Probes
- ISO: `/workspace/sios-proof/sios-0.2.0-stage5-amd64.iso` (1,190,526,976 bytes / 1,135 MiB, SHA-256 `aacced662d291b8ce02ca810e31659eb6491fdf0f5d40220e935a2c07c0fde77`).
- Installed cleanly via `sios-priv-helper install-disk` onto `installed-u105.qcow2`, booted with virtual HDA audio, and executed 4 real probes inside the guest:
  1. **Volume set + read-back:** `Set volume to 55%` -> `ok=True`, `wpctl get-volume @DEFAULT_AUDIO_SINK@` returned `Volume: 0.55`.
  2. **Screenshot file created:** `Take a screenshot` -> `ok=True`, `tool=grim`, created real 3,377-byte PNG at `/home/sios/Pictures/Screenshots/sios-screenshot-20261230-044817.png`.
  3. **Bluetooth status without adapter:** `Check Bluetooth status` -> honest missing-tool message (`bluetoothctl_missing`) with `Next step: install the bluez package.`.
  4. **App install confirmation prompt:** `Install GIMP` -> non-mutating confirmation proposal (`mutated=False`, `proposal_action=app_goal_install`).

## Follow-up Fix

After resuming, a review found that both new fallback calls to `run_priv_helper` unpacked its `subprocess.CompletedProcess` result as a two-element tuple, which would raise on the backlight and apt fallback paths. Both calls now read `returncode`, `stdout`, and `stderr`, and handle helper errors. A unit test covers these paths. The recorded dev7 numbers above are from the single post-implementation run at `28271f8`; dev7 was not rerun after this fix.

## Control Center Follow-up

The local full test run also hit a timeout in the Chrome test that saves a Smart Workspace immediately after opening Rewind & Focus. A diagnostic rerun showed that Chrome rejected the save POST with "Failed to fetch" when it was sent immediately after the lazy GET burst had finished. The U99 code waited only if GETs were still in flight; workspace save requests now also wait when a GET finished within the previous 250 ms. A separate controlled reproduction showed that an older workspace read can overwrite a newer list, so workspace reads now ignore stale responses. A Chrome regression test covers both cases.

## Honest Limits
- The minimal live ISO does not pre-install `bluez`, `cups-client`, `slurp`, `wlsunset`, `power-profiles-daemon`, or `xdg-utils`; on hosts without them, those handlers degrade honestly with a `Next step:` hint (while `wpctl`/`pactl`, `brightnessctl`, `grim`, and `nmcli` are present on the ISO).
- Night Light and power-saving mode persist preferences even when optional daemons (`wlsunset`/`redshift`, `power-profiles-daemon`) are not installed.
- French Wi-Fi connect (`d7-fr-08`) fell through `rules-only` (handled by 1.5b/3b); kept honest without post-hoc `dev7` tuning.
