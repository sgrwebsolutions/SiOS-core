# ADR 0137: Zero-Jargon Error Translator & Automatic Next-Step Recovery

- **Date:** 2026-12-28
- **Status:** Accepted

## Context
SiOS's core philosophy is *"never just errors (finds or builds a way)"* and *"minimum technical complexity to user"*. While individual subsystems already had friendly summaries, unexpected Python/Linux/HTTP errors could still surface raw error codes or tracebacks without telling an ordinary user what happened or what to click/run next.

## Decision
1. **Zero-Jargon Error Translator (`src/sios/core/human_errors.py`)**:
   - Implemented `translate_error(exc_or_msg, context="")` returning `{code, human_message, why_it_happened, suggested_actions, recoverable}` across 15 everyday failure categories (file not found, permission denied, disk full, offline/DNS, timeout, blocked secret file, blocked SSRF, confirmation/approval required, corrupt JSON/settings, missing app/command, missing local AI/Ollama, port in use, read-only filesystem, invalid input/bad path, and a warm non-scary fallback).
   - Implemented strict `scrub_error_text()` to strip API tokens (`sk-`, `ghp_`, `Bearer`, `Basic`), credential key/value pairs, raw Python tracebacks, and full filesystem paths outside safe basenames.
   - Added a bounded private error journal (`SIOS_HOME/friendly_errors.json`, atomic `0o600` writes, max 20 entries) via `record_friendly_error()` and `get_recent_friendly_errors()`.
2. **Additive, Non-Breaking Wiring Across SiOS Surfaces**:
   - **`src/sios/core/self_repair.py`**: `diagnose_self_repair()` surfaces `recent_friendly_errors`, `recent_error_count`, and deduplicated `recovery_suggestions` while preserving `healthy=True` when all 5 local pillars pass.
   - **`src/sios/core/chat_router.py` & `src/sios/core/nlu_intent.py`**: Added `"what went wrong"` and `"something broke"` routing to self-repair diagnostics, and translated caught `router_error` exceptions through `record_friendly_error()`.
   - **`src/sios/core/human_orchestrator.py`**: Wrapped read-only capability execution so unexpected exceptions record a friendly error and return a `recovered_error` step with a clear next action instead of crashing.
   - **`src/sios/ui/web_shell.py`**: Added `_enrich_json_error()` on 4xx/5xx JSON responses to attach additive `human_message`, `why_it_happened`, `suggested_action`, and `suggested_actions` fields while preserving all existing `ok`/`error` keys.
   - **`src/sios/cli.py`**: Added lazy top-level exception translation (`_handle_cli_exception`) in `main()` so ordinary users never see raw Python tracebacks unless `SIOS_DEBUG=1`, keeping `import sios.cli` strictly lazy (≤ 45 ms).

## Verification
- `tests/test_human_errors.py` (all 15 categories, secret scrubbing, `0o600` + 20-entry cap, `self_repair`/`chat_router`/`human_orchestrator`/`web_shell`/`cli` integration, `import sios.cli` ≤ 45 ms, Python 3.10 AST & ≤ 250-line check).
- Regenerated `src/sios/core/protected_manifest.json` (`verify_protected_core()` `healthy=True`, 0 mismatches/missing).
- Sequential verification: targeted tests, full unit suite (`bash scripts/test.sh`), Go USB Maker (`go test ./...`), and full E2E suite (`bash tools/e2e/run.sh`).
