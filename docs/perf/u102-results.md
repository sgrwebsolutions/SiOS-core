# SiOS Upgrade 102 — Before/After Performance Results (ADR 0178)

> **Honesty note:** Numbers are from QEMU software emulation (TCG; this host has no `/dev/kvm`). They are **not** bare-metal timings. Each profile is one cold boot of an installed disk after first-boot onboarding. Absolute seconds are slower than a real PC. Memory footprints and before/after deltas are the useful comparison. Host load can move wall-clock times by a few seconds.

## Method

Same script and QEMU arguments as the baseline (`qemu_base_args` from `tools/e2e/qemu_iso_proof.py`):

- Weak: 2048 MiB RAM, 2 vCPU
- Mid: 4096 MiB RAM, 4 vCPU
- Desktop ready: `labwc` + `python3 -m sios ui` + a Wayland socket
- Idle sample: 5 s settle, then 60 s of `/proc/stat` and per-process CPU ticks
- Rules-only first reply: cold subprocess, `SIOS_LLM=mock`, `route_chat_message("what is my disk space")`

Baseline ISO SHA-256: `42e0fa3cad0a30a2d6ebd6a348ac94bcc2f259ba4d01f906681a03c0cb8b2b01` (HEAD `c53b964`)

Measured after-ISO SHA-256: `f622b765c83f36fb7c4455f898e5240a8ebea3f03ca5914091c43b716cb4766d` (HEAD `3b9fc54`)

After these measurements, the on-demand Ollama activation was changed to keep the system model store owned by root. Idle behavior is unchanged: Ollama remains stopped on the weak tier until local AI is requested.

An intermediate optimized ISO (`409aa204…`, `ec4513c`) improved the weak tier but **regressed mid-tier memory and idle CPU**. Cause: QEMU std VGA exposes `/dev/dri/card0` but no render node, and SiOS treated any `card*` as a GPU. The GL path started, fell back to frames, and kept the mid animation rate. The final ISO treats only `renderD*` as hardware GL and caps software animation at 2 FPS.

## Weak PC (2 GB RAM, 2 vCPU)

| Metric | Before (`c53b964`) | After (`3b9fc54`) |
|---|---:|---:|
| Wall boot → login | 47.71 s | 44.78 s |
| Wall boot → desktop ready | 55.56 s | 52.47 s |
| Guest uptime when desktop processes were seen | 31.72 s | 30.02 s |
| `systemd-analyze` total | 22.06 s | 20.55 s |
| Session-ready marker | absent | `ready uptime=38.37` |
| SiOS session RSS / PSS | 181.40 / 137.62 MiB | 144.96 / 114.40 MiB |
| `sios ui` RSS / PSS | 96.36 / 75.29 MiB | 97.10 / 81.10 MiB |
| Session supervisor | Python `sios ui --session` 41.36 / 31.57 MiB | bash `sios-session` 2.88 / 0.89 MiB |
| `ollama serve` at idle | active, 44.58 MiB PSS | inactive until local AI is requested |
| Total used RAM | 374.3 MiB | 340.5 MiB |
| Swap / zram | 0 / absent | 986.5 MiB zram, 0 used |
| earlyoom | not installed | active |
| Idle CPU busy % (whole VM, 60 s) | 21.66% | 2.45% |
| `sios ui` idle CPU (1-core %) | 39.25% | 4.35% |
| Rules-only first chat reply, cold | 3178 ms | 2963 ms |
| Rules-only chat reply, warm | 62.2 ms | 59.0 ms |
| `import sios.cli` | 17.84 ms | 17.01 ms |

## Mid PC (4 GB RAM, 4 vCPU)

| Metric | Before (`c53b964`) | After (`3b9fc54`) |
|---|---:|---:|
| Wall boot → login | 43.81 s | 41.32 s |
| Wall boot → desktop ready | 51.20 s | 48.59 s |
| Guest uptime when desktop processes were seen | 27.92 s | 26.29 s |
| `systemd-analyze` total | 18.73 s | 17.25 s |
| Session-ready marker | absent | `ready uptime=32.84` |
| SiOS session RSS / PSS | 294.21 / 249.49 MiB | 160.07 / 128.97 MiB |
| `sios ui` RSS / PSS | 208.87 / 187.26 MiB | 111.99 / 95.46 MiB |
| Session supervisor | Python `sios ui --session` 41.77 / 31.85 MiB | bash `sios-session` 2.94 / 0.91 MiB |
| `ollama serve` at idle | active, 41.83 MiB PSS | active, 43.53 MiB PSS (RAM ≥ 3 GiB) |
| Total used RAM | 489.1 MiB | 445.4 MiB |
| Swap / zram | 0 / absent | 1960.5 MiB zram, 0 used |
| earlyoom | not installed | active |
| Idle CPU busy % (whole VM, 60 s) | 38.13% | 14.97% |
| `sios ui` idle CPU (1-core %) | 147.63% | 58.60% |
| Rules-only first chat reply, cold | 1878 ms | 1744 ms |
| Rules-only chat reply, warm | 54.6 ms | 31.6 ms |
| `import sios.cli` | 16.35 ms | 18.13 ms |

## What changed

- `sios.voice` and `sios.ants` load heavy submodules lazily. Importing `sios.ui.app` no longer pulls Ants, Brain, Goals, STT, or TTS.
- Voice recorder and synthesizer are created on first use.
- Idle polls are slower on the weak tier. Settings reload is skipped when config mtimes are unchanged. Timer checks still run whenever the timer file exists, so a due timer is not missed.
- Software frame loops are decimated to about 16 frames. Software animation is capped at 2 FPS.
- Display-only `card0` is no longer treated as a GPU, so mid-tier QEMU uses the frames renderer instead of llvmpipe.
- `sios-session` prepares the environment once, then a small bash supervisor replaces the resident Python supervisor.
- The ISO installs `systemd-zram-generator` and `earlyoom`. The UI process is named `sios-ui` so earlyoom can avoid it.
- `ollama.service` starts at boot only when RAM is at least 3 GiB. On the weak tier it stays stopped until `select_backend` needs local AI. On the final image, `select_backend` creates `/run/sios-ollama/start`, and a systemd path unit starts the fixed system `ollama.service`. The system model store remains owned by root.
- The Breath UI writes `/tmp/sios-session-ready` with guest uptime.

## Limits

- One sample per profile. No bare-metal run.
- Mid idle CPU of the UI is still about 59% of one core under TCG software rendering.
- Cold rules-only chat improved only modestly (about 3.2 s → 3.0 s on weak).
- The session-ready marker is written when the window is presented, several seconds after the desktop processes appear.
- On-demand Ollama adds startup latency the first time local AI is requested on a weak PC.
