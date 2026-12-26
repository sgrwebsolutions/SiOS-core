# ADR 0080: Smart Files (FTS5 Search, Cleanup Preview/Undo) & Universal "Open Anything" Inspector in Breath Evolved

- **Status:** Accepted
- **Date:** 2026-12-26

## Context

SiOS already includes a 100% local SQLite FTS5 file index (`src/sios/files/index.py`), Rewind-backed folder cleanup and duplicate analysis (`src/sios/files/organizer.py`), magic-byte format detection and archive-bomb safety inspection (`src/sios/opener/detect.py`, `security.py`, `universal.py`), Preview-before-doing (`src/sios/core/preview.py`), and fail-closed `PermissionBroker` authorization (`src/sios/security/broker.py`).

We needed to wire these subsystems cleanly into the Breath Evolved web shell (`src/sios/ui/web_shell.py`) and Control Center drawer without duplicating logic, weakening path security, or cluttering the default landing canvas.

## Decision

1. **Modular Hardened Files & Open-Anything API (`src/sios/ui/files_api.py` + `src/sios/ui/web_shell.py`):**
   - Added symlink-safe path validation (`is_forbidden_secret_path` / `validate_safe_path`) on every file endpoint using `os.path.realpath` and `sios.security.guard.is_secret_read_path`, hard-denying secret/credential folders (`.ssh`, `.gnupg`, `.aws`, `.kube`, `.config/gh`, `sealed_keys`, `keys`, `/etc/shadow`, etc.) and symlinks pointing into them with HTTP 403.
   - `GET /api/files/search?q=...&limit=...` (and hardened `POST /api/files/search`) runs local SQLite FTS5 search and auto-filters any secret-folder hits.
   - `POST /api/files/open-inspect` inspects real magic bytes (`sniff`, `detect`) and runs `scan_file_safety` (zip-bomb, ZipSlip, polyglot, mislabeled executable, and dropper checks) plus `inspect_macos_dmg_or_pkg` / `inspect_linux_package_or_portable` without executing the file.
   - `POST /api/files/cleanup-preview` runs read-only dry-run folder organization and duplicate detection (zero disk mutation) and returns a `core/preview.py` Preview-before-doing report with Rewind readiness and byte savings.
   - `POST /api/files/cleanup-apply` and `POST /api/files/cleanup-undo` are fail-closed gated by `PermissionBroker` and explicit confirmation (`confirmed: true`), create a Rewind checkpoint before any disk mutation, and persist atomic mode-0600 undo receipts.

2. **5th Tab ("Files") in Breath Evolved Control Center (`index.html`, `control_center.js`, `control_center.css`):**
   - Preserves the untouched default landing view (drawer hidden on load).
   - Provides local FTS5 file search (with one-click Inspect), the Open Anything magic-byte inspector, and Downloads cleanup Preview / Apply (with Rewind) / Undo controls using strictly XSS-safe DOM APIs (`createElement`, `textContent`, `replaceChildren`; zero `innerHTML`, zero external CDNs).

3. **Verification (`tests/test_files_and_open_anything_shell.py`):**
   - Live HTTP tests for FTS5 search, secret-path & symlink-to-secret HTTP 403 enforcement, magic-byte detection (`.exe`, `.AppImage`, Linux ELF, plain text) and zip-bomb refusal, strictly read-only cleanup preview, fail-closed `PermissionBroker` apply/undo gating, and exact directory restoration via Rewind.
   - Headless Chrome verification across desktop (1440×900), tablet (1024×768), and mobile (390×844) viewports with 0 console errors and 0 page errors.

## Consequences

- Everyday file search, universal file inspection, and Rewind-safe folder cleanup are accessible on demand in Breath Evolved with strict symlink-safe secret-folder denial and fail-closed mutation gates.
