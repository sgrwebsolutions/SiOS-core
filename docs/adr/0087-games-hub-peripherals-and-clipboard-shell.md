# ADR 0087: Live Games Compatibility Hub, Linux Peripherals & Secret-Safe Clipboard in Breath Evolved

- **Status:** Accepted
- **Date:** 2026-12-26

## Context

SiOS already contains real backend subsystems for ProtonDB/anti-cheat game compatibility (`src/sios/games/`), Linux hardware peripheral detection (`src/sios/hw_autopilot/peripherals.py`), and the Secret-Safe Clipboard (`src/sios/workspace/clipboard.py`). To surface them honestly inside the Breath Evolved Control Center without duplicating logic, violating privacy invariants, or pre-installing game stores, we need a modular, fail-closed API and on-demand drawer tab.

## Decision

1. **Modular API (`src/sios/ui/games_clipboard_api.py` + route wiring in `src/sios/ui/web_shell.py`):**
   - `GET /api/games/live` — real GPU/driver/Vulkan/Proton/Wine detection, honest installed store detection (never pre-installing stores; `PREINSTALLED_STORES_DEFAULT` remains empty), SHA-256 / Ed25519 ProtonDB dataset verification status, and built-in + local per-game recipes.
   - `GET /api/games/check?q=<title>` — read-only lookup against the signed local ProtonDB dataset and per-game recipe matcher returning compatibility tier, anti-cheat verdict (with alternatives for kernel-blocked titles), compatibility runner choice, and a non-destructive dry-run readiness plan.
   - `GET /api/peripherals/status` — honest Linux sysfs/proc/dev probe (`/proc/asound/cards`, `/proc/bus/input/devices`, `/sys/class/drm`, `/sys/bus/usb/devices`, `/sys/class/power_supply`, `/sys/class/bluetooth`, plus `hw_autopilot/peripherals.py` capture/display/printer/Bluetooth helpers) that accurately reports headless/minimal systems without faking hardware.
   - `GET /api/clipboard/status` — Secret-Safe Clipboard metadata and defense-in-depth redacted previews ensuring private keys, API tokens, JWTs, and passwords are never exposed.
   - `POST /api/clipboard/clear` — fail-closed gated by `WebConfirmationStore` single-use action+target-bound `approval_token` + `PermissionBroker`; blind `{"confirmed": true}` requests are rejected with HTTP 403.

2. **Breath Evolved `Games & Devices` Tab (`src/sios/ui/web/index.html`, `control_center.js`):**
   - Added inside the on-demand Control Center drawer (default Breath Evolved canvas remains clean and drawer closed on load).
   - Zero `innerHTML` with API data (strictly `createElement`, `textContent`, `replaceChildren`), zero external CDNs.
   - Live game compatibility search form, honest peripherals summary, and two-step frosted-glass confirmation modal for clearing clipboard history.

## Verification

- Added `tests/test_games_devices_clipboard_shell.py` covering live HTTP endpoints, Ed25519 dataset verification, anti-cheat blocking, unknown titles, secret non-exposure, fail-closed 403 rejection of blind/wrong/replayed tokens, Python 3.10 AST/modularity checks, and headless Chrome verification across desktop (1440x900), tablet (1024x768), and mobile (390x844) with 0 console errors, 0 page errors, and 0 horizontal overflow.
