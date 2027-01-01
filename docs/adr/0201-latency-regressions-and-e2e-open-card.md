# ADR 0201: Latency regressions after Upgrade 128 and the E2E "open VLC.dmg" failure (Upgrade 129)

## Status

Accepted (1 Jan 2027).

## Context

Upgrade 128 (ADR 0200) made weak PCs wake less (idle SiOS wakeups 7.68 -> 4.22 per
second) and made the chat router import faster (595 -> 235 ms on the weak VM).
Some single-run numbers looked slower afterwards:

| Metric | Before U128 | After U128 |
| --- | --- | --- |
| Host voice turn, weak tier (end of speech to first audio) | 2654 ms | 3757 ms |
| Host Control Center open | 31.1 ms | 52.2 ms |
| Host indexing of 300 files | 38.3 ms | 49.6 ms |
| Weak VM cold rules-only chat, first reply | 1525 ms | 1939 ms |
| Weak VM mock LLM first reply | 2142 ms | 2366 ms |

Separately, E2E scenario AK (POST /api/chat with "open VLC.dmg") failed with a
5 s client timeout, also at the pre-U128 baseline 4705ef6.

## Measurement

Repeated measurements, baseline 4705ef6 against 40bf1a6, interleaved:

- Host micro-benchmarks: `tests/bench/latency_repeat_u129.py` (fresh child
  process per sample).
- Control Center: the U128 Chrome/CDP measurement, 6 invocations of 7 clicks per
  commit (42 samples each).
- Voice: `tests/bench/voice_latency_bench.py after`, 5 runs per commit.
- Weak VM (2 vCPU, 2 GiB, TCG): `tests/bench/latency_repeat_guest_u129.py`,
  7 repetitions inside one boot of each installed disk from U128.

| Metric | Baseline median [range] | U128 median [range] | Verdict |
| --- | --- | --- | --- |
| Host voice turn | 2461 ms [2363-3980], 5 runs | 2458 ms [2265-2645], 5 runs | noise |
| Control Center open | 50.3 ms [20.3-69.8], 42 clicks | 52.9 ms [17.3-73.4], 42 clicks | noise |
| Host indexing 300 files | 37.2 ms [33.7-45.4], 18 runs | 35.5 ms [33.2-40.1], 18 runs | noise |
| Host cold rules chat, first reply | 122.2 ms [114.0-140.3], 18 runs | 155.5 ms [143.7-170.9], 18 runs | real, about +33 ms |
| Weak VM cold rules chat, first reply | 1504.8 ms [1411-2254], 7 runs | 1824.5 ms [1771-2017], 7 runs | real, about +320 ms |
| Weak VM mock LLM first reply | 2095 ms [1912-2644], 7 runs | 1942 ms [1746-2289], 7 runs | noise |

The cold rules chat metric times the first reply after the router import, not
the import itself. Counting import plus first reply, the host total was
177.2 ms before and 176.1 ms after U128, so the user-visible cold chat did not
get slower; part of the cost moved from import to the first reply.

## Cause

Upgrade 128 made the `sios.core` preview exports lazy. Before that, importing
`sios.core` also imported `sios.core.preview`, the security broker and, through
the guard, `urllib.request` with `ssl` and `http.client`. After it, the first
handled chat reply imports `sios.core.dialogue_state`, which imports
`sios.security.guard`, and the first reply then also imports `sios.toolkit`,
which imported `urllib.request`. The first reply therefore paid for the HTTP
stack that the import used to pay for.

## Decision

1. **Load the HTTP stack only when it is used.** `sios.security.guard` imports
   `ipaddress`, `socket` and `urllib.request` on first use. The redirect
   handler class is built on first `safe_urlopen`, and module `__getattr__`
   still exposes `ipaddress`, `socket`, `urllib` and `SafeRedirectHandler`.
   `sios.toolkit` imports `urllib.request` only inside its web lookup. URL
   checks stay fail-closed. The lazy `sios.core` exports stay lazy.
2. **Deterministic answers win over the local AI planner.** The open-anything
   route has declined the bare legacy phrase "open VLC.dmg" since Upgrade 64 so
   the Breath shell can show its Open Anything card. Once the local AI planner
   was added, unmatched text went to the planner, which called the local model
   (about 4-6 s) and answered instead of the shell. The same happened to the
   shell's Ants privacy and brain cards. The planner now skips any short
   request that asks to open, launch or run a file with a known extension, and
   any phrase the shell answers with its own privacy or brain card. This is a
   general rule, not a list of test phrases.
3. **Bound the planner.** The planner budget for the standard and performance
   tiers was 6 s and 7 s, above the 5 s a chat client may wait. Every tier now
   has a 4 s budget, so a slow model returns the fallback within about 4 s.

## Result

Host cold rules chat first reply, 18 runs each: baseline 122.2 ms, U128
155.5 ms, after this upgrade 141.9 ms [135.7-187.2]. Import plus first reply:
baseline 177.2 ms, U128 176.1 ms, after this upgrade 162.5 ms. Router import
stays at about 21 ms (baseline 54.5 ms).

Weak VM numbers after this upgrade: see `docs/perf/u129-results.md`.

## Wine space undo

The QEMU proof intermittently left the last Wine space on disk after undo, while
undo reported that it had removed it. Undo now stops the current user's processes
that belong only to that Wine space, retries removal for a bounded time, and
reports a failure without marking the journal entry undone if the folder remains.
The shared Wine base and other Wine spaces are left alone. The proof records the
undo result for diagnosis; its assertion is unchanged.
