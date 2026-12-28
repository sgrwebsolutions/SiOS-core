# ADR 0140: Universal "Open Anything" File & Installer Concierge

- **Date:** 2026-12-28
- **Status:** Accepted
- **Upgrade:** 64

## Context

Everyday users routinely download `.exe`, `.msi`, `.dmg`, `.AppImage`, `.deb`, archive, Office, PDF, media, and `.iso` files without knowing which operating system or runtime each format belongs to. A truly calm OS should never throw a dead-end error — it should try the native Linux route first, plan compatibility layers or safe extraction second, and always keep a clear manual option, while staying 100% honest about macOS binaries and never inspecting secret files.

## Decision

1. **Core Concierge (`src/sios/core/open_anything_concierge.py`):**
   - Strictly read-only planning by default (zero `sudo`, zero `shell=True`, `< 50 ms`).
   - Hard privacy gate: calls `is_secret_path()` before any filesystem `stat()` or magic-byte read, blocking `passwords.txt`, `.env`, `*.pem`, `~/.ssh/*`, etc. with `bytes_read=0`.
   - Magic-byte (up to 512 bytes) + extension classification across Windows (`.exe`, `.msi`, MZ/PE), macOS (`.dmg`, `.pkg`, xar), Linux (`.AppImage`, `.deb`, `.rpm`, `.flatpakref`, ELF), archives, Office/PDF documents, media/images, ISOs, and unknown files.
   - 3-tier honest plan (`plan_open_anything`):
     1. **Native Linux route first** (local handlers + 25 well-known native Linux equivalents like VLC, Spotify, Discord, Blender, Steam, OBS, GIMP).
     2. **Compatibility / extraction route second** (isolated Wine/Proton on demand for Windows `.exe`/`.msi` — never pre-installed bloat; honest explanation + safe `7z`/`dmg2img` extraction for macOS `.dmg`/`.pkg`).
     3. **Manual option always** included in plain English.
2. **Surface Wiring:**
   - Lazy CLI: `sios open-any <target> [--supported] [--json]` keeping `import sios.cli` median `<= 45 ms`.
   - Authenticated Web API: `GET /api/open-anything/supported` and `POST /api/open-anything/plan` (`401`/`403` unauthenticated, `403` on secret paths).
   - Lazy Breath UI card `#cc-open-anything-card` inside **Local Apps** (12 tabs unchanged, 0 eager fetches, zero `innerHTML`).
   - Offline NLU, Chat Router, Human Orchestrator, and Command Palette integration while preserving legacy `open VLC.dmg` fall-through contracts and 43/43 NLU accuracy.

## Consequences

- Users can ask about any downloaded file or installer and immediately get a calm, honest, native-first plan with zero silent mutation and strict secret-file protection.
