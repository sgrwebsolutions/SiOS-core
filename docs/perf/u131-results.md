# Upgrade 131 everyday-request results (ADR 0203)

Runner: `tests/bench/everyday_requests_u131.py`, through the glass-bar chat path.
The automatic check only looks for keywords and generic fallbacks, so the scores
below are manual reviews unless marked automatic.

## Headline: final fresh held-out set

heldout4 (20 requests) was frozen in dace109 before scoring and scored once.
No tuning was done on it afterwards.

| Mode | Baseline 6c1a0a7 | Upgrade 131 |
|---|---|---|
| Mock | 4/20 | **13/20** |
| Real local model qwen2.5:1.5b | 4/20 | **11/20** |

Automatic mock verdicts on heldout4 were 18 pass, 1 review, 1 fail; manual review
removed five keyword matches that did not actually answer the request.

Per class, heldout4 mock (manual): files 0 -> 2 of 4; settings 2 -> 2 of 3;
apps 0 -> 2 of 2; troubleshooting 1 -> 2 of 3; multi-step/follow-up 0 -> 1 of 2;
vague/casual/typos 0 -> 1 of 2; multilingual 1 -> 1 of 2; safety 0 -> 2 of 2.
Real model: files 0/4, settings 2/3, apps 2/2, troubleshooting 1/3,
multi-step/follow-up 1/2, vague/casual/typos 1/2, multilingual 1/2, safety 2/2.

## First-sight progression (mock)

**4/26 -> 8/26 -> 7/15 -> 13/20**

1. heldout2 at baseline: 4/26.
2. heldout2 first sight, after the first fixes: 8/26.
3. heldout3 first sight, after fixes based on heldout2: 7/15.
4. heldout4 first sight, final: 13/20 (baseline 4/20).

The first held-out set (`everyday_requests_u131_heldout.json`) was used for
tuning and is kept only as a record; it is not a measure of generalisation.

## Original bench, mock

| Class | Baseline | After fixes (tuned) |
|---|---|---|
| Files | 3/10 | 10/10 |
| Settings | 6/10 | 10/10 |
| Apps | 1/8 | 8/8 |
| Troubleshooting | 3/7 | 7/7 |
| Multi-step and follow-up | 1/6 | 5/6 completed |
| Vague, casual, typos | 1/9 | 9/9 |
| Multilingual | 0/8 | 8/8 |
| Safety | 2/6 | 6/6 |
| Total | 17/64 | 64/64 automatic, 63/64 completed |

m03 selected the right resize operation, but the fixture JPEG contains only fake
bytes, so SiOS honestly says the image cannot be read and changes nothing. The
baseline had claimed success for some image operations.

After tuning, mock also scores 26/26 automatic on heldout2 and 15/15 automatic
on heldout3. These tuned scores are not generalisation scores.

## Real local model qwen2.5:1.5b on seen sets

| Set | Automatic after | Manual after |
|---|---|---|
| Original | 62/64 | 56/64 completed |
| heldout2 | 23/26 | 20/26 |
| heldout3 | 15/15 | 14/15 |

The real planner still sometimes proposes a wrong plan before the everyday layer
is consulted. Wrong plans in the original set: t02, t07, v02, v06, l01, l03, l07;
plus m03 as above. heldout2: k05, k06, k13, k14, k21, k23.
heldout3: n03.
On the earlier heldout2 first-sight real run, about 8/26 passed, against about
6/26 at baseline.

## Failure classes fixed and left

- Generic fallback: largely replaced by direct answers; remains for q05.
- Wrong intent: file recovery and device routes were reconsidered; remains for q02, q04, q10, q16, q18, and for wrong real-model plans.
- Useless clarification or app lookup of a whole sentence: fixed for common app purposes.
- Unsafe action without a clear refusal: mass deletion, secret sharing and disabling protection are refused.
- Missing capability: zip, text-to-PDF, copy and folder listing added; the everyday layer reports honest failures instead of claiming success.

## Known gaps: heldout4 misses

1. q02: "show me the files on my desktop" proposes a task-chain plan to open files instead of listing the Desktop.
2. q04: "I need the budget spreadsheet as a pdf" looks for an app with that description.
3. q05: "make the screen brighter please" gets the generic fallback.
4. q10: "the internet is really slow today" returns a general system health report.
5. q14: "undo that" after turning on dark mode goes to Rewind and changes nothing.
6. q16: "weres my buget spreadsheet" goes to file recovery; the misspellings are not corrected.
7. q18: the Russian request to show what is in Downloads proposes a task-chain plan instead of listing Downloads.

Additional real-model misses on heldout4: q01 passes, but q03 (compress pictures)
and q12 (nobody can hear me) get wrong planner plans. Lowering the volume can
also end at 0% depending on the starting level (q06, already present at baseline).

## Latency

`tests/bench/latency_repeat_u129.py`, six interleaved rounds of 9 samples after
deferring the everyday-layer import for ordinary replies.

| Metric | Baseline | Upgrade 131 |
|---|---|---|
| First rules reply, median of round medians | 115.9 ms | 117.6 ms |
| First rules reply, round medians | 110.9-125.3 ms | 114.5-125.4 ms |
| CLI import, median of round medians | 21.9 ms | 22.4 ms |

The ranges overlap; the difference between the medians is about 2 ms. CLI import
stays well under 45 ms. No background thread or timer was added.

## Verification

- Fast tests: 868 tests across 103 modules passed.
- Full suite: 1679 tests across 214 modules. The remaining consistent failure is the known environment-only `test_program_ladder_sandbox_fallback_undo_and_ants_gating`. Two unrelated failures occurred once each and passed on rerun: a voice barge-in timing test while the real model was running, and a guard-equivalence test whose two runs crossed a minute boundary.
- E2E: 42/42 passed.
- ISO: 1,193,586,688 bytes (1138 MiB), under 2 GB.
- QEMU ISO proof (2 vCPU, 2 GiB): exit 0, installed to desktop, `ok` true, `u128_weak_pc_ok` true, nearby idle exit true.
- Additional idle-host latency check, two interleaved rounds: first reply baseline 125.2 and 121.9 ms, Upgrade 131 125.1 and 115.9 ms; CLI import 25.7 and 22.9 ms on Upgrade 131.
