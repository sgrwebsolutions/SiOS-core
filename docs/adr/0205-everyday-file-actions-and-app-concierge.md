# ADR 0205: Talk-to-Your-PC File Actions & Everyday App Concierge (Upgrade 133)

- **Status:** Accepted
- **Date:** 2027-01-01
- **Extends:** ADR 0203 (Upgrade 131), ADR 0204 (Upgrade 132)

## Context

Upgrade 132 raised unseen everyday-request understanding on `heldout5` to 28/30 (mock and real `qwen2.5:1.5b`), leaving two clear capability classes:

1. `r04` (`"copy my todo list to documents"`) only found `todo.txt` instead of copying it.
2. `r10` (`"open something to play my music"`) echoed the user's phrase back through `app_goal_concierge` instead of recommending an installed music player or a concrete Linux distro install choice.

More broadly, everyday users expect to talk to their PC to organize files (copy, move, rename, duplicate, create folders, put files into folders, move to trash, zip/unzip, follow up with "now rename it to X" or "undo that") and ask for apps by everyday need ("I need an app to edit photos / open a RAR file / read an ebook / record my screen") in English, French, or Russian—without ever touching a terminal, risking silent overwrites or permanent deletes, or bloating the slim ISO.

## Decision

1. **Talk-to-your-PC file actions (`src/sios/core/everyday_file_actions.py`):**
   - Pure-Python `pathlib`, `shutil`, and `zipfile` implementation (zero `shell=True`, zero `sudo`).
   - Resolves targets via `everyday_vocab.fuzzy_find_user_files` (with cross-lingual EN/FR/RU hints) and conversation context from `$SIOS_HOME/everyday_file_actions_history.json`.
   - **Fail-closed safety:** checks every path token and resolved path against `sios.security.guard.is_secret_path`, system directories (`/etc`, `/usr`, `/bin`, `/boot`, `/sys`, `/var`, `/root`, etc.), symlink escapes, home-directory confinement, and mass-delete of the home directory.
   - **Confirmation & trash:** destructive actions (delete/trash) and destination name collisions/overwrites always require explicit chat confirmation via `pending_confirm` (`everyday_file_confirm`), never silently overwrite (even if asked to "overwrite without asking"), and move files to `$SIOS_HOME/trash/` rather than permanently deleting.
   - **Rewind Hub integration:** every completed action is recorded atomically (0o600) and registered as source `everyday_file_actions` in `src/sios/core/rewind_hub.py`, so `"undo that"` / `"actually undo that"` restores copies, moves, renames, folder creations, trash moves, zips, and unzips.

2. **Data-driven everyday app concierge (`src/sios/core/everyday_app_concierge.py`):**
   - Compact data-driven `NEEDS_CATALOG` with EN/FR/RU synonyms covering music, video, photo editing, RAR archives, ebooks, video calls, word processing, calculator, screen recording, PDF editing, and diagrams.
   - Checks already-installed Linux apps first (`shutil.which`) and offers to open the best match.
   - When nothing is installed, offers **one** clear Linux distro-repo install choice through the existing approved `app_goal_concierge` + `pending_confirm` (`app_goal_install`) confirmation flow, never installing silently and adding zero packages to the slim ISO.

3. **Zero latency regression:**
   - Both new modules are imported lazily through `everyday_smart.py`, preserving `import sios.cli` (20.9 ms, <= 45 ms budget) and first-reply latency (117.8 ms).

## Consequences

- Frozen unseen `heldout6` (34 requests, scored once with zero tuning): **5/34 → 33/34** (mock) and **4/34 → 33/34** (real `qwen2.5:1.5b`).
- `heldout5` rises from 28/30 to **30/30** (fixing both `r04` and `r10`).
- One remaining gap on `heldout6` (`f10`, typo-heavy copy routed to `live_explainer`) is left untouched and documented for a future pass.
