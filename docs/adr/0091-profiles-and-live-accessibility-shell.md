# ADR 0091: Local User Profiles and Live Accessibility Controls in Breath Evolved

- **Status:** Accepted
- **Date:** 2026-12-26

## Context

Family profiles (`src/sios/family/`, ADR 0062) and accessibility settings (`src/sios/accessibility/`, ADR 0062) existed as local subsystems, but the Breath Evolved web shell only had an in-memory profile label (`POST /api/family`) and in-memory accessibility flags (`POST /api/accessibility`). Neither was shown in the Control Center, and the profile label could be changed without any confirmation.

## Decision

1. **Profiles & Accessibility API (`src/sios/ui/profiles_access_api.py`, wired in `src/sios/ui/web_shell.py`):**
   - `GET /api/profiles/live` lists the real profiles from the `FamilyStore` (`<base_dir>/family/profiles.json`) with role, Unix user, kid-safe / restricted boundaries (guardian approval for installs and purchases, screen-time limit) and the active profile from `family/active.json`. No profiles are invented; PIN salts and hashes are never returned. Old-OS import readiness is read from `old_os_import_state.json` and always reported as `optional: true, mandatory: false`.
   - `POST /api/profiles/switch` is fail-closed: a missing `approval_token` (including blind `confirmed: true`) is rejected with HTTP 403, `confirmed: true` is required, and the single-use token must be bound to action `profile_switch` and the exact `profile_id` in `WebConfirmationStore`. A scoped single-approval `PermissionBroker` then authorizes the action. Missing or malformed ids return HTTP 400; unknown ids return HTTP 404.
   - Kid-safe boundary: when the active profile has a restricted role (`kid` or `guest`), switching to an `owner` or `member` profile is refused with HTTP 403 `privilege_escalation_blocked`, even with a valid approval token. The switch only records the active profile atomically; the HTTP server never starts desktop sessions.
   - `GET /api/accessibility/live` returns the persisted settings (`reduced_motion`, `high_contrast`, `text_scale`, `spoken_replies`) from `accessibility.json`, defaulting to `false, false, 1.0, false`. A legacy `large_text: true` maps to text scale 1.22.
   - `POST /api/accessibility/settings` strictly validates booleans and a numeric `text_scale` within `0.9..1.4` (out-of-range or wrong types return HTTP 400) and persists atomically while keeping the other stored accessibility keys.

2. **Breath Evolved UI (`src/sios/ui/web/`):**
   - Saved accessibility settings are applied on `document.documentElement` on load and after each change: `data-reduced-motion="true"`, `data-high-contrast="true"`, and `--sios-font-scale` together with `data-text-scaled="true"`. Attributes are only set for non-default values, and all new CSS is scoped to those attributes, so the default Breath Evolved canvas, colors and drawer stay unchanged.
   - New lazy-loaded `Profiles & Access` tab lists profiles with a two-step confirmed `Switch` button (Switch is disabled for privileged targets while a restricted profile is active) and accessibility toggles plus a text-scale slider.
   - `profiles` (and alias `accessibility`) added to the chat deep-link pill allowlist.

3. **Chat router (`src/sios/core/chat_router.py`):**
   - "accessibility settings", "show profiles", "high contrast", "reduced motion" (and close variants, including "switch profile ...") return live read-only profile and accessibility status with `suggested_tab="profiles"`. Chat never switches profiles or changes settings.

## Verification

- `tests/test_profiles_and_accessibility_shell.py`: live HTTP for profiles and accessibility, blind switch 403, wrong-action token 403, two-step switch, token replay 403, invalid/unknown ids 400/404, kid-to-owner escalation blocked, accessibility persistence and 400 validation, read-only chat routing, and Headless Chrome across desktop (1440x900), tablet (1024x768) and mobile (390x844) checking default load stays clean, toggles update `document.documentElement` live, settings survive reload, with 0 console errors, 0 page errors and 0 horizontal overflow.
- `tests/test_control_center_all_tabs.py` includes the `profiles` tab.
