# ADR 0162: Actionable Self-Improvement, Ants P2P Privacy Proof, and Borrow Power Controls (Upgrade 86)

- **Status:** Accepted
- **Date:** 2026-12-28

## Context
SiOS's namesake pillars — sandboxed **Self-Improvement**, opt-in **Ants P2P** with verifiable privacy proof, and **Borrow Power** — already had full backend machinery in `src/sios/self_improve/`, `src/sios/ants/`, and `src/sios/power/`, but native chat only exposed read-only status strings for several of them and the Settings drawer lacked a dedicated Borrow Power consent control alongside Ants and Self-Improvement.

## Decision
Connect the existing subsystems directly to native chat (`src/sios/core/chat_router.py`, `src/sios/core/pending_confirm.py`) and the GTK4 Breath Settings drawer (`src/sios/ui/app.py`) without introducing parallel modules:

1. **Self-Improvement from chat:**
   - Read-only status/history queries (`"what did you improve lately?"`, `"show self-improvement history"`, `"self-improvement status"`) summarize real journal entries in plain English and mention easy rollback when applied changes exist.
   - `"pause self-improvement"` and `"resume self-improvement"` persist immediately through `update_improve_settings`.
   - `"run a self-improvement check"` / `"improve yourself"` uses a two-step yes/no proposal (`self_improve_run_proposal` -> `self_improve_run_execute`): turn 1 is strictly non-mutating and explains sandbox isolation; `"yes"` runs `SelfImprovementLoop.run_once(force=True, approved=True)` and reports the honest outcome.

2. **Ants P2P & Verifiable Privacy Proof from chat:**
   - `"what did Ants send?"`, `"verify Ants privacy"`, and `"check Ants privacy proof"` run `build_privacy_proof_bundle(base_dir=...)` and report exact outbound packet count, bytes, scrubbing status, and Ants mode (`Off`, `Receive only`, `Full sharing`).
   - `"turn off Ants"` / `"disable Ants"` / `"stop Ants sharing"` disables Ants immediately in one step.
   - `"turn on Ants"`, `"receive fixes from Ants"`, and `"enable full Ants sharing"` never mutate on turn 1; they create a single-use expiring `ants_mode_enable` proposal naming the exact mode (`receive` or `full`) and require out-of-band native approval via `NativeConfirmBridge` / `NativeApprovalVerifier` (failing closed if denied or no UI is available).

3. **Borrow Power from chat & Settings drawer:**
   - `"borrow power status"` / `"can I borrow power?"` reports live status from `sios.power.config`.
   - `"turn off borrow power"` / `"stop borrowing power"` disables Borrow Power immediately in one step.
   - `"turn on borrow power"` / `"borrow power from the network"` creates a `borrow_power_enable` proposal and requires out-of-band native approval (fail-closed) before persisting `borrow_enabled = True`.
   - `src/sios/core/privacy_receipt.py` now reads `power/settings.json` so Privacy Receipts stay aligned with `sios.power.config`.
   - The GTK4 Settings drawer (`src/sios/ui/app.py`) shows live `Community fixes (Ants)`, `Borrow Power` (1-click Off, inline informed consent card before enabling), and `Self-improvement` (`Active`/`Paused` 1-click toggle, `Ask first`, `History`, `Undo last`) with zero overlap at 1280x800 and 1024x768.

## Consequences
- Users can inspect, pause/resume, and safely trigger all three namesake SiOS pillars in plain English from native chat or the Settings drawer.
- Zero relaxation of Audit 1–5 invariants: Ants and Borrow Power remain off by default, never enable on turn 1, and fail closed without out-of-band native approval; Self-Improvement never modifies protected core files.
