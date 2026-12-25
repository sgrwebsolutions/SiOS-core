# ADR 0044: Real Wine execution through the hardened opener

- **Status:** Accepted
- **Date:** 2026-12-25
- **Builds on:** ADR 0039 (Open Anything Hardened)

## Context
ADR 0039 built the sandbox command, but a real Wine run on this machine failed before the program started. The proof uses real PE binaries through `hardened_open`: detect, safety gate, ladder, bwrap, cgroup limits, per-app prefix, journal undo.

## Bugs found and fixed
1. **systemd-run --user was assumed available** because the binary exists. This box has no user bus and PID 1 is not systemd, so every launch failed with "Failed to connect to user scope bus". Limits now probe the user bus, then use a delegated cgroup v2 via `python -m sios.opener.cgroup_exec`, then `prlimit` as a last resort.
2. **usr-merge paths:** `/lib64` is the dynamic linker path (`/lib64/ld-linux-x86-64.so.2`). Binding `/lib64` as a symlink did not expose it inside bwrap, so `execvp` failed with "No such file or directory". The sandbox recreates `/lib`, `/lib64`, `/bin` and `/sbin` as symlinks.
3. **`--unshare-ipc` broke GUI Wine** with an MIT-SHM X error and `kernel32.dll` status `c0000135`. IPC is no longer unshared. The X11 socket is bound only when a display is requested.
4. **Journal recording used the wrong signature**, so undo fell back to a slug and never wrote a journal entry. Prefix creation is now journaled as `opener_wine_prefix`, and undo removes that prefix.
5. **Recipe saving used the wrong signature**, so successful launches were not remembered.
6. **Bottles fallback was dishonest** when `bottles-cli` is absent. The next strategy is now a fresh isolated Wine prefix, and the explanation says so.
7. **Program arguments** can be passed (`program_args`), needed for 7-Zip operations and silent `/S` installers.
8. **Installed programs inside a prefix** now reuse that prefix instead of creating a new one.
9. Default Wine timeout raised to 180 s so cold prefix creation is not treated as a hang.

## Proof
`tests/e2e/wine_real.sh` compiles mingw samples, downloads 7-Zip 26.06 with pinned SHA-256, and runs the cases through `hardened_open`. It skips cleanly if Wine or mingw is missing.
