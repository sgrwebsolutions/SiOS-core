# ADR 0094: Personal Learning ("What SiOS Learned") & Offline Artifact Trust Verifier in Breath Evolved

## Status
Accepted

## Context
SiOS already had a local Week-One Learning engine ("Like a Pet", ADR 0052) and an
offline artifact trust / SLSA provenance verifier (ADR 0053), but neither was
reachable from the Breath Evolved Control Center or the offline glass-bar chat
router. Users could not see, correct or reset what SiOS learned about them from
the shell, and could not check a downloaded file's SHA-256 or provenance there.

## Decision

### Backend: `src/sios/ui/personal_trust_api.py`
- Personal data is read from and written to `SIOS_HOME/personal`, the same
  location the `sios me` CLI uses by default.
- `GET /api/personal/live` is strictly read-only and returns `what_do_you_know()`,
  the settings (`enabled`, `paused`, do-not-learn list, autopilot approvals),
  current suggestions, the hardware-aware pre-warm plan, learned routines and
  bound personal phrase shortcuts.
- `POST /api/personal/shortcut` validates a non-empty trimmed `phrase` and
  `routine_key` (each at most 120 characters) and binds them with
  `bind_shortcut`. Unknown routines or invalid input return HTTP 400.
- `POST /api/personal/settings` updates the reversible booleans `enabled` and/or
  `paused` (HTTP 400 for non-boolean values or an empty update).
- `POST /api/personal/forget` supports `mode=forget` (calls `forget(key)`),
  `mode=dont_learn` (calls `dont_learn(key)`) and `mode=reset`. Reset is
  fail-closed: it requires `confirmed=true` and a single-use
  `WebConfirmationStore` approval token bound to action `personal_reset` and
  target `all`. Missing, invalid, replayed or differently bound tokens return
  HTTP 403 and nothing is reset. Reset clears learned routines and shortcuts but
  keeps the learning settings.
- `POST /api/trust/verify` requires `artifact_path`: an existing regular file,
  without `..`, and not a sensitive file or a symlink to one (`.ssh`, `.gnupg`,
  `.aws`, `.kube`, `.env`, private keys, `*.pem`, `*.key`, `/proc`, `/sys`,
  `/dev`); bad paths return HTTP 400. It computes the SHA-256 locally, compares
  an optional `expected_sha256`, and when an optional `provenance_path` (validated
  the same way) is given, verifies the signed SLSA provenance with
  `verify_provenance` and `verify_artifact`. The result is a structured report
  with `verdict` (`verified`, `mismatch` or `digest_only`), checks and a plain
  explanation. The artifact is only read and never executed.

### Breath Evolved UI
- Memory & Habits tab: new **What SiOS Learned (Personal Adaptation)** card with
  the learning enabled toggle, learned routines and suggestions with per-item
  Forget and Don't Learn buttons, the shortcut list with a Phrase + Routine key +
  Bind Shortcut form, and Reset All Learned Routines through the existing
  frosted-glass two-step confirmation modal.
- Privacy tab: new **Artifact Trust & Provenance Verifier** card with inputs for
  the artifact path, optional expected SHA-256 and optional provenance JSON path,
  a Verify Artifact button, and a result rendered with `textContent` only.
- Both cards load only when their tab opens. The default canvas is unchanged and
  no new top-level tab was added.

### Offline chat router
- "what have you learned about me", "my learned routines" and "my personal
  shortcuts" return a read-only summary (routine count, shortcut count, learning
  on/off) with `suggested_tab=memory`.
- "verify artifact", "check provenance" and "verify sha256" explain offline
  SHA-256 and signed provenance verification with `suggested_tab=privacy`.
- After all built-in routes, an explicitly bound personal phrase shortcut is
  resolved read-only through `resolve_personal_phrase` and answered with what it
  maps to, with `suggested_tab=memory`. Generic fallbacks are not used.

### Test hardening
- The headless Chrome CDP client default timeouts rise from 30 s to 60 s, and the
  `/json/list` startup probe uses a 5 s per-probe timeout within a 20 s startup
  window, reducing flakes under heavy CPU load.

## Consequences
- Users can inspect, correct and reset personal learning, and verify artifacts
  offline, directly from Breath Evolved.
- Destructive reset stays behind the two-step confirmation; verification is
  read-only.
