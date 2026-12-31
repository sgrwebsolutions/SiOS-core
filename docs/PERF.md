# SiOS Performance Diet & Hardware Scaling

SiOS runs comfortably on a **2 GB RAM, 2-core old x86_64 CPU, HDD, no-GPU** floor without making the PC suffer, while scaling up automatically on 4 GB mid-range PCs and >= 8 GB / GPU machines.

## Measured Before vs. After (2 GB Weak-PC Floor)

| Metric | Baseline (Before Diet) | After Diet | Weak-PC CI Budget | Notes |
| --- | ---: | ---: | ---: | --- |
| Cold `sios.cli` import time | **89.1 ms** | **~59.3 ms** (**-33.4%**) | `<= 80.0 ms` | Lazy-loaded `sios.agent`, `sios.ants.cli`, `sios.updates.cli` |
| Cold CLI PSS (`/proc/self/smaps_rollup`) | **18.22 MB** | **~17.57 MB** | `<= 40.0 MB` | Reduced eager imports |
| First chat reply (template brain) | **6.66 ms** | **~6.74 ms** | `<= 150.0 ms` | 0 MB LLM RAM on 2 GB floor |
| GTK4 Breath evolved shell startup (Cairo, Xvfb) | **148.7 ms** | **~149 ms** | `<= 1500.0 ms` | Automatic `GSK_RENDERER=cairo` + `glass_lite` |
| GTK4 shell PSS (Cairo) | **85.27 MB** | **~85.3 MB** | `<= 140.0 MB` | No heavy GPU blur shaders on weak PCs |
| Total SiOS Idle PSS (all active SiOS services) | ~180 MB (eager bg) | **~98.0 MB** | `<= 220.0 MB` | Socket-activated helper (0 MB idle), nonessential bg daemons off |
| QEMU UEFI/Secure Boot (`-m 2048 -smp 2`) boot | **28.2 s** | **28.2 s** | `<= 45.0 s` | Verified by `tests/vm/qemu_first_boot_proof.py` |

## Hardware Tier Ladder (`src/sios/perf/profile.py`)
- **Weak (`<= 2.5 GB RAM` or `< 4 GB & <= 2 cores`):** Template-only brain (optional `qwen2.5:0.5b` on demand), auto-offers Borrow Power for heavy AI, `GSK_RENDERER=cairo` + `glass_lite`, zram 50% (zstd), `vm.swappiness=100`, `mq-deadline` + 256 KB readahead on rotational HDDs, `earlyoom` protecting `sios-ui|sios-chat|sios-voice`, socket-activated helper, nonessential background services OFF unless requested.
- **Mid (`4 GB – 7.9 GB RAM`):** `qwen2.5:1.5b` / `3b`, `glass_standard`, zram 35%, `vm.swappiness=60`, 2–4 parallel workers.
- **Strong (`>= 8 GB RAM` or dedicated GPU):** `7b+` with GPU offload, 4–8 parallel workers, `glass_full`, automatic personal pre-warming enabled.

## Running the Reproducible Harness
```bash
PYTHONPATH=src python3 tests/perf/run_perf_bench.py
bash tests/real/19_weak_pc_real.sh
```

## Upgrade 128 weak-PC pass (ADR 0200)

Weak VM (2 vCPU / 2 GiB, TCG, mean of 2 boots): SiOS idle wakeups fell from about
7.7/s to about 4.2/s, and chat router import from about 595 ms to about 235 ms.
Boot to glass bar (about 49 s guest uptime), idle CPU (about 5.9%) and SiOS PSS
(about 123 MiB) stayed the same. See [perf/u128-results.md](perf/u128-results.md).
