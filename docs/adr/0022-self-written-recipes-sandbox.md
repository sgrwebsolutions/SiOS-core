# ADR 0022 — Self-Written Recipes, Static Safety Checker & OS Sandbox

- **Status:** Accepted
- **Date:** 2026-12-24
- **Extends:** ADR 0020 (General Goal Engine)

## Context

The initial Goal Engine composer (`sios.goals.composer`) could only combine a small whitelist of declarative primitives. While that is the right safety boundary for tiny models on weak PCs, stronger local models (>= ~7B or GPUs with >= 8 GB VRAM) can solve novel tasks by authoring small bash or Python scripts — provided every script is safety-checked, sandboxed first, and confirmed by the user.

## Decision

Split recipe composition into two tiers (`sios.goals.composer` + `sios.goals.sandbox`):

1. **Tier A (weak PCs / small models < 7B)**:
   - Composes strictly from `COMPOSER_ALLOWED_ACTIONS` whitelisted primitives and dry-runs in `SimulatedGoalSystem`.

2. **Tier B (models >= ~7B, GPUs >= 8 GB VRAM, or explicit user opt-in)**:
   - Allows the model to author a small `bash` or `python` script recipe (`action="script_recipe"`).
   - **Static safety checker** blocks dangerous patterns (`rm -rf /`, `dd` to block devices, `mkfs`/partitioners, bootloader/EFI changes, `curl|sh` from unknown hosts, credential/SSH/token files, fork bombs, `chmod -R 777 /`) unless explicitly confirmed.
   - **OS sandbox first**: detects and uses `bwrap` (bubblewrap), `firejail`, `unshare`, or a restricted throwaway tempdir fallback; disables network (`--unshare-net`) unless the recipe declares `allow_network: true`; enforces a strict timeout; and captures the filesystem diff (`created`, `modified`, `deleted`).
   - **Confirmation & undo**: verifies the goal end-state probe, shows the user the plan plus a plain-language summary of what the script does, requires confirmation (`risk_level="confirm"`), and executes under the undo journal.

3. **Versioning & Ants sharing**:
   - Learned recipes auto-increment `version` on updates.
   - Opt-in Ants sharing publishes signed, scrubbed `goal_recipe` packets.
   - Every imported Ants recipe **must re-pass the local sandbox** on the receiving machine before it can be used; the sender's `sandbox_verified` flag is never trusted.

## Consequences

- Weak PCs stay fast and safe on Tier A primitives (and benefit from Ants-shared recipes).
- Stronger PCs can self-author solutions to unprogrammed tasks without risking host files, bootability, or credentials.
