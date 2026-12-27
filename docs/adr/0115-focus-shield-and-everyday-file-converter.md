# ADR 0115: Focus & Distraction Shield and Instant Everyday File Converter

- **Status:** Accepted
- **Date:** 2026-12-27

## Context
Everyday users frequently need two calm, zero-friction capabilities without opening a terminal or hunting for sketchy online websites:
1. A one-click **Focus & Distraction Shield** that quiets notifications and switches comfort/layout/power settings for a timed session, then cleanly restores everything when the timer finishes or stops — without root privileges or `/etc/hosts` edits.
2. An **Instant Everyday File Converter** that converts common text, Markdown, HTML, CSV, JSON, and image files completely offline without ever overwriting the user's original file.

## Decision
1. **`src/sios/core/focus_shield.py`**:
   - 100%-local, user-space reversible focus session manager stored in `SIOS_HOME/focus_state.json` and `SIOS_HOME/focus_history.json` (atomic writes, `0o600` permissions).
   - Safe duration clamping (5–240 minutes), presets (`quiet`, `deep`, `reading`), automatic snapshotting of current reversible settings via `human_settings`, and exact restoration on stop or automatic expiry.
2. **`src/sios/core/file_converter.py`**:
   - Enforces the Audit 4 user-folder allowlist (`~/Desktop`, `~/Documents`, `~/Downloads`, `~/Pictures`, `~/Music`, `~/Videos`, and `SIOS_HOME`), rejecting symlinks, path traversal, hidden/secret paths, non-regular files, and files over 50 MiB.
   - Pure-Python conversions (`md->txt`, `md->html` with strict `html.escape` and inline CSS only, `txt->md`, `html->txt` via stdlib `html.parser`, `csv<->json`, `json->txt`) plus optional Pillow image conversions (`png`, `jpg`, `jpeg`, `webp`, `bmp`) with graceful fallback when Pillow is absent.
   - Collision-safe output naming (never overwrites originals), two-step single-use `confirm_token` (`preview_conversion` -> `execute_conversion`), and one-click `undo_conversion(undo_id)` recorded in `SIOS_HOME/convert_history.json` (`0o600`).
3. **API, Breath UI, CLI, and Chat Router**:
   - Authenticated local endpoints (`/api/focus`, `/api/focus/start`, `/api/focus/stop`, `/api/convert/formats`, `/api/convert/preview`, `/api/convert/run`, `/api/convert/undo`) behind loopback + `X-SiOS-Token`.
   - Lazy Breath UI cards added inside existing **Rewind & Focus** and **Files** tabs (12 top-level tabs unchanged, 0 eager fetches on initial page load, strictly `createElement`/`textContent`).
   - Lazy-imported CLI subcommands `sios focus` and `sios convert` (`--json` supported, CLI import time kept <= 80 ms).
   - Read-only/preview plain-English intents added to `src/sios/core/chat_router.py`.

## Consequences
- Users get calm distraction control and offline file conversion with guaranteed reversibility and zero external dependencies.
- Protected core manifest (`src/sios/core/protected_manifest.json`) is regenerated to cover the new core and UI modules.
