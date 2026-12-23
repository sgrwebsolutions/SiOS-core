# ADR 0008: Every change is journaled; undo is always available

## Status

Accepted

## Context

People want to undo. Fear of breaking something stops them from trying.

## Decision

Every state-changing tool records a journal entry with the information
needed to reverse it. Deletes and overwrites move data into
'$SIOS_HOME/trash'. "undo" in chat is handled by the agent directly, not by
the model, so it works with any backend. Because deletes and file changes
can be undone, only genuinely risky actions ask for confirmation.

## Consequences

- Users can try things without fear.
- Some actions (for example running arbitrary commands) cannot be undone
  and are marked "[cannot undo]" in 'sios changes'.
