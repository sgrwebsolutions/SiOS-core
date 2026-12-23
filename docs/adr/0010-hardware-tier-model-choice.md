# ADR 0010: The hardware tier picks the local model

## Status

Accepted

## Context

SiOS must run on weak and strong PCs. Small models are fast but less
capable; bigger models are slower on CPU.

## Decision

Use Ollama with native tool calling. Map the tier's model size to a list
of preferred Qwen2.5 instruct models (1.5b for tiny, 3b for small, 7b for
medium) and use the first one that is installed. Fall back to an
OpenAI-compatible API, then to the built-in helper.

## Consequences

- The user never chooses a model.
- On the development machine (standard tier, CPU only), qwen2.5:3b runs at
  about 10 tokens/s and answers a task in a few seconds.
