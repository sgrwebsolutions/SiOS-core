# SiOS Voice Privacy

Consistent with the **Ants privacy ethos** (`docs/ANTS.md`), SiOS treats your microphone with strict, verifiable local-only guarantees:

1. **100% Local — Zero Network Egress**
   - Microphone capture, Voice Activity Detection (VAD), wake-word detection, and Speech-to-Text (STT) run **entirely on your PC**.
   - Audio never leaves your machine and is never sent to Ants or any cloud server.
   - Automated tests verify `network_bytes_sent == 0` with outbound sockets blocked during wake + STT.

2. **In-Memory Only — Zero Audio Stored by Default**
   - `PushToTalkRecorder`, `MicrophoneStream`, `WakeWordEngine`, and `transcribe_pcm()` process raw 16 kHz mono PCM **strictly in RAM**.
   - No temporary `.wav` recordings are written to disk unless you explicitly enable `store_audio_opt_in = true`.
   - Attempting to record a persisted audio file while `store_audio_opt_in` is `False` raises a `PermissionError` in `VoicePrivacyAudit`.

3. **Wake Word Is Off by Default (Explicit Opt-In)**
   - Out of the box, SiOS uses **push-to-talk only** (tap the glass bar / Mic button or press the hotkey).
   - The local wake word (`"Hey SiOS"` / `"Salut SiOS"` / `"Привет СиОС"`) is **disabled by default** (`wake_word_enabled = false`) and only runs when you explicitly turn it on in Settings or via `sios voice set --wake-on`.

4. **Always-Visible Listening Indicator**
   - The central glass bar always displays the current listening state:
     - `Push-to-talk ready`
     - `Listening for "Hey SiOS" (local)`
     - `Listening…`
     - `Understanding…`
     - `Speaking… (tap or speak to interrupt)`
     - `Voice paused (game/call)`
     - `No mic — type here`

5. **Automatic Suppression During Games & Calls**
   - Just like the screen-aware helper (ADR 0026), ambient voice listening is automatically paused whenever a game, fullscreen app, or active voice/video call is running.

6. **Verify Anytime**
   - Run `sios voice privacy` (or `sios voice privacy --json`) to inspect live local privacy counters and confirm `0 network bytes sent, 0 audio files written`.
