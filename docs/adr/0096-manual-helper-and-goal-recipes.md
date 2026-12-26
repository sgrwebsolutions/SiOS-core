# ADR 0096: Manual Mode Helper & Goal Recipes in Breath Evolved

## Status
Accepted

## Context
The Screen-Aware Manual Mode Helper (`sios.helper`: struggle detection, the
two-step "Do you want some help?" / "Is this what you wanted to do?" flow, and
local screen context) and the Goal Engine's recipe registry (`sios.goals.registry`,
plus self-written learned recipes in `learned_goal_recipes.json`) were only
partly visible in the Breath Evolved Control Center. Users could not tune the
helper, see what it would suggest, or review and clean up self-written recipes
from the shell.

## Decision

### Backend: `src/sios/ui/helper_recipes_api.py`
- Each call binds `SIOS_HOME` to the shell's `base_dir` under a process-wide
  re-entrant lock and restores the previous value afterwards.
- `GET /api/helper/live` is read-only. It returns the helper UI settings
  (`enabled`, `sensitivity`: gentle | balanced | proactive, `quiet_hours`) from
  `helper_settings.json` under the state dir, recent local nudges and dismissals
  from `helper_log.jsonl`, the two helper prompts, and privacy metadata
  (`local_only: true`, `uploads_screenshots: false`, `status_note`).
- `POST /api/helper/settings` updates `enabled`, `sensitivity`, `quiet_hours`
  and/or `clear_nudges` and writes the settings file atomically. `enabled` and the
  sensitivity tuning (cooldown and repeat thresholds) are mirrored into the core
  helper settings so the real detector follows them. Unknown fields, non-boolean
  flags and sensitivities outside the allowlist return HTTP 400.
- `POST /api/helper/preview` accepts `situation`, `window_title` and
  `recent_errors`, builds in-memory struggle events, and runs the real helper
  modules (`StruggleDetector`, `HelpFlowSession.start_offer`, `guess_intent`,
  `infer_screen_assistance`, `helper_copy`) with the model disabled. It returns
  the two-step prompt, the guessed intent, proposed safe steps, alternatives,
  confidence and `dry_run: true`. The detector has no log or profile path, so the
  preview writes nothing and never executes an action or shell command.
- `GET /api/recipes/live` lists built-in recipes from `BUILTIN_RECIPES` and
  self-written recipes from `load_learned_recipes()` (plus runtime custom
  registrations), normalized to `id`, `name`, `description`, `source`
  (built-in | self-written), `sandboxed`, `steps_count` and `domain`, with
  summary counts and the list of local capabilities (`GENERIC_TOOLS` plus recipe
  capabilities).
- `POST /api/recipes/preview` accepts `{"goal": "..."}` and builds a dry-run
  plan with `parse_goal_intent` and `GoalEngine.resolve` on a non-persistent
  `SimulatedGoalSystem`, with `persist_answers=False` and a stub backend that
  never calls a model. It returns the matched recipe, planned steps, required
  capabilities, blockers and `dry_run: true`. Nothing is executed or installed.
- `POST /api/recipes/remove` removes one self-written recipe. The recipe id must
  match `^[a-z0-9][a-z0-9._-]{1,64}$` and contain no path separators, `..`,
  `~` or NUL (otherwise HTTP 400). Built-in recipes are hard-denied with HTTP
  403; unknown ids return HTTP 404. Without a token the endpoint issues a
  `WebConfirmationStore` challenge for action `recipe.remove` and the recipe id
  and returns HTTP 409 with the challenge payload. With a valid single-use
  `confirm_token` (or `approval_token`) bound to that action and id, the recipe
  is deleted atomically from `learned_goal_recipes.json` and the removal is
  recorded in the action journal; the confirmation store writes its own audit
  entries. Invalid, replayed or differently bound tokens return HTTP 403.

### Breath Evolved UI
- Rewind & Focus tab: **Manual Mode Helper** card with an enabled toggle, a
  sensitivity selector, a quiet-hours toggle, the "100% local — never uploads
  screenshots" badge, recent nudge counts, and a dry-run preview box ("Test what
  the helper would suggest") that shows the two-step prompt and proposed steps.
- Local Apps tab: **Goal Recipes & Capabilities** card with summary pills
  (built-in, self-written, capabilities), a search box and source filter, a
  dry-run goal preview ("Preview how SiOS would handle a goal"), and a Remove
  button on self-written recipes only. Removal first calls the endpoint without a
  token (HTTP 409 challenge), then uses the frosted-glass two-step confirmation
  modal with action `recipe.remove`.
- Both cards load only when their tab opens. The default canvas is unchanged, no
  new top-level tab was added, and all API data is rendered with
  `createElement` and `textContent`.

### Offline chat
- Read-only intents "manual helper", "screen helper", "manual mode helper" and
  "is the screen helper on" summarize helper state and privacy and suggest the
  Rewind & Focus tab. Phrases containing "helper" are routed before the legacy
  manual-mode switch, so "I wanna use the pc manually" still switches to Manual
  Mode.
- Read-only intents "goal recipes", "list my recipes", "self-written recipes" and
  "what capabilities do you have" summarize recipe and capability counts and
  suggest the Local Apps tab.

### Test hardening
- `tests/test_adaptive_memory.py` now bounds its Memory tab promise with a 30 s
  deadline, so a stalled load fails with a snapshot instead of hanging until the
  60 s CDP socket timeout. The CDP client it imports already uses the hardened
  60 s timeout and waits for navigation after `Page.navigate`.
