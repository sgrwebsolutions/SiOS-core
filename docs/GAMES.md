# SiOS Games & Proton Compatibility (ADR 0065)

SiOS makes `"I wanna run Cyberpunk"` (or `"Je veux lancer Cyberpunk"` / `"Хочу запустить Киберпанк"`) work from start to finish without preinstalling game stores or hiding compatibility limits.

## On-Demand Stores (Never Preinstalled)
- **Steam**, **Heroic** (GOG & Epic), and **Lutris** are **never preinstalled**.
- When a game exists on multiple stores (for example, Cyberpunk 2077 on Steam and GOG), SiOS asks which store you want before installing anything.

## Compatibility Layer & Hardware Tiers
`sios.games.select_compat_layer()` chooses per game and hardware:
- **Runtime:** `Native Linux`, `Proton Experimental`, `GE-Proton9-22`, or `Proton 9.0`.
- **Graphics translation:** `vkd3d-proton` (DirectX 12), `dxvk` (DirectX 9/10/11), or `wined3d_lavapipe` (software/no-GPU fallback).
- **Performance & shader caches:** Automatically enables `gamemoderun`, `gamescope` on capable GPUs, `WINE_FULLSCREEN_FSR=1` on low/struggle tiers, and persistent shader caches under `$SIOS_HOME/games/shader_cache/<slug>/`.
- **Honest weak-PC advice:** On PCs without a capable GPU, SiOS warns up front (`"will run poorly"`) rather than pretending otherwise.

## Signed ProtonDB Dataset & Kernel Anti-Cheat
- Ships a signed cached ProtonDB-style dataset (`sios.games.compat`). In **Local mode**, lookups stay 100% offline. In **Connected mode**, optional online ProtonDB lookups refine tiers.
- **Kernel anti-cheat** (Riot Vanguard, publisher-blocked EAC, RICOCHET, BattlEye) is detected up front with honest EN/FR/RU explanations and Linux-native or cloud alternatives.

## Per-Game Self-Improving Fix Recipes
Launch options, environment variables, and `winetricks` dependencies are stored as recipes under `$SIOS_HOME/recipes/learned/game_<slug>.json` and applied through the **Self-Improvement Loop** (`apply_game_fix_recipe()`) — tested in isolation, measured, backed by a **Rewind** checkpoint, and automatically rolled back if a change regresses or fails the health check.

## Readiness Flow & "Open Anything"
- `check_game_readiness()` checks anti-cheat, store choice, Vulkan/Mesa/NVIDIA/Lavapipe drivers, disk headroom, and game controllers, then asks:
  - EN: *"Everything is ready. You wanna play now?"*
  - FR: *"Tout est prêt. Tu veux jouer maintenant ?"*
  - RU: *"Всё готово. Хочешь поиграть сейчас?"*
- Double-clicking a Windows `.exe` game installer (e.g. `Cyberpunk2077_Setup.exe`) routes through `sios.opener.ladder` -> `sios.games.route_game_exe_installer()` (attaching Proton/shader-cache settings and blocking kernel anti-cheat installers).
- Gaming activity (on-demand stores, recipe counts, online lookup counts, zero telemetry) is included in the signed **Weekly Privacy Receipt** (`payload.games`).
