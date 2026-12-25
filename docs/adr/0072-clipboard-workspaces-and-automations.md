# ADR 0072: Secret-Safe Local Clipboard, Workspaces, Focus Modes & Plain-Language Automations

- **Status:** Accepted
- **Date:** 2026-12-25

## Context
Everyday desktop productivity relies on clipboard history, switching cleanly between project contexts, silencing distractions during deep work or gaming, and automating repetitive file chores. Existing OS tools either store plaintext passwords/credit cards in clipboard history, lack reversible safety nets for automations, or require scripting.

## Decision
Add `src/sios/workspace/` — 100% local, zero-egress, Rewind-backed everyday productivity primitives:

1. **Secret-Safe Local Clipboard (`src/sios/workspace/clipboard.py`):**
   - Atomic `0600` JSON store sealed at rest via `KeySealManager` (authenticated SHA-256 CTR + HMAC-SHA256) with configurable TTL (default 24h) and max item cap.
   - Automatic secret exclusion: never stores text from password-manager/private windows (`KeePassXC`, `Bitwarden`, `1Password`, Private Browsing/Incognito) or text matching Luhn-valid credit cards (13–19 digits), PEM private keys, JWTs, API tokens (`ghp_`, `sk-`, `xai-`, `AKIA...`, `Bearer ...`), or password assignments. Only increments integer `secrets_skipped_count`.
   - EN/FR/RU search (`"what was that link I copied?"`, `"quel était ce lien?"`, `"какая была ссылка?"`), pin, and clear.

2. **Named Workspaces & Focus / Gaming Modes (`src/sios/workspace/modes.py`):**
   - Save & restore named workspaces (`"ProjectAlpha setup"`) capturing apps, active folder, tabs, documents, and notes, linked directly to SiOS Resume (`SessionStore`).
   - Focus Mode & Gaming Mode enable DND, pause background model downloads, Ants gossip, and Borrow Power lending, suppress Struggle Helper, and restore exact prior flags cleanly on exit or expiry.

3. **Plain-Language Local Automations (`src/sios/workspace/automations.py`):**
   - Compiles EN/FR/RU plain-language rules into deterministic folder-watch (`move_files`, `organize_folder`) and schedule (`backup_folder`) rules.
   - Strict allowlist (`ALLOWED_ACTIONS`) — rejects arbitrary shell commands; enforces symlink & path-traversal checks, dry-run preview before enabling, automatic **Rewind** checkpoint before any file-modifying run (with `undo_last_move_run`), and rate/loop guards.

4. **Integration & Privacy Receipt:**
   - Lazy-loaded `sios clipboard`, `sios workspace`, and `sios auto` CLI subcommands (`test_perf_diet` green).
   - Breath Evolved live shell chat intents + `/api/clipboard`, `/api/workspace`, `/api/automations`.
   - Signed Weekly Privacy Receipt `workspace_and_automations` section proving `clipboard_local_only: true`, `secrets_skipped_count`, `active_automations`, and `cloud_egress_bytes: 0`.

## Verification
- Real E2E proof: `tools/workspace_automations_e2e_proof.py`.
- Unit tests: `tests/test_workspace_automations.py`.
- Chroot E2E: `scenario_ao_clipboard_workspaces_automations` in `tools/e2e/harness.py`.
