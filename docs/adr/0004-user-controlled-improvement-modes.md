# ADR 0004: User-controlled local and connected modes

## Status

Accepted

## Context

Self-improvement can use local compute and, optionally, a mother git
repository. The user must be able to switch modes at any time.
Contribute-back must never be silent.

## Decision

Default to **local** mode. **Connected** mode may fetch from a
configurable `mother_remote`. Fetch does not apply changes. Contribute
stays off until the user allows it. The mother URL is not hard-coded;
the intended long-term GitHub account is `sgrwebsolutions`.

## Consequences

- Offline machines stay fully usable.
- The owner can point Connected mode at whichever mother repo exists.
- Updates still have to pass the sandbox loop before they land.
