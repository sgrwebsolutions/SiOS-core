# ADR 0003: Pluggable LLM with a mock fallback

## Status

Accepted

## Context

SiOS is chat-first, but many machines will have no local model and no
API key. The skeleton must still run, demo, and pass tests.

## Decision

Use a small backend interface. Support:

- mock (deterministic, no model)
- Ollama / other local OpenAI-compatible servers
- remote OpenAI-compatible APIs

Auto-select from hardware and what is actually available. Always keep
mock mode working.

## Consequences

- Development and CI do not need a model.
- Users with Ollama or an API key get a richer chat later without
  changing the agent loop.
