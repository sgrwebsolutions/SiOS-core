# ADR 0020: General Goal Engine (Recursive Capability Resolution)

- **Status:** Accepted
- **Date:** 2026-12-24

## Context

Earlier milestones gave SiOS strong building blocks: hardware detection, the
comfort budget, the journal/undo layer, the "open anything" ladder, the Breath
evolved UI, offline voice, and the local "Need a hand?" helper.

Stage 6 is not a single-purpose gaming feature — it is how a person uses a PC
in SiOS. Whether the user says *"Play Bohemian Rhapsody"*, *"I wanna play
Cyberpunk 2077"*, *"Fix my sound"*, *"Print invoice.pdf"*, *"Video call with
mom"*, *"Watch YouTube"*, or *"Open report.docx"*, the OS should treat every
sentence as a **goal with a concrete end state**, probe what the machine can
currently do, fill only the missing gaps with undo-backed recipes, and verify
the end state is reached.

## Decision

Introduce `sios.goals` — a general, recursive **Goal Engine**:

1. **Multilingual intent parsing (`sios.goals.intents`)**:
   - Turns English, French, and Russian sentences (with fuzzy game-name matching)
     into a `GoalIntent` declaring a concrete `end_state`, `required_capabilities`,
     ready-screen copy, and helper-suppression policy.

2. **Recursive capability resolver (`sios.goals.engine`, `sios.goals.registry`)**:
   - Each required capability is checked by a **probe** against the active
     `GoalSystem` (real Linux probes via `wpctl`, `dpkg`, `lpstat`, `/dev/video*`,
     or `SimulatedGoalSystem` for deterministic testing and demos).
   - If a capability is missing, the resolver picks a declarative **provider
     recipe**, recursively resolves that recipe's own `requires` capabilities
     first (cycle-protected, topological order), and builds a minimal `GoalPlan`.
   - After executing each step, the engine **re-probes** the capability to
     confirm it is satisfied, or surfaces an honest blocker (e.g., insufficient
     disk space, missing microphone).

3. **User preference questions vs. technical decisions (`sios.goals.preferences`)**:
   - Genuine user-facing choices (browser: Firefox / Chrome / Brave / Chromium;
     music service: YouTube Music / Spotify; video call app) ask **one short
     question with options** and remember the answer in `sios.memory`.
   - Technical choices (i386 multiarch, `contrib`/`non-free`, GPU driver
     packages, SOF/Linux audio firmware, Proton version, GameMode, FSR launch
     options) are decided automatically without nagging the user.

4. **Undo-backed execution & safety (`sios.journal`)**:
   - Every system-mutating step records a `goal_step` undo entry in
     `sios.journal`, so `sios undo` / `journal.undo_last()` rolls back package
     installs, multiarch/repo additions, audio sink/mute/firmware changes,
     Bluetooth state, Steam Play/Proton config, and CUPS changes.
   - Risky changes (proprietary NVIDIA driver, bootloader) carry
     `risk_level = "confirm"` (`requires_confirmation = True`) and keep a safe
     fallback boot entry.
   - Hardware fit (CPU, RAM, GPU, VRAM) is assessed honestly for games (e.g.,
     *"will run on low settings — FSR enabled"*); SiOS warns instead of refusing.

5. **Extensible, Ants-shareable recipe registry (`sios.goals.schema`)**:
   - Provider recipes (`CapabilityRecipe`) are **data-only** JSON dicts with a
     strict allowlist of fields, action names, and package-name regexes
     (`validate_goal_recipe`). No shell code or arbitrary commands are allowed.
   - `export_recipe_for_ants()` wraps validated recipes for future signed,
     sandbox-tested sharing over Ants.

6. **Initial goal packs shipped in Stage 6**:
   - `play_music` (local audio files & streaming with browser/service choice + audio readiness)
   - `play_game` (Steam + ProtonDB lookup with offline catalog fallback, plugin interface for GOG / Epic via Heroic / Lutris, GPU drivers per vendor, hardware fit & launch options, disk check)
   - `open_web` (browser preference + audio readiness)
   - `fix_sound` (missing firmware, PipeWire service, HDMI vs speakers, Bluetooth headset, unmute)
   - `print_document` (CUPS install/start, printer discovery, print job)
   - `video_call` (browser, audio, camera check with honest audio-only warning, mic unmute)
   - `open_file` (delegates to the existing `sios.opener` open-anything ladder)

7. **UI wiring (`sios.ui.state`, `sios.ui.app`)**:
   - Preference question card and numbered Goal Plan card rendered as frosted
     glass overlays in Breath evolved.
   - Working screen shows live step text and progress fill; Ready/Done screen
     supports *"Play now"* / *"Done"* and *"Later"* (persisted to
     `deferred_goals.json`).
   - Helper suppression (`game_running`, `call_active`) keeps *"Need a hand?"*
     silent while a game or video call is active.


8. **Resilience & Everyday Polish (Stage 6 additions)**:
   - **Never a dead end (`sios.goals.composer`)**:
     - Every capability step can declare `fallback_recipes` (e.g., Flatpak Firefox or Chromium if `apt` Firefox fails; built-in speakers if Bluetooth headset fails).
     - When no built-in recipe exists for a missing capability or free-form goal, the **LLM Composer hook** asks the local model (`sios.llm`) to compose a declarative recipe ONLY from a strict whitelist of safe primitives (`apt_install`, `flatpak_install`, `service_enable`, `set_setting`, `launch_uri`, `launch_app`, `allowlisted_cmd`). Composed recipes must pass `validate_goal_recipe()`, a throwaway sandbox dry-run, and explicit user confirmation, and are persisted to `learned_goal_recipes.json` ONLY if the post-execution end-state probe passes.
     - If every provider and composer fails, SiOS returns a calm plain-language explanation with concrete alternatives — never a raw traceback or error code.
   - **Survives reboots (`sios.goals.persistence`)**:
     - Active goal runs are persisted under `$SIOS_HOME/goals_state/` after every step. Steps that update kernel modules (such as `gpu.nvidia-proprietary`) declare `requires_reboot = True`; SiOS pauses cleanly with `status = "awaiting_reboot"` and automatically resumes on the Working screen after restart.
   - **Account handoff (`account_signed_in`)**:
     - Services requiring sign-in (Steam, Spotify) open the official login window/URL, never ask for or store passwords, wait via probe polling or the *"I'm signed in"* confirmation, and then continue automatically.
   - **Heads-up before big downloads**:
     - Before downloads >= 1 GB (or any download on a metered connection detected via NetworkManager `GENERAL.METERED`), SiOS displays estimated size, ETA from bandwidth, free disk space, metered warning if applicable, and asks *"Go?"*.
   - **Whole-goal undo & clean midway cancel**:
     - Every journal entry recorded during a goal run is tagged with `goal_run_id`, `goal_id`, and `goal_target`. `sios undo --goal <id>` and chat/voice *"undo everything you did for X"* roll back the entire goal in reverse order. Cancelling midway stops cleanly between steps.
   - **Sticky preferences + Settings UI + Voice answers**:
     - Answered preferences are persisted in `sios.memory` so the same question is never asked twice, exposed in the Breath evolved Settings drawer for easy editing, and answerable by voice via push-to-talk STT + fuzzy option matching (`match_preference_option`).

## Consequences

- Every future capability (photo editing, GOG/Epic/Lutris stores, printer
  drivers, VPNs, dev toolchains) plugs into the same probe + declarative recipe
  registry without adding one-off flows.
- Simulation mode (`SimulatedGoalSystem` + named hardware profiles) lets the
  entire flow, every hardware profile, and every rollback be tested in CI and
  on headless machines without installing drivers or Steam.
- Live hardware verification (real NVIDIA/AMD GPU, physical microphone/camera,
  real Steam login) remains deferred to physical-PC testing before ISO release.
