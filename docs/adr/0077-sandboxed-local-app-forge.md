# ADR 0077: Sandboxed Local App Forge ("Ask for an App, Get an App")

- **Date:** 2026-12-26
- **Status:** Accepted

## Context

SiOS already included an initial offline app-template maker (ADR 0047), fail-closed Bubblewrap (`bwrap`) isolation (ADR 0073), sealed Ed25519 key storage via `KeySealManager` (ADR 0070/0074), Preview-Before-Doing diffs (ADR 0075), and live Breath Evolved shell telemetry (ADR 0076). However, turning a plain-language request into a real, hosted local mini-app inside Breath Evolved still lacked:

1. A fail-closed offline App Forge pipeline combining static exfiltration/CDN analysis with real `bwrap --unshare-net` smoke verification before anything touches `$SIOS_HOME/apps/`.
2. Cryptographic bundle integrity (SHA-256 of every file + Ed25519 signature over `manifest.json` backed by `KeySealManager`) verified on every load and HTTP request.
3. Strict CSP-isolated hosting in Breath Evolved (`/apps/<app_id>/`), live `/api/apps` management routes, `PermissionBroker`-gated deletion with Rewind checkpoints, and a modular `sios app` CLI.

## Decision

1. **Sandboxed Local App Forge (`src/sios/apps/forge.py` & `src/sios/apps/forge_builders.py`):**
   - Generates self-contained, zero-CDN offline apps stored under `$SIOS_HOME/apps/<app_id>/` (`index.html` for web mini-apps or `main.py` for CLI tools, plus signed `manifest.json`).
   - Supports optional local LLM generation via `BrainManager` / local Ollama when explicitly requested (`use_llm=True`), backed by genuinely functional offline builders for common everyday apps: Pomodoro/focus timer, Markdown notes with local search, unit/currency calculator, habit/task tracker, generic custom mini-app scaffold, and Python CLI tools.
   - **Fail-Closed Verification Pipeline:**
     - `analyze_app_safety()`: rejects external URLs (`http://`, `https://`, `ws://`, `wss://`, protocol-relative `//...`), `<script src=...>`, `fetch()`, `XMLHttpRequest`, `WebSocket`, `eval()`, network/process Python imports, and secret-path reads (`~/.ssh`, `~/.gnupg`, `~/.aws`, `.sealed.json`, etc.).
     - `verify_in_bwrap()`: runs inside `bwrap --unshare-net --unshare-ipc --unshare-uts --die-with-parent --new-session` with read-only `/app` and empty environment; parses and validates HTML structure for web apps and compiles + executes `--smoke-test` for Python apps. Missing `bwrap` or non-zero exit fails closed and installs nothing.
   - **Cryptographic Signing, Preview & Rewind:**
     - Seals the node's Ed25519 signing seed inside `KeySealManager` (`app_forge_ed25519`) with zero plaintext private keys written to disk and zeroizes temporary key buffers after signing.
     - Computes SHA-256 of every file in the bundle, signs `manifest.json`, builds a read-only `build_file_preview()` diff, creates a `RewindStore` snapshot, and installs atomically.
     - `verify_app(app_id)` verifies the Ed25519 signature against the node's sealed public key, checks every signed file's SHA-256, and rejects symlinks or unsigned extra files.

2. **Breath Evolved Hosting & Modular CLI (`src/sios/ui/web_shell.py`, `src/sios/apps/cli.py`, `src/sios/cli.py`):**
   - `GET /api/apps`: lists installed forged apps with live cryptographic verification status.
   - `POST /api/apps/create`: forges, `bwrap`-verifies, signs, and installs an app (HTTP 201 on success, honest 400/422 errors on rejection).
   - `GET /apps/<app_id>/` (and safe subpaths): rejects path traversal (`..`, null bytes, symlinks), runs `verify_app()` before serving (HTTP 403 on tamper), and serves under strict headers:
     `Content-Security-Policy: default-src 'self' 'unsafe-inline'; connect-src 'none'; img-src 'self' data:; object-src 'none'; frame-ancestors 'self'`
     and `X-Content-Type-Options: nosniff`.
   - `DELETE /api/apps/<app_id>`: gated fail-closed by `PermissionBroker` with a Rewind snapshot before removal.
   - Extracted `_BreathRequestHandler` to module scope so every handler method in `web_shell.py` remains concise and modular.
   - Added `sios app create|list|verify|remove` via `register_app_forge_cli()`.

## Consequences

- Users can ask for everyday offline tools in plain language and run them immediately inside Breath Evolved with zero external network dependencies, zero CDN leakage, cryptographic tamper resistance, and one-click Rewind safety.
- The Weekly Privacy Receipt continues to report zero plaintext private keys on disk.
