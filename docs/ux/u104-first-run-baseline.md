# SiOS Upgrade 104 — First-Run Baseline Audit (ADR 0180)

> **Honesty note:** Timings below are measured in QEMU software emulation (TCG; 4096 MiB RAM, 4 vCPU, mid-tier profile) on an installed disk built from the Upgrade 103 Stage-5 ISO (`/workspace/sios-proof/sios-0.2.0-stage5-amd64.iso`, SHA-256 `d62174972bc7ffaf9943a29cd992ecfc7df7a15628e751907bf50884d1cfe2dc`). They are not bare-metal timings.

## Current First-Run Path (Before Upgrade 104)

On first desktop boot (`first_boot_onboarding_done == False`), `sios ui` starts on `UIScreen.FIRST_BOOT` instead of `UIScreen.HOME`, blocking the central glass bar behind a linear multi-screen wizard (`FirstBootFlow` in `src/sios/first_boot.py` and `_render_first_boot` in `src/sios/ui/app.py`):

1. **Screen 1 — `SCAN` ("Welcome to SiOS · Hardware Check"):** Displays hardware summary and a `Continue` button (1 click / `Esc`).
2. **Screen 2 — `LANGUAGE` ("Welcome to SiOS · Language"):** Prompts for English / Français / Русский even though locale was already auto-detected (1 click / `Esc`).
3. **Screen 3 — `VOICE` ("Welcome to SiOS · Voice"):** Blocking step for Calm Male / Warm Female / Quiet + optional voice preview; does not offer inline wake-word opt-in (1 click / `Esc`).
4. **Screen 4 (conditional) — `WIFI` ("Welcome to SiOS · Wi-Fi (Optional)"):** Shown only when offline and a wireless NIC exists (1 click to skip, or SSID + password text entry to join).
5. **Screen 5 — `MODE` ("Welcome to SiOS · Connection & Privacy"):** Blocking step for Local only (default) vs Connected (1 click / `Esc`).
6. **Screen 6 — `ANTS` ("Welcome to SiOS · Privacy & Ants"):** Blocking step for Keep Ants off (default) vs Join Ants (1 click / `Esc`).
7. **Screen 7 (conditional) — `IMPORT` ("Welcome to SiOS · Optional File Import"):** Shown on alongside installs when an old OS is detected (1 click / `Esc`).
8. **Screen 8 — `READY` ("Welcome to SiOS · Ready"):** Shows "What do you want to do today?", 3 tier chips, and a `Start` button (1 click / `Esc`). Clicking a chip switches to `HOME` and populates the glass bar input without submitting it (still requires pressing `Enter`).

### Friction & Gaps Found

| Scenario | Screens before glass bar usable | Clicks / keypresses to glass bar | Required text entry | Accessibility toggles in first-run |
|---|---:|---:|---:|---|
| Online replace install (QEMU default) | **6** (`SCAN → LANGUAGE → VOICE → MODE → ANTS → READY`) | **6** | 0 | None (must finish wizard & open Settings) |
| Offline replace install with Wi-Fi | **7** (adds `WIFI`) | **7** | 0 if skipped (2 fields if joining) | None |
| Alongside install (online / offline+Wi-Fi) | **7–8** (adds `IMPORT`) | **7–8** | 0 if skipped | None |

Additional issues observed in the baseline:
- **Broken offline starter chip:** `TIER_SUGGESTIONS["mid"]` and `TIER_SUGGESTIONS["strong"]` included `"Play your music"`, which returned `handled=False (intent='unmatched')` when sent to `route_chat_message` offline.
- **No inline voice / wake-word opt-in:** Wake-word ("Hey SiOS") was only mentioned as a static tip ("turn on 'Hey SiOS' in Settings") rather than offered inline.
- **No accessibility toggles in first-run:** Large text and high-contrast toggles were not reachable on the Welcome screen.
- **Ready chip did not execute:** Clicking a Ready chip only filled `self.entry` without submitting, requiring an extra `Enter` keypress to trigger the first useful action.

## Baseline QEMU Measurements (Mid Tier: 4 GB RAM, 4 vCPU, TCG)

Measured on a fresh qcow2 overlay of `/workspace/sios-proof/installed-u103.qcow2`:

- **Cold boot → login prompt:** 40.14 s
- **Cold boot → desktop ready (`/tmp/sios-session-ready`):** 52.62 s
- **Headless `FirstBootFlow` state-machine walk (6 steps: `scan → language → voice → mode → ants → ready` + `apply()`):**
  - `perform_scan(run_autopilot=False)`: 242.4 ms
  - Total 6-step walk + `apply()`: 514.2 ms
  - First useful action (`route_chat_message("open my files")`): 1032.9 ms (cold import + route)
  - Total scan → first action (programmatic, excluding human reading/clicking time): 1547.1 ms
- **Interactive GTK UI (`sios ui` on Wayland):** 6 distinct screens must be read and dismissed sequentially before `UIScreen.HOME` and the central glass bar appear.

## Mid-Tier Cold Rules-Only Chat Latency Check (U102 vs U103)

To verify whether the U103 report's mid-tier cold rules-only chat jump (1744 ms in U102 → 2683 ms in U103) was a real regression, we ran **3 fresh cold Python processes** (`SIOS_LLM=mock`, `route_chat_message("what is my disk space", base_dir=...)`) on both installed VM disks under identical QEMU TCG 4 GB / 4 vCPU settings, plus host-side runs:

| Environment | Run 1 | Run 2 | Run 3 | Mean |
|---|---:|---:|---:|---:|
| **U102 VM (`a4aee3c`)** | 1741.3 ms | 1658.7 ms | 1786.6 ms | **1728.9 ms** |
| **U103 VM (`d768104`)** | 1790.4 ms | 1593.7 ms | 1680.1 ms | **1688.1 ms** |
| **U102 host (warm `.pyc`)** | 140.0 ms | 140.5 ms | — | **140.3 ms** |
| **U103 host (warm `.pyc`)** | 139.6 ms | 134.4 ms | 140.8 ms | **138.3 ms** |

- `git diff a4aee3c..d768104` confirms **zero changes** to `src/sios/core/chat_router.py` or any routing/planning module between U102 and U103.
- **Verdict:** **Not a regression.** U103 is ~41 ms faster on average than U102 across 3 cold VM runs; the 2683 ms figure in `docs/perf/u103-results.md` (skewed by a single 3172 ms outlier) was TCG/host scheduling noise.
- **Bonus finding from `cProfile`:** Cold `route_chat_message` spends ~550 ms on module import and ~1140 ms on first-call regex compilation under TCG (~48 ms import + ~90 ms call on host). Warming `sios.core.chat_router` once in a low-priority idle timer after `win.present()` removes that cold cost from the user's first UI chat without affecting boot time or idle CPU.
