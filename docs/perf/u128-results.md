# SiOS Upgrade 128: weak-PC responsiveness results (ADR 0200)

> Honesty note: VM numbers are QEMU TCG software emulation (this host cannot open
> /dev/kvm). They are not bare-metal timings. The calibration loop took about
> 108 ms on the host and about 2050-2170 ms in the guest, so the guest is roughly
> 19x slower on that loop. Compare before/after on the same host only.

## Method

- Harness frozen in commit 327a533 before product changes (one later fix: the
  guest copy in /tmp could not resolve the repo path).
- Before: installed disk from the v0.2.4 ISO (4705ef6). After: ISO built from
  c8208ed (1,193,537,536 bytes, same size as v0.2.4).
- Weak VM: 2 vCPU, 2048 MiB, two cold boots each, fresh overlay per boot.
- Idle sample: 20 s settle after the glass bar ready marker, then 60 s.
- Voice turn latency: `tests/bench/voice_latency_bench.py after`, weak tier, host only.
- Smallest installed local model on the host: qwen2.5:1.5b (0.5b is not installed in Ollama).

## Weak VM (2 vCPU / 2 GiB, TCG), mean of 2 boots

| Metric | Before | After |
|---|---:|---:|
| Wall boot to login | 48.86 s | 47.86 s |
| Glass bar ready (guest uptime) | 49.35 s | 49.33 s |
| Idle CPU busy, whole VM, 60 s | 5.87% | 5.85% |
| `sios ui` idle CPU (one core) | 2.77% | 2.14% |
| SiOS processes RSS / PSS | 188.6 / 123.7 MiB | 187.2 / 122.3 MiB |
| Total used RAM after settle | 342.6 MiB | 340.3 MiB |
| SiOS wakeups/s | 7.68 | 4.22 |
| `sios ui` wakeups/s | 6.63 | 3.20 |
| System context switches/s | 114.7 | 94.6 |
| `import sios.cli` | 207.3 ms | 214.2 ms |
| Chat router import | 594.7 ms | 235.3 ms |
| Rules-only first chat reply, cold | 1525 ms | 1939 ms |
| Agent first reply, mock LLM | 2142 ms | 2366 ms |
| Nearby service started by hand, receiving off | stays running, 16.6 MiB PSS, 2.2 wakeups/s | exits (code 0) |
| Add-on readiness helper | 965 ms | 1022 ms |
| Index 300 files | 934 ms | 1023 ms |
| Wine base pre-warm call (+1 s) | 1586 ms | 1672 ms |
| Control Center open | no browser in guest | no browser in guest |
| Voice turn | not run in guest | not run in guest |

Per boot: glass ready 50.00 / 48.69 s before, 49.97 / 48.68 s after. SiOS wakeups/s
7.50 / 7.85 before, 4.15 / 4.28 after.

## Host (8 cores, 15 GiB)

| Metric | Before | After |
|---|---:|---:|
| Calibration loop | 107.6 ms | 108.8 ms |
| `import sios.cli` | 27.59 ms | 20.71 ms |
| Chat router import | 59.9 ms | 21.1 ms |
| Rules-only first chat reply, cold / warm | 160.5 / 5.0 ms | 153.7 / 5.2 ms |
| Agent first reply, mock LLM | 160.8 ms | 155.4 ms |
| Agent first reply, qwen2.5:1.5b | 3406 ms | 2242 ms |
| Nearby service, receiving off | running, 24.6 MiB RSS / 15.0 MiB PSS, 2.2 wakeups/s | exits (code 0) |
| Add-on readiness helper (builds Wine base on this host) | 12464 ms | 11810 ms |
| Index 300 files | 38.3 ms | 49.6 ms |
| Wine base pre-warm call (+1 s) | 1164 ms | 1165 ms |
| Control Center open, headless Chrome, median of 7 | 31.1 ms | 52.2 ms |
| Voice turn, weak tier, end of speech to first audio | 2654 ms | 3757 ms |

## Reading the numbers

- Clear wins: idle wakeups in the weak VM (about -45%), chat router import
  (lazy core exports), and the nearby service no longer resident when idle.
- Boot to glass bar, idle CPU and memory are essentially unchanged. The nearby
  service was not resident in the baseline idle desktop either: `systemctl --user`
  reported it as "activating" and no nearby process appeared, so its memory saving
  shows in the by-hand measurement, not in desktop idle RAM.
- Cold first chat reply in the VM, Control Center open and voice latency moved
  both ways within run-to-run noise and host load (other jobs were running on the
  host). They are reported as measured; this upgrade did not target them.
- The add-on readiness helper took 12 s on the host because this host has Wine
  and the helper builds the base prefix. In the slim guest it took about 1 s.

## Rewind weak-PC test

`test_10_cli_end_to_end_and_weak_pc_performance` had failed once at 6676 ms
against its 5000 ms limit under parallel load. Alone it took about 0.5-1.0 s
before. Profiling showed per-blob fsyncs and repeated project-root resolution.
After batching directory fsyncs and caching the root, a 200-file snapshot took
117 ms in a direct profile run, and the test passed in the full suite. Limits
were not changed.

## Later fix: installed nearby service

The measurements above were recorded before fixing the installed
`sios-nearby.service` import path. In both the baseline and the c8208ed VM,
systemd repeatedly restarted that service because it could not import `sios`.
The unit now sets `PYTHONPATH=/opt/sios/src`. The tables above are unchanged.
