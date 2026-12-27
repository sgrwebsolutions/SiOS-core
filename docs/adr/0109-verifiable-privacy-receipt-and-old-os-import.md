# ADR 0109 — Verifiable "Prove My Privacy" Receipt & Optional Reversible Old-OS File Importer

- **Status:** Accepted
- **Date:** 2026-12-27

## Context
Non-technical users want two concrete assurances when trying or living on SiOS:
1. **Verifiable privacy proof** they can read in plain English *and* independently check via a SHA-256 fingerprint — without fabricated numbers, external trackers, or `sudo`.
2. **Optional, zero-pressure old-OS file migration** that previews first, never modifies or deletes anything on the old OS, strictly refuses sensitive paths and symlinks, copies into tidy allowlisted subfolders, and supports one-click Undo.

## Decision
1. **Verifiable Privacy Proof Receipt (`src/sios/core/privacy_receipt.py`)**:
   - `generate_privacy_receipt()` walks real `SIOS_HOME` state files without following symlinks, reporting real sizes, mtimes, and POSIX permission bits (flagging any file looser than `0o600`).
   - Reports real local-only status: `0` telemetry bytes sent (no telemetry beacon), `127.0.0.1` web shell loopback binding, real Ants P2P / Borrow Power config (defaulting honestly to `disabled`), and real protected core manifest integrity (`healthy: bool`).
   - Emits a 3-sentence plain-English summary, structured `PASS`/`WARN` checks, and a deterministic `receipt_sha256` over the canonicalized receipt payload.
   - `request_export_receipt()` / `export_privacy_receipt(confirm_token)` enforce a two-step single-use `confirm_token` before atomically writing `~/Documents/SiOS-Privacy-Receipt-<YYYY-MM-DD>.txt` (strictly inside the Audit 4 `Documents` allowlist, symlink-safe via `os.path.realpath`, collision-safe, `0o600`).
2. **Optional Old-OS File Importer (`src/sios/core/old_os_import.py`)**:
   - `preview_old_os_import(source_root, categories=None)` resolves `source_root` via `os.path.realpath`, refuses system roots (`/`, `/etc`, `/proc`, `/sys`, etc.) and the live home directory, walks only the 6 standard user folders (`Documents`, `Downloads`, `Pictures`, `Music`, `Videos`, `Desktop`), skips all symlinks and hidden files/dirs, refuses sensitive paths (`AppData`, `Keychains`, `NTUSER.DAT`, `.ssh`, `.gnupg`, `.aws`, `.env`, `Cookies`, `Login Data`, etc.), and issues a single-use `confirm_token` bound to `(source_root, selected_categories, plan_hash)`.
   - `apply_old_os_import(confirm_token)` copies only regular files into `~/<Category>/Imported-From-Old-OS/` with collision-safe naming (never overwriting, never touching the old OS) and writes a reversible batch receipt to `SIOS_HOME/old_os_import_history.json` (`0o600`).
   - `undo_old_os_import(batch_id=None)` removes only the newly copied files recorded in the batch (verifying each path is still inside the allowlisted `Imported-From-Old-OS/` folder and symlink-safe) and removes empty created directories.
3. **API, UI, CLI, Chat Router & Manifest**:
   - Authenticated local endpoints (`GET /api/privacy/receipt`, `POST /api/privacy/receipt/export`, `POST /api/import/preview`, `POST /api/import/apply`, `POST /api/import/undo`) in `src/sios/ui/privacy_import_api.py` + `web_shell.py`.
   - Lazy-loaded card inside the existing **Privacy & Kernel** tab (12 tabs unchanged, 0 eager fetches on initial load, 100% `createElement`/`textContent` DOM safety, 0 external CDNs).
   - Lazy CLI subcommands `sios privacy-receipt` and `sios import-old-os` keeping CLI import time <= 80 ms.
   - Chat router intents for `"prove my privacy"`, `"what data leaves my pc"`, `"show my privacy receipt"`, and `"import files from my old os"`.
   - Regenerated `src/sios/core/protected_manifest.json` with `healthy=True` and 0 mismatches.
