# ADR 0007: Chat first, with a protected recovery core

## Status

Accepted

## Context

The primary interface is conversation. A traditional desktop is
secondary. If an improvement goes wrong, the user must still be able
to reach SiOS.

## Decision

Start with CLI chat. Keep voice and desktop as later, hardware-gated
features. Protect a minimal core: recovery, rollback, CLI entry, agent
loop, and improvement loop. Risky actions need confirmation. Dangerous
commands are refused.

## Consequences

- The user-facing story stays simple.
- Self-modification cannot target the modules required to recover.
- Desktop and voice can be added without changing the safety rules.
