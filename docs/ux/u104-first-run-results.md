# SiOS Upgrade 104 — Before/After First-Run Results (ADR 0180)

> **Honesty note:** Timings are from QEMU software emulation (TCG; 4096 MiB RAM, 4 vCPU, mid-tier profile) comparing an installed disk from the Upgrade 103 ISO (`d6217497…`) against an installed disk from the rebuilt Upgrade 104 ISO (`b1b862af…`). They are not bare-metal timings.

## Before vs After First-Run Path

| Metric | Before (U103, `d6217497`) | After (U104, `b1b862af`) |
|---|---:|---:|
| Screens before glass bar is usable (online replace) | **6** (`SCAN → LANGUAGE → VOICE → MODE → ANTS → READY`) | **1** (single Welcome screen) |
| Screens before glass bar is usable (offline + Wi-Fi) | **7** (adds blocking `WIFI` step) | **1** (inline Wi-Fi toggle, hidden when online) |
| Screens before glass bar is usable (alongside install) | **7–8** (adds blocking `IMPORT` step) | **1** (inline Import toggle) |
| Clicks / keypresses to usable glass bar | **6–8** | **1** ("Start using SiOS" or `Esc`, or click any hint chip) |
| Required text entry | **0** | **0** |
| Language selection | Blocking screen | Auto-guessed from locale/keyboard + 1-tap cycle |
| Voice & wake-word ("Hey SiOS") | Blocking voice screen; wake-word tip only | Inline voice cycle + preview + inline "Hey SiOS" opt-in (OFF by default) |
| Accessibility in first-run | Not reachable | Inline **Large text** and **High contrast** toggles (live + persisted) |
| Verified offline "Try saying…" hints | 3 chips, but `"Play your music"` returned `unmatched` | 3 chips per tier, **100% verified `handled=True` offline** against `route_chat_message` |
| Privacy defaults without consent | Local-only, Ants off | Local-only, Ants off, wake-word off — **0 network/sharing enabled without consent** |
| Cold boot → desktop ready (QEMU mid TCG) | 52.62 s | 50.56 s |
| Programmatic `FirstBootFlow` scan + apply (QEMU mid TCG) | 514.2 ms (6 step transitions + apply) | 524.5 ms (1-step `welcome_state` + `complete_quick_start`) |
| First useful action (`route_chat_message("open my files")`) | 1032.9 ms (cold) | 1030.4 ms (cold; UI warms `chat_router` once 2.5 s after session-ready) |

## Mid-Tier Cold Rules-Only Chat Latency Verdict

3 fresh cold Python processes (`SIOS_LLM=mock`, `route_chat_message("what is my disk space")`) on both installed VM disks (4 GB / 4 vCPU TCG):

| Build | Run 1 | Run 2 | Run 3 | Mean |
|---|---:|---:|---:|---:|
| U102 (`a4aee3c`) | 1741.3 ms | 1658.7 ms | 1786.6 ms | **1728.9 ms** |
| U103 (`d768104`) | 1790.4 ms | 1593.7 ms | 1680.1 ms | **1688.1 ms** |

**Verdict:** Not a regression. U103 is 40.8 ms faster on average than U102, and `git diff a4aee3c..d768104` shows zero changes to `chat_router.py`. The 2683 ms figure in `docs/perf/u103-results.md` was TCG/host scheduling noise. To reduce cold first-chat latency inside the interactive desktop UI without affecting boot time or U103 idle CPU, `sios ui` now runs a one-shot `_warm_chat_router_once` callback 2.5 s after session-ready.

## Honest Limits

- Measurements are QEMU TCG only (no bare-metal timing).
- In the automated QEMU serial probe where `sios ui` was killed and relaunched from `ttyS0`, QEMU monitor `sendkey esc` did not deliver focus to the relaunched Wayland window, so the interactive single-keystroke GTK path was verified via unit tests and the in-guest end-to-end `u104_first_run_ok` probe inside `qemu_iso_proof.py`.
- Human reading/clicking wall time is reduced qualitatively from 6–8 sequential screens to 1 screen; programmatic state-machine time (~520 ms) is dominated by the hardware scan (~234 ms) and config writes.
