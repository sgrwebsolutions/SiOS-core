# ADR 0113: Safe Share Privacy Scrubber & 100%-Offline Everyday Text Helper

- **Status**: Accepted
- **Date**: 2026-12-27

## Context
Everyday PC users regularly need to share photos or a handful of documents without accidentally leaking hidden camera EXIF/GPS location data or learning terminal `zip` flags. They also frequently paste private notes, checklists, or messages into random online "text cleaner" or "redactor" sites just to format a list or mask an email or API key.

## Decision
1. **Safe Share Privacy Scrubber & File Bundler (`src/sios/core/safe_share.py`)**:
   - Enforces strict Audit 4 path boundaries: operates only on regular files inside the 6 allowlisted user folders (`Downloads`, `Desktop`, `Documents`, `Pictures`, `Music`, `Videos`), resolving symlinks via `os.path.realpath` and refusing symlinks, hidden files/segments (`.` prefix), secret paths (`~/.ssh`, `~/.gnupg`, `/etc`, `..`), and oversized files.
   - Pure-Python JPEG (`APP1` EXIF/XMP/GPS, `APP13` IPTC, `COM`) and PNG (`tEXt`, `zTXt`, `iTXt`, `eXIf`) metadata inspection and stripping with zero external binaries and zero Pillow dependency.
   - Never modifies or deletes originals: creates a collision-safe `<stem>-clean.<ext>` copy beside the original, or a flat-named `~/Documents/SiOS-Shared-<slug>.zip` bundle, gated by single-use `confirm_token`s.
   - Records receipts in `SIOS_HOME/share_history.json` (`0o600`) with one-click `undo_last_share()` that removes only the newly generated copy or zip.
2. **100%-Offline Everyday Text Helper (`src/sios/core/text_helper.py`)**:
   - Deterministic offline transformations (`clean_text`, `extract_checklist`, `summarize_stats`, `redact_secrets`) with bounded input size (200,000 chars), zero network calls, and zero fabricated prose.
3. **Local API, Lazy Breath UI, CLI & Chat Router**:
   - Added authenticated `POST /api/share/{inspect,clean-copy,bundle,undo}` and `POST /api/text/transform` endpoints in `src/sios/ui/share_text_api.py` + `src/sios/ui/web_shell.py`.
   - Added a lazy, user-triggered **Safe Share & Offline Text Helper** card inside the existing **Privacy & Kernel** tab (12 tabs unchanged, 0 eager fetches, 100% `document.createElement` + `textContent`, 0 `innerHTML`).
   - Added lazy-imported CLI commands `sios safe-share` and `sios text-helper`, plus read-only chat router intents in `src/sios/core/chat_router.py`.

## Verification
- Unit, HTTP auth, CLI, chat router, headless Chrome (12 tabs, 0 eager fetches, XSS-safe DOM, 0 console/page errors), Python 3.10 AST, function length <= 250 lines, and `protected_manifest.json` integrity (`healthy=True`, 0 mismatches) verified in `tests/test_safe_share_and_text_helper.py`.
- `src/sios/core/protected_manifest.json` regenerated and verified `healthy=True`.

## Related: sending files to people (Upgrade 121 / ADR 0194)

Safe Share still prepares private local copies and bundles. Upgrade 121 adds delivery to a person on top of the same path checks: nearby SiOS device, desktop mail app draft, or a one-time local share link, always after an explicit confirmation. See ADR 0194.

