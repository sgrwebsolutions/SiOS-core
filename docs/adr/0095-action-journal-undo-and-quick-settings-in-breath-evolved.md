# ADR 0095: Action Journal Undo & Quick Settings in Breath Evolved

## Status
Accepted

## Context
SiOS records every state change in a local action journal (`sios.journal`) with
undo data where possible, and Manual Mode already has a persisted Quick Settings
backend (Wi-Fi, Bluetooth, volume, brightness, display scale, keyboard layout,
default browser). Neither was reachable from the Breath Evolved Control Center:
users could not review recent actions or undo one from the shell, and could not
adjust quick settings without leaving the Breath Evolved canvas.

## Decision

### Backend: `src/sios/ui/quick_journal_api.py`
- The journal and quick settings live under `SIOS_HOME`. Each call binds
  `SIOS_HOME` to the shell's `base_dir` under a process-wide re-entrant lock and
  restores the previous value afterwards, so isolated test homes stay isolated.
- `GET /api/journal/live` is strictly read-only. It returns the 25 most recent
  journal entries (undo bookkeeping entries excluded), most recent first, each
  with `id`, `at`, `action`, `description`, `undoable` and `undone`, plus the
  total count and the id of the latest undoable entry.
- `POST /api/journal/undo` undoes `entry_id` (via `undo_entry`) or the last
  undoable action when the target is `last` or omitted (via `undo_last`). It is
  fail-closed: it requires `confirmed=true` and a single-use
  `WebConfirmationStore` approval token bound to action `journal_undo` and the
  exact target. Missing, invalid, replayed, wrong-action or wrong-target tokens
  return HTTP 403 and nothing is undone. Malformed entry ids return HTTP 400.
  The response carries the result message and the updated journal snapshot.
- `GET /api/quick-settings/live` returns the persisted quick settings state,
  `nmcli_available()`, the supported option lists, and, with `?scan=1`, the
  result of `scan_wifi()`. When `nmcli` is absent it honestly returns
  `networks: []` with the note "No Wi-Fi hardware / nmcli unavailable".
- `POST /api/quick-settings/update` changes exactly one setting per request,
  given either as `{key, value}` or as a single setting field. Validation:
  `volume` and `brightness` are whole numbers 0..100, `muted`, `wifi` and
  `bluetooth` are booleans, `display_scale` is a number 0.75..2.5,
  `keyboard_layout` is one of us, uk, fr, de, es, be, ru, ch, ca, jp, and
  `default_browser` is one of firefox, chromium, brave, librewolf, vivaldi,
  edge, chrome. Invalid keys or values return HTTP 400. Changes are persisted
  through the Manual Mode quick settings backend in dry-run mode (state saved
  locally, no system commands run) and each change is recorded in the action
  journal with its previous value, so it appears in Action Journal & Undo and
  can be undone.

### Breath Evolved UI
- Rewind & Focus tab: new **Action Journal & Undo** card listing recent actions
  (most recent first) with an **Undo** button on each entry that is undoable and
  not yet undone, plus **Undo Last Action** and **Refresh Journal** buttons. Every
  undo goes through the existing frosted-glass two-step confirmation modal with
  action `journal_undo`.
- Games & Devices tab: new **Quick Settings & Wi-Fi** card with a volume slider,
  mute checkbox, brightness slider, Wi-Fi and Bluetooth toggles, display scale,
  keyboard layout and default browser selects, and a **Scan Wi-Fi** button that
  lists detected networks or shows the honest no-hardware note.
- Both cards load only when their tab opens. The default canvas is unchanged,
  the Control Center drawer stays closed on load with zero eager fetches, and no
  new top-level tab was added. All API data is rendered with `textContent` and
  DOM helpers.

### Offline chat router
- "undo last action", "what did you just change" and "show action journal"
  return a read-only list of the most recent journal actions with
  `suggested_tab=rewind`. Chat never undoes anything.
- "quick settings", "wifi networks", "volume and brightness" and "use the pc
  manually" return a read-only quick settings summary and manual-mode note with
  `suggested_tab=games`. The phrase "I wanna use the pc manually" keeps falling
  through to the existing manual-mode pipeline.

## Consequences
- Users can review and undo recent SiOS actions and adjust quick settings from
  the Control Center, with undo protected by two-step confirmation.
- Quick settings changed from the shell are saved locally; applying them to real
  audio, display or radio hardware remains the job of the Manual Mode backend
  when it runs outside dry-run mode.
