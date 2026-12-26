# ADR 0093: Optional Copy-Only Old-OS Import & Live Resource Comfort Autopilot

## Status
Accepted

## Context
SiOS already had an optional, copy-only Old-OS File Import engine (ADR 0027),
a comfort-budget resource scheduler (ADR 0011) and a Hardware Autopilot
(ADR 0025), but none of them were reachable from the Breath Evolved Control
Center or the offline glass-bar chat router.

## Decision

### Backend: `src/sios/ui/importer_comfort_api.py`
- `GET /api/import/live` lists detected old-OS partitions from
  `sios.importer.detect` (an honest empty list with the message
  "No other OS partitions mounted — import is always optional" when none are
  mounted), the supported categories (`documents`, `pictures`, `music`,
  `downloads`, `bookmarks`), the first-boot offer state and previous receipts
  from `sios.importer.state`. It never mounts or copies anything.
- `POST /api/import/preview` validates `source_root` (absolute, existing real
  directory, no `..`, not a symlink, not a sensitive location; otherwise
  HTTP 400) and performs a read-only dry run: file count, total bytes, sample
  relative paths, bookmark count and `skipped_sensitive`. The scan never
  follows symlinks. Sensitive entries (`.ssh`, `.gnupg`, `.aws`, `.kube`,
  `.config/gcloud`, `.env`, `id_rsa`, `id_ed25519`, `*.pem`, `*.key`,
  `credentials*`, `secrets*`) and every symlink are hard-denied and reported.
- `POST /api/import/run` is fail-closed: it requires `confirmed=true` and a
  single-use `WebConfirmationStore` approval token bound to action
  `import_run` and target `<resolved source_root>|<sorted categories>`.
  Missing, invalid, replayed or differently bound tokens get HTTP 403. On
  success it copies (never moves) the allowed regular files into a new folder
  under `SIOS_HOME/imports/old-os/`, re-checking each file at copy time, writes
  bookmarks through `sios.importer.bookmarks`, and records a receipt via
  `sios.importer.state.record_import_receipt`. Nothing in `source_root` is
  modified or deleted, and existing destination files are never overwritten.
- `GET /api/comfort/live` reports live readings from `sios.comfort.sensors`
  (CPU percent/load, RAM total/used/pressure, disk free, thermal and battery
  as honest `null` when absent), the active AI budget from
  `sios.comfort.budget` for the persisted preset (`eco` | `balanced` |
  `full`, stored in `SIOS_HOME/comfort_preset.json`, default `balanced`;
  mapped to comfort modes quiet/balanced/turbo), and a fast read-only Hardware
  Autopilot summary built from `lspci`/`lsusb` with short timeouts (no
  scanners, no root).
- `POST /api/comfort/budget` validates the preset (HTTP 400 otherwise) and
  writes it atomically.

### Breath Evolved UI
- Backup & Phone tab: new **Optional Old-OS Import** card (detected sources,
  folder path input, category checkboxes, Preview Import, Copy Selected Files
  through the existing frosted-glass two-step confirmation modal).
- Health tab: new **Resource Comfort & Autopilot** card (live readings, Eco /
  Balanced / Full preset buttons, AI budget description, hardware summary).
- Both cards load only when their tab opens; the default canvas is unchanged
  and no new top-level tab was added.

### Offline chat router
- Import phrases ("import from Windows", "bring my old OS files over",
  "import old bookmarks") get a read-only reply: import is optional and
  copy-only, with detected sources or none found; `suggested_tab=backup`.
- Comfort phrases ("how's my CPU and RAM", "resource comfort", "AI budget",
  "hardware autopilot") get a live sensor and AI budget summary;
  `suggested_tab=health`.

## Consequences
- Users can bring files over from an old OS only when they choose to, with
  secrets and symlinks excluded and the source left untouched.
- Resource comfort and hardware status are visible and the AI budget preset is
  adjustable from the Health tab without changing the default look.
