# ADR 0092: Unified Fail-Closed Header Profile Switcher & 100% Local Spoken Replies

## Status
Accepted

## Context
ADR 0091 added real local profiles with Guardian / Kid-Safe boundaries and a
two-step confirmed `POST /api/profiles/switch`, but the Breath Evolved header
dropdown still posted to the legacy `POST /api/family`, which changed an
in-memory label (`owner` / `family_member` / `guest`) with no confirmation and
no link to the real family store. The Accessibility setting `spoken_replies`
was stored and exposed on the page, but nothing actually spoke chat replies.

## Decision

### Unified header profile switcher
- The header `#family-select` now lists the real profiles from
  `GET /api/profiles/live` (no hardcoded placeholder profiles). When the active
  profile is restricted (kid/guest), privileged options are disabled.
- Changing the header selection reverts the visible selection immediately and
  routes through the same frosted-glass two-step confirmation modal and
  `POST /api/profiles/switch` used by the `Profiles & Access` tab. After the
  attempt, both the header label and the tab reload from the real store.
- `GET /api/family` is kept as a read-only, backward-compatible view: it reports
  the real active profile when profiles exist, otherwise the legacy label.
- `POST /api/family` now delegates to the gated `switch_profile_gated` path, so
  it requires a valid single-use `profile_switch` approval token plus
  `confirmed=true`, and kid/guest non-escalation is enforced. Ungated calls get
  HTTP 403 and change neither the real store nor the legacy label.

### 100% local spoken replies
- New `POST /api/voice/speak` (`{"text": "..."}`) in
  `src/sios/ui/models_voice_api.py`, routed from `web_shell.py`.
- `text` must be a non-empty string of at most 1200 characters; otherwise
  HTTP 400. Control characters are stripped. Text is only ever passed as data to
  the existing offline TTS engines (Supertonic / Piper), never to a shell.
- Synthesis uses the saved Male/Female persona and speaking speed, writes to a
  temporary WAV that is deleted right away, and returns real `audio/wav`
  RIFF/WAVE bytes. If no local TTS engine is installed, or synthesis fails, it
  returns an honest JSON 503 (`tts_unavailable`). Audio is never faked and no
  cloud service is contacted.
- Every assistant chat reply in the glass bar gets an accessible frosted-glass
  `Listen` button (built with `createElement` / `textContent`) that fetches
  `/api/voice/speak` and plays it with `Audio` + `URL.createObjectURL`.
  Autoplay or missing-audio-device failures are caught silently.
- When `spoken_replies` is enabled in Accessibility, new assistant replies are
  spoken automatically. It stays off by default, so the default look and
  behaviour are unchanged.

## Consequences
- Every profile switch path is fail-closed and confirmation-gated.
- Spoken replies work fully offline on hosts with a local TTS engine and report
  honestly when none is installed.
