# ADR 0002: Hardware tiers drive adaptation

## Status

Accepted

## Context

The same SiOS build must feel usable on a small laptop and a strong
desktop. The user should not pick model sizes or feature flags.

## Decision

Detect CPU, RAM, GPU, storage, and battery. Classify the machine as
`nano`, `lite`, `standard`, or `performance`. The tier chooses
concurrency, local-model size, and which features are enabled.

## Consequences

- First boot writes an adaptive config automatically.
- Weak machines stay in mock or remote-LLM mode.
- Strong machines may use a local model and later voice/desktop.
