# Upgrade 130 latency results (ADR 0202)

Frozen benches: `tests/bench/latency_repeat_u129.py` and
`tests/bench/latency_repeat_guest_u129.py`. Medians with [min-max].

## Host, 3 rounds x 7 interleaved samples (21 per version)

| Metric | Baseline 4705ef6 | U129 4faf95a | U130 |
| --- | --- | --- | --- |
| Router import | 56.4 ms [52.2-67.8] | 21.2 ms [18.9-28.7] | 21.1 ms [19.5-25.7] |
| First rules reply | 122.2 ms [117.1-161.4] | 145.4 ms [133.4-190.6] | 116.0 ms [112.3-138.9] |
| Warm reply | 5.4 ms [4.7-8.5] | 6.4 ms [5.3-8.4] | 6.5 ms [6.0-8.7] |
| CLI import | 22.7 ms [21.2-32.2] | 22.1 ms [20.7-28.7] | 22.9 ms [20.3-27.8] |

## Weak VM (2 vCPU, 2 GiB, TCG), 7 repetitions per boot

U130 sources were copied onto the installed U129 disk and recompiled as root.

| Boot | Router import | First rules reply | Warm reply |
| --- | --- | --- | --- |
| Baseline 4705ef6 | 589.3 ms | 1421.6 ms [1375.2-1651.7] | 61.1 ms |
| Baseline 4705ef6 | 610.0 ms | 1452.9 ms [1342.0-1632.7] | 63.3 ms |
| Baseline 4705ef6 | 588.2 ms | 1470.7 ms [1378.3-1694.2] | 63.8 ms |
| U130 | 244.4 ms [225.9-281.6] | 1414.5 ms [1309.2-1861.6] | 82.0 ms |
| U130 | 244.2 ms [227.9-300.4] | 1383.1 ms [1339.8-1492.4] | 81.2 ms |

The first reply is at or below the baseline median, and the router-import gain
from Upgrade 128 is kept (about 244 ms against about 590 ms).

## Verification

- Fast tests: only `test_program_ladder_sandbox_fallback_undo_and_ants_gating` (known env-only) and `test_rejects_invalid_and_unsafe_plans_with_plain_english_fallback`. The planner test also fails at 4faf95a when a local Ollama model is reachable: after an invalid stub plan, escalation asks the installed 3b model, which can return a plan. The full suite did not hit that failure.
- Full suite: 1679 tests, only the known env-only `test_program_ladder_sandbox_fallback_undo_and_ants_gating` failed.
- E2E: 42/42 passed.
- ISO: 1193541632 bytes (1138 MiB), under 2 GB.
- QEMU ISO proof: exit 0, `ok` true, `u128_weak_pc_ok` true, nearby idle exit true.
