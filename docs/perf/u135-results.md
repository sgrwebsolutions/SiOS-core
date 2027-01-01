# Upgrade 135 speech recognition accuracy results (ADR 0207)

Base: `c0716d2` (Upgrade 134 final). The unseen spoken set was frozen in
`24ae9e3` before product changes. It has 24 everyday requests (12 English,
6 French, 6 Russian), each rendered with two fresh Piper voices, clean and with
room noise at 10 dB SNR, for 96 clips. Audio stayed local and is not committed.

The frozen scorer misses two valid intents, `doc_reader_help` (u10) and
`everyday_control_battery_status` (u11). Both the frozen scorer and an extended
scorer that accepts those intents are reported.

## Frozen unseen spoken set

| Mode | Build | Scorer | Clean | Noisy 10 dB |
|---|---|---|---|---|
| Mock | Baseline at `24ae9e3` | Frozen | 32/48 | 24/48 |
| Mock | Baseline at `24ae9e3` | Extended | 36/48 | 28/48 |
| Mock | First sight after initial fixes, blind | Frozen | 32/48 | 29/48 |
| Mock | First sight after initial fixes, blind | Extended | 36/48 | 33/48 |
| Mock | Final code `e8cfc86`, not blind | Frozen | 32/48 | 24/48 |
| Mock | Final code `e8cfc86`, not blind | Extended | 36/48 | 28/48 |
| Real `qwen2.5:1.5b` | Final code `e8cfc86`, not blind | Frozen | 32/48 | 24/48 |
| Real `qwen2.5:1.5b` | Final code `e8cfc86`, not blind | Extended | 36/48 | 28/48 |

The blind first-sight noisy gain, 24/48 to 29/48, came from always-on audio
conditioning and command hotwords. Those changes also dropped the U134 main
noisy score, so they are off on the final first pass. On the final code the
unseen set is back at the baseline, 32/48 clean and 24/48 noisy. That final
score is not blind, because the set had already been inspected while tuning.

## U134 main spoken bench

| Mode | Build | Clean | Noisy 10 dB | Hand-written |
|---|---|---|---|---|
| Mock | Upgrade 134 | 82/84 | 72/84 | 16/16 |
| Mock | Before the regression fix (`59d6fe5`) | 79/84 | 63/84 | 16/16 |
| Mock | Final `e8cfc86` | 82/84 | 72/84 | 16/16 |
| Real `qwen2.5:1.5b` | Final `e8cfc86` | 82/84 | 72/84 | 16/16 |

One repeat of the same restored code scored 77/84 clean and 66/84 noisy, with
three empty decodes. A later repeat and the final rescore both returned to
82/84 and 72/84. The spoken scores are not perfectly stable from run to run.

## U134 held-out spoken bench

| Mode | Build | Clean | Noisy 10 dB |
|---|---|---|---|
| Mock | Upgrade 134 | 17/30 | 16/30 |
| Mock | Before the regression fix (`59d6fe5`) | 22/30 | 20/30 |
| Mock | Final `e8cfc86` | 20/30 | 17/30 |
| Real `qwen2.5:1.5b` | Final `e8cfc86` | 20/30 | 17/30 |

The final held-out scores stay above Upgrade 134, but they are lower than the
earlier 22/30 and 20/30. A repeat of the restored code scored held-out clean
19/30 and noisy 17/30, still above 17/30 and 16/30.

## Typed regression sets (mock, automatic)

| Set | Result |
|---|---|
| Original bench (U131) | 64/64 |
| heldout4 | 20/20 |
| heldout5 | 30/30 |
| heldout6 | 34/34 |

## Latency

| Measurement | Upgrade 134 | Final `e8cfc86` |
|---|---|---|
| First reply, 5 reps | 121.4 ms idle; 135.8 ms final combined | 119.8 ms |
| `import sios.cli` | 22.2 to 24.5 ms | 22.9 ms |
| Audio to spoken-reply WAV, median of 20 turns | 1071.1 ms recorded | 1250.8 ms and 1242.6 ms |

A same-host rerun of the Upgrade 134 tree measured 1156.4 ms for the audio
median, between the two final-code runs. The final audio-to-reply median is
still slower than the recorded Upgrade 134 median, and slower than that
same-host Upgrade 134 rerun. The earlier regression was 1583.5 ms. Part of the
remaining gap is a longer reply on one noisy French clip, and part is speech
recognition time. The synthesizer cache also moves the total.

### Weak-PC idle wakeups

Installed 2 vCPU / 2 GB VM, 60-second sample, after Wine settled (`SETTLED 5`),
with no SiOS benchmark running beside it.

| Measurement | Upgrade 134 | Final `e8cfc86` |
|---|---|---|
| SiOS wakeups/s | 4.03 | 4.15 |
| `sios ui` wakeups/s | 3.02 | 3.10 |
| Idle CPU busy | 1.01% | 1.07% |

The host was not fully quiet: a long-running grep and an ollama server were
active. The guest sample is close to Upgrade 134 and far from the earlier
invalid sample of 11.03 wakeups/s, which was taken while Wine was still
initializing and host speech recognition was running.

## Verification

- Fast tests: 374/374 across 39 modules.
- Full suite (`SIOS_LLM=mock`): 1723 tests across 218 modules; the only failure was the known environment-only `test_program_ladder_sandbox_fallback_undo_and_ants_gating`.
- E2E: 42/42.
- ISO: 1,193,693,184 bytes, under 2 GB.
- QEMU install proof: ok true, desktop started, 610 core files checked, 0 mismatches. First Windows app opened in 7.11 s.

## Trade-off

Restoring the Upgrade 134 first-pass decode brings the main spoken bench back
to 82/84 clean and 72/84 noisy, and keeps a smaller held-out gain. It gives up
the blind unseen-set noisy gain. Audio-to-reply remains slower than the
recorded Upgrade 134 median.
