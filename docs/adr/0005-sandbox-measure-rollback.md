# ADR 0005: Sandbox, measure, and rollback for every self-change

## Status

Accepted

## Context

A self-improving system can break the thing the user needs most: the
ability to talk to SiOS and recover.

## Decision

Every self-change follows:

observe → propose → test in isolation → measure → apply or reject → log

Apply only when sandbox tests pass and the score improves. Snapshot
files before apply. Keep `sios rollback` and `sios recover`. Allow
improvements only under `lab/` and `skills/`. Never let the loop edit
the recovery core.

## Consequences

- The demo can show a real accept, log, and rollback.
- A bad patch is rejected without touching the live tree.
- Future experiments, including new internal representations, use the
  same gate.
