# SiOS Hands-Free Voice Stack (ADR 0057)

SiOS is **chat- and voice-first**, designed so talking to your PC feels natural, calm, fast, and 100% private.

## 1. Locked Voice Presets
| Preset | Primary Engine (Supertonic 3) | Speed | Fallback Engine (Piper, clean-licensed) |
|---|---|---|---|
| **Male (default)** | Style `M5` | `0.95` | `en_US-joe-medium` (CC0) |
| **Female** | Blend `2x F3 + 1x F5` | `0.88` | `en_US-kristin-medium` (Public Domain) |

## 2. Call-Style Conversation Mode (All Tiers, ADR 0187)
One tap on the mic button (or saying `"Hey SiOS"` when wake word is enabled) opens a **live conversation session** — like a voice call with your PC:
- **Continuous multi-turn listening:** VAD endpointing detects when you finish speaking, SiOS replies aloud, and immediately keeps listening for your next turn with **zero clicks between turns**.
- **Works on every hardware tier:** Weak PCs use the lighter STT model and still get full call-style conversation mode (hold-to-talk remains available as an option in Control Center).
- **Natural session end:** Say `"bye"` / `"thanks"` / `"stop"` (EN/FR/RU), tap the mic again, or stay silent for `conversation_silence_timeout_s` (default **45 s**, configurable `5–300 s`).
- **Always-visible privacy indicator:** While a session is open, the on-screen `"In conversation — listening"` indicator and mic icon stay visible.
- **First-run mic consent:** On first run, SiOS asks once in plain words for microphone permission and enables conversation mode by default when granted.
- **Game & call suppression:** Respects `suppress_in_games_calls` so games and voice calls are never interrupted.
- **Desktop controls:** The welcome screen asks for microphone consent. Control Center and the desktop Settings drawer let you revoke microphone permission, choose hold-to-talk, change the silence timeout, and turn automatic app installation on or off. The global hold-to-talk key still records a single turn.

## 3. Tier-Aware Wake Word & Idle CPU Budgets
Wake word (`"Hey SiOS"` / `"Salut SiOS"` / `"Привет СиОС"`) is **off by default** (explicit opt-in) and adapts to hardware tier (ADR 0055). Idle CPU budgets remain strictly bounded; session-active CPU may be higher while you are actively talking:

| Hardware Tier | Idle Wake Mode | Conversation Mode | CI Budget (Idle VAD CPU / RSS) |
|---|---|---|---|
| **Weak** (<= 2.5 GB RAM or 2-core < 4 GB) | Tap mic (or optional Push-to-Talk) | **Yes** (lighter STT, 45 s timeout) | <= `2.0%` CPU / <= `180 MB` RSS |
| **Mid** (4 GB RAM, 2–4 cores) | VAD-gated offline KWS (or `openWakeWord` ONNX) | **Yes** (45 s timeout) | <= `3.5%` CPU / <= `260 MB` RSS |
| **Strong** (>= 8 GB RAM, >= 4 cores) | `openWakeWord` ONNX or VAD-gated offline KWS | **Yes** (45 s timeout) | <= `5.0%` CPU / <= `420 MB` RSS |

## 4. VAD, Endpointing, Barge-In & Inline Confirmations
- **VAD & Endpointing (`src/sios/voice/vad.py`):** Supports Silero VAD ONNX (`faster_whisper.vad`), `webrtcvad`, and adaptive RMS+ZCR energy VAD with a 300 ms pre-roll buffer — CPU-only and strictly in RAM.
- **Barge-In:** Speaking over active TTS immediately terminates playback (`VoiceSynthesizer.stop_speaking()`), recording exact `barge_in_latency_ms`.
- **Follow-Up Listening Window:** After a hands-free reply, SiOS enters `ListeningState.FOLLOW_UP` for `follow_up_window_s` (default 6 s on strong tier) so you can say `"make it louder"` without repeating `"Hey SiOS"`. Saying `"thanks"` / `"merci"` / `"спасибо"` / `"done"` closes the window immediately.

## 4. EN / FR / RU Short-Utterance Language Detection
Small multilingual Whisper models often misclassify short English commands containing `"SiOS"` (e.g. `"Hey SiOS, play your music"`) as Spanish or French.
`src/sios/voice/lang.py` (`detect_spoken_language`) strips the wake prefix, checks Cyrillic script, French diacritics/clitics, and curated EN/FR command lexicons before fusing with Whisper's language probability.
- **Text & Goal Replies:** Follow the detected language (`en`, `fr`, `ru`).
- **Deferred FR/RU TTS Voices:** Native French and Russian TTS voices are intentionally deferred. When a reply is in `fr` or `ru`, text stays in the detected language and TTS falls back gracefully to the English voice with `tts_language_fallback=True` and an explicit `tts_language_note`.

## 5. Spoken Confirmations & Long-Task Progress
- **Risky Actions (`src/sios/voice/confirm.py`):** Fail-closed spoken gate in EN/FR/RU before destructive or privileged actions.
- **Long Tasks (`src/sios/voice/progress.py`):** Short tasks (< 15 s ETA) stay silent. Long tasks emit brief, rate-limited (>= 20 s) cues: `"Installing, about 2 minutes."`, `"Almost done."`, `"Done."`.

## 6. Privacy & Weekly Privacy Receipt
- Audio stays strictly in RAM ring buffers; **zero audio files** are written and **zero transcripts** are logged unless explicitly opted in (`store_audio_opt_in=False`, `log_transcripts_opt_in=False`).
- The device-signed **Weekly Privacy Receipt** (`src/sios/privacy/receipt.py`) includes a `voice_privacy` proof verifying `voice_bytes_egress == 0` and `verified_zero_egress == True`.

## 7. Measured Tuning Bench Results (`tests/bench/voice_bench.py`)
Measured on this CPU-only Linux box using **real synthesized TTS audio** fed into **real `faster-whisper` STT** (cached `small` int8 model):

| Metric | Measured Result |
|---|---|
| Short-utterance EN/FR/RU language-ID (45 phrases, adversarial Whisper tags) | **45/45 (100.0%)** |
| False-wake rate — 60-phrase EN/FR/RU text corpus (incl. BIOS / iOS / chaos / silos) | **0/60 (0.0%)** |
| False-wake rate — 8 synthesized non-wake audio clips via `faster-whisper` | **0/8 (0.0%)** |
| True-wake recall — synthesized `"Hey SiOS, play your music."` | **2/2 (100.0%)** |
| Barge-in stop latency (5 real playback-process trials) | **1.081 ms mean** |
| Weak-PC idle VAD CPU (10 s silence + 50/120 Hz hum) | **0.153%** (budget <= 2.0%, 0 false triggers) |
| Weak-PC voice process RSS | **36.86 MB** (budget <= 180 MB) |
| E2E latency — `weak` tier (PTT, `small` 2T, Piper joe) | **3,531.1 ms** |
| E2E latency — `mid` tier (VAD-KWS, `small` 4T, Supertonic M5) | **3,131.2 ms** |
| E2E latency — `strong` tier (VAD-KWS, `small` 8T, Supertonic M5) | **3,265.0 ms** |

## 8. Honest Hardware Caveats
- **No physical microphone exists on this CI/build box.** All acoustic measurements above used **synthetic TTS loopback audio** (Supertonic 3 / Piper WAVs converted to 16 kHz mono PCM and streamed through VAD -> Wake -> `faster-whisper` -> Goal Engine -> TTS).
- Real-world room acoustics, far-field reverberation, speaker-to-mic acoustic echo cancellation (AEC during barge-in), background TV/music false-wake testing, and real PipeWire/ALSA mic latency must be validated on a physical test PC with a real microphone and speakers.
- E2E latencies on this box reflect the locally cached `faster-whisper small` CPU int8 model; weak/mid PCs with `tiny` cached will achieve lower STT latency.

## 9. Voice Response Latency (ADR 0058)

Measured by `tests/bench/voice_latency_bench.py before|after`. End of speech -> first TTS audio, median of 9 runs per tier (EN/FR/RU synthesized with Supertonic, real endpointer, real faster-whisper, real Goal Engine, real TTS). The endpointer hangover is real-time wait; speculative STT overlap was measured with real threads and real-time pacing.

| Tier | Before (ms) | After, novel reply (ms) | After, cached/prewarmed reply (ms) | After, instant earcon (ms) | Target |
|---|---|---|---|---|---|
| weak | 4416 | 1936 | 1857 | 1856 | <= 2500 |
| mid | 3897 | 2051 | 1390 | 1389 | <= 1500 |
| strong | 3973 | 1915 | 1261 | 1260 | <= 1500 |

Stage medians, before -> after (ms):

| Tier | Endpoint wait | STT | STT exposed after hangover | Goal | TTS first chunk |
|---|---|---|---|---|---|
| weak | 660 -> 450 | 3148 -> 1748 | 3148 -> 1387 | 56 -> 53 | 619 -> 78 (Piper) |
| mid | 660 -> 450 | 1789 -> 1236 | 1789 -> 850 | 54 -> 52 | 1370 -> 640 (Supertonic) |
| strong | 660 -> 450 | 1631 -> 1137 | 1631 -> 777 | 51 -> 53 | 1639 -> 633 (Supertonic) |

Notes:
- Novel replies on mid/strong still pay ~600 ms of resident Supertonic synthesis (10 steps, locked voice), so they land around 1.9–2.1 s. Replies already in the in-memory cache, and the instant earcon, meet <= 1.5 s.
- The previous ADR 0057 figure (3.1–3.5 s) did not include the 660 ms hangover; the "before" column here does.
- FR clips synthesized by the English Supertonic voice are transcribed as "Salut SiOS due to music" by `small` in both before and after; this is a synthetic-pronunciation limitation, not a latency-path regression.
- All audio is synthetic. Real microphone latency, echo and room noise are not measured.

### Gap closure (earcon, prewarm, streaming, follow-up)

| Tier | Novel short reply (ms) | Cached/prewarmed reply (ms) | Earcon (ms) | Long novel, full synthesis (ms) | Long novel, streamed first chunk (ms) | Target |
|---|---|---|---|---|---|---|
| weak | 1828 | 1726 | 1727 | 1849 | 1764 | <= 2500 |
| mid | 1935 | 1294 | 1295 | 2566 | 1854 | <= 1500 |
| strong | 2003 | 1281 | 1281 | 2596 | 1885 | <= 1500 |

- Earcon: 140 ms breath chime at goal acceptance, `earcon_enabled` (default on), skipped when the reply is cached.
- Prewarm: common acknowledgements and progress phrases for the locked voice, at idle, skipped below 900 MB available memory, and paused while a voice turn runs.
- Streaming: first few words synthesized first for replies of 40+ characters. Short bench replies are not split.
- Follow-up after a short pause, paced clip "Hey SiOS, play your music." then "Make it louder.", speculative STT on: pauses of 350, 500 and 700 ms now deliver the second phrase as a follow-up turn. A 250 ms pause stays one utterance and both phrases are transcribed together. "Make it louder" is not a goal intent, so that follow-up is answered by chat.
- `voice_bench`: language-ID 45/45, false wakes 0, weak-PC budget within limits. Strong-tier wake recall is flaky on this box (8 STT threads in that bench) both before and after this change.

## Real-Mic Robustness & Echo Cancellation (Upgrade 115 / ADR 0189)

Jarvis conversation mode is hardened for real laptops, speakers, and noisy rooms:

1. **PipeWire WebRTC Acoustic Echo Cancellation (AEC) + Noise Suppression**:
   - The SiOS ISO installs `/etc/pipewire/pipewire.conf.d/60-sios-echo-cancel.conf`, loading `libpipewire-module-echo-cancel` with `aec/libspa-aec-webrtc` (echo cancellation, noise suppression, gain control, and high-pass filtering).
   - Creates virtual nodes `sios-aec-source` (mic input) and `sios-aec-sink` (speaker reference). SiOS automatically routes TTS output to `sios-aec-sink` and mic capture from `sios-aec-source` when active.
   - **Automatic fallback**: if PipeWire AEC is unavailable, mid/strong hardware automatically uses software self-voice rejection (TTS playback reference correlation + residual energy gating), and weak hardware pauses mic capture during TTS playback to guarantee zero self-interruption.
   - Configurable via voice settings (`echo_cancel_enabled`, `aec_fallback_mode`: `auto | half_duplex | pause_capture | off`) and Control Center's Voice section.

2. **Self-Voice Rejection**:
   - During spoken replies, SiOS compares incoming mic frames against the known TTS playback reference using coarse-to-fine normalized cross-correlation and orthogonal residual energy, plus a minimum speech duration gate.
   - Pure TTS speaker leakage (across delays and speaker volumes) does not trigger barge-in, while the user speaking over SiOS interrupts immediately.

3. **Real-Mic Setup & Headset Hot-Plug**:
   - Auto-selects the best non-monitor input: `sios-aec-source` (when AEC is enabled) -> USB/Bluetooth headset -> internal mic array -> default source. Monitor sources are never selected.
   - Runs a quick gain, clipping, and silence check when conversation starts; if levels are too quiet or silent, SiOS shows a plain message (*"I can't hear you well — move closer or pick another mic"*).
   - Calibrates the VAD noise floor to the current room on startup and automatically switches sources when a USB or Bluetooth headset is plugged in or unplugged.

4. **Noisy-Room Endpointing & Control Center Status**:
   - Tier-tuned VAD profiles reject steady fan/street hum (stationary noise tracking) and short keyboard clacks (onset confirmation + ZCR filtering).
   - Control Center → Models & Voice shows plain-language audio status (echo cancellation on/off, chosen mic, and last mic levels) with zero eager fetches and zero audio bytes saved to disk.

## Web Shell Continuous Conversation (Upgrade 116 / ADR 0190)

The Breath web shell has the same call-style conversation as the desktop:

- **Start:** tap **Mic** next to **Go** (or press Space when no text field is focused). The browser asks once for microphone permission; SiOS adds no dialog of its own.
- **During the call:** the line under the glass bar shows "● In conversation — listening, tap to end", "thinking…", or "speaking, you can interrupt". Just keep talking; there are no clicks between turns. Speaking while SiOS talks interrupts the reply.
- **End:** say "bye", tap **Mic** again, or stay silent for the configured timeout (default 45 s).
- **Actions:** everyday actions run right away and the reply offers undo, exactly as on the desktop. Only real-risk actions ask, inline.
- **Fallback:** if the browser blocks the microphone or none is found, the status line says so and you can type. If "hold-to-talk" is chosen in Control Center, hold **Mic** (or Space), speak, and release. If microphone use was revoked in Control Center, the web shell respects that.
- **Privacy:** microphone audio is streamed only to the local SiOS server, processed in memory, and never saved.


## Turn-Taking Polish (Upgrade 117 / ADR 0191)

- **Follow-ups while thinking:** if you speak again while SiOS is still working out or answering your previous request, it keeps listening and handles what you said right after, in the order you said it. For example, say "set volume to 50" and then "actually make it 30%" while SiOS is still working: both are handled, once each. Up to 3 follow-ups (30 seconds) are kept, in memory only. Saying "bye" still ends the conversation, and talking over a reply still interrupts it.
- **Mic check:** SiOS no longer warns "I can't hear you well" just because the call started with a quiet moment. It checks the level once you actually speak, or after about 6 seconds if nothing is heard at all.
- **Web shell audio:** the browser uses AudioWorklet for microphone capture, loaded from SiOS itself, and falls back to the older method on browsers without it.
- **Web hold-to-talk:** releasing Mic or Space before recording has started now always stops the recording.

## Conversational Corrections & Short-Term Context (Upgrade 118 / ADR 0192)

SiOS remembers the last few turns of the current conversation, in memory only, and uses them to understand follow-ups:
- **Corrections:** "set volume to 50" then "actually make it 30%" ends at 30%, with one change for the correction. "a bit more" / "a bit less" adjust whatever you just changed.
- **Taking it back:** "undo that" or "never mind" right after a volume or brightness change puts it back to the earlier value.
- **References:** "the second one", "open it", "no, the other one", "do the same for the other file" and "send that to Alex" refer to files or folders from the previous turns. If several files match, SiOS asks which one. Sending a file always asks for confirmation first.
- **Safety:** while SiOS is waiting for a yes/no on a risky action, your answer goes to that question first.
- **Same everywhere:** typed chat, desktop voice and web voice share this logic.
- **Privacy:** at most 8 turns are kept, they expire after 10 minutes, and they are forgotten when the conversation ends or you say "bye". Since Upgrade 119 they are also kept in one private local file so the desktop and web screen can share them (see below).

## Conversation Context Hardening (Upgrade 119 / ADR 0193)

- **Safe opens:** when you refer to a file or folder ("open it", "the second one", "the other one"), SiOS opens it only through the normal opener. If that opener refuses or cannot find it, SiOS says so and does not open it another way.
- **Confirmations that count:** "send that to Alex" asks first. A following "yes" or "do it" confirms, "no" or "cancel" cancels. The question expires after 2 minutes and works only once. Since Upgrade 121 (see below), a confirmed "yes" sends the file through a real channel.
- **Choices from what you saw:** "the second one" and "no, the other one" use the files from the last search or folder listing. After opening a folder, "the other one" uses the folders next to it, and asks which one if there are several.
- **Shared between desktop and web:** the desktop and the web screen of the same SiOS home share the recent conversation through one private file (readable only by your user) in the SiOS home. It is cleared for that home only when the conversation ends or you say "bye".
- **French and Russian:** corrections and references also work in French and Russian, for example "en fait mets 30%", "annule ça", "ouvre-le", "вообще-то сделай 30%", "отмени это", "открой его".

## Send Files to People (Upgrade 121 / ADR 0194)

- **Contacts stay local:** add people yourself, for example "add Alex as a contact, email alex@example.com" (also "ajoute Alex comme contact, email alex@example.com" or "добавь Alex в контакты, email alex@example.com"), or in Control Center under Privacy & Kernel, "Contacts & Sending Files". Contacts are kept in a private file on this PC only. "list my contacts", "change Alex's email to ..." and "remove Alex from contacts" work by chat and voice.
- **SiOS picks a channel and tells you:** first a nearby SiOS device on your local network if the contact is paired with one ("pair Alex with nearby device 192.168.1.20"), then your desktop mail app with the file attached if the contact has an email, otherwise a one-time share link on your local network (with a QR code saved privately).
- **Always asks first:** "Send gamma_report.pdf to Alex by email to alex@example.com, using your mail app? yes/no". Nothing happens before "yes". With the mail app, SiOS opens the draft and you press Send yourself.
- **Protected files:** secret, hidden or symlinked files, and files outside your six standard folders, are refused.
- **Receiving:** a PC accepts files from nearby SiOS devices only after you say "start receiving files from nearby devices"; they land in Downloads/SiOS Received.
- **Receipt:** sends appear in the weekly privacy receipt.


## Encrypted Nearby Transfer & Easy Pairing (Upgrade 122 / ADR 0195)

- **Encrypted & authenticated:** nearby SiOS-to-SiOS file transfers use mutual TLS with pinned per-device certificate fingerprints. Plain HTTP and unpaired devices are rejected.
- **Short pairing code & QR:** say "show my pairing code" (French: "montre mon code de jumelage", Russian: "покажи код сопряжения") or press "Show Pairing Code" in Control Center. Confirm the same 6-digit single-use code on both PCs.
- **Opt-in discovery:** say "turn on nearby device discovery" / "turn off nearby device discovery" (off by default; never auto-pairs).
- **Persistent service:** one-time share links and an enabled inbox survive SiOS UI restarts via the per-user `sios-nearby.service` daemon.

## Spoken Everyday Requests (Upgrade 134 / ADR 0206)
Voice transcripts are normalized before routing: fillers and repeated false starts are removed, self-corrections keep the corrected request, contextual homophones and number words are rewritten, and misheard file names are matched by sound against files in the standard user folders. Typed messages do not go through this normalizer. A short ambiguous voice turn can use the language of recent voice turns, remembered locally in the SiOS home. Spoken confirmations accept yes and no in English, French and Russian; silence or an ambiguous answer does not perform the action. Spoken replies name files instead of reading full paths and summarise long lists. Results: [docs/perf/u134-results.md](perf/u134-results.md).
