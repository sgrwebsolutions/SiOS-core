# ADR 0049 — Pick Up Where I Left Off (Privacy-First Crash-Safe Session Continuity)

- **Status:** Accepted
- **Date:** 2026-12-25

## Context
After a reboot, crash, power cut, or the next morning, desktop operating systems scatter the user's context across browser tabs, documents, terminals, Wine apps, and half-finished tasks. Full-screen recording tools ("Recall"-style) violate privacy, while simple OS session managers lose browser tabs, document pages, terminal directories, and in-progress AI goals.

## Decision
Implement **Pick Up Where I Left Off** (`src/sios/resume/`) as a **metadata-only, crash-safe local session recorder and restorer**:

1. **Privacy First (Zero Screenshots, Zero Keystrokes):** Only lightweight metadata is recorded (window titles/geometry, document paths & page numbers, non-private browser tab URLs/titles, terminal CWDs, Wine prefixes, in-progress SiOS goals). Private/incognito windows and excluded apps (password managers by default) are stripped before anything touches disk. Users can pause or forget sessions anytime.
2. **Native & App-Specific Adapters:** Uses `wmctrl`/X11 geometry, Firefox `sessionstore.json[lz4]`, Chromium tab metadata, LibreOffice `registrymodifications.xcu` + `.~lock.*#` crash lockfile detection, `/proc/<pid>/cwd` for terminals, `/proc/<pid>/environ` for Wine prefixes, and a generic file-relaunch fallback.
3. **Crash-Safe Atomic Persistence:** Writes `sessions.json` with `tmp` + `fsync` + `os.replace`, guarded by an `active.lock` sentinel removed only on clean shutdown. After a `kill -9` or power cut, SiOS detects the unclean shutdown automatically and surfaces AutoRecovery hints.
4. **Offline Topic Clustering & Natural-Language Search:** Groups sessions automatically by topic offline (`"Thesis & Cache Eviction"`, `"Coding & Development"`) and answers weekday/time-of-day or topic queries (*"what was I doing Tuesday afternoon?"*, *"reopen my thesis session"*).
5. **Gentle Hardware-Aware UX & Rewind/Ants Tie-Ins:** One Breath evolved frosted-glass login card lets users reopen all or a chosen subset, never auto-reopens heavy apps (Wine/games/LibreOffice) on weak PCs (`< 6 GB RAM`) without asking, optionally links to Rewind snapshots, and supports opt-in encrypted metadata-only cross-PC handoff over Ants.

## Consequences
- Users resume work in seconds after reboots or power cuts without surveillance or bloat.
- Weak PCs never thrash at login from heavy apps auto-relaunching.
