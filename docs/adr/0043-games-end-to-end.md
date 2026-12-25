# ADR 0043: Games End-to-End ("I wanna run Cyberpunk")

- **Status:** Accepted
- **Date:** 2026-12-25
- **Builds on:** ADR 0037 (Manual Mode & Helper), ADR 0038 (Hardware Autopilot v2), ADR 0039 (Open Anything Hardened), ADRs 0040–0042 (Safe Signed Updates)

## Context
A user should be able to say *"I wanna run Cyberpunk"* (in EN, FR, or RU, even with typos or nicknames like `CP2077` or `le Witcher 3`) and have SiOS prepare GPU drivers, Vulkan, the right store client on demand, Proton/DXVK/VKD3D, controllers, shaders, and a hardware-tuned performance profile — then ask *"Everything is ready, you wanna play now?"* — while **never** preinstalling any game store in the base OS.

## Decision
1. **Multilingual Fuzzy Resolution & Anti-Cheat Intelligence (`src/sios/games/catalog.py`):**
   - Resolves EN/FR/RU voice queries, typos, and nicknames against a bundled offline ProtonDB + multi-store snapshot (optional online refresh when Internet is enabled).
   - Honestly refuses games blocked by Windows kernel anti-cheat (e.g. VALORANT / Riot Vanguard) and suggests working Linux alternatives.
   - Evaluates CPU/GPU/VRAM/RAM/disk against requirements, offering Ultra-Low/upscaling or cloud gaming (GeForce NOW) on too-weak PCs, and alternate drives or cleanup when disk space is tight.
2. **On-Demand Store Clients & Zero Preinstall Hard Rule (`src/sios/games/stores.py`):**
   - `PREINSTALLED_STORES_DEFAULT = ()` and `verify_no_stores_preinstalled()` enforce that Steam, Heroic, and Lutris are never preinstalled.
   - Multi-store games ask **once** which store the user owns the game on and remember the choice. Only that client is installed on demand via signed recipes.
   - Sign-in is always handed off to the store's own login UI (SiOS never touches passwords). *"I don't own it"* shows buy links with zero auto-purchase.
3. **Readiness Pipeline, Crash Fallback, Library & Clean Uninstall (`src/sios/games/pipeline.py`, `ui_cards.py`, `cli.py`):**
   - Pipeline: GPU driver & Vulkan check → Proton/GE + DXVK/VKD3D → disk check → pausable bandwidth-friendly download + shader pre-cache → controller detection & Bluetooth pairing → hardware performance profile (preset, DLSS/FSR, gamemode, CPU governor, quiet helper/notifications/voice suppression) → dry launch test → localized ready prompt + voice prompt.
   - Crash fallback automatically walks known-good launch recipes, saves the working recipe locally (Ants sharing opt-in only), and explains honestly if all recipes fail.
   - Installed games appear as clean Breath-evolved GTK4 cards (`src/sios/games/ui_cards.py`, zero mascots); *"play Cyberpunk"* launches directly next time. Uninstall removes the store client only if no other installed game still uses it.
