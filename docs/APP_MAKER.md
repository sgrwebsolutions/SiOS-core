# SiOS Ask for an App, Get an App

Describe what you need in English, French, or Russian. SiOS first checks proven native/Flatpak/web apps; if your need is small or custom, SiOS builds, tests, and installs a sandboxed Breath evolved mini-app on the spot.

## CLI Reference

```bash
sios apps find "I need something to cut my videos"
sios apps make "a timer that beeps every 25 min"
sios apps make "track my fuel expenses" --offline
sios apps list
sios apps edit fuel-expense-tracker "change color to green and add column station"
sios apps rollback fuel-expense-tracker --version 1
sios apps run fuel-expense-tracker --smoke
sios apps share fuel-expense-tracker --allow
sios apps remove fuel-expense-tracker
```

## Safety & Permissions

- Every mini-app declares `files`, `network`, and `mic` permissions explicitly (default: none).
- Every build, edit, and imported Ants app must pass static safety, `py_compile`, auto-generated unit tests, and `--smoke` inside `bwrap` (`--unshare-net`, no user `$HOME`) before appearing in **Your apps**.
