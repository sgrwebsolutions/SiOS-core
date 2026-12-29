# ADR 0174: Upgrade 98 — Weak-Tier Planner Accuracy, Global Hold-to-Talk & Load-Resilient Test Determinism

- **Status:** Accepted
- **Date:** 2026-12-29
- **Builds on:** ADR 0171, ADR 0172, ADR 0173, and `docs/audit/self-audit-u96.md`

## Context

Three concrete gaps remained after Upgrade 97 and the GitHub Actions CI green-up:

1. **Weak-tier local planner accuracy & speed:** On CPU-only weak/modest hardware, `qwen2.5:1.5b` still hit 6 s timeouts on multi-step chains and missed common EN/FR/RU patterns due to unanchored French pronoun regexes (`Ouvre le dossier Documents` hijacked as a bare pronoun), single-step DND idiom stripping ignoring conjunctions, ASCII-only folder name sanitization, and narrow `chain_move_files` category tokens.
2. **Session-wide hold-to-talk:** Mic buttons inside SiOS supported true hold-to-talk, whereas the global shortcut operated as press-to-start / press-to-stop. Users needed a configurable, fail-closed global hold-to-talk key held anywhere in the session that streams into the floating Ask SiOS overlay, releases to submit, pauses on screen lock, and can be switched off from Control Center without adding tabs or eager fetches.
3. **Load-sensitive test flakiness:** Under full-suite CPU load, three test families occasionally failed while passing standalone: Ants P2P swarm/multicast/auto-ban tests (fixed sleeps and post-churn peer discovery), `TestRealSynthesizedAudioENFRRUEndToEnd` (VAD noise-floor bleed across utterances, 300 ms pre-roll clipping soft French onsets, unseeded Piper VITS draws + unbounded Whisper temperature fallback, and Russian `аканье` wake phonetics), and Headless Chrome viewport tests (layout measurements racing ahead of CSS media-query reflow after `Emulation.setDeviceMetricsOverride`).

## Decision

### 1. Blind benchmark `dev5_blind.json` & generic weak-tier planner improvements

- Froze a new 30-case multilingual blind benchmark (`tests/bench/dev5_blind.json`, 10 EN / 10 FR / 10 RU across `freeform_single`, `freeform_chain`, `followup`, and `safety_reject`) in commit `aac26f5` **before** inspecting planner/rules source code.
- Applied strictly generic fixes (zero benchmark phrases in `src/`; few-shot examples drawn exclusively from `dev1`):
  - Anchored EN/FR branches of `_PRONOUN_OPEN_RE` and `_PRONOUN_DELETE_RE` in `src/sios/core/dialogue_state.py`.
  - Fixed `is_multistep_request()` in `src/sios/core/multilingual_fastpath.py` so stripping single-step idioms (`do not disturb`, `ne pas déranger`, `не беспокоить`) still evaluates conjunctions; added standard EN/FR/RU grammatical verbs, Russian inflected folder forms, and folder-noun prefix stripping.
  - Normalized generic `chain_move_files` `what` categories (`pdfs`, `photos`, `files`) and allowed safe Unicode word characters in folder names (`src/sios/core/local_planner.py`, `src/sios/core/task_chain.py`, `src/sios/core/task_planner.py`).
  - Added optional `num_ctx` override to `OllamaLLM.complete()` (`src/sios/llm.py`) and set `DEFAULT_PLANNER_NUM_CTX = 1024` and `DEFAULT_PLANNER_NUM_PREDICT = 160` for the planner.

#### Honest single-run blind results (`tests/bench/dev5_blind.json`, strict scorer)

| Mode | Accuracy | Valid | Max latency | Timeouts | Clarify |
| --- | --- | --- | --- | --- | --- |
| Built-in rules only | 40.0% (12/30) | 40.0% | 126.98 ms | 0 | 0 |
| Rules + `qwen2.5:1.5b` | 80.0% (24/30) | 86.7% | 6003.88 ms | 4 | 1 |
| Rules + `qwen2.5:3b` | 76.7% (23/30) | 76.7% | 6004.62 ms | 6 | 1 |

*(Note: `dev5_blind.json` was run once after tuning and never tuned against. On CPU-only hardware under the 6 s latency cap, `qwen2.5:1.5b` outperformed `qwen2.5:3b` because `3b` hit 6 timeouts on 2–3 step chains vs. 4 for `1.5b`. Tuning-set `dev1` `1.5b` accuracy was 88.9% (40/45) at Upgrade 96; a later verification rerun of `dev1` on the Upgrade 98 code scored 95.6% (43/45, 2 timeouts). An earlier draft of this note said 97.8% (44/45); that figure was not reproduced and is not claimed here.)*

### 2. Fail-closed global hold-to-talk in the session

- Added `src/sios/ui/global_hold_to_talk.py` (`GlobalHoldToTalkMonitor`, `GLOBAL_HTT_KEYS` allow-list: `RightAlt`, `RightCtrl`, `F8`, `F9`, `Pause`, `ScrollLock`):
  - **Zero keylogging:** every non-target `EV_KEY` event is discarded immediately without recording or logging.
  - **Fail-closed:** inactive when disabled, screen-locked, suspended, or lacking readable `/dev/input/event*` permissions (no `sudo`, no privilege escalation). Screen lock, suspend, or disable immediately cancels any active hold without submitting.
  - **Dual transport:** direct Linux evdev reader when readable plus compositor IPC (`sios ui --htt-press` / `sios ui --htt-release`) wired into `build_labwc_rc_xml()` via labwc's native `onRelease="yes"` keybind.
- Wired into `VoiceSettings`, `VoiceOverlayController`, `BreathApp._poll_summon_signal()`, `ensure_labwc_config()`, and Control Center `/api/voice/settings` (toggle + key selector inside the existing Models & Voice card; exact 12 tabs preserved, 0 eager fetches, invalid keys rejected with HTTP 400).

### 3. Load-resilient test determinism (no loosened assertions, no skips)

- **Ants P2P swarm (`tests/test_ants_p2p.py`):** Replaced fixed `asyncio.sleep` calls in LAN multicast discovery and malicious-node auto-ban with deterministic `_wait_until` polling; added `peer_exchange()` for newly joined nodes after churn and bounded convergence polling in `test_multi_node_bootstrap_seedless_survival_churn_and_resandbox`.
- **Voice E2E (`src/sios/voice/vad.py`, `stt.py`, `wake.py`, `tests/test_voice_input.py`):** Added `VoiceActivityDetector.reset()` called by `EndpointingStateMachine.reset()` so noise floor never bleeds across turns; raised `pre_roll_ms` from 300 ms to 600 ms so soft French greetings aren't clipped; capped `OPENBLAS_NUM_THREADS`, `MKL_NUM_THREADS`, and `CT2_NUM_THREADS` in `STTWorker`; bounded Whisper temperature fallback to `(0.0, 0.2)`; added Russian `аканье` wake phonetics (`сиас`); cached verified Piper WAV fixtures under `/workspace/sios-voice/fixtures/` to eliminate random VITS draw drift.
- **Chrome viewport tests (`tests/test_breath_live_panels.py`, `tests/test_hive_explorer.py`):** Added deterministic two-frame `requestAnimationFrame` wait automatically after `Emulation.setDeviceMetricsOverride`, raised CDP startup readiness timeout to 35 s, and ensured `_stop_chrome()` cleans up orphan processes on startup failure.

## Honest Real-vs-Simulated Statement

- **Real on this box:** Ollama `qwen2.5:1.5b` and `qwen2.5:3b` inference on `dev5_blind.json`, real Piper neural TTS fixtures + offline `faster-whisper` STT + VAD + Wake + Goal Engine, real local UDP Noise_XX Ants swarm with `bwrap` + seccomp sandboxing, real Headless Chrome CDP across desktop/tablet/mobile viewports, real Go `usb-maker` build/tests, and independent GitHub Actions CI across Python 3.10–3.13.
- **Simulated / not proven on bare metal:** Global hold-to-talk evdev and labwc `onRelease` keybinds were verified via packed Linux `input_event` frames, compositor IPC signal files, labwc XML generation, and Control Center API/UI tests, not yet with a physical keyboard + physical microphone on bare-metal Wayland hardware. On the blind set, the 6 s budget cap was hit on 4 of 30 cases (13%) with `qwen2.5:1.5b` and 6 of 30 (20%) with `qwen2.5:3b`; every one of those timeouts was a `freeform_chain` case, i.e. 4 of 9 (44%) and 6 of 9 (67%) of the multi-step chain cases.
