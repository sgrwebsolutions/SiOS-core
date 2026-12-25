# Pick Up Where I Left Off

SiOS remembers your working context (metadata only — **no screenshots, no keystrokes**) so you can resume cleanly after a reboot, crash, power cut, or the next morning.

## What It Remembers (and What It Never Touches)
- **Recorded:** open window positions/titles, document paths & page numbers, normal browser tabs (Firefox/Chromium), terminal working directories, Wine/game prefixes, and in-progress SiOS goals.
- **Never recorded:** Private/Incognito windows or tabs, password managers (`keepassxc`, `bitwarden`, `1password`, `gnome-keyring`), or any app you exclude.
- **Crash recovery:** Atomic writes + dirty-session lock detect crashes/`kill -9`/power cuts and surface LibreOffice `.~lock.*#` AutoRecovery hints.
- **Weak-PC safe:** Never auto-reopens heavy apps (Wine, games, LibreOffice) on `< 6 GB RAM` machines without explicit confirmation.

## CLI
```bash
sios resume list [--query "Tuesday afternoon"] [--json]
sios resume show [SESSION_ID]
sios resume restore [SESSION_ID|TOPIC] [--subset documents,tabs,terminals] [--allow-heavy] [--rewind-files]
sios resume pause [on|off]
sios resume forget [SESSION_ID]
sios resume snapshot
```

## Chat (EN / FR / RU) & UI
- Say *"pick up where I left off"*, *"what was I doing Tuesday afternoon?"*, *"reopen the stuff from my thesis session"*, *"reprendre là où j'en étais"*, or *"продолжить с того места"*.
- Login glass card: `sios ui --demo-screen resume`.
