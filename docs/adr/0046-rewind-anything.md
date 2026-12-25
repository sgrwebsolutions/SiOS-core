# ADR 0046: Rewind Anything — Whole-PC Time Machine

- **Status:** Accepted
- **Date:** 2026-12-25
- **Scope:** `src/sios/rewind/`, `src/sios/ui/rewind_view.py`, Goal Engine, Helper, CLI

## Context

SiOS already had a per-action undo journal (`src/sios/journal.py`) and basic Btrfs snapshot helpers for the installer (`src/sios/install/snapshots.py`). To make users truly fearless ("Put my PC back how it was yesterday at 3pm", "bring back the file I deleted last week", "rewind just my settings"), SiOS needs a unified, filesystem-adaptive, scoped time machine across files, settings, and apps that never loses newer personal data silently and never breaks boot, chat, or voice.

## Decision

1. **Filesystem-Adaptive Snapshot Layer (`src/sios/rewind/store.py`):**
   - Auto-detects the host filesystem. Uses instant read-only CoW `btrfs subvolume snapshot -r` when root/home is `btrfs` and the `btrfs` CLI is available.
   - Falls back cleanly on `ext4` / `overlay` / `tmpfs` to a content-addressed, SHA-256 deduplicated incremental store (`cas_ext4`) with `(size, mtime_ns)` stat-caching so unchanged files are never re-hashed and identical blobs consume zero extra space.
   - Never reads, indexes, or overwrites encrypted/private folders (`.ssh`, `.gnupg`, `.Private`, `*.ecryptfs`, `gocryptfs.conf`, or any directory containing `.sios-no-rewind`).

2. **Smart Retention & Adaptive Disk Budget (`src/sios/rewind/retention.py`):**
   - Keeps hourly snapshots for 24h, daily for 14d (2 weeks), and weekly for 60d (~2 months), plus recent pre-action snapshots and pinned/safety snapshots.
   - Computes an adaptive budget from free disk space (15% of usable free space above a safety floor, capped at 10 GB) and runs blob garbage collection when pruning so Rewind never fills the disk even on small SSDs or weak PCs.

3. **Unified Human Timeline & EN/FR/RU Parser (`src/sios/rewind/timeline.py`):**
   - Merges snapshots with `sios.journal` entries into one chronological human timeline.
   - Parses natural-language times and scopes in English, French, and Russian (`"yesterday at 3pm"`, `"hier à 15h"`, `"вчера в 15:00"`, `"before I installed GIMP"`, `"this morning"`, `"everything SiOS did today"`, `"undo that rewind"`).

4. **Safe Scoped Rewind, Merge Mode, Rewind-the-Rewind & Boot Watchdog (`src/sios/rewind/engine.py`):**
   - Always computes a `RewindPreview` first and requires confirmation for big rewinds.
   - Always creates a `pre_rewind` safety snapshot before applying any rewind, so every rewind is itself undoable (`sios rewind undo`).
   - Preserves personal files created after the target snapshot by default (`keep_newer_files=True`, merge mode).
   - Enforces `sios.protected.is_core_path` so protected core, boot, chat, and voice survive any rewind. Whole-system rewinds touching boot paths stage through `RewindBootWatchdog` for automatic rollback on failed boot.

5. **Interfaces & Automatic Hooks:**
   - Automatic `pre_action`, `pre_self_improve`, `pre_update`, and `pre_driver` hooks.
   - `sios rewind` CLI (`status`, `snapshot`, `timeline`, `preview`, `restore`, `undo`, `versions`, `prune`).
   - Chat & voice Goal Engine integration (EN/FR/RU).
   - Helper integration offering `"Put things back how they were before <X>"` when a user struggles after a recent change.
   - Breath evolved scrubbable GTK4 timeline view (`src/sios/ui/rewind_view.py`, `--demo-screen rewind`).

## Consequences

- Users can experiment freely without fear of breaking their PC or losing personal files.
- On hosts without kernel `btrfs` support (such as the current build box), `cas_ext4` is proven end-to-end on real mounted ext4 loop images; real Btrfs CoW subvolume swap remains to be proven on a Btrfs-capable Linux host/test PC.
