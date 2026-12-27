# ADR 0132: Plain-English Voice, Comfort & Accessibility Studio + Spoken Daily Brief

- **Status:** Accepted
- **Date:** 2026-12-27
- **Upgrade:** Upgrade 58

## Context
SiOS is designed as a calm, human-first operating system that works equally well on older low-RAM PCs and modern desktops, for both sighted and low-vision users, and for people who prefer reading silently or listening to a warm local voice. Users need one plain-English place to adjust voice persona, speaking pace, text size, reduced motion, high contrast, and Focus-aware quiet hours — plus a calm Spoken Daily Brief synthesized strictly from local signals.

## Decision
1. **Local Comfort Profile & Presets (`src/sios/core/voice_comfort.py`):**
   - Persist the user's comfort profile and up to 20 reversible `undo_records` in `SIOS_HOME/voice_comfort.json` using atomic `0o600` writes with strict path and symlink checks.
   - Support validated fields (`voice_persona`, `speech_speed` clamped to `0.75..1.35`, `text_scale`, `reduced_motion`, `high_contrast`, `auto_speak_replies`, `quiet_hours_respect`) and 5 plain-English presets (`default`, `calm_reading`, `low_vision`, `weak_pc_still`, `voice_first`).
   - Detect local voice-engine readiness lazily via `shutil.which("piper")` and `importlib.util.find_spec("faster_whisper")` with zero heavy imports.
2. **Spoken Daily Brief (`build_spoken_brief`):**
   - Synthesize a 3–4 sentence plain spoken English brief from local `session_continuity`, `focus_shield`, `quick_notes`, and `self_repair` signals, stripped of all markdown symbols and code backticks.
   - Automatically respect `quiet_hours_respect` when Focus Shield is active (`should_speak_aloud=False`, `quiet_reason="Focus Shield is active"`) or when voice is muted.
3. **Preview-First Safety & Rewind Hub (20th Subsystem):**
   - Require a single-use 15-minute `confirm_token` from `preview_comfort_update` before `apply_comfort_update` mutates `voice_comfort.json`.
   - Snapshot the prior profile before every apply and register `voice_comfort` as the 20th subsystem in `rewind_hub.py`.
   - Add `voice_comfort.json` to `personal_backup.py`'s allowlisted personal stores (11 stores) so accessibility and comfort preferences travel with personal OS backups.
4. **Surface Integration:**
   - Authenticated loopback + `X-SiOS-Token` endpoints (`/api/comfort/profile`, `/api/comfort/brief`, `/api/comfort/preview`, `/api/comfort/apply`, `/api/comfort/undo`) via `src/sios/ui/voice_comfort_api.py` and `web_shell.py`.
   - Lazy `#cc-voice-comfort-card` inside the existing **Models & Voice** tab (12 top-level tabs unchanged, 0 eager fetches on initial load, DOM `createElement`/`textContent` only) plus CSS helper classes (`sios-reduced-motion`, `sios-high-contrast`, `sios-text-large`, `sios-text-xlarge`).
   - Lazy CLI subcommand `sios comfort` keeping `sios.cli` import latency well below 45 ms.
   - Read-only/preview routes in `chat_router.py`, 29th capability in `human_orchestrator.py`, and Command Palette indexing in `command_palette.py`.

## Consequences
- Users can tailor visual comfort, motion, contrast, and voice behavior in plain English with zero risk of getting stuck (every change is previewed and 100% reversible).
- Spoken briefings remain calm, local-only, and respectful of Focus Shield quiet hours.
