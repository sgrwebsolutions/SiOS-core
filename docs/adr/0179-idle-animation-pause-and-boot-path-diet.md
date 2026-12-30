# ADR 0179: Upgrade 103 — Idle Animation Pause and Boot-Path Diet

**Status:** Accepted  
**Date:** 2026-12-30  
**Extends:** ADR 0055, ADR 0178

## Context

Upgrade 102 left two costs. On the mid VM, `sios ui` still used about 59% of one core while idle. Weak boot to desktop was 52.5 s, with `systemd-analyze` at 20.5 s and the session-ready marker at uptime 38.4 s.

Profiling the mid session showed the 2 FPS software animation timer redrawing the glass form every 500 ms even when nobody was using the desktop. The Python draw callback was cheap; the GTK4 Cairo repaint and scaled pixbuf blit were not. The weak tier already showed a still sprite, so it did not pay this cost. The swaylock poll also scanned `/proc` inefficiently every 3 s.

## Decision

- Cap animation FPS per tier: weak stays still; mid software frames 2 FPS and GL 10 FPS; strong software frames 4 FPS and GL 15 FPS.
- Stop the animation timer after 6 s without input on software rendering (10 s for strong hardware GL), and when the window is not active. Listening, speaking, and working states keep animating while appropriate. Pointer, keyboard, summon, focus, and voice-state changes restart it.
- Redraw a glass form only when its frame, state, or progress changed.
- Cache pixbufs pre-scaled to the display size so Cairo does not rescale them on every paint.
- Scan `/proc` for swaylock with `os.scandir`. A missing `/proc` still raises `OSError`, so the lock guard stays fail-closed.
- Slow the summon poll to 250 ms on every tier, and slow mid settings and timer polls.
- Mask `NetworkManager-wait-online` and ModemManager, and disable apt, dpkg-backup and fstrim timers plus `grub-common`, smartmontools, systemd-pstore and remote-fs on the ISO. NetworkManager itself stays enabled.
- Start the tty1 autologin getty with `Type=simple`.
- Precompile `/opt/sios/src` bytecode in the ISO.
- Prepare the session with `python3 -m sios.ui.session --prepare-session` instead of importing the CLI.
- Start the wake-word listener, global hold-to-talk monitor, and lock watcher on an idle callback after the window is presented.
- Use a 2 s GRUB timeout for a single-OS install. Alongside installs keep 5 s so "Your old OS" remains easy to choose. The menu entries, safe-graphics recovery entry, TTY chat fallback, and rollback are unchanged.

## Measurements

See `docs/perf/u103-results.md`. Means of two TCG cold boots per profile:

- Mid `sios ui` idle CPU: 58.60% → 2.17% of one core. Whole-VM idle CPU: 14.97% → 0.67%.
- Weak `sios ui` idle CPU: 4.35% → 2.00%.
- Weak boot to desktop: 52.47 s → 48.73 s. Mid: 48.59 s → 43.53 s.
- `systemd-analyze` did not improve. The boot gain is outside systemd's own startup accounting, mainly the shorter single-OS GRUB timeout plus earlier session start.

## Consequences

An idle desktop no longer animates forever on mid and strong software rendering, so the breathing effect is still after a few seconds of no input and resumes on the next input. That is a visible behavior change while idle, chosen to keep weak and mid machines cool.

The first checkpoint of this upgrade called a non-existent `prepare_session_env()` from the new session entry point. The launcher would have fallen back to a minimal environment. This was fixed before the ISO was built, and the rebuilt ISO was checked to contain the corrected call.

Limits: TCG only, two boots per profile, no hardware-GL measurement, and no screenshot comparison of animation quality while interacting.
