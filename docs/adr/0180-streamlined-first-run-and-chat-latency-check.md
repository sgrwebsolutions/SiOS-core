# ADR 0180: Upgrade 104 — Streamlined 1-Screen First-Run & Chat-Latency Audit

- **Status:** Accepted
- **Date:** 2026-12-30
- **Extends:** ADR 0059, ADR 0161, ADR 0179

## Context

After Upgrade 103 cut idle CPU and boot time, two user-facing items remained:

1. **First-run friction:** On first desktop boot, `sios ui` blocked the central glass bar behind 6 to 8 sequential onboarding screens (`SCAN → LANGUAGE → VOICE → [WIFI] → MODE → ANTS → [IMPORT] → READY`). Accessibility toggles (`Large text`, `High contrast`) were not reachable during first-run, wake-word opt-in was only a static tip, and one starter chip (`"Play your music"`) returned `unmatched` offline.
2. **Mid-tier cold chat latency check:** `docs/perf/u103-results.md` noted mid-tier cold rules-only chat moving from 1744 ms (U102) to 2683 ms (U103) and flagged it as possible noise.

## Decisions

### 1. Single-Screen Welcome Experience (`src/sios/first_boot.py`, `src/sios/ui/app.py`)
- **At most 1 screen before the glass bar:** `FirstBootFlow.welcome_state()` and `FirstBootFlow.complete_quick_start()` present all hardware-derived defaults on a single Breath glass Welcome screen. One click ("Start using SiOS") or pressing `Esc` applies choices and opens the glass bar immediately.
- **Inline, non-blocking controls:**
  - Language guessed from locale and keyboard layout (`XKB_DEFAULT_LAYOUT` / `KEYMAP`) with a 1-tap `cycle_language()` button.
  - Voice selection + audio preview + inline `"Hey SiOS"` wake-word opt-in toggle (OFF by default).
  - Accessibility toggles (`Large text`, `High contrast`) reachable in first-run, applied live to the GTK window and persisted to `sios.accessibility.settings`.
  - Wi-Fi offered inline **only** when offline and a wireless interface is detected (`wifi_needed`).
  - Privacy choices remain explicit and fail-closed: `mode="local"`, `ants_level="off"`, `wake_word_enabled=False` unless explicitly opted in.
- **Verified offline "Try saying…" hints:** Updated `TIER_SUGGESTIONS` so all 3 hints per tier (`weak`, `mid`, `strong`) are verified `handled=True` offline against `route_chat_message`. Clicking a hint chip on Welcome completes first-run and submits that request immediately; the same 3-chip hint row is shown unobtrusively on `HOME`.
- **Backwards compatibility:** Legacy step-by-step methods (`finish_scan`, `choose_*`, `skip_step`, `answer_by_voice`, `restore_progress`) remain intact for CLI and power-cut resume tests.

### 2. Mid-Tier Cold Rules-Only Chat Latency Verdict
- Three cold VM runs each on U102 (`a4aee3c`: 1728.9 ms mean) vs U103 (`d768104`: 1688.1 ms mean) plus zero `chat_router.py` diff confirm **no regression**; the U103 2683 ms reading was TCG scheduling noise.
- Added a one-shot `_warm_chat_router_once` callback 2.5 s after `win.present()` so interactive desktop users do not pay cold `chat_router` import latency on their first message, without impacting boot time or U103 idle CPU.

## Verification

- Unit tests: `tests/test_first_run_u104.py` + full `scripts/test.sh`.
- Go USB maker: `go test ./... && go build ./...`.
- E2E harness: `tools/e2e/run.sh`.
- Rebuilt Stage-5 ISO (`b1b862af…`, 1,190,494,208 bytes) verified with `tools/e2e/qemu_iso_proof.py` including the new in-guest `u104_first_run_ok` probe.
- Baseline & before/after measurements recorded in `docs/ux/u104-first-run-baseline.md` and `docs/ux/u104-first-run-results.md`.
