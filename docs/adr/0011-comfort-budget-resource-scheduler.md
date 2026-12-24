# ADR 0011: Comfort budget and resource scheduler for the local AI

## Status

Accepted and implemented (milestone 4, no-lag mode). See [docs/NO_LAG.md](../NO_LAG.md).

## Context

SiOS must feel smooth on weak PCs and still use strong hardware fully.
Local AI inference can saturate the CPU, fill RAM, heat the machine, and
drain the battery. Users notice lag immediately and blame the system.

## Decision

The local AI uses every resource the machine has: CPU, GPU or integrated
GPU, NPU where available, and the SSD (memory-mapped or streamed model
weights) when RAM is short. A resource scheduler decides how much each
resource the AI may use, within a **comfort budget**:

- Always reserve headroom for the user (CPU, RAM, I/O), so the desktop and
  chat stay responsive.
- When the user is active, drop AI work (inference, self-improvement,
  indexing) to low priority and give resources back.
- Be thermal-aware: slow down when the machine gets hot.
- Be battery-aware: use less power on battery, more when plugged in.
- On strong hardware, scale up automatically: bigger models, parallel
  requests, speculative decoding.

The scoreboard measures speed and responsiveness (time to first reply,
task duration, slowdown while the user is active), not only pass/fail, so
SiOS can tune these settings per machine through the same safe improvement
loop (sandbox, measure, apply or reject, rollback).

## Consequences

- Weak PCs never lag because of the AI.
- Strong PCs get more capability without configuration.
- Scheduler settings become tunable parameters judged by measured
  responsiveness.

## Implementation (milestone 4)

- `src/sios/comfort/`: sensors, budget (quiet / balanced / turbo), placement,
  enforcement (cgroups v2 or systemd scope when available, else nice/ionice and
  Ollama thread limits), background defer/pause queue, tool picking, smoothness.
- `sios comfort [quiet|balanced|turbo]`, chat tool `comfort_status`.
- `sios bench --smoothness` measures first token, tokens/s and user lag.
- Streaming chat replies.
- Measured on the development box with qwen2.5:3b under background load: chat
  answer 345 s -> 9.9 s while the user types, user-lag median 16.9 ms -> 7.8 ms.

