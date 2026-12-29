# ADR 0169: Upgrade 93 — Live Mic Wake Listener, Streaming Partials, Hold-to-Talk & Floating Overlay

- **Status:** Accepted
- **Date:** 2026-12-29
- **Builds on:** ADR 0166 (omnipresent assistant overlay), ADR 0167 (responsive Manual bar), ADR 0168 (voice-first overlay)

## Context

Upgrade 92 left these rough edges:
1. Breath built the opt-in wake listener with no microphone source, so enabling the wake word showed an armed indicator but did not capture audio.
2. The overlay transcript showed "Listening…" and then the final transcript, not words while the user was speaking.
3. Push-to-talk was a toggle, not hold-to-talk.
4. Super+Space raised the fullscreen SiOS window, so another app such as foot was completely hidden.
5. `short_spoken_summary()` was also applied to ordinary Breath spoken replies, not only overlay replies.

## Decision

### 1. Live microphone for the opt-in wake listener
- Added `LiveWakeFrameSource` in `src/sios/voice/capture.py`. It streams 16 kHz mono S16_LE frames into memory from PipeWire `pw-record`, PulseAudio `parec`/`parecord`, ALSA `arecord`, or `sounddevice` when that Python package is installed.
- Breath wires this source into `WakeOverlayListener` only when the wake word is enabled in Settings. Disabling the wake word stops capture immediately.
- Suspend is watched through logind `PrepareForSleep`, which stops capture before suspend and resumes it afterwards only if the wake word is still enabled. Screen-lock pause exists on the listener (`pause_for_lock_or_suspend`), but the desktop does not yet subscribe to a screen-lock signal.
- While the listener is running, the overlay status shows `● Wake listening ("Hey SiOS", local)`.
- Raw audio stays in memory. The privacy audit reports 0 network bytes and 0 audio files written.
- With no microphone or no capture tool, the listener does not start and Settings shows a plain-English status such as "No microphone detected".
- On this machine the selected backend was **parec** (PulseAudio). Idle CPU with live `parec` capture, measured over 5.0 s of silence: **17.61 ms** process CPU over **5010.8 ms** wall, about **0.35%** of one core, 103 frames, 0 spotter calls.

### 2. Streaming partial transcript
- `StreamingTranscriptWorker` re-decodes a bounded in-memory snapshot (at most 256000 bytes, at most 40 partials) on a daemon thread, so the GTK loop is not blocked.
- `PushToTalkRecorder.snapshot_pcm()` copies the current buffer under a lock.
- The overlay transcript line updates with partial words while recording.

### 3. Hold-to-talk
- `HoldToTalkStateMachine`: holding the mic orb, the overlay Mic button, or in-app `Ctrl+Shift+Space` / `Super+Shift+Space` records; releasing after at least 0.25 s sends.
- A quick tap (under 0.25 s) falls back to toggle mode: recording continues until the next press.
- The labwc `W-S-space` keybind runs `sios ui --summon --voice` and does not deliver a key-release event to SiOS, so that global shortcut stays a toggle: press once to start, press again to stop.
- In-app shortcuts and pointer holds on the mic controls use real hold-to-talk because GTK delivers key-release and button-release.

### 4. Floating overlay
- `build_floating_command_overlay()` opens a compact "Ask SiOS" window. If gtk4-layer-shell is available it uses the overlay layer; otherwise it uses a small undecorated always-on-top window.
- labwc rules target only `title="Ask SiOS"` for Focus/Raise, and mark that window undecorated and always-on-top. The fullscreen Breath shell is no longer raised over the other app.
- `sios ui --summon` opens this floating card. Esc closes it and returns to the app underneath.
- The ISO installs `gir1.2-gtk4layershell-1.0` and `pulseaudio-utils`.

### 5. Speech shortening only for the overlay
- `_speak_reply_async()` shortens speech only when the command overlay is open. Ordinary Breath replies are spoken in full again.

## Stage-5 ISO and QEMU proof
- ISO: `/workspace/sios-proof/sios-0.2.0-stage5-amd64.iso`, **1186828288 bytes**, SHA-256 `a10bb3324134c9551ce9a4b3225648e9799fedfcc232f6dc064f4e2a35623be0`.
- Fresh live install, then reboot from `/workspace/sios-proof/installed-u93.qcow2`: overall `ok: true`. Install succeeded, the desktop started, and the protected core is healthy (602 files, 0 mismatches, 0 missing).
- `u93_live_wake_ok: true`: a subprocess fed synthetic PCM into `LiveWakeFrameSource`, the wake listener matched "Hey SiOS open notes", hold-to-talk and partial transcript stubs passed, and the labwc config targets the floating "Ask SiOS" window. Network bytes and audio files written were 0.
- `u93_floating_overlay_ok: true`: foot ("OtherApp") was opened and focused. The QEMU monitor sent `sendkey meta_l-spc`. `installed_overlay_floating_u93.png` shows the compact Ask SiOS card over foot, with the dark foot window still visible above and below the card (above dark fraction 1.0, below 1.0, card light fraction 0.964). Esc then dismissed the card and foot was back (card light fraction 0.0, centre dark fraction 1.0).
- Probe fixes during this proof:
  - The first guest feature probe failed because a generated bytes literal contained real NUL bytes. It now uses `bytes([1, 0])`.
  - The card detector previously looked at the top centre, which is light even when only foot is open. It now looks at the card in the centre of the frame.
  - The "foot visible around the card" check previously sampled the light desktop beside and below foot. It now samples the dark foot area above and below the card.

## Verification
- Phase 1 commit: `b8c7c25`.
- `scripts/test.sh`: 1357 tests. After moving the U92/U93 guest snippet out of `_run_installed_feature_checks` (it was 251 lines), the remaining failures were the 2 known CI-workflow checks. 1 test was skipped.
- Go USB maker tests: pass. E2E: 41/41.
- `import sios.cli`: about 9–17 ms.

## Honest rough edges
- Screen lock does not yet stop the wake listener. Suspend does, through logind `PrepareForSleep`.
- Global `Super+Shift+Space` from labwc cannot see key release, so it remains a toggle.
- Partial transcripts depend on local speech-to-text being available; without it the overlay still shows "Listening…" and the final transcript.
- The floating card sits over foot, and the Breath desktop chrome (clock, mode switcher) remains visible around foot because Breath is the desktop shell. The other app is not covered by a fullscreen SiOS raise.
- Live wake capture was measured with `parec` on the build machine. The installed guest has no real microphone, so the guest wake check used a subprocess PCM feeder.
