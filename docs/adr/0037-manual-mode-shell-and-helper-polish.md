# ADR 0037 — Complete Breath Evolved Manual Mode Shell & "Do You Want Some Help?" Helper Polish

- **Status:** Accepted
- **Date:** 2026-12-24

## Context
Manual Mode ("I wanna use the PC manually") existed as a basic 6-folder grid, and the local struggle helper ("Need a hand?") covered 5 basic triggers with a single-turn English plan. Users need a complete, coherent desktop in the **Breath evolved** aesthetic (frosted glass, iridescent peach-rose-periwinkle accents, proper SVG folder/file icons, no mascots, smooth comfort-budget transitions) plus a genuinely smart, non-annoying, multilingual (EN/FR/RU) helper that detects real desktop friction, guesses intent accurately, and executes undoably via the Goal Engine or Quick Settings without ever leaking private screen data.

## Decision
1. **Complete Breath evolved Manual Mode shell (`sios.ui.manual`, `sios.ui.icons`, `sios.ui.app`)**:
   - Expand the Breath evolved SVG icon pack with 19 new icons (audio, video, archive, doc, code, home/generic folders, and 12 quick-settings/system icons) while keeping the 6 core folder tiles intact.
   - Add modular, testable backends in `src/sios/ui/manual.py`:
     - `QuickSettingsBackend`: Wi-Fi, Bluetooth, Sound/Mute, Brightness, Display Scale (100%–200%), Keyboard Layout (US/FR/BE/RU/DE), Default Browser — backed by Linux CLI tools with config persistence and `sios.journal` undo.
     - `FileBrowserModel`: breadcrumbs, Back/Up, Breath icons, Wine-free launch hints for `.exe`/`.msi` delegating to `sios.opener`, and user-folder search.
     - `AppLauncherIndex`: `.desktop` discovery + SiOS built-ins with search and categories.
     - `WindowSwitcherBackend`: Wayland (`lswt`/`wlrctl`), X11 (`wmctrl`), and internal views.
     - `NotificationCenter`: notification history + Do-Not-Disturb toggle (which also suppresses the helper).
     - `ManualShellState.search`: unified search across apps, files, and settings that emits local struggle signals on help queries (`"how do i..."` EN/FR/RU) or repeated empty searches.
   - Wire all panels, keyboard shortcuts (`Ctrl+Space`, `Alt+Tab`, `Ctrl+Shift+H`, `Escape`), comfort-scaled `Gtk.Stack` transitions (220ms FULL / 100ms REDUCED / 0ms MINIMAL), and one-click return to chat-first via the top-right mini iridescent glass form.
2. **Expanded local struggle detection & per-user learning (`sios.helper.detector`, `sios.helper.screen`)**:
   - Add 7 new local heuristics: `failed_click`, `failed_search`, `menu_hunting`, `dialog_loop`, `idle_stuck` (strictly gated on prior error or same-target friction), `undo_loop`, and `help_query_in_search`.
   - Add `UserHelperProfile` (stored locally in `~/.sios/helper_profile.json`, never transmitted) so declining offers for a category automatically raises that category's trigger threshold.
   - Extend `SuppressionContext` with `typing_active` and `dnd_enabled` alongside `fullscreen`, `game_running`, and `call_active`.
   - Add an opt-in, strictly in-memory OCR fallback (`read_ocr_labels(enabled=False)`) that is off by default, never writes screenshots to disk, and immediately redacts sensitive text.
3. **Multilingual EN/FR/RU voice & text Help Flow (`sios.helper.planner`, `sios.helper.flow`)**:
   - `guess_intent()` combines struggle signals, screen context (window title + AT-SPI labels), Goal Engine intents, and optional local LLM refinement to return a primary guess plus 2 ranked alternatives.
   - `HelpFlowSession` implements the exact flow in EN/FR/RU for both text and voice:
     `"Do you want some help?"` → `"<X> — is this what you wanted to do?"` → on Yes, executes via Quick Settings / Opener / FileBrowser / Goal Engine with glass-form progress and full undo; on No ("Not quite"), presents 2 alternatives or lets the user say/type what they wanted.

## Consequences
- Manual Mode feels like a complete, distinctive Breath evolved desktop that scales cleanly on weak hardware and returns to chat-first in one click or shortcut.
- All 5 scripted struggle scenarios trigger once, guess accurately, execute, and undo cleanly; normal usage, gaming, typing, calls, fullscreen, DND, and password windows produce zero false positives.
- Visual layout of Manual Mode screens and Helper overlays was verified internally under Xvfb (`DISPLAY=:11`).
