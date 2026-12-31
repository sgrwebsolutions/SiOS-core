# No-lag mode: the comfort-budget resource scheduler

SiOS uses whatever the computer has (CPU, GPU or integrated GPU, NPU, SSD),
but it always leaves the person using it enough room, so nothing glitches.
Weak computers are not made to suffer, and strong computers still fly.
See [ADR 0011](adr/0011-comfort-budget-resource-scheduler.md).

## For the user

    sios comfort            show what the AI is using, in plain words
    sios comfort quiet      hold back more (cool, silent, battery friendly)
    sios comfort balanced   default
    sios comfort turbo      use more of the machine when it is comfortable

In chat, "comfort" or "is it lagging?" shows the status, and "switch to quiet
mode" changes it. Replies stay one line, for example:

    AI may use 3 of 8 cores, keeping 2 free for you; holding back because you're typing. Background work: paused because you're using the computer. Mode: balanced.

## 1. Comfort budget

`src/sios/comfort/sensors.py` samples, cheaply:

- CPU busy fraction (/proc/stat) and load average
- RAM available and swap use (/proc/meminfo)
- pressure stall information: CPU, memory and IO (/proc/pressure/*)
- disk busy time (/proc/diskstats)
- temperature (thermal zones and hwmon)
- battery / AC (/sys/class/power_supply)
- user activity: keyboard/mouse idle time from X11 (XScreenSaver extension via
  ctypes, no extra package), falling back to keyboard/mouse interrupt counters
  in /proc/interrupts

Missing sensors return "unknown" and are simply ignored.

`src/sios/comfort/budget.py` turns a reading into a budget:

- **Headroom** reserved for the user and never touched: 50% of cores in quiet,
  25% in balanced, 12.5% in turbo (at least one core, except on 1-core machines).
- The AI's share shrinks when the user is active (input in the last 30 s), when
  other programs keep the machine busy, when it is warm (>= 80 C) or hot
  (>= 90 C), on battery (more when the battery is below 20%), and under
  pressure (PSI).
- **Background work** (self-improvement, scoreboard runs, Hive verification) is
  only allowed when the user is idle, memory is not tight, the machine is not
  hot and pressure is low. Strong machines may run two background jobs at once,
  weak ones one.

## 2. Enforcement

`src/sios/comfort/enforce.py` and `jobs.py`:

- **Model calls**: every Ollama request gets `num_thread` from the budget,
  `num_ctx` from the tier and memory, `num_gpu` when a GPU exists, `use_mmap`,
  and a shorter `keep_alive` on battery, in quiet mode or when memory is tight.
  When memory is tight the loaded models are unloaded (keep_alive 0).
- **Priority**: background jobs start with `nice -n 15` and `ionice -c 3`.
- **cgroups v2**: if a writable cgroup is available (or `systemd-run --user --scope`
  works), background work goes into `sios-background` with a CPU quota and low
  CPU/IO weight, and Ollama's runners into `sios-ai` capped at the AI's cores.
  Otherwise it falls back to nice/ionice plus the thread limit. On this
  development box there is no user systemd bus and the cgroup is root-owned, so
  the fallback is what runs here.
- **Defer / pause queue**: `sios improve`, `sios hive verify` and
  `sios bench --background` wait for a comfortable moment. If none comes within
  120 s (`SIOS_BG_MAX_WAIT`), the job is recorded in
  `$SIOS_HOME/comfort/deferred.jsonl` and SiOS says it will do it later.
  `--now` skips the wait. A running background job is paused (SIGSTOP) when the
  user comes back or a chat reply starts, and resumed (SIGCONT) afterwards.
- **Interactive first**: while the chat is answering, a marker tells background
  jobs to wait, so the reply the user is waiting for is never starved.
- Opening programs (including Wine) is something the user asked for and waits
  for, so it keeps normal priority.

`SIOS_COMFORT=off` disables the scheduler (used for the before/after runs).

## 3. Placement per hardware

`src/sios/comfort/placement.py` picks the model, context, threads, GPU layers and
keep-alive from the hardware tier and the live budget:

- RAM short: switch to a smaller installed model and keep weights memory-mapped
  so they stream from the SSD.
- GPU / integrated GPU / NPU detected (nvidia-smi, DRM cards, /dev/accel):
  layers go to the GPU (`num_gpu`), partly if VRAM is small.
- Strong, idle machine in turbo: a bigger installed model.
- Background slots: 1 on weak machines, 2 on machines with 8+ cores and 12 GB+.

## 4. Smoothness on the scoreboard

`sios bench --smoothness [--stress-user active|idle]` adds time to first token,
tokens per second and a **user-lag probe**: a tiny fixed interactive task
repeated while the AI and background work run; its median and p95 latency show
lag and jitter.

`scripts/comfort_stress.py` runs the stress scenario: 8 background CPU jobs plus a
60-token chat answer from the real `qwen2.5:3b` model, with the scheduler off and on.

Measured on this box (8 cores, 15 GB RAM, no GPU), 24 December 2026:

| Scenario | Scheduler | First token | Tokens/s | Chat answer (60 tokens) | User-lag median / p95 |
|---|---|---|---|---|---|
| User typing | off | 6.14 s | 0.18 | 345 s | 16.9 / 24.6 ms |
| User typing | on (background deferred, 3 threads) | 2.77 s | 8.44 | 9.9 s | 7.8 / 10.5 ms |
| User idle | off | 6.22 s | 0.18 | 344 s | 16.5 / 24.9 ms |
| User idle | on (background runs at low priority, 6 threads) | 2.79 s | 14.6 | 6.9 s | 7.7 / 14.5 ms |

Idle baseline of the probe with nothing running: about 7.8 ms. With no-lag mode
the user's small tasks stay at idle speed, and the chat answer arrives about 35
times faster under background load.

## 5. Streaming replies

On a terminal, chat replies are printed token by token as the model writes
them. Tool-call output is never shown as text. `SIOS_STREAM=off` disables it.

## 6. Only relevant tools

`src/sios/comfort/toolpick.py` sends the model only the tool groups that match the
request (files, system, software, web, settings, improvement, open, commands),
plus undo and remember. If nothing matches clearly, the full catalog is sent.
`SIOS_TOOLPICK=off` disables it.

Measured with `qwen2.5:3b` on five requests, prompt cache defeated with a nonce:

| | Tools sent | Prompt tokens | Prompt reading time |
|---|---|---|---|
| All tools | 32 | 1772 | 7.66 s |
| Relevant tools | 7.6 | 620 | 2.47 s |

The same tools were chosen by the model in both cases.

## Limits

- This box has no temperature, battery or GPU sensors, so those paths are
  covered by tests with mocked sensors only.
- Hard CPU caps need a writable cgroup v2 or a systemd user session; elsewhere
  SiOS uses nice/ionice and thread limits, which keep interactive work fast but
  do not hard-cap background CPU.
- Without X11 (Wayland, console), user activity falls back to input interrupt
  counters, which only tell whether input happened recently.
- User activity from input is only known while SiOS can read it; chat activity
  is always known.

## Background Wine base pre-warming (ADR 0198)

`sios.opener.wine_spaces.prewarm_wine_base_async()` initializes the shared
Wine base prefix in the background only when `comfort.budget.background_allowed`
is true, explicitly refusing to run on weak hardware tiers (`<= 2` cores or
`< 4 GB` RAM) while the user is active or when battery is below 20%. It runs
under `ionice -c 3` (idle I/O) and `nice -n 19` (lowest CPU priority).

## Weak-PC responsiveness pass (ADR 0200)

- The nearby transfer service exits when receiving is off, no pairing is active
  and no share link is live. Creating a link, turning receiving on or starting
  pairing starts it again.
- The Breath UI watches the summon signal file instead of polling it every
  250 ms, with a slow safety poll (2 s on the weak tier).
- `sios.core` loads its preview helpers lazily.
- Measurement: `tests/bench/weak_pc_bench_u128.py` and
  `tools/e2e/qemu_weak_pc_bench_u128.py`. Results: [perf/u128-results.md](perf/u128-results.md).
