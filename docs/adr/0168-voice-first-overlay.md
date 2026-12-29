# ADR 0168: Upgrade 92 — Voice-First Overlay, STT Language Fix & Overlay Above Other Apps

- **Status:** Accepted
- **Date:** 2026-12-29
- **Builds on:** ADR 0166 (omnipresent assistant overlay) and ADR 0167 (responsive Manual bar, Stage-5 ISO proof)

## Context

Upgrade 91 left three gaps:
1. `test_real_en_fr_ru_audio_through_wake_stt_goal_and_privacy` failed in the full suite and standalone: the French clip "Salut SiOS, joue de la musique." came back as English.
2. The "Ask SiOS" overlay could be opened by shortcut or orb, but it did not start listening by itself, had no live transcript or listening indicator, and had no wake-phrase path.
3. The Upgrade 91 proof summoned the overlay while Breath itself was focused, and only checked that the labwc `W-space` bind existed. It never showed the overlay rising above another focused Wayland app, and never injected the key.

## Decision

### 1. Voice language regression (`src/sios/voice/stt.py`)
Root cause: every faster-whisper request carried the mixed-language prompt `"Hey SiOS. Salut SiOS. Привет СиОС."`. On short French clips this biased decoding toward English. Whisper sometimes translated or rewrote the French command into English (for example "Hey SiOS, play the music."), and the language label followed that English text. The failure was intermittent because it depended on the synthesized clip and decode path. Separately, the low-latency path trusted the tiny language-ID model at probability >= 0.5, and tiny often labels short French audio as English at about 0.55-0.85.

Fix (in the product, not the test):
- The worker first runs language detection on the primary model. If the top language is EN/FR/RU with probability >= 0.5, decoding is conditioned on it. Otherwise the best supported language with probability >= 0.2 is used.
- The initial prompt is now single-language and matches the chosen language (`Hey SiOS`, `Salut SiOS`, `Привет СиОС`). When the language is still unknown, no prompt is sent.
- `transcribe_low_latency()` trusts the tiny language-ID result only at probability >= 0.90. Otherwise the primary model decides.
- `condition_on_previous_text=False` avoids carry-over between segments.

The test was not changed. After the fix, `tests/test_voice_input.py` passed 13/13, and the EN/FR/RU test passed inside the full suite.

### 2. Voice-first omnipresence (`src/sios/ui/voice_overlay.py`, `command_overlay.py`, `app.py`, `cli.py`)
- Added `VoiceOverlayController` and `WakeOverlayListener`. The wake listener is off by default and starts only after the user turns the wake word on in Settings. Turning it off stops it.
- `Super+Shift+Space` (labwc `W-S-space`, running `sios ui --summon --voice`) and the in-app `Ctrl+Shift+Space` open the overlay and start listening. The overlay mic button still toggles listening.
- The overlay shows a status pill (`Listening…`, `Thinking…`, `Speaking…`, or `Wake armed (local)`) and a transcript line (`Listening…`, then `Heard: …`).
- Spoken requests go through the existing native chat router and task chaining, so confirmation and native approval for mutating steps stay in place. The controller reports `pending_proposal` as needing confirmation.
- Replies are shortened with `short_spoken_summary()` and spoken by the existing local TTS. Starting a new listen, typing, or pressing Esc barges in and stops speech.
- With no microphone, the overlay keeps the text box, focuses it, and shows "No microphone detected — type your request above instead."
- Audio stays local and in memory. The privacy audit reports 0 network bytes and 0 audio files written.

Idle CPU of the wake listener, measured over 5 s of silence with injected silent frames: 29.37 ms of process CPU over 5000.8 ms wall, about **0.59%** of one core. It processed 125 frames and made 0 spotter (STT) calls, because silence only goes through the energy check.

### 3. Overlay above other apps (labwc)
- `W-space` and `W-S-space` now also run labwc `ForEach` with `query identifier="org.sios.BreathShell"`, then `Focus` and `Raise`. The compositor does the raising, so SiOS comes to the front even when another Wayland app such as foot is focused. This is set in `build_labwc_rc_xml()` and in `/etc/xdg/labwc/rc.xml` in `scripts/build_iso.sh`.
- `wlr-randr` was added to the ISO so the guest resolution can be changed during the proof.

### 4. Stage-5 ISO and QEMU proof
- ISO: `/workspace/sios-proof/sios-0.2.0-stage5-amd64.iso`, **1186746368 bytes**, SHA-256 `f5cb42d58bfd0f9f9ff39d27c2e5a6296c2256bcfd7ca0f2e389d2da1803ac39`.
- Fresh live install, then reboot from the installed disk `/workspace/sios-proof/installed-u92.qcow2`: overall `ok: true`. Install succeeded, the desktop started, and the protected core is healthy (602 files, 0 mismatches, 0 missing).
- `u92_voice_overlay_ok: true`. It combines:
  - `u92_voice_overlay_core_ok`: the labwc raise actions are present, the wake word is off by default, the single-language prompts are correct, the no-mic fallback works, and the stub push-to-talk path speaks with 0 network bytes.
  - `u92_sendkey_over_app_ok`: foot ("OtherApp") is opened on the visible compositor and is focused. A screenshot confirms the dark foot window covers the centre. The QEMU monitor then sends the real key `sendkey meta_l-spc`. The next screenshot shows the "Ask SiOS" card on top, with SiOS raised over foot (`installed_overlay_over_app_u92.png`).
- `u92_manual_1024_resized: true`: the guest output was switched to 1024x768 with `wlr-randr`, and Manual mode was opened through the UI state file. `installed_manual_1024_u92.png` is 1024x768 and shows Files, Apps, Search, More, Ask, the Talk | Hybrid | Manual switcher, and the back-to-chat orb, all visible.
- Probe fixes made during this proof:
  - `su - sios` from the already unprivileged serial shell asked for a password, so foot never started. The probe now runs as `sios` directly.
  - After the welcome flow, the UI is relaunched on `wayland-1` while `wayland-0` still exists. Foot launched on `wayland-0` was not on the visible screen. The probe now uses the `WAYLAND_DISPLAY` of the newest Breath UI process.
  - The first pixel check treated the light home background as the overlay card. The "before" check now looks for the dark foot window instead.

## Verification
- Phase 1 commit: `6919804`.
- `scripts/test.sh`: 1348 tests. The failures were the 2 known CI-workflow checks and 1 headless-Chrome test that passed when rerun on its own. 1 test was skipped.
- Go USB maker tests: pass. E2E: 41/41.
- `import sios.cli`: about 9-11 ms.

## Honest rough edges
- The Breath UI creates `WakeOverlayListener` without a microphone frame source, so turning on the wake word in Settings shows the armed indicator but does not yet capture audio in the running desktop. The wake path is covered by tests with injected frames. Wiring a live microphone stream is the next step.
- The transcript line shows listening and then the final local transcript. It is not a partial, word-by-word stream.
- Push-to-talk is a toggle (press to start, press again to stop), not hold-to-talk.
- `short_spoken_summary()` is also applied to ordinary spoken replies in Breath, not only overlay replies.
- After Super+Space, SiOS is raised fullscreen, so foot is completely hidden behind it. The proof shows foot focused beforehand and the overlay on top afterwards.
