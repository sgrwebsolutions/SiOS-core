# ADR 0127: Personal Plain-English Recipes & One-Click Workflows

- **Status:** Accepted
- **Date:** 2026-12-27

## Context
Users frequently repeat the same multi-step local checks — starting their day with PC health + where they left off + Today Hub, checking battery/thermals before deep focus or gaming, or running a safe cleanup check. Typing compound requests every time is unnecessary friction, while traditional shell scripts are intimidating and unsafe for everyday users.

## Decision
1. **Personal Plain-English Recipes Engine (`src/sios/core/personal_recipes.py`):**
   - Provide 4 built-in read-only/preview-safe starter recipes (`Morning Brief`, `Deep Work`, `Safe Cleanup Check`, `Game Readiness`) plus up to 30 custom user recipes stored locally in `SIOS_HOME/personal_recipes.json` (`0o600` atomic writes, secret-pattern scrubbed).
   - Execute every recipe strictly through `sios.core.human_orchestrator` (zero shell execution, zero `sudo`, zero `eval`/`exec`).
   - Pre-validate custom prompts on `save_recipe()` so users immediately see the planned SiOS steps.
   - Enforce preview-first safety: read-only recipes run immediately and update `run_count` / `last_run_at`; any recipe containing a state-changing step never runs without a single-use `confirm_token` issued by `preview_recipe()` (15-minute TTL).
2. **Command Palette, API, Breath UI, CLI, Chat Router & Orchestrator Integration:**
   - Index both built-in and custom recipes in `command_palette.search_palette()` (`kind="recipe"`) so `Ctrl+K` finds and launches them instantly.
   - Add authenticated `GET /api/recipes`, `POST /api/recipes/save`, `POST /api/recipes/delete`, and `POST /api/recipes/run` endpoints in `src/sios/ui/personal_recipes_api.py` wired through `web_shell.py`'s modular dispatchers.
   - Add a lazy `#cc-personal-recipes-card` inside the existing `Memory & Habits` Control Center tab (12 tabs unchanged, 0 eager fetches on initial load, pure DOM `createElement`/`textContent` rendering).
   - Add lazy CLI subcommands `sios recipes [--json]` and `sios run-recipe <name-or-id> [--preview] [--json]`, read-only/preview `chat_router` routes, and register `personal_recipes` as the 24th `human_orchestrator` capability.

## Consequences
- Everyday users can build and run reusable multi-step SiOS workflows in plain English with zero code and full preview-first safety.
- All personal recipes stay 100% local, secret-scrubbed, searchable via `Ctrl+K`, and covered by `protected_manifest.json`.
