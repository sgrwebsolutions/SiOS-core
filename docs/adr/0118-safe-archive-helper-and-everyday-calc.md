# ADR 0118: Safe Archive & Zip Helper and Offline Everyday Math, Unit & Timezone Calculator

## Status
Accepted (2026-12-27)

## Context
Everyday desktop users frequently need to inspect or unpack downloaded archives (`.zip`, `.tar.gz`, etc.), bundle files into a clean `.zip`, and perform quick math, percentage, unit, or timezone conversions without relying on cloud calculators or risking zip-slip / zip-bomb attacks.

## Decision
1. **Safe Archive & Zip Helper (`src/sios/core/archive_helper.py`)**:
   - Strictly enforces the Audit 4 user-folder allowlist (`~/Desktop`, `~/Documents`, `~/Downloads`, `~/Pictures`, `~/Music`, `~/Videos`, plus `SIOS_HOME`), refusing symlinks, `..` traversal, hidden/secret paths, non-regular files, and compressed archives over 100 MiB.
   - Uses Python stdlib only (`zipfile`, `tarfile`) for `.zip`, `.tar`, `.tar.gz`, `.tgz`, `.tar.bz2`, and `.tar.xz`.
   - Protects against zip-slip, tar-slip, and zip-bombs: caps member count (`<= 1000`), caps total uncompressed size (`<= 256 MiB`), rejects absolute paths, `..` components, Windows drive prefixes, symlinks/hardlinks/FIFOs/devices, and streams extraction in 64 KiB chunks with live byte-budget enforcement.
   - Provides read-only `inspect_archive`, collision-safe `preview_extract_archive` / `execute_extract_archive`, `preview_create_zip` / `execute_create_zip` (all writes gated by single-use `confirm_token`), and reversible `undo_archive_action` moving newly created archives or extracted folders into `SIOS_HOME/trash/archive-<id>/` (history stored in `SIOS_HOME/archive_history.json` with `0o600` permissions).
2. **Offline Everyday Math, Unit & Timezone Calculator (`src/sios/core/everyday_calc.py`)**:
   - 100%-offline pure-Python evaluator with zero network calls and zero `eval()`/`exec()`.
   - Safe AST arithmetic (`+`, `-`, `*`, `/`, `//`, `%`, `**` with exponent clamped `<= 1000`), percentages (`"15% of 240"`, `"add 20% to 80"`, `"split 185 by 4"`), unit conversions (length, mass, temperature, volume, data, speed, time), and world clock / timezone conversions via stdlib `zoneinfo.ZoneInfo`.
   - Keeps the last 20 calculations in `SIOS_HOME/calc_history.json` (`0o600`).
3. **API, Breath UI, CLI, and Chat Router**:
   - Authenticated local endpoints in `src/sios/ui/archive_calc_api.py` wired into `src/sios/ui/web_shell.py` behind loopback + `X-SiOS-Token`.
   - Lazy Breath UI cards added inside existing **Files** (Safe Archive & Zip Helper) and **Rewind & Focus** (Everyday Calculator & World Clock) tabs — 12 top-level tabs unchanged, 0 eager fetches on initial page load, strictly `createElement`/`textContent`.
   - Lazy-imported CLI subcommands `sios archive [inspect|extract|zip|undo]` and `sios calc <query>` (`--json` supported, CLI import time kept <= 80 ms).
   - Read-only plain-English intents added to `src/sios/core/chat_router.py`.

## Consequences
- Users can safely inspect, extract, and create archives and run everyday math, unit, and timezone queries completely offline with zero risk of zip-slip, arbitrary code execution, or accidental deletion of original files.
- Protected core manifest (`src/sios/core/protected_manifest.json`) is regenerated to cover the new core and UI modules.
