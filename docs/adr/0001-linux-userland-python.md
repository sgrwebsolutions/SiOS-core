# ADR 0001: Linux userland and Python agent

## Status

Accepted

## Context

SiOS should run on weak and strong PCs. A custom kernel would slow the
first useful system down and raise the risk of an unbootable machine.

## Decision

Start with a Linux base. Build SiOS as userland plus an agent layer.
Use Python 3.10+ and the standard library for the skeleton so a fresh
clone can run tests and the demo with no extra packages.

## Consequences

- Hardware support comes from Linux.
- The first interface is a CLI chat.
- A custom kernel, compositor, or ISO can come later without rewriting
  the agent contracts.
