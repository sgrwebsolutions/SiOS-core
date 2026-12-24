# ADR 0024 — Any App From a Double-Click (XDG Handler, Per-App Wine, FUSE-Free AppImage, APK/JAR/DMG)

- **Status:** Accepted
- **Date:** 2026-12-24
- **Stage:** 7

## Context
ADR 0013 established the open-anything ladder. In Stage 7 we make double-clicking any executable or package format in the file manager (`.exe`, `.msi`, `.AppImage`, `.deb`, `.rpm`, `.flatpakref`, `.dmg`, `.apk`, `.jar`, or unknown files) work seamlessly without users ever touching Wine or the terminal, while keeping a manual path available.

## Decision
1. **XDG MIME & Desktop integration (`src/sios/opener/xdg.py`):**
   - `sios open --install-xdg` writes `sios-open.desktop` and registers 11 executable/package MIME types in `~/.config/mimeapps.list` pointing to `sios open --yes %f`.
2. **Format-specific double-click handlers (`src/sios/opener/handlers.py`):**
   - **Linux-native first:** Before launching Wine, `.exe`/`.msi` targets are checked against `EQUIVALENTS` for a native Linux version.
   - **`.exe` / `.msi`:** Creates an isolated per-app Wine prefix under `~/.sios/wine-prefixes/<app>`, installs `wine` on demand if missing, heuristically detects common winetricks dependencies (`vcrun2019`, `dotnet48`, `d3dx9`, `corefonts`) from PE imports/strings, and prints a manual override hint when requested.
   - **`.AppImage`:** Sets executable bit and runs directly when `/dev/fuse` is present; automatically falls back to `--appimage-extract` into `~/.sios/appimage-cache/<app>` and runs `AppRun` when FUSE is absent.
   - **`.deb` / `.rpm` / `.flatpakref`:** Installs `.deb` via APT, `.flatpakref` via `flatpak install --from`, and converts `.rpm` via `alien` (or explains cleanly if unavailable).
   - **`.dmg`:** Honestly inspects with `7z`/`dmg2img`, recommends Linux/Windows/web alternatives from `MAC_ALTERNATIVES`/`EQUIVALENTS`, and explains clearly why macOS binaries cannot run natively.
   - **`.apk`:** Offers Waydroid (on-demand install when Wayland/binder is present; honest explanation otherwise).
   - **`.jar`:** Auto-installs `default-jre` if Java is missing, then runs `java -jar`.
   - **Unknown files:** Delegates to the Goal Engine (`sios.goals.engine`) so SiOS never dead-ends.

## Consequences
- Double-clicking any downloaded installer or app package does the right thing automatically, preferring native Linux apps and hiding Wine completely, while preserving full transparency and manual control.
