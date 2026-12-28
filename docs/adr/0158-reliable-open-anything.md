# ADR 0158: Reliable Open Anything End-to-End (Upgrade 82)

- **Status:** Accepted
- **Date:** 2026-12-28

## Context
SiOS's core promise is "Open Anything" — opening everyday documents, archives, URLs, Linux apps, Windows installers (`.exe`, `.msi`), macOS bundles (`.dmg`, `.pkg`), and portable Linux packages (`.AppImage`, `.deb`, `.rpm`, `.flatpakref`) smoothly from both chat and the native GTK4 desktop Files view.

Previously:
- `detect.py` did not recognize `http://`/`https://` URLs, did not skip secret paths during bare-filename searches, and did not disambiguate when multiple user folders contained the same filename.
- `resolve.py` launched `.AppImage` without confirmation, left `.rpm` and `.flatpakref` unhandled, did not extract safe archives into a clean subfolder, and did not wire `WEB_APPS` fallbacks (Notion, Figma, WhatsApp, etc.) into the app ladder.
- `chat_router.py` only returned a read-only `plan_open_anything` preview for file requests instead of opening safe files or guiding executables through confirmation.
- `ui/app.py` and `ui/manual.py` called `open_anything(str(path))` without `NativeConfirmBridge` or inline desktop feedback.

## Decision
Connect and harden the existing `src/sios/opener/` machinery rather than adding a parallel system:

1. **Detection & Safe Lookup (`src/sios/opener/detect.py`, `catalog.py`):**
   - Detect `http://`/`https://` URLs as `kind="url"`.
   - Add `find_matching_files()` to search `~/Downloads`, `~/Documents`, `~/Desktop`, `~`, and CWD safely (skipping `is_secret_path()` on bare-name searches, supporting case-insensitive fallback, and returning `kind="ambiguous"` with all matches when multiple files share a name).
   - Expand `FLATPAK_APPS` and `WEB_APPS` with Telegram, Signal, WhatsApp Web, Zoom Web, Google Docs, Gmail, and Trello Web.

2. **Resolution, Safe Archive Extraction & Safety Gates (`src/sios/opener/resolve.py`):**
   - Require explicit confirmation before making `.AppImage` executable or running it, before installing `.deb`/`.rpm`/`.flatpakref`, and before installing Wine or running `.exe`/`.msi`. Fail closed when no approval is given.
   - Extract safe `.zip`, `.tar.gz`, `.tgz`, `.tar`, `.7z`, and `.rar` archives into a clean subfolder with per-member resolved-path traversal checks (zero zip-slip) on top of `scan_file_safety()`.
   - Give honest, plain-English macOS (`.dmg`/`.pkg`/`.app`) explanations noting why macOS Mach-O binaries cannot run natively on Linux and recommending recognized Linux-native, Flatpak, or web alternatives (plus readable-file extraction).
   - Wire `WEB_APPS` as the `web_app` strategy in `Opener._ladder` for `kind="app"`.

3. **Chat & Native GTK4 Desktop Integration (`chat_router.py`, `pending_confirm.py`, `native_chat.py`, `manual.py`, `app.py`):**
   - Route safe read-only file opens, URLs, safe archives, and known apps directly through `open_anything`, while gating executables and downloaded packages behind a clear yes/no confirmation (`open_anything_execute`) + out-of-band `NativeConfirmBridge` / `NativeApprovalVerifier` approval (fail closed without UI).
   - Expand `_HIGH_RISK_PROMPT_RE` and `_SENSITIVE_CONFIRM_RE` to cover downloaded executables and packages.
   - Wire native Files view clicks and double-clicks in `ui/app.py` through `open_anything(..., confirm=bridge.confirm)` off the GTK main thread with an inline feedback banner.

## Consequences
- Every file category works reliably end to end across chat and the native Files view with clear plain-English feedback.
- All Audit 1–5 safety invariants (out-of-band native approval, fail-closed execution, `is_secret_path()`, zip-slip/zip-bomb refusal, zero `sudo`, zero `shell=True`) remain intact and strengthened.
