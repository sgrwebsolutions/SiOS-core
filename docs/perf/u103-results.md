# SiOS Upgrade 103 — Before/After Performance Results (ADR 0179)

> **Honesty note:** Numbers are from QEMU software emulation (TCG; this host has no usable KVM for these runs). They are **not** bare-metal timings. "Before" is the Upgrade 102 final result (`docs/perf/u102-results.md`, one cold boot per profile). "After" is the mean of **two** cold boots per profile of the rebuilt Upgrade 103 ISO. Host load can move wall-clock times by a few seconds.

## Method

Same QEMU arguments as Upgrade 102 (`qemu_base_args` from `tools/e2e/qemu_iso_proof.py`):

- Weak: 2048 MiB RAM, 2 vCPU
- Mid: 4096 MiB RAM, 4 vCPU
- Installed disk booted from a fresh qcow2 overlay each run (cold boot), after first-boot onboarding
- Desktop ready: `labwc` + `python3 -m sios ui` + a Wayland socket
- Idle sample: 5 s settle, then 60 s of `/proc/stat` and per-process CPU ticks
- Rules-only chat: `SIOS_LLM=mock`, `route_chat_message("what is my disk space", base_dir=...)`

Before ISO SHA-256: `bd175c9919657bb5077fa70a71d35046c0d0bffb4b61b6039ef43bda27777200` (HEAD `a4aee3c`)

After ISO SHA-256: `d62174972bc7ffaf9943a29cd992ecfc7df7a15628e751907bf50884d1cfe2dc` (HEAD `40ab307`, 1,190,490,112 bytes)

A first measurement pass recorded boot times but its in-guest profiler crashed before printing (`route_chat_message` needs `base_dir`), so idle CPU and memory from that pass were lost. Boot times from that pass (weak desktop 48.52 s and 49.46 s; mid 47.27 s and 48.70 s) are consistent with the second pass below. The second pass is the one reported.

## Profiling root cause (mid idle CPU)

On the Upgrade 102 installed disk, mid-tier `sios-ui` used 66% of one core over 10 s. A callback profile inside the real Wayland session over 15.37 s measured 10.92 s of process CPU (71.1% of one core):

| Callback | Calls | CPU |
|---|---:|---:|
| `GlassFormView._draw_frame` | 23 | 0.43 s |
| `_poll_swaylock_guard` | 3 | 0.30 s |
| `_poll_summon_signal` (150 ms) | 45 | 0.05 s |
| other timers | — | ~0.05 s |

The Python callbacks were only about 0.8 s. The other ~10 s was GTK4/GSK Cairo software repainting and scaled pixbuf blits, triggered because the 2 FPS animation timer called `queue_draw()` on every mapped glass form every 500 ms forever, even with no user input. The weak tier was already a still sprite (`glass_lite`), which is why it sat at 4.35%. Separately, `default_swaylock_running` walked every `/proc` PID with `Path.iterdir()` and `read_text()` (~100 ms per call).

## Weak PC (2 GB RAM, 2 vCPU)

| Metric | Before (u102 after, 1 boot) | After (u103, mean of 2) |
|---|---:|---:|
| Wall boot → login | 44.78 s | 42.83 s |
| Wall boot → desktop ready | 52.47 s | 48.73 s |
| Guest uptime when desktop processes were seen | 30.02 s | 28.59 s |
| `systemd-analyze` total | 20.55 s | 20.87 s |
| Session-ready marker uptime | 38.37 s | 35.52 s |
| SiOS session RSS / PSS | 144.96 / 114.40 MiB | 131.41 / 100.91 MiB |
| `sios ui` RSS / PSS | 97.10 / 81.10 MiB | 93.74 / 77.77 MiB |
| Total used RAM | 340.5 MiB | 314.3 MiB |
| Idle CPU busy % (whole VM, 60 s) | 2.45% | 1.13% |
| `sios ui` idle CPU (1-core %) | 4.35% | 2.00% |
| Rules-only first chat reply, cold | 2963 ms | 2008 ms |
| Rules-only chat reply, warm | 59.0 ms | 29.9 ms |

## Mid PC (4 GB RAM, 4 vCPU)

| Metric | Before (u102 after, 1 boot) | After (u103, mean of 2) |
|---|---:|---:|
| Wall boot → login | 41.32 s | 39.14 s |
| Wall boot → desktop ready | 48.59 s | 43.53 s |
| Guest uptime when desktop processes were seen | 26.29 s | 23.31 s |
| `systemd-analyze` total | 17.25 s | 17.18 s |
| Session-ready marker uptime | 32.84 s | 30.54 s |
| SiOS session RSS / PSS | 160.07 / 128.97 MiB | 149.27 / 118.08 MiB |
| `sios ui` RSS / PSS | 111.99 / 95.46 MiB | 111.56 / 95.00 MiB |
| Total used RAM | 445.4 MiB | 446.1 MiB |
| Idle CPU busy % (whole VM, 60 s) | 14.97% | 0.67% |
| `sios ui` idle CPU (1-core %) | 58.60% | 2.17% |
| Rules-only first chat reply, cold | 1744 ms | 2683 ms |
| Rules-only chat reply, warm | 31.6 ms | 29.0 ms |

Per-run after values:

| Run | Desktop ready | `sios ui` idle CPU |
|---|---:|---:|
| Weak 1 | 48.95 s | 2.02% |
| Weak 2 | 48.50 s | 1.97% |
| Mid 1 | 43.74 s | 2.18% |
| Mid 2 | 43.33 s | 2.17% |

## Boot path observations

- `systemd-analyze` itself did not improve (weak 20.55 s → 20.87 s). `NetworkManager.service` (~3.1 s) is still on the critical chain to `network.target`, and `dev-vda3.device` (~4.9 s) is disk probing under TCG. `NetworkManager-wait-online`, ModemManager, `grub-common`, smartmontools and `apt-daily.timer` are confirmed inactive/masked on the installed system, but they were not on the critical path to the login prompt.
- The wall-clock gain (about 3.7 s weak, 5.1 s mid, boot to desktop) comes from the installed GRUB menu timeout dropping from 5 s to 2 s on a single-OS install, `getty@tty1` `Type=simple` instead of `idle`, the direct `sios.ui.session --prepare-session` helper, precompiled `.pyc` (431 files), and deferring wake-word, hold-to-talk and lock-watcher startup until after the window is presented.
- Session-ready uptime improved by about 2.9 s on weak and 2.3 s on mid.

## Limits

- Two cold boots per profile, TCG only, no bare metal.
- The mid idle CPU result is for the software frames renderer used by QEMU std VGA. Hardware GL animation was not measured on this host.
- Visual quality while interacting was not compared with screenshots. The animation still runs at the tier FPS cap while the user is active, and during listening, speaking and working.
- Mid cold rules-only chat was slower in this pass (1744 ms → 2683 ms); one of the two mid runs was 3172 ms. This upgrade did not target chat latency, and the spread looks like host/TCG noise, but it is reported as measured.
- In-guest `import sios.cli` measured about 86 ms in these runs, versus about 17 ms recorded in Upgrade 102. On the host the same import is about 8 ms, within the 45 ms budget. The guest figure was taken after the 60 s idle sample and chat calls, and the method may differ from Upgrade 102, so it is not treated as a regression without a matching measurement.
