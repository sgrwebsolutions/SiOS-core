# ADR 0116: Privacy-First Clipboard Helper and Offline Everyday Document & PDF Reader

- **Status:** Accepted
- **Date:** 2026-12-27

## Context
Everyday desktop users routinely need two practical, privacy-preserving capabilities without installing third-party cloud utilities or touching the command line:
1. A **Privacy-First Clipboard Helper** that keeps recent clips locally, lets users search, pin, and clean tracking parameters from copied links, pauses on demand, and automatically refuses to record obvious secrets (private keys, bearer/API tokens, password assignments).
2. An **Offline Everyday Document & PDF Reader** that lets users inspect and extract plain text from common documents (`.pdf`, `.docx`, `.odt`, `.txt`, `.md`, `.csv`, `.json`, `.html`, `.xml`, `.log`) strictly inside their standard user folders, and optionally export a collision-safe `.txt` copy without ever overwriting the original.

## Decision
1. **`src/sios/core/clipboard_vault.py`**:
   - 100%-local clipboard history stored under `SIOS_HOME/clipboard_history.json` with atomic `0o600` writes (max 50 items, max 64 KiB per item).
   - `looks_sensitive(text)` detects PEM headers, bearer/API/JWT token patterns, and `password=` / `passphrase=` assignments, automatically skipping sensitive strings (`skipped_sensitive=True`).
   - `set_clipboard_paused(paused)`, `clean_paste_text(text)` (strips `utm_*`, `fbclid`, `gclid`, `mc_cid`, `mc_eid` tracking query parameters and redundant whitespace), deduplicated `add_clipboard_item()`, `list_clipboard_items()`, `toggle_pin_item()`, `delete_clipboard_item()`, and two-step single-use `confirm_token` clear (`preview_clear_clipboard` -> `execute_clear_clipboard`).
2. **`src/sios/core/doc_reader.py`**:
   - Enforces the Audit 4 user-folder allowlist (`~/Desktop`, `~/Documents`, `~/Downloads`, `~/Pictures`, `~/Music`, `~/Videos`, and `SIOS_HOME`), refusing symlinks, path traversal, hidden/secret paths, non-regular files, and files over 50 MiB.
   - Extracts `.pdf` via `pdftotext`/`pdfinfo` (`shell=False`, 10 s timeout, graceful fallback when `poppler-utils` is absent), `.docx`/`.odt` via stdlib `zipfile` + `xml.etree.ElementTree` with a 10 MiB uncompressed read cap against zip bombs, and text/HTML/XML formats in pure Python.
   - Provides read-only `inspect_document()` and two-step collision-safe `.txt` export (`preview_export_text` -> `execute_export_text`, `0o600` atomic write).
3. **API, Breath UI, CLI, and Chat Router**:
   - Authenticated local endpoints in `src/sios/ui/clip_doc_api.py` wired into `src/sios/ui/web_shell.py` behind loopback + `X-SiOS-Token`.
   - Lazy Breath UI cards added inside existing **Rewind & Focus** (Clipboard Helper) and **Files** (Everyday Document Reader) tabs — 12 top-level tabs unchanged, 0 eager fetches on initial page load, strictly `createElement`/`textContent`.
   - Lazy-imported CLI subcommands `sios clip [list|add|clean|pause]` and `sios read-doc <path>` (`--json` supported, CLI import time kept <= 80 ms).
   - Read-only plain-English intents added to `src/sios/core/chat_router.py`.

## Consequences
- Users gain a local, secret-aware clipboard history and offline document/PDF reader with zero external network dependencies and strict Audit 4 folder boundaries.
- Protected core manifest (`src/sios/core/protected_manifest.json`) is regenerated to cover the new core and UI modules.
