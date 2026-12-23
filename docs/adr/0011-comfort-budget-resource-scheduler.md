# ADR 0011: Comfort budget and resource scheduler for the local AI

## Status

Proposed (docs only; planned for the next milestone)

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
