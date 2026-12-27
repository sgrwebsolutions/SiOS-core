# ADR 0112: Plain-English Connected Device Helper & Offline Human Phrasebook

## Status
Accepted

## Context
Non-technical users switching to a Linux-based OS should never have to decode `/dev/sdb1`, `/sys/class/drm/card0-HDMI-A-1`, or `lsusb` output just to know what is plugged into their PC, nor should they have to memorize commands or search online to discover what they can ask SiOS in plain English.

## Decision
1. **Plain-English Connected Device Helper (`src/sios/core/device_helper.py`)**:
   - Performs strictly read-only inspection (zero `sudo`, zero fabricated hardware, graceful degradation on headless/container hosts) across:
     - Removable / USB drives via `/sys/block/*/removable`, `/sys/block/*/size`, and `/proc/mounts` (with path overrides for deterministic testing), reporting human-readable size, mount path, and safe next-step hints (`"Open with Old-OS Importer"`, `"Scan before opening"`).
     - Displays / monitors via `/sys/class/drm/card*-*/status` and `modes`, reporting connected resolutions or honestly stating `"No physical display detected on this headless host"`.
     - Cameras (`/dev/video*`), Bluetooth adapters (`/sys/class/bluetooth/*`), and read-only audio (`wpctl`/`pactl` when installed).
   - Provides `get_connected_devices_summary()` and `answer_device_question(query)`.
2. **Offline "What Can I Ask?" Human Phrasebook (`src/sios/core/phrasebook.py`)**:
   - Curates 25 verified plain-English phrases across 7 everyday categories (`Files & Tidy`, `Apps & Games`, `Fix & Speed`, `Comfort & Modes`, `Privacy & Undo`, `Workspaces & Habits`, `Connected Devices`).
   - `get_phrasebook(mode=None)` reads active `workspace_mode` (`Talk`/`Hybrid`/`Manual`) and highlights starter phrases for that mode.
   - `search_phrases(query, limit=12)` runs fast deterministic token/prefix/edit-distance-1 fuzzy matching 100% offline (< 5 ms).
3. **Authenticated Local API, Lazy Breath UI, CLI & Chat Router**:
   - Exposes `GET /api/devices/summary` and `GET /api/phrasebook` behind `127.0.0.1` + `X-SiOS-Token` + `Host`/`Origin` validation (`src/sios/ui/device_phrasebook_api.py`).
   - Adds a lazy-loaded **Connected Devices & What Can I Ask?** card inside the existing **Games & Devices** Control Center tab (12 tabs unchanged, 0 eager fetches on initial page load, 100% `createElement`/`textContent` DOM safety, one-tap phrase chips filling the Breath chat input).
   - Exposes lazy-imported CLI commands `sios devices` and `sios phrases` (CLI import <= 80 ms) and read-only chat router intents.

## Consequences
- Users get honest, calm answers about connected hardware and instant offline discovery of every SiOS capability in plain English without adding any startup latency, extra tabs, or privilege requirements.
