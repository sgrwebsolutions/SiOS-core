# SiOS Real-World Proofs

Recorded on **2026-12-25** on the real Debian 13 (trixie) test box (8 CPU cores, 15 GB RAM, no physical GPU, no physical Wi-Fi/Bluetooth radio, no physical microphone). Every proof script lives under `tests/real/` with CI `SKIP` guards when host-specific binaries/daemons are absent.

## Summary Matrix

| # | Area | Script | Status | Key Real Measurements |
|---|---|---|---|---|
| 1 | Voice (Loopback TTS → STT → Goal → TTS, Wake, Barge-in, Game Suppression) | `tests/real/01_voice_real.sh` | **PASS** | EN/FR/RU Supertonic (1.36–1.43 s) + Piper (0.50 s) via live PulseAudio `speakers`/`speakers.monitor` → `faster-whisper` (0.78–3.68 s), RMS 1396–3246, real-audio wake word hit, game suppression `suppressed:game_running`, live barge-in interrupt **251.6 ms** |
| 2 | Ants P2P + Ants Chain + Governance | `tests/real/02_ants_real.sh` | **PASS** | **6 real OS processes** (incl. 1 inside real Linux `ip netns` + `veth` `10.99.77.2 ↔ 10.99.77.1`), LAN multicast, signed seeds, Kademlia DHT (5 peers), `Noise_XX`, hole-punch + relay circuit across `netns`, recipe sharing, **51,645 real wire bytes** with **0 unlogged bytes**, ban score `-100.0`, 2-block chain + fork choice, `MOTHER_ONLY → HYBRID → ANTS_PRIMARY → HYBRID` after `SIGKILL` |
| 3 | Signed Updates (HTTP + MITM + Freeze + Watchdog Rollback) | `tests/real/03_updates_real.sh` | **PASS** | Real 2-of-3 Ed25519 TUF + transparency log served over `python3 -m http.server`, good apply (**4.7 ms**), bad update watchdog rollback restoring exact prior bytes, real local MITM proxy tampering rejected, freeze/expiry attack detected |
| 4 | Games End-to-End | `tests/real/04_games_real.sh` | **PASS** | Real `supertuxkart` 1.4 (`apt`) via `GameManager.prepare_game()` under Xvfb (real X11 window `800x600` detected in **0.31 s**, exact ready prompt), real Win32 GUI demo via Wine 10.0 + Xvfb (**5.77 s**), zero-preinstalled-stores verified, Steam on-demand sign-in handoff boundary verified |
| 5 | Hardware Autopilot | `tests/real/05_hw_autopilot_real.sh` | **PASS** | Real VM scan in **32.3 ms** (0 GPUs, 1 audio sink, **0 wrong actions**), live PulseAudio mute induction → `sound.muted` detected → `LiveHardwareExecutor` ran `sound.unmute` via `pactl` → verified unmuted; honest report that `rfkill`/`nmcli` are not installed |
| 6 | Self-Improvement Loop | `tests/real/06_self_improve_real.sh` | **PASS** | Real local LLM `qwen2.5:3b` via Ollama: proposal note (3.58 s), **N=3** measured trials (`["B","B","B"]`, median **110.8 ms**), sandbox + apply (`core_intact: true`), induced regression caught by watchdog → `rollback_last()` restored exact bytes & green tests |
| 7 | Model Lifecycle & Knowledge Transfer | `tests/real/07_model_lifecycle_real.sh` | **PASS*** | Real two-model switch `qwen2.5:1.5b ↔ qwen2.5:3b` via Ollama (**107.1 ms** switch, all 5 knowledge stores preserved, real RAM telemetry **1,261 MB → 2,270 MB**, transferred memory fact `"Harbor City"` recalled by `3b`, rollback + re-switch verified). *Note: pulling `qwen2.5:0.5b` from `r2.cloudflarestorage.com` was blocked by the sandbox egress proxy, so the real switch was executed using the two locally cached models (`1.5b` and `3b`), after which `1.5b` was deleted keeping only `qwen2.5:3b`.* |
| 8 | Manual Mode + Helper | `tests/real/08_manual_helper_real.sh` | **PASS** | Real **GTK4 4.18** window under Xvfb, **3 real `xdotool` clicks** delivered, real `read_focused_window_x11()` read title, `StruggleDetector` fired `"Need a hand?"`, accept → real `QuickSettingsBackend` changed `display_scale` **1.0 → 1.25** → `undo_last()` restored **1.0** |
| 9 | First Boot + Real NTFS Smart Shrink | `tests/real/09_first_boot_ntfs_real.sh` | **PASS** | Real 512 MiB GPT disk image with FAT32 EFI + NTFS `Windows` partition: real `blkid` + `sios.installer` dual-boot plan, real `ntfsresize` shrink to 200 MiB + `sfdisk` + `mkfs.ext4` `SIOS` partition in **1 s** with 100% Windows file byte integrity; plus existing real QEMU UEFI Secure Boot proof (Boot 1 **55.2 s**, Boot 2 direct UEFI Secure Boot **27.9 s**) |

## Real Bugs Found & Fixed During This Sweep

1. **`src/sios/voice/stt.py`:** `faster-whisper` returned an empty transcript on clean loud speech surrounded by leading/trailing silence (observed on real Piper loopback audio, RMS 3146). Fixed by adding a single VAD-filtered fallback retry when the first pass returns empty on non-silent audio (`RMS > 0.005`).
2. **`src/sios/games/catalog.py`:** `assess_hardware_fit()` entered the `too_weak` branch for `gpu_vendor == "none"` without appending a reason, producing `"below the minimum requirements for Counter-Strike 2 ()"`. Fixed by appending `"No hardware GPU detected (software renderer only)."`.
3. **`src/sios/opener/ladder.py`:** `_gpu_supports_dxvk()` imported a nonexistent `collect_inventory` from `sios.hw_autopilot.inventory` (silently returning `False` via broad `except`). Fixed to use `collect_deep_snapshot` + `diagnose_hardware`.
4. **`src/sios/hw_autopilot/recipes.py`:** `LiveHardwareExecutor` only invoked `wpctl` for `unmute_sink`, `mute_sink`, and `set_default_sink` even though `inventory.py` supports `pactl`, causing live unmute fixes to fail on PulseAudio hosts. Fixed with clean `pactl` fallback.
5. **`src/sios/helper/screen.py`:** `read_focused_window_x11()` only called `xdotool getactivewindow`, which fails on minimal X11 / Xvfb / tiling WMs lacking `_NET_ACTIVE_WINDOW`. Fixed by falling back to `xdotool getwindowfocus`.
6. **`src/sios/helper/flow.py`:** `HelpFlowSession.execute_selected()`'s `goal_engine` branch imported nonexistent `execute_goal, plan_goal, undo_goal` from `sios.goals.engine`. Fixed to use the real `GoalEngine` + `get_goal_system` + `journal.undo`.

## What Could Not Be Proven Physically on This Box

- **Physical GPU / Vulkan / NVIDIA-AMD-Intel driver staging:** No discrete or integrated GPU is attached to this VM (`gpus: []`). Software Mesa `llvmpipe` was used for Xvfb/SuperTuxKart/GTK4, and Hardware Autopilot was verified to take zero wrong actions on a no-GPU host.
- **Physical Wi-Fi / Bluetooth radios & `rfkill`/`nmcli`:** No wireless hardware or NetworkManager/rfkill binaries exist in this VM.
- **Physical microphone / speakers:** Proven end-to-end using PulseAudio's real `speakers` null sink + `speakers.monitor` virtual loopback with real synthesized speech WAVs.
- **`qwen2.5:0.5b` live download:** Blocked by the sandbox egress proxy (`r2.cloudflarestorage.com`); real two-model lifecycle switching and knowledge transfer were proven using the locally cached `qwen2.5:1.5b ↔ qwen2.5:3b`.
