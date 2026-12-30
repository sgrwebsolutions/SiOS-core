# ADR 0182: Upgrade 106 — ISO Everyday Tools On-Demand, Handler Honesty & Fast Tool Preflight

- **Status:** Accepted
- **Date:** 2026-12-30
- **Extends:** ADR 0156, ADR 0178, ADR 0179, ADR 0181

## Context

Upgrade 105 (ADR 0181) added real multilingual handlers in `src/sios/core/everyday_tasks.py`, but left three gaps:
1. The minimal ISO lacked six lightweight desktop utilities (`bluez`, `cups-client`, `slurp`, `wlsunset`, `power-profiles-daemon`, `xdg-utils`), so Bluetooth, printers, region screenshots, Night Light, power profiles, and default apps fell back to missing-tool replies on the ISO.
2. Three handlers reported `ok=True` even when they did not perform the requested live change: Night Light and power profiles returned `ok=True` after saving only a preference when their daemon/tool was absent or failed, and `take_screenshot(mode="window")` silently fell back to full-screen `grim` / `import -window root`.
3. `dev7` rules-only max latency reached ~4.0 s because `default_run_cmd` used uncached `shutil.which()` lookups, a 4.0 s timeout, no Wayland/X11 display preflight, and allowed interactive X11 `import <dest>` in area-screenshot mode (which blocked until timeout on headless X11). Also, `subprocess.TimeoutExpired` returned exit code `127`, causing timeouts to be misreported as "not installed".

## Decisions

### 1. Lightweight Everyday Tools on the ISO with On-Demand Service Diet (`scripts/build_iso.sh`)
- Added `bluez`, `cups-client`, `slurp`, `wlsunset`, `power-profiles-daemon`, and `xdg-utils` with `--no-install-recommends` (+2.5 MiB ISO size: 1,190,502,400 -> 1,193,086,976 bytes).
- `power-profiles-daemon.service` starts only through D-Bus. `bluetooth.service` starts through `bluetooth.target` only when udev detects a Bluetooth adapter, so paired devices can reconnect; D-Bus activation also remains available.
- Added `/etc/NetworkManager/conf.d/10-sios-fastboot.conf` (`connectivity.enabled=false`). The initial drop-in did not remove `After=network.target` from local user sessions. A full override, `/etc/systemd/system/systemd-user-sessions.service`, now copies the vendor unit and removes only that ordering dependency. NetworkManager and wpasupplicant still start normally for Ethernet and Wi-Fi.

### 2. Handler Honesty & Detached `wlsunset` Launch (`src/sios/core/everyday_tasks.py`, `src/sios/core/everyday_controls.py`)
- **Night Light:** `set_night_light(True)` launches `wlsunset` detached on Wayland (verifying it stays alive past 150 ms) instead of blocking in `subprocess.run`. When no color-temperature tool is installed or the display rejects it, it still saves the preference (`preference_saved=True`) but returns `ok=False, mutated=False, applied=False` with a clear explanation and `Next step:`.
- **Power profiles:** `set_power_profile` returns `ok=False, mutated=False, applied=False, preference_saved=True` whenever `powerprofilesctl` is missing or the daemon rejects the switch, with a concrete `Next step:`.
- **Window screenshots:** `take_screenshot(mode="window")` only attempts genuine single-window tools (`gnome-screenshot -w`, `scrot -u`) and never silently falls back to full-screen `grim` or `import -window root`; when unavailable, it returns `ok=False, applied=False, path=""` with a `Next step:` suggesting area or full-screen capture.

### 3. Cached Tool Lookup, Display Preflight & Short Timeouts (`src/sios/core/everyday_controls.py`)
- Added PATH-keyed `find_tool()` / `clear_tool_cache()` to avoid repeated `shutil.which()` scans. Cache entries expire after 30 seconds so newly installed tools are detected.
- Added fast Wayland (`WAYLAND_DISPLAY`) and X11 (`DISPLAY`) preflight in `default_run_cmd` (bypassed when a test runner is injected), plus fast `/sys/class/bluetooth` check in `control_bluetooth` when `bluetoothctl` is installed on a real system.
- Lowered default command timeout from 4.0 s to 1.5 s (with 4.0 s for installed D-Bus on-demand CLIs and 10.0 s for interactive `slurp` when `WAYLAND_DISPLAY` is active), removed blocking interactive `import` from `area` mode, and added `-define png:compression-level=1` to X11 full-screen `import -window root` (2,424 ms -> 245 ms).
- User-requested connection actions retain longer limits: 20 s for Wi-Fi connection, 15 s for Bluetooth pairing/connection, and 4 s for other NetworkManager commands, Flatpak, and grim captures.
- Changed `subprocess.TimeoutExpired` to return exit code `124` (never `127`) and tightened `_is_not_found`, preventing timeouts or D-Bus errors from being misreported as missing packages.

## Verification Results

### Blind Benchmark (`tests/bench/dev7_everyday_blind.json`, strict scorer)
| Mode | Before (valid / acc) | After (valid / acc) | p50 (ms) | p90 (ms) | Max (ms) | LLM calls |
|---|---:|---:|---:|---:|---:|---:|
| `rules-only` | 25/36 (69.4%) | 24/36 (66.7%) | 9.50 -> 6.11 | 46.76 -> 40.25 | 4,006.10 -> 296.36 | 0 -> 0 |
| `qwen2.5:1.5b` | 25/36 (69.4%) | 25/36 (69.4%) | 11.73 -> 6.14 | 2,398.45 -> 56.62 | 6,029.77 -> 5,957.32 | 1 -> 1 |
| `qwen2.5:3b` | 25/36 (69.4%) | 24/36 (66.7%) | 12.12 -> 7.18 | 2,387.54 -> 67.17 | 6,035.03 -> 6,037.27 | 1 -> 1 |

- In all modes, `d7-ru-04` (window screenshot) previously passed by silently capturing the full X11 root window (`import -window root`) and now honestly reports that no single-window tool is installed. In the final 1.5b run, the model also solved `d7-fr-08`, which previously fell back; this kept the 1.5b total unchanged. The remaining roughly 6 s maximum in model modes is the model call for `d7-fr-08`.
- Leak scan: 0 `dev7` prompts in `src/` or changed files. `import sios.cli`: 8.57 ms (budget <= 45 ms).

### Rebuilt ISO & QEMU Guest Probes
- ISO: `/workspace/sios-proof/sios-0.2.0-stage5-amd64.iso` (1,193,086,976 bytes / 1,137 MiB, SHA-256 `65f7b0a9d62f11d5eb5ffea76c9e671c7b991fd00a14cc6804e09e45ed3912ef`).
- **On-demand idle check:** `bluetooth.service` inactive, `power-profiles-daemon.service` inactive, `NetworkManager.service` active; all 9 binaries present.
- **Bluetooth status:** `handled=True`, `error=no_bluetooth_adapter`, `adapter_present=False`, honest `Next step:` (real `bluez` present).
- **Night Light:** `wlsunset` launched on `labwc` Wayland (`on_ok=True, on_applied=True, wlsunset_running_after_on=True`) and stopped cleanly (`off_ok=True, wlsunset_running_after_off=False`).
- **Printer list:** `lpstat` ran (`ok=True, printers=[]`) with honest `Next step:`.
- **Region screenshot:** interactive `slurp` + `grim` mouse drag via QEMU monitor produced a real 1,043-byte PNG (`ok=True, tool=grim+slurp`).
- **Window screenshot honesty:** `ok=False, applied=False, path=""` with `Next step:` (no silent full-screen fallback).
- **Power profile honesty:** D-Bus activated `power-profiles-daemon`; Polkit denied non-graphical ttyS0 seat switch and handler honestly reported `ok=False, preference_saved=True, tool=powerprofilesctl` with `Next step:`.

### QEMU Boot & Idle Comparison (TCG software emulation, mean of 2 cold boots per profile)
| Profile & Metric | Before (U105 ISO) | After (U106 ISO) | Delta |
|---|---:|---:|---:|
| Weak (2 GB / 2 vCPU) wall boot -> login | 44.80 s | 46.69 s | +1.89 s |
| Weak wall boot -> desktop ready | 51.30 s | 51.23 s | -0.07 s |
| Weak `systemd-analyze` total | 22.78 s | 24.85 s | +2.07 s |
| Weak session-ready uptime | 39.41 s | 39.72 s | +0.31 s |
| Weak `sios-ui` idle CPU (1-core %) | 3.24% | 2.73% | -0.51% |
| Weak VM idle CPU busy % | 1.69% | 1.44% | -0.25% |
| Weak SiOS session PSS | 101.24 MiB | 101.00 MiB | -0.24 MiB |
| Weak total used RAM | 307.55 MiB | 319.55 MiB | +12.00 MiB |
| Mid (4 GB / 4 vCPU) wall boot -> login | 41.33 s | 39.55 s | -1.78 s |
| Mid wall boot -> desktop ready | 46.86 s | 41.83 s | -5.03 s |
| Mid `systemd-analyze` total | 19.36 s | 18.48 s | -0.88 s |
| Mid session-ready uptime | 35.05 s | 29.91 s | -5.14 s |
| Mid `sios-ui` idle CPU (1-core %) | 3.13% | 2.67% | -0.46% |
| Mid VM idle CPU busy % | 0.85% | 0.79% | -0.06% |
| Mid SiOS session PSS | 117.53 MiB | 120.09 MiB | +2.56 MiB |
| Mid total used RAM | 443.20 MiB | 442.15 MiB | -1.05 MiB |

The first ISO built for this upgrade still used the ineffective drop-in and reached the desktop in 53.83 s (weak) and 52.05 s (mid). The table above is the rebuilt ISO with the full override. One mid-profile guest measurement lost its serial data and was rerun successfully.

## Honest Limits
- Weak-profile desktop readiness is essentially unchanged, and mid-profile readiness improved by about 5 s. NetworkManager is still on the critical chain to `multi-user.target`. Weak `systemd-analyze` total increased by 2.07 s, and weak serial login was 1.89 s later.
- Idle CPU decreased on both profiles. Weak total used RAM averaged 12.00 MiB higher (334.9 and 304.2 MiB in the two runs, versus 307.4 and 307.7 MiB before); mid total used RAM was unchanged within measurement variation.
- The ISO includes CUPS client tools but not a CUPS print server. Printing requires a CUPS server. If no print server is running, the printer list reports that no printers are set up.
- The power-profile probe ran from a serial console without an active local desktop session, where PolicyKit denies switching; successful profile switching from an active desktop session was not verified in QEMU.
- Single-window capture on Wayland/`labwc` remains honestly unsupported until a compositor window-geometry query protocol is added; area capture (`slurp` + `grim`) works natively.
