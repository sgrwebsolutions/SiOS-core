# SiOS Upgrade 102 — Baseline Performance Measurements (HEAD `c53b964`)

> **Honesty note:** All measurements below were taken inside QEMU software emulation (TCG, no `/dev/kvm` on this build host) booting a freshly built Stage-5 ISO installed onto a 48 GiB thin-provisioned virtio `qcow2` disk, using the exact `qemu_base_args` from `tools/e2e/qemu_iso_proof.py`. VM TCG numbers are **not** bare-metal numbers; absolute timings are slower than real hardware, while memory footprints (RSS/PSS, total RAM, swap/zram) and relative before/after deltas are directly comparable.

## Test Setup

- **Commit:** `c53b964` (pre-Upgrade 102)
- **ISO:** `/workspace/sios-proof/sios-0.2.0-stage5-amd64.iso`
  - Size: `1,186,897,920` bytes (1,131 MiB)
  - SHA-256: `42e0fa3cad0a30a2d6ebd6a348ac94bcc2f259ba4d01f906681a03c0cb8b2b01`
- **Installed disk:** Fresh replace-mode install onto virtio `/dev/vda`, first-boot onboarding completed once, then cleanly powered off so each profile measures a cold desktop boot straight to the Breath Home screen.
- **Method:** Cold boot -> wait for `labwc` + `python3 -m sios ui` + Wayland socket -> record `systemd-analyze` -> settle 5 s -> sample `/proc/stat` and per-PID CPU ticks over 60 s idle -> collect `/proc/<pid>/smaps_rollup` RSS/PSS, `/proc/meminfo`, zram/swap, `earlyoom`/`ollama` service state, and rules-only first chat reply (`SIOS_LLM=mock`).

## Baseline Summary Table

| Metric | Weak PC (2 GB RAM, 2 vCPU) | Mid PC (4 GB RAM, 4 vCPU) |
|---|---:|---:|
| Wall boot -> login prompt | 47.71 s | 43.81 s |
| Wall boot -> desktop ready (`labwc` + `sios ui` + Wayland) | 55.56 s | 51.20 s |
| Guest uptime at desktop ready | 31.72 s | 27.92 s |
| `systemd-analyze` total (kernel + userspace) | 22.06 s (8.91 s + 13.15 s) | 18.73 s (9.43 s + 9.30 s) |
| SiOS session RSS at 60 s idle (`sios ui` + `sios-session` + `labwc`) | 181.40 MiB | 294.21 MiB |
| SiOS session PSS at 60 s idle (`sios ui` + `sios-session` + `labwc`) | 137.62 MiB | 249.49 MiB |
| `python3 -m sios ui` RSS / PSS | 96.36 / 75.29 MiB | 208.87 / 187.26 MiB |
| `python3 -m sios ui --session` RSS / PSS | 41.36 / 31.57 MiB | 41.77 / 31.85 MiB |
| `labwc` RSS / PSS | 35.21 / 22.29 MiB | 35.09 / 21.90 MiB |
| `ollama serve` RSS / PSS (eager at boot) | 44.58 / 44.58 MiB (active) | 41.83 / 41.83 MiB (active) |
| Total used RAM (`MemTotal - MemAvailable`) | 374.3 / 1,973.6 MiB | 489.1 / 3,921.3 MiB |
| Swap / zram | 0.0 MiB (`zram0` absent) | 0.0 MiB (`zram0` absent) |
| `earlyoom` status | not installed (exit 4) | not installed (exit 4) |
| Idle CPU busy % over 60 s (whole VM) | **21.66%** (78.34% idle) | **38.13%** (61.87% idle) |
| `python3 -m sios ui` idle CPU (1-core %) | **39.25%** | **147.63%** |
| Running systemd services | 10 | 10 |
| `import sios.cli` (in-VM) | 17.84 ms | 16.35 ms |
| Rules-only first chat reply — cold subprocess (`SIOS_LLM=mock`) | **3,178.24 ms** | **1,878.32 ms** |
| Rules-only chat reply — warm in-process | 62.20 ms | 54.56 ms |

## Key Bottlenecks Identified by the Profile

1. **Idle CPU burn in `python3 -m sios ui` (39.3% of 1 core on 2 GB; 147.6% on 4 GB):**
   - Multiple tight idle timers (`150 ms` summon poll, `250 ms` state-file poll, `1000 ms` settings JSON reload, `1000 ms` timers/reminders poll, `2000 ms` `/proc` swaylock scan) plus continuous 10 FPS software Cairo redraws on 4 GB RAM without hardware GL (which also bloated `sios ui` PSS from 75.3 MiB to 187.3 MiB!).
2. **Eager import bloat in `sios.ui.app` and `sios.core.chat_router`:**
   - Importing `sios.ui.app` eagerly loads **81 `sios.*` modules** (301 total modules), dragging in all 18 `sios.ants.*` modules, all 10 `sios.brain.*` modules, `sios.goals.*`, `sios.voice.*`, and `cryptography` via `sios.voice.__init__ -> sios.voice.pipeline -> sios.goals.engine`.
   - `python3 -m sios ui --session` stays resident at **41.4 MiB RSS / 31.6 MiB PSS** for the entire session just waiting on `labwc`.
   - Cold rules-only `route_chat_message` takes **3,178 ms** on 2 GB / 2 vCPU because `chat_router` eagerly imports heavy subsystems.
3. **Eager `ollama.service` at boot (+44.6 MiB PSS on 2 GB):**
   - `ollama.service` is unconditionally enabled in `multi-user.target.wants`, consuming ~45 MiB PSS even when local AI is not requested on weak hardware.
4. **Missing zram & earlyoom on ISO:**
   - `zram0` is absent (0 MiB swap on a 2 GB PC) and `earlyoom` is not installed in `scripts/build_iso.sh`.
5. **Eager hidden UI drawers in `_do_activate`:**
   - `first_boot`, `settings`, `quick_settings`, and `notifications` drawers are built eagerly on every startup even when closed.
6. **No session-ready marker:**
   - `/tmp/sios-session-ready` is not written when the Breath UI finishes activating.
