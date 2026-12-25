# SiOS Rewind Anything

Rewind Anything is SiOS's built-in, whole-PC time machine across files, settings, and apps.

## User Promise

- *"Put my PC back how it was yesterday at 3pm"* / *"Remets mon PC comme hier à 15h"* / *"Верни компьютер как вчера в 15:00"*
- *"Undo whatever I did this morning"*
- *"Bring back the file I deleted last week"*
- *"Rewind just my settings"* / *"just this folder"* / *"just this app"* / *"everything SiOS did today"*
- *"Undo that rewind"* — every rewind is itself undoable.

## Safety Guarantees

1. **Preview first:** SiOS always shows what will change (files restored, settings reverted, app changes undone, newer personal files kept) and asks confirmation for big rewinds.
2. **Merge mode by default:** Personal files created after the target time are **kept** unless you explicitly ask to discard newer files (`--discard-newer`).
3. **Rewind-the-rewind:** Before touching anything, SiOS saves a `pre_rewind` snapshot. Run `sios rewind undo` or say *"undo that rewind"* to put everything right back.
4. **Protected core & boot watchdog:** Boot, chat, and voice (`sios.protected`) are never deleted or corrupted. Whole-system rewinds touching boot paths stage through `RewindBootWatchdog`.
5. **Private & encrypted folders respected:** `.ssh`, `.gnupg`, `.Private`, `*.ecryptfs`, `gocryptfs.conf`, and any folder containing `.sios-no-rewind` are never read, copied, or overwritten.
6. **Never fills your disk:** Adaptive disk budget + smart retention (hourly 24h, daily 14d, weekly 60d) + automatic blob garbage collection.

## CLI Reference

```bash
sios rewind status
sios rewind snapshot --label "Before editing thesis"
sios rewind timeline --limit 20
sios rewind preview "yesterday at 3pm"
sios rewind restore "before I installed GIMP" --yes
sios rewind restore "this morning" --scope settings --yes
sios rewind versions thesis.md
sios rewind undo
sios rewind prune
```

## Breath Evolved Timeline UI

Launch the scrubbable frosted-glass timeline directly:

```bash
python3 -m sios ui --demo-screen rewind --windowed
```
