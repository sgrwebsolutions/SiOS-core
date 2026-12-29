# ADR 0170: Upgrade 94 — Conversational Follow-ups, Local-AI Planner & Screen-Lock Wake Pause

- **Status:** Accepted
- **Date:** 2026-12-29
- **Builds on:** ADR 0166–0169 (omnipresent overlay, task chaining, voice-first overlay, live mic wake listener)

## Context

Upgrade 93 left the live wake listener running across screen lock. Conversational follow-ups such as "do that again", "same for Downloads", and "open it" were not resolved from recent turns. Free-form requests that the deterministic rules could not parse had no strictly validated local-model plan.

## Decision

### 1. Screen lock pauses the wake listener

`src/sios/ui/lock_watcher.py` (`ScreenLockWakeGuard`) subscribes on the system bus to:

- logind `Manager.PrepareForSleep`
- session `Lock` and `Unlock`
- `org.freedesktop.DBus.Properties.PropertiesChanged` for `LockedHint`

The session object is resolved with `GetSession` (`XDG_SESSION_ID`), then `GetSessionByPID`, then `GetSession("auto")`. The initial `LockedHint` is read before listening is allowed.

The labwc/swaylock path is covered by polling `/proc` every 2 seconds for a `swaylock` process owned by the current user. SiOS locks the screen with swaylock, and swaylock does not always set logind `LockedHint`.

Fail-safe rules:

- If the bus is missing, the session cannot be found, `LockedHint` cannot be read, or the lock check raises, the state is `unknown` and the wake listener stays paused.
- Unlock or resume restarts the listener only when the wake word is still enabled and no other pause source (suspend or swaylock) is active.

This is desktop Python wiring only. No ISO or session-config change was required, so the ISO was not rebuilt.

### 2. Conversational follow-ups

`src/sios/core/dialogue_state.py` keeps the last 12 turns in process memory, keyed by the resolved SIOS home. It is not written into SIOS_HOME, so read-only chat stays read-only. Secret paths are dropped via `is_secret_path()`. The state is cleared on request ("clear conversation") and on interface mode reset.

Resolved follow-ups, wired through `route_chat_message` and therefore text chat, the overlay, and voice:

- "do that again" repeats the last actionable request or plan preview.
- "undo that" / "never mind" proposes the existing journal undo or rewind preview and still waits for confirmation.
- "same for Downloads" / "now do it for ProjectAlpha" rewrites the previous request with the new target.
- "and also remind me at 6" extends the pending plan, still non-mutating until one confirmation, capped at 8 steps.
- Pronouns such as "open it" and "delete them" build a preview plan. Delete and open steps keep native approval, which fails closed.
- "what did you just do?" summarizes the last turn and the latest journal entry.
- An ambiguous singular pronoun with several candidates asks one short clarifying question.

### 3. Free-form local-AI planning

When deterministic routes do not handle a request, `src/sios/core/local_planner.py` asks the tier-selected local model (`select_backend()`, qwen2.5 on this box). The proposal is validated against `KNOWN_CHAIN_ACTIONS` and per-action argument schemas, capped at 8 steps, previewed without mutation, and confirmed once. Unknown actions, extra arguments, secret paths, paths outside home, and unsafe tokens are rejected. Invalid plans return a plain-English "here's what I can do" reply. Under `SIOS_LLM=mock` or when no local backend is available, the planner falls through to the existing agent path.

## Dev bench

`tests/bench/dev_followups.json` has 45 cases (English, French, Russian; placeholders only). The sealed held-out subset was not read or run.

Results on this 8-core CPU-only box, tier-selected `qwen2.5:3b`:

| Path | Plan validity | Intent accuracy | Median latency | Mean latency |
| --- | ---: | ---: | ---: | ---: |
| Rules only | 22/45 (48.9%) | 19/45 (42.2%) | 1.85 ms | 24.87 ms |
| Rules + LLM | 40/45 (88.9%) | 30/45 (66.7%) | 807.89 ms | 1782.08 ms |

The local model was called on 27 cases. Those calls had a median of 2585.68 ms and a mean of 2926.47 ms. Several rules+LLM misses produced a valid plan whose actions did not match the expected action labels, especially settings requests phrased as router steps. Ollama was stopped after the bench.

## Verification

- Code commit: `5fd0563`.
- `scripts/test.sh`: 1372 tests, 1 skipped. Remaining failures were the 2 known CI-workflow checks, plus 2 Chrome flakes (`test_headless_chrome_today_hub_ui`, `test_headless_chrome_files_tab_across_viewports`) that passed when rerun standalone.
- Go USB maker tests: pass.
- E2E: 41/41. `tests/e2e/results/latest.{json,md}` restored afterwards.
- `import sios.cli`: about 14 ms.

## Honest rough edges

- Dialogue state is process-local. A separate one-shot CLI process does not see earlier turns. The desktop chat, overlay, and voice share one process.
- If logind is unavailable, the wake listener stays paused even when the screen is unlocked. That is intentional fail-safe behavior.
- swaylock detection is a 2-second `/proc` poll, so the pause can lag briefly after the lock screen appears.
- Local planning on this CPU is often 2–3 seconds per model call, and intent accuracy on the dev bench is 66.7%, not complete.
- French and Russian settings phrasing is still weaker than English for the local planner.
