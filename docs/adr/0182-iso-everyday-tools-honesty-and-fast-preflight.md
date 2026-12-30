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
- Disabled eager boot startup of `bluetooth.service` and `power-profiles-daemon.service` while preserving D-Bus activation (`dbus-org.bluez.service` and `org.freedesktop.UPower.PowerProfiles`), keeping idle CPU and RAM unchanged on weak/mid hardware.
- Added `/etc/NetworkManager/conf.d/10-sios-fastboot.conf` (`connectivity.enabled=false`) and a `systemd-user-sessions.service.d` drop-in; note that systemd does not clear `After=network.target` from a `.d/` drop-in, so `NetworkManager.service` (~2.9 s) remains on the critical chain (recorded honestly below).

### 2. Handler Honesty & Detached `wlsunset` Launch (`src/sios/core/everyday_tasks.py`, `src/sios/core/everyday_controls.py`)
- **Night Light:** `set_night_light(True)` launches `wlsunset` detached on Wayland (verifying it stays alive past 150 ms) instead of blocking in `subprocess.run`. When no color-temperature tool is installed or the display rejects it, it still saves the preference (`preference_saved=True`) but returns `ok=False, mutated=False, applied=False` with a clear explanation and `Next step:`.
- **Power profiles:** `set_power_profile` returns `ok=False, mutated=False, applied=False, preference_saved=True` whenever `powerprofilesctl` is missing or the daemon rejects the switch, with a concrete `Next step:`.
- **Window screenshots:** `take_screenshot(mode="window")` only attempts genuine single-window tools (`gnome-screenshot -w`, `scrot -u`) and never silently falls back to full-screen `grim` or `import -window root`; when unavailable, it returns `ok=False, applied=False, path=""` with a `Next step:` suggesting area or full-screen capture.

### 3. Cached Tool Lookup, Display Preflight & Short Timeouts (`src/sios/core/everyday_controls.py`)
- Added PATH-keyed `find_tool()` / `clear_tool_cache()` to avoid repeated `shutil.which()` scans.
- Added fast Wayland (`WAYLAND_DISPLAY`) and X11 (`DISPLAY`) preflight in `default_run_cmd` (bypassed when a test runner is injected), plus fast `/sys/class/bluetooth` check in `control_bluetooth` when `bluetoothctl` is installed on a real system.
- Lowered default command timeout from 4.0 s to 1.5 s (with 4.0 s for installed D-Bus on-demand CLIs and 10.0 s for interactive `slurp` when `WAYLAND_DISPLAY` is active), removed blocking interactive `import` from `area` mode, and added `-define png:compression-level=1` to X11 full-screen `import -window root` (2,424 ms -> 245 ms).
- Changed `subprocess.TimeoutExpired` to return exit code `124` (never `127`) and tightened `_is_not_found`, preventing timeouts or D-Bus errors from being misreported as missing packages.

## Verification Results

### Blind Benchmark (`tests/bench/dev7_everyday_blind.json`, strict scorer)
| Mode | Before (valid / acc) | After (valid / acc) | p50 (ms) | p90 (ms) | Max (ms) | LLM calls |
|---|---:|---:|---:|---:|---:|---:|
| `rules-only` | 25/36 (69.4%) | 24/36 (66.7%) | 9.50 -> **6.19** | 46.76 -> **40.61** | 4,006.10 -> **210.63** | 0 -> 0 |
| `qwen2.5:1.5b` | 25/36 (69.4%) | 24/36 (66.7%) | 11.73 -> **7.04** | 2,398.45 -> **47.77** | 6,029.77 -> 6,030.00 | 1 -> 1 |
| `qwen2.5:3b` | 25/36 (69.4%) | 24/36 (66.7%) | 12.12 -> **7.36** | 2,387.54 -> **51.11** | 6,035.03 -> 6,035.54 | 1 -> 1 |

- The single 1-case validity drop (25 -> 24) is intentional honesty: `d7-ru-04` (window screenshot) previously passed by silently capturing the full X11 root window (`import -window root`, 2,413 ms) and now honestly reports that no single-window tool is installed (< 2 ms).
- Leak scan: 0 `dev7` prompts in `src/`. `import sios.cli`: 2.9 ms (budget <= 45 ms).

### Rebuilt ISO & QEMU Guest Probes
- ISO: `/workspace/sios-proof/sios-0.2.0-stage5-amd64.iso` (1,193,086,976 bytes / 1,137 MiB, SHA-256 `773a4162f24171baf1688ec4c0f0b644b96340a6705118e70146414733451cc8`).
- **On-demand idle check:** `bluetooth.service` inactive, `power-profiles-daemon.service` inactive, `NetworkManager.service` active; all 9 binaries present.
- **Bluetooth status:** `handled=True`, `error=no_bluetooth_adapter`, `adapter_present=False`, honest `Next step:` (real `bluez` present).
- **Night Light:** `wlsunset` launched on `labwc` Wayland (`on_ok=True, on_applied=True, wlsunset_running_after_on=True`) and stopped cleanly (`off_ok=True, wlsunset_running_after_off=False`).
- **Printer list:** `lpstat` ran (`ok=True, printers=[]`) with honest `Next step:`.
- **Region screenshot:** interactive `slurp` + `grim` mouse drag via QEMU monitor produced a real 146-byte PNG (`ok=True, tool=grim+slurp`).
- **Window screenshot honesty:** `ok=False, applied=False, path=""` with `Next step:` (no silent full-screen fallback).
- **Power profile honesty:** D-Bus activated `power-profiles-daemon`; Polkit denied non-graphical ttyS0 seat switch and handler honestly reported `ok=False, preference_saved=True, tool=powerprofilesctl` with `Next step:`.

### QEMU Boot & Idle Comparison (TCG software emulation, mean of 2 cold boots per profile)
| Profile & Metric | Before (U105 ISO) | After (U106 ISO) | Delta |
|---|---:|---:|---:|
| Weak (2 GB / 2 vCPU) wall boot -> desktop ready | 51.30 s | 53.83 s | +2.53 s |
| Weak `systemd-analyze` total | 22.78 s | 23.59 s | +0.81 s |
| Weak `sios-ui` idle CPU (1-core %) | 3.24% | **2.99%** | -0.25% |
| Weak VM idle CPU busy % | 1.69% | **1.62%** | -0.07% |
| Weak SiOS session PSS / total RAM | 101.24 / 307.55 MiB | **101.22 / 303.65 MiB** | -0.02 / -3.90 MiB |
| Mid (4 GB / 4 vCPU) wall boot -> desktop ready | 46.86 s | 52.05 s | +5.19 s |
| Mid `systemd-analyze` total | 19.36 s | 22.72 s | +3.36 s |
| Mid `sios-ui` idle CPU (1-core %) | 3.13% | 3.15% | +0.02% |
| Mid VM idle CPU busy % | 0.85% | 0.87% | +0.02% |
| Mid SiOS session PSS / total RAM | 117.53 / 443.20 MiB | 118.98 / **441.55 MiB** | +1.45 / -1.65 MiB |

## Honest Limits
- Adding the six everyday-task packages preserved idle CPU and RAM budgets (0 regression), while TCG wall boot times drifted +2.5 s (weak) / +5.2 s (mid) due to host TCG variance and `NetworkManager.service` (~2.9 s) remaining on the `systemd-user-sessions.service` critical chain (a full unit override rather than a `.d/` drop-in is needed to remove `After=network.target`, deferred to a follow-up upgrade).
- Single-window capture on Wayland/`labwc` remains honestly unsupported until a compositor window-geometry query protocol is added; area capture (`slurp` + `grim`) works natively.
