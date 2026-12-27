# ADR 0122: One-Ask "Run Anything" App & Game Concierge

- **Status:** Accepted
- **Date:** 2026-12-27
- **Upgrade:** 48

## Context
SiOS already has individual building blocks for compatibility advice (`compat_runner.py`), readiness checks (`ready_launcher.py`), and hardware profiling (`hardware_tuner.py`), but everyday users shouldn't have to know which tool to call or understand Linux packaging, Wine/Proton prefixes, or hardware tiers just to ask *"open Firefox"*, *"install VLC"*, *"play Cyberpunk"*, or *"run setup.exe"*.

## Decision
Introduce a unified, 100% offline **One-Ask App & Game Concierge** (`src/sios/core/app_concierge.py`) that brings installed-app discovery, compatibility planning, hardware-aware launch guidance, and local pinned favorites under one plain-English interface:

1. **Installed App & Runtime Discovery (`discover_installed_apps`)**:
   - Scans `.desktop` entries in `/usr/share/applications` and `~/.local/share/applications` (or injected `app_dirs` for deterministic testing), skipping `NoDisplay=true`/`Hidden=true` entries and deduplicating by normalized name.
   - Probes local runtimes (`flatpak`, `wine`, `steam`, `lutris`, `firefox`, `vlc`, `libreoffice`, `python3`, etc.) via `shutil.which` and `compat_runner.detect_local_runtimes`.
2. **One-Ask Natural-Language Planning (`plan_app_request`)**:
   - Already-installed apps return `status="ready"` with `"Everything is ready — open <App> now?"`.
   - Known Linux native apps return a preview-first, install-on-demand plan (Flatpak/native package) without ever installing silently.
   - Windows `.exe`/`.msi` installers and PC games delegate to `compat_runner` + `hardware_tuner`, recommending `eco`/`balanced`/`full` mode with zero hardware shaming and preserving SiOS's install-on-demand policy (game stores are never pre-installed).
   - macOS `.dmg`/`.pkg` targets suggest clean native Linux, web, or Windows-compat alternatives instead of dead-end errors.
   - Unknown apps return helpful Flatpak/AppImage/web guidance.
3. **Local Pinned Favorites (`SIOS_HOME/app_concierge.json`)**:
   - Atomic `0o600` persistence for up to 50 pinned apps/games via `list_pinned_apps`, `pin_app`, and `unpin_app`.
4. **Surface Integration**:
   - Authenticated loopback API (`src/sios/ui/app_concierge_api.py`): `GET /api/apps/concierge`, `POST /api/apps/plan`, `POST /api/apps/pin`, `POST /api/apps/unpin`.
   - Lazy Breath UI card (`#cc-app-concierge-card`) inside the existing **Local Apps** tab — 12 top-level tabs unchanged, 0 eager fetches on initial page load, DOM-only rendering (0 `innerHTML`).
   - Lazy CLI subcommands: `sios apps-ready [--json]` and `sios app-plan <query> [--json]`.
   - Chat router (`_route_app_concierge`) and Unified Natural-Language Orchestrator (`app_concierge` capability) integration so compound asks like *"check my pc health and see if I can run Cyberpunk"* chain safely offline.

## Safety & Invariants
- Zero `sudo`, zero `shell=True`, zero `eval`/`exec`, zero external CDNs.
- Strictly preview-first: planning never mutates files, installs packages, or launches binaries.
- Protected core manifest regenerated and verified (`healthy=True`).
