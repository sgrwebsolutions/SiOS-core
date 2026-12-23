# ADR 0009: The scoreboard gates self-improvement

## Status

Accepted

## Context

Self-improvement is only as good as its measurement. A lab workload alone
does not show whether SiOS still does everyday tasks.

## Decision

A scoreboard of realistic user tasks runs in throwaway sandboxes with
automatic checks. The improvement loop measures it before and after a
candidate change and rejects any change that lowers the score. The gate
uses the deterministic built-in planner so results are repeatable; the
real model can be scored separately with 'sios bench --backend ollama'.
Failed real tasks can be added as cases.

## Consequences

- Improvements cannot quietly break everyday tasks.
- The scoreboard becomes the engine for choosing what to improve.
