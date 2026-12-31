# ADR 0199: Fast first Windows app (Upgrade 126)

## Status

Accepted.

## Context

After Upgrade 125 (ADR 0198), each Windows app used a thin copy-on-write layer
over one shared base prefix, so later launches were fast (about 3 s in the
QEMU-installed ISO). The first-ever Windows app on a fresh install still took
about 249 s in QEMU, because SiOS installed Wine through the approved install
path and initialized the shared base prefix at that moment.

## Decision

Chosen option: **A**, plus **B** as the fallback for systems where Wine is missing.

1. **Ship Wine in the ISO** (`scripts/build_iso.sh`): `wine`, `wine64` and
   `wine32:i386` (with i386 multiarch), without recommends. Debian 13's 64-bit
   Wine cannot run 32-bit programs by itself (`syswow64/ntdll.dll` missing), so
   wine32 is required for real 32-bit support.
2. **Ship prepared base prefixes** at `/usr/lib/sios/wine-base/{win64,win32}`,
   created during the ISO build as the `sios` user, owned by root and not
   writable by users. Font registrations pointing outside the installed system
   are removed.
3. **Seed, don't initialize** (`src/sios/opener/wine_ready.py`): on first use,
   if the per-user shared base does not exist, SiOS hardlinks the shipped base
   into `$SIOS_HOME/opener/wine/_bases/` (copying only across filesystems) and
   repoints per-user folder links at the current user's home. An existing base is
   never overwritten. A shipped base built for a different Wine version is skipped.
4. **Background readiness (B)**: shortly after session start, a detached helper
   seeds the shipped bases. If Wine is missing, it installs Wine only through the
   existing approved app-install path, and only when "Let SiOS install and set up
   apps for me" is on, the PC is online, and the U125 comfort, weak-tier and
   low-battery guards allow it. Progress is stored locally.
5. **Join, don't duplicate**: opening a Windows program waits for in-progress
   preparation (thread event or cross-process lock) before checking whether Wine
   is installed.
6. **Honest status**: Control Center (PC tuning section, loaded only when that
   tab opens) and chat ("Is Windows app support ready?") read local state and show
   e.g. "Getting Windows app support ready… 60%", or explain that background
   installs are turned off.

## Safety

- No silent installs when the user turned automatic app installs off.
- Shipped bases are read-only to users; per-app writes go to the app layer.
- No sudo, shell=True, eval or exec in src; Control Center uses textContent.

## Consequences

See the upgrade notes for measured ISO size and first-launch timings.
