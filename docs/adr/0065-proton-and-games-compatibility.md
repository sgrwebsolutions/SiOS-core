# ADR 0065: Proton & Games Compatibility ("I wanna run Cyberpunk" End-to-End)

- **Status:** Accepted
- **Date:** 2026-12-25
- **Related:** ADR 0038 (Hardware Autopilot v2), ADR 0041 (Self-Improvement Loop), ADR 0043 (Games End-to-End), ADR 0044 (Real Wine Proof), ADR 0046 (Privacy Receipt), ADR 0063 (Self-Improvement E2E Proof)

## Context

Earlier ADRs (0043, 0044) established on-demand store plugins and sandboxed Wine execution. To make `"I wanna run Cyberpunk"` work end to end across any hardware and language without preinstalling bloat or misleading users about anti-cheat or weak hardware, SiOS needed:
1. A dedicated compatibility layer (`src/sios/games/`) selecting **Proton vs GE-Proton** and **DXVK vs VKD3D-Proton vs WineD3D/Lavapipe** per game and GPU tier.
2. A **signed cached ProtonDB-style dataset** with optional **Connected-mode online lookup** (never hitting the network in Local mode).
3. Up-front **kernel anti-cheat detection** (Riot Vanguard, publisher-blocked EAC, RICOCHET, BattlEye) with honest EN/FR/RU explanations and alternatives.
4. **Per-game fix recipes** (launch options, env vars, winetricks) stored and tested through the **Self-Improvement Loop** (sandboxed, measured, Rewind-backed, auto-rolled back on failure).
5. A complete **readiness flow** (drivers/Vulkan via hardware autopilot, disk headroom, controller detection, FSR/gamescope/gamemode + persistent shader caches, honest weak-PC warnings) ending with `"Everything is ready. You wanna play now?"` in EN/FR/RU.
6. **"Open anything"** routing so double-clicking a Windows `.exe` game installer routes through Proton compatibility and anti-cheat checks.
7. A **Weekly Privacy Receipt** `games` section.

## Decision

1. **`src/sios/games/compat.py`:**
   - Built-in signed ProtonDB-style dataset (`COMPAT_DATASET`, `sign_compat_dataset`, `verify_compat_dataset`), plus Connected-mode `lookup_game_compat(..., online=True)`.
   - `select_compat_layer()` chooses `Proton Experimental` / `GE-Proton9-22` / `Proton 9.0` / `Native Linux`, picks `vkd3d-proton` (DX12) vs `dxvk` (DX9/10/11) vs `wined3d_lavapipe` (no dedicated Vulkan GPU), sets FSR/gamescope/gamemode by tier, configures persistent shader caches (`DXVK_STATE_CACHE_PATH`, `VKD3D_SHADER_CACHE_PATH`, `__GL_SHADER_DISK_CACHE_PATH`), and emits honest EN/FR/RU weak-PC warnings.
   - `check_anti_cheat()` blocks kernel anti-cheat titles up front with localized explanations.
2. **`src/sios/games/recipes.py`:**
   - `apply_game_fix_recipe()` stores per-game fixes under `$SIOS_HOME/recipes/learned/game_<slug>.json` and routes them through `SelfImprovementLoop.evaluate_and_apply()` (isolated test, `N=3` measurement, Rewind checkpoint, automatic rollback on regression or canary failure).
3. **`src/sios/games/readiness.py`:**
   - `check_game_readiness()` enforces anti-cheat -> store ambiguity prompt (never preinstalling Steam/Heroic/Lutris) -> driver/Vulkan probe -> disk headroom -> controller probe -> compat layer -> localized ready prompt.
   - `route_game_exe_installer()` is wired into `src/sios/opener/ladder.py` so double-clicked Windows `.exe` game installers route to `proton_game` (with shader cache & compat env vars) or `proton_anticheat_blocked`.
   - `games_privacy_receipt_section()` is wired into `src/sios/privacy/receipt.py`.
4. **Multilingual Chat Intents (`src/sios/goals/intents.py`):**
   - Extended `play_game` to match `"I wanna run Cyberpunk"`, `"Je veux lancer Cyberpunk"`, and `"Хочу запустить Киберпанк"`, with localized `ready_title`.

## Live Box Proof Results (`tools/games_proton_e2e_proof.py`)

- **Total wall time:** 18.9s.
- **Real `/usr/bin/wine` execution:** `wine cmd /c "echo SIOS_WINE_REAL_OK"` inside a per-app prefix exited `0` in 8.44s (`SIOS_WINE_REAL_OK`).
- **All 16 checks passed:** EN/FR/RU intents, Ed25519 signed dataset (tampered rejected), Local offline vs Connected mocked ProtonDB lookup, Steam/GOG ambiguity prompt, RTX 4070 DX12 VKD3D-Proton `great` tier, RX 6600 DX11 DXVK, weak 4GB PC honest `"will run poorly"` warning + FSR, kernel anti-cheat refusals (Valorant/Fortnite/LoL), per-game recipe apply + regression reject + canary auto-rollback, `open_anything` `.exe` routing & anti-cheat block, and signed Weekly Privacy Receipt `games` section.

## Caveats

- This development box has no discrete GPU, so hardware Vulkan/RTX/AMD GPU tiers and Steam/ProtonDB network responses are tested with mocked profiles/endpoints alongside real `/usr/bin/wine` execution.
