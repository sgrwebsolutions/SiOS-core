# Upgrade 129 results (ADR 0201)

Repeated measurements. Baseline is 4705ef6 (before Upgrade 128), U128 is 40bf1a6,
and U129 is 24076bd. Weak VM: 2 vCPU, 2 GiB, TCG.

## Host

| Metric | Baseline | U128 | U129 | Verdict |
| --- | --- | --- | --- | --- |
| Voice turn, weak tier | 2461 ms [2363-3980], 5 runs | 2458 ms [2265-2645], 5 runs | not changed by U129 | noise |
| Control Center open | 50.3 ms [20.3-69.8], 42 clicks | 52.9 ms [17.3-73.4], 42 clicks | not changed by U129 | noise |
| Indexing 300 files | 37.2 ms [33.7-45.4], 18 runs | 35.5 ms [33.2-40.1], 18 runs | 36.0 ms [33.2-63.6], 18 runs | noise |
| Cold rules chat, first reply | 122.2 ms [114.0-140.3], 18 runs | 155.5 ms [143.7-170.9], 18 runs | 141.9 ms [135.7-187.2], 18 runs | real regression, partly recovered |
| Router import | 54.5 ms | 20.1 ms | 20.9 ms | U128 gain kept |
| Import + first reply | 177.2 ms | 176.1 ms | 162.5 ms | better than baseline |
| Mock agent first reply | 156.1 ms | 157.8 ms | 162.2 ms | noise |

## Weak VM, 7 repetitions per boot

| Metric | Baseline | U128 | U129 |
| --- | --- | --- | --- |
| Cold rules chat, first reply | 1504.8 ms [1411-2254] | 1824.5 ms [1771-2017] | 1894.2 ms [1771-2285] |
| Router import | 642.1 ms [608-793] | 245.7 ms [220-322] | 255.6 ms [245-406] |
| Import + first reply | 2147 ms | 2070 ms | 2150 ms |
| Mock agent first reply | 2095 ms [1912-2644] | 1942 ms [1746-2289] | 1969 ms [1867-2396] |
| Indexing 300 files | 913 ms [833-1105] | 850 ms [789-979] | 880 ms [854-1087] |
| Idle SiOS wakeups per second | 7.5-7.85 | 4.15-4.28 | 4.15 (single U128 guest bench boot) |

The VM first-reply metric still shows the cost that moved from the router import
to the first reply. Import plus first reply on the VM is about the same as the
baseline (2147 vs 2150 ms).
