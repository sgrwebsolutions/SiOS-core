# ADR 0071: 100% Local File Intelligence & Everyday Organizer

- **Status:** Accepted
- **Date:** 2026-12-25

## Context
Everyday PC usage still forces users to hunt through cluttered `Downloads/`, remember cryptic filenames, manually deduplicate copies, and risk irreversible folder cleanups. Cloud desktop search indexes leak private documents and burn RAM/CPU on weak PCs.

## Decision
Add `src/sios/files/` — a **100% local, zero-egress File Intelligence & Everyday Organizer**:

1. **Lightweight Local Index (`src/sios/files/index.py`):**
   - SQLite **FTS5** (`WAL` mode, `0600` permissions, automatic corrupt-DB rebuild recovery) + BM25 ranking + file metadata table.
   - Incremental indexing keyed on `(mtime, size)` with bounded SHA-256 hashing (2 MB read cap, 64 KB indexed text cap) for weak-PC friendliness and zero background spin.
   - Native extractors: text/markdown/code, PDFs via `pdftotext -q -- <path> -` (poppler-utils, `--` argument guard, 5s timeout), Office/ODF zip XML (`.docx/.odt/.xlsx/.ods/.pptx/.odp`), and PNG/JPEG dimensions + EXIF `DateTimeOriginal`.
   - Security & privacy boundaries: never follows symlinks, skips hidden dotfiles, its own DB directory, `.ssh`, `.gnupg`, `keys`, `sealed_keys`, `private`, `family_private`, and respects `.siosignore`.
   - EN/FR/RU natural-language search with multilingual synonym expansion (`invoice` / `facture` / `счёт`, `photo` / `фото`).

2. **Everyday Organizer Autopilot (`src/sios/files/organizer.py`):**
   - **Smart folder cleanup:** dry-run plan first (`plan_folder_cleanup`), Rewind snapshot before moving a single byte (`apply_folder_cleanup`), and clean one-call undo via `RewindEngine` (`undo_folder_cleanup`).
   - **Duplicate finder & safe dedup:** 3-stage `size -> 4KB partial SHA-256 -> full SHA-256`, dry-run by default, requires explicit confirmation, moves duplicates to Rewind-recoverable trash.
   - **Batch rename & archive:** EXIF/mtime date-prefixed rename (collision-safe, Rewind-backed) and symlink-safe `.zip` / `.tar.gz` folder compression.

3. **Shell, CLI & Privacy Receipt Integration:**
   - Lazy-loaded `sios files` CLI subcommand (keeping `test_perf_diet` CLI import budget green).
   - Breath Evolved live shell chat intents + `POST /api/files/search` and `POST /api/files/clean`.
   - Signed Weekly Privacy Receipt `file_intelligence` section proving `index_local_only: true`, `cloud_egress_bytes: 0`, `sensitive_dirs_excluded: true`.

## Verification
- Real E2E proof: `tools/file_intelligence_e2e_proof.py` (PDF via `pdftotext`, DOCX XML, JPEG EXIF, PNG IHDR, duplicates, `.ssh`/`.siosignore` exclusion, EN/FR/RU search, Downloads cleanup + Rewind undo, privacy receipt).
- Unit tests: `tests/test_file_intelligence.py`.
- Chroot E2E: `scenario_an_local_file_intelligence` in `tools/e2e/harness.py`.
