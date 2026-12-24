# ADR 0023 — Real Goal Engine Executor Backend & Clean Debian 13 End-to-End Proof

- **Status:** Accepted
- **Date:** 2026-12-24
- **Stage:** 7

## Context
Through Stage 6b, the Goal Engine (`sios.goals`) resolved plans, capability probes, preferences, fallback recipes, and whole-goal undo deterministically, but `RealGoalSystem.execute_action()` only handled `audio_unmute`, `launch_uri`, and `open_anything` — all package installs, multiarch/repository changes, audio service startup, and Tier B script execution were simulated.

## Decision
1. **Full `RealGoalSystem` backend (`src/sios/goals/system.py`):**
   - Implements real Debian 13 (`trixie`) execution for `apt_install` (with pre/post `dpkg-query` diff), `apt_multiarch`, `apt_repo_component` (supporting both deb822 `debian.sources` and legacy `sources.list` with original backup), `audio_start_service` (PipeWire or PulseAudio with automatic headless `module-null-sink`), `audio_select_sink`, `audio_unmute`, `play_local_audio`, `launch_uri` (headless/Xvfb-aware for `firefox-esr`/`chromium`), `script_recipe` (mandatory static safety check + sandbox dry-run before real execution with file-creation diff), `flatpak_install`, `service_enable`, `set_setting`, `cups_enable`, `gamemode_enable`, and `steam_install_game`.
   - Implements real `undo_goal_step()` for `sim=False`: `apt-get purge -y` + `autoremove --purge`, `dpkg --remove-architecture`, APT sources restoration, script-created file deletion, audio remute, and setting/service revert.
2. **Repeatable clean Debian 13 E2E proof (`tools/e2e/run.sh` + `tools/e2e/harness.py`):**
   - Bootstraps a minimal Debian 13 (`mmdebstrap --variant=minbase`) rootfs under `/workspace/sios-e2e` (outside the repo, gitignored) and clones a fresh copy per run.
   - Runs all five real scenarios with `SIOS_GOALS_SIMULATE=0`:
     - (a) Play local audio file from scratch (installs audio stack + player, plays to null sink, verifies playback).
     - (b) Play song URL requiring a browser (asks browser preference, installs `firefox-esr`, opens headless).
     - (c) Install Steam on demand (enables `i386` multiarch + `contrib`/`non-free`, installs `steam-installer`, stops cleanly at interactive Steam sign-in).
     - (d) Unseen task via Tier B script composer (static safety check, sandbox dry-run, real zip creation + archive verification).
     - (e) Whole-goal undo (really purges `firefox-esr` and deletes created files).
   - Writes structured results to `tests/e2e/results/latest.json` and `tests/e2e/results/latest.md`. Skips cleanly if `chroot`/`mmdebstrap`/root is unavailable.

## Consequences
- The SiOS core goal loop is proven end-to-end on real Debian 13 packages, audio, browser, Steam installer, sandboxed self-written recipes, and real undo — not just in simulation.
