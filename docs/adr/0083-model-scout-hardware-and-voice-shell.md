# ADR 0083: Hardware Profile, Model Scout & Voice Controls in Breath Evolved

- **Status:** Accepted
- **Date:** 2026-12-26

## Context

Breath Evolved already exposes live telemetry, local App Forge, Ants/Power, Smart Files, Rewind Time-Machine, Focus/Gaming workspaces, and single-use two-step web confirmations (ADR 0082). Users also need a transparent, local-first way inside the on-demand Control Center drawer to:

1. Inspect real live hardware metrics (CPU, RAM, GPU/VRAM, disk free space) and the computed 5-level hardware tier (`tiny`, `weak`, `mid`, `strong`, `workstation`) with its recommended local model stack.
2. View active and installed local models, verify the signed fallback catalog and local knowledge-store transfer readiness, and switch active local models safely without ever allowing cloud/OpenAI models in Local mode.
3. Configure local voice persona (Male Supertonic M5 0.95x / Female Supertonic F3x2+F5 0.88x / Piper fallback), speaking speed, and opt-in hands-free wake settings with atomic persistence.

## Decision

1. **Modular Backend API (`src/sios/ui/models_voice_api.py` + routes in `src/sios/ui/web_shell.py`):**
   - `GET /api/hardware/profile` — reads live hardware via `sios.hardware.detect_hardware` and `sios.brain.tiers.recommend_model_stack`, mapping to the 5-level scale (`tiny` / `weak` / `mid` / `strong` / `workstation`) with zero fake numbers.
   - `GET /api/models/live` — returns active local model, installed models, hardware recommendation, signed catalog verification (`verify_fallback_catalog`), hardware fit estimates, and honest knowledge-store counts (`collect_knowledge_inventory`).
   - `POST /api/models/switch` — fail-closed gated by `WebConfirmationStore` (`approval_token` bound to `("model_switch", model_id)`) and `PermissionBroker`. Rejects blind `confirmed: true` without an approval token with HTTP 403, hard-blocks cloud/OpenAI model identifiers in Local mode with HTTP 403, and switches models atomically via `sios.brain.manager.switch_model` with live canary checks and knowledge-store preservation verification.
   - `GET /api/voice/settings` & `POST /api/voice/settings` — exposes live voice persona, real TTS engine/voice ID, effective speed, and opt-in hands-free wake state. Strictly validates `persona` (`male`|`female`), `speed` (`0.7..1.4`), and `hands_free` (`bool`), returning HTTP 400 on invalid inputs and persisting valid changes atomically via `sios.core.atomic.write_atomic_json`.

2. **Breath Evolved Control Center `Models & Voice` Tab (`src/sios/ui/web/index.html`, `control_center.js`, `control_center.css`):**
   - Added as a 7th on-demand tab inside the Control Center drawer so the default Breath Evolved glass orb canvas remains clean and the drawer stays closed on load.
   - Built with zero `innerHTML` on API data (`createElement` / `textContent` / `replaceChildren`) and zero external CDNs.
   - Every "Switch model" button triggers the frosted-glass two-step confirmation modal (`X-SiOS-Confirm: 1`).

## Verification

- `tests/test_models_and_voice_shell.py`:
  - Live HTTP tests for `GET /api/hardware/profile`, `GET /api/models/live`, `GET/POST /api/voice/settings` (persistence + strict HTTP 400 validation), and `POST /api/models/switch` (blind `confirmed: true` → 403, cloud models in Local mode → 403, wrong-target/replayed tokens → 403, legitimate two-step flow → 200 with knowledge stores intact).
  - Live Headless Chrome E2E verification across desktop (1440x900), tablet (1024x768), and mobile (390x844) with 0 console errors, 0 page errors, and 0 horizontal overflow.
