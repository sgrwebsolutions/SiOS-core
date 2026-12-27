# ADR 0111: Download Guardian & Offline Mini-Tool Maker

## Status
Accepted

## Context
Regular users should never have to guess whether a downloaded file is safe or disguised (for example, an executable renamed `.pdf`, a double extension like `invoice.pdf.exe`, or a ZIP archive containing zip-slip traversal paths), nor should they need technical skills or internet access to build small everyday tools like a Pomodoro timer, unit converter, expense splitter, packing checklist, or focus breathing timer.

## Decision
1. **Download Guardian (`src/sios/core/download_guardian.py`)**:
   - Inspects only regular files strictly inside the 6 Audit 4 allowlisted user folders (`Downloads`, `Desktop`, `Documents`, `Pictures`, `Music`, `Videos`), resolving real paths and refusing symlinks, hidden files/segments, secret paths, and paths outside the allowlist.
   - Uses bounded header magic-byte detection, streamed SHA-256 hashing, execute-bit inspection, extension-spoofing/double-extension checks, and bounded read-only ZIP central-directory peeking (never extracts, never executes, zero `sudo`).
   - Returns a plain-English verdict (`safe_document`, `caution_installer`, or `warning_mismatch`), concrete next steps, and a single-use `confirm_token` for reversible quarantine into `SIOS_HOME/quarantine/<batch_id>/` (mode `0o600`) with collision-safe restore.
2. **Offline Mini-Tool Maker (`src/sios/core/mini_tool_forge.py`)**:
   - Generates self-contained single-file HTML mini-apps offline in `SIOS_HOME/mini_tools/<tool_id>.html` (`0o600`) with metadata in `index.json` (`0o600`) across 5 everyday templates (`pomodoro`, `unit_converter`, `expense_splitter`, `packing_checklist`, `breathing_timer`).
   - Enforces a strict `Content-Security-Policy` (`default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'`), 100% DOM-safe `createElement`/`textContent` rendering (zero `innerHTML`, zero external CDNs), script-safe JSON escaping for user prompts, and two-step single-use `confirm_token` deletion.
3. **Authenticated API, Lazy Breath UI, CLI & Chat Router**:
   - Wired behind `127.0.0.1` + `X-SiOS-Token` + `Host`/`Origin` validation (`/api/guardian/check`, `/api/guardian/quarantine`, `/api/guardian/restore`, `/api/minitools`, `/api/minitools/create`, `/api/minitools/delete`).
   - Exposed as a lazy card inside the existing **Privacy & Kernel** Control Center tab (12 tabs unchanged, 0 eager fetches), previewing generated mini-tools strictly inside `<iframe sandbox="allow-scripts">` (no `allow-same-origin`).
   - Exposed via lazy-imported CLI commands `sios check-download` and `sios minitool` (CLI import <= 80 ms) and read-only chat router intents.

## Consequences
- Users gain plain-English download safety inspection with reversible quarantine and sub-second offline mini-app creation while preserving every Audit 4 security boundary.
