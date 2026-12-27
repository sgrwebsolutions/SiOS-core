# ADR 0120: Plain-English Battery, Thermal & Startup Speed Advisor & Offline PDF Combiner & Splitter

- **Status:** Accepted
- **Date:** 2026-12-27

## Context
Everyday users often ask why their laptop battery drains quickly, whether their PC is running too hot, or why login feels sluggish — without wanting to decipher raw sysfs counters or daemon logs. Likewise, combining two PDFs or pulling out a few pages is one of the most common daily document tasks, yet users often upload sensitive documents to third-party websites because no simple, safe offline tool is built in.

## Decision
1. **Plain-English Battery, Thermal & Startup Speed Advisor (`src/sios/core/power_startup.py`):**
   - 100%-read-only, zero-`sudo` advisor accepting optional `sys_root`, `proc_root`, and `home_dir` overrides for deterministic testing.
   - Reads Linux sysfs battery sensors (`BAT*`, `AC*`) for charge %, status, battery health %, cycle count, and power draw in Watts, returning a plain-English verdict (`Healthy`, `Aging`, or `Desktop / AC only`).
   - Reads thermal zones and `hwmon` temperature inputs (filtering bogus/negative values) for hottest sensor and verdict (`Cool` < 65 C, `Warm` 65-82 C, `Hot` > 82 C, or `No sensors reported` on VMs).
   - Reads `/proc/uptime`, `/proc/loadavg`, and enabled `~/.config/autostart/*.desktop` entries without ever blocking on `systemd-analyze`, producing a headline and actionable zero-jargon recommendations.
2. **Offline Everyday PDF Combiner & Splitter (`src/sios/core/pdf_toolkit.py`):**
   - Strictly enforces the Audit 4 user-folder allowlist (`Desktop`, `Documents`, `Downloads`, `Pictures`, `Music`, `Videos`, and `SIOS_HOME`), refusing symlinks, `..` traversal, hidden/secret paths, non-regular files, non-`.pdf` files, and files > 50 MiB.
   - Uses `poppler-utils` (`pdfinfo`, `pdfunite`, `pdfseparate`) via `subprocess.run(..., shell=False, timeout=20)` with a clean non-crashing error if any binary is missing.
   - Never overwrites originals: writes collision-safe new `.pdf` files beside the first source (or an allowlisted `output_dir`), requires single-use `confirm_token`s, and records `0o600` undo history moving newly created PDFs into `SIOS_HOME/trash/pdf-<id>/`.
3. **API, Lazy Breath UI, Lazy CLI, and Chat Router:**
   - Authenticated loopback endpoints `GET /api/power-startup` and `POST /api/pdf/{inspect,merge/preview,merge/run,split/preview,split/run,undo}` in `src/sios/ui/power_pdf_api.py` and `src/sios/ui/web_shell.py`.
   - Lazy cards `#cc-power-startup-card` (inside **Health & Activity**) and `#cc-pdf-toolkit-card` (inside **Files**) — 12 top-level tabs unchanged, 0 eager fetches on initial load, `createElement`/`textContent` only.
   - Lazy-imported CLI commands `sios power-check` and `sios pdf [inspect|merge|split|undo]` (keeping CLI import time <= 80 ms) plus read-only/preview plain-English intents in `chat_router.py`.

## Verification
- Unit, API, CLI, chat-router, and headless Chrome UI tests in `tests/test_power_and_pdf.py`.
- Audit 2-4 attack tests, full unit suite, Go USB-maker tests, E2E suite, and `verify_protected_core()` manifest check.
