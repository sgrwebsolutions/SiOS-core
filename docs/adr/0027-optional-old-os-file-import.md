# ADR 0027 — Optional Old-OS File Import (Read-Only, Copy-Only, Resumable, Undoable)

- **Status:** Accepted
- **Date:** 2026-12-24
- **Stage:** 7

## Context
Users who install SiOS alongside Windows, macOS, or another Linux distro often want their Documents, Pictures, Music, Videos, Desktop, and browser bookmarks — but file import must NEVER be mandatory, must NEVER nag repeatedly, and must NEVER risk modifying or deleting files on the old OS.

## Decision
1. **Strictly optional, one-time first-boot offer (`src/sios/importer/state.py`):**
   - Offered once at first boot ONLY when installed alongside another OS: `"Want me to bring over your files from <old OS>?"` with **Yes / Not now / Never**.
   - Never shown again after any answer, while remaining permanently accessible in Settings, CLI (`sios import-files`), and chat.
2. **Read-only mount & detection (`src/sios/importer/detect.py`):**
   - Detects NTFS, ext4, and APFS (via `apfs-fuse` when available, with honest messaging if absent) partitions via `lsblk -J`.
   - Always mounts strictly read-only (`mount -o ro`).
3. **Browser bookmarks (`src/sios/importer/bookmarks.py`):**
   - Reads Chrome and Edge `Bookmarks` JSON and Firefox `places.sqlite` (via a read-only temporary copy) and exports a portable Netscape HTML file (`Imported_Bookmarks.html`).
4. **Copy-only, size heads-up, resume & undo (`src/sios/importer/transfer.py`):**
   - `estimate_import_size()` computes exact file count, total bytes, and compares against SiOS free disk space BEFORE copying.
   - Copies only (`shutil.copy2`), never moves or deletes source files, never overwrites pre-existing unrelated SiOS files.
   - Resumable via size + mtime check and manifest tracking; fully undoable via `undo_file_import()` and the SiOS undo journal.

## Consequences
- Moving into SiOS from Windows/Linux/macOS is effortless and completely safe, with zero risk to the old OS and full user control.
