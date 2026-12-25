# ADR 0055: Weak-PC Performance Diet & Multi-Tier Hardware Scaling

- **Status:** Accepted
- **Date:** 2026-12-25

## Context
SiOS must run smoothly on a 2 GB RAM, 2-core old x86_64, HDD, no-GPU floor without forcing hardware upgrades, while scaling up automatically to saturate modern multi-core / GPU machines.

## Decision
1. **Measure first & enforce CI budgets (`src/sios/perf/`, `tests/perf/run_perf_bench.py`):** Track cold CLI import time, per-process PSS (`/proc/self/smaps_rollup`), template-brain first reply latency, GTK4 Cairo shell startup & PSS, and total SiOS idle PSS against strict tier budgets (`<= 220 MB` idle SiOS PSS on 2 GB RAM).
2. **Real cuts:** Lazy-load heavyweight CLI imports (`sios.agent`, `sios.ants.cli`, `sios.updates.cli`), cutting cold CLI import time by **33.4%** (89.1 ms -> 59.3 ms); generate deployable `zram-generator.conf` (50% zstd), `99-sios-diet.conf` (`vm.swappiness=100`), `60-sios-hdd-scheduler.rules` (`mq-deadline` + 256 KB readahead), `earlyoom.conf` protecting chat/voice/UI, and socket-activated `sios-helper.socket`; enforce `glass_lite` + `cairo` and disable nonessential background daemons on 2 GB while auto-offering Borrow Power.
3. **Strong-PC scaling:** Enable GPU offload, 7B+ model tier, 4–8 parallel workers, `glass_full`, and personal pre-warming on `>= 8 GB` / GPU hardware.

## Verification
- Unit & CI budget tests: `tests/test_perf_diet.py` (3/3)
- Real proof: `tests/real/19_weak_pc_real.sh` (live Xvfb GTK4 Cairo measurement + 6 diet configs + regression gate)
- QEMU 2 GB / 2-core UEFI boot: `tests/vm/qemu_first_boot_proof.py` (28.2 s <= 45 s budget)
