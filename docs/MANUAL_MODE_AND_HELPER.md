# Manual Mode & "Do You Want Some Help?" Helper

## Manual Mode ("Breath evolved")
Say **"I wanna use the PC manually"** (or *"mode manuel"* / *"ручной режим"*) from the glass bar, or press `Ctrl+Shift+H`, to enter Manual Mode. Click the mini iridescent glass form in the top-right corner (or press `Ctrl+Shift+H`) to return to chat-first at any time.

### What's included
- **Top Bar**: Files, Apps, Windows, Terminal, Universal Search (`Ctrl+Space`), Quick Settings, Notifications, Settings, and the mini iridescent glass form.
- **File Manager**: Breath evolved SVG icons for Documents, Photos, Music, Downloads, Videos, Games, and file types (PDF, images, audio, video, archives, documents, code, apps). Double-clicking `.exe`/`.msi`/AppImage/etc. launches automatically via `sios.opener` without exposing Wine configuration.
- **App Launcher**: Discovers installed `.desktop` apps alongside SiOS built-ins with category pills and instant search.
- **Window Switcher**: `Alt+Tab` or the Windows pill lists open windows (Wayland `wlr-foreign-toplevel` / X11 `wmctrl` / internal views) to switch or close.
- **Quick Settings**: Frosted glass drawer for Wi-Fi, Bluetooth, Sound/Mute, Brightness, Display Scale (100%–200%), and Keyboard Layout (US/FR/BE/RU/DE). Every change is journaled and undoable.
- **Notifications**: Frosted glass drawer with notification history and a Do-Not-Disturb toggle.
- **Hardware Scaling**: Transitions and breathing animations scale automatically via `ComfortMotion` (220ms / 15 fps on strong PCs; 100ms / 10 fps on mid-range; 0ms / static on weak PCs).

## "Do You Want Some Help?" Helper
- **100% Local & Private**: Observation, AT-SPI inspection, rolling memory window, and per-user threshold learning (`~/.sios/helper_profile.json`) never leave the PC or touch Ants. Sensitive/password windows are redacted immediately. OCR fallback is strictly opt-in (off by default) and in-memory only.
- **Never Annoying**: Suppressed during games, video calls, fullscreen apps, active typing, and Do-Not-Disturb. Enforces cooldowns, exponential backoff on decline, per-task mute, a global off switch, and automatic threshold raising when you decline a category.
- **Interaction Flow (EN / FR / RU, Text & Voice)**:
  1. Calm non-modal pill: *"Do you want some help?"* / *"Tu veux un coup de main ?"* / *"Нужна помощь?"*
  2. Intent guess: *"<X> — is this what you wanted to do?"*
  3. **Yes** executes via Quick Settings, `sios.opener`, File Browser, or the Goal Engine with live glass-form progress and one-click Undo.
  4. **Not quite** shows 2 ranked alternatives or lets you say/type what you wanted in your own words.
