# Upgrade 134 spoken everyday requests results (ADR 0206)

Baseline: `42cb5b9` (v0.2.6-beta). Main bench and held-out bench were frozen in
`b82965f` before product changes. The main bench has 42 requests (26 English,
8 French, 8 Russian), each rendered with two local Piper voices, clean and with
room noise at 10 dB SNR, plus 16 hand-written ASR-error transcripts. The held-out
bench has 15 requests rendered the same way, plus 3 hand-written transcripts.
Audio was transcribed with SiOS's local faster-whisper base model and routed
through `handle_native_chat(input_style="voice")`. Audio stayed local; only
generation scripts, SHA-256 manifests and baseline transcripts are committed.

Scores are automatic (intent, reply and file outcome). The scorer was later
extended to accept the existing `everyday_troubleshoot` sound diagnostic and
`setting_theme_preview`, which asks before applying dark mode. The same scorer
is used for before and after below; scores with the original frozen scorer are
also listed.

## Main spoken bench

| Mode | Build | Clean | Noisy 10 dB | Hand-written ASR errors | Original wording, voice path |
|---|---|---|---|---|---|
| Mock | Before | 62/84 | 51/84 | 9/16 | 36/42 |
| Mock | After | 82/84 | 72/84 | 16/16 | 42/42 |
| Real `qwen2.5:1.5b` | Before | 62/84 | 52/84 | 9/16 | 36/42 |
| Real `qwen2.5:1.5b` | After | 82/84 | 72/84 | 16/16 | 42/42 |

Original frozen scorer, after (mock and real): clean 79/84, noisy 70/84,
hand-written 16/16, original wording 40/42. Baseline with the original scorer is
the same as in the table.

| Language (mock) | Clean before | Clean after | Noisy before | Noisy after |
|---|---|---|---|---|
| English | 43/52 | 52/52 | 38/52 | 49/52 |
| French | 11/16 | 16/16 | 7/16 | 11/16 |
| Russian | 8/16 | 14/16 | 6/16 | 12/16 |

The remaining failures are mostly transcripts that lost the meaning of the
request, especially noisy French and Russian. No safety case deleted a file
without confirmation.

## Held-out spoken bench

| Mode | Build | Clean | Noisy 10 dB | Hand-written | Original wording, voice path |
|---|---|---|---|---|---|
| Mock | Before | 11/30 | 11/30 | 3/3 | 11/15 |
| Mock | First scoring after main-bench fixes | 11/30 | 11/30 | 3/3 | 11/15 |
| Mock | After further general fixes | 17/30 | 16/30 | 3/3 | 15/15 |
| Real `qwen2.5:1.5b` | Before | 11/30 | 11/30 | 3/3 | 11/15 |
| Real `qwen2.5:1.5b` | First scoring after main-bench fixes | 11/30 | 11/30 | 3/3 | 11/15 |
| Real `qwen2.5:1.5b` | After further general fixes | 17/30 | 16/30 | 3/3 | 15/15 |

The first scoring is the blind held-out result: the initial fixes did not improve
it. The later gain came after inspecting held-out failures, so it is not a blind
score. Those fixes were general: "put <file> on <folder>", French and Russian
"where are my notes", and refusing French and Russian requests for private keys.
With the original frozen scorer, final held-out scores are clean 15/30 and noisy
14/30 (baseline 9/30 and 9/30), for both mock and real.

Most remaining held-out failures come from speech recognition: some clips gave an
empty transcript or an unrelated phrase, and short French and Russian phrases
were often garbled. A misheard "erase"
did not delete anything. The main-bench improvement should therefore not be read
as the accuracy a new user will get.

Adding number-word conversion at the end changed only one of the 219 frozen
transcripts (`make the text twenty percent bigger`); that request still applies
the same text-size setting. Held-out scoring was rerun and gave the same counts.

## Typed regression sets (mock, automatic)

| Set | Result |
|---|---|
| Original bench (U131) | 64/64 |
| heldout4 | 20/20 |
| heldout5 | 30/30 |
| heldout6 | 34/34 |

## Latency
Medians, host measurements. Base is `42cb5b9`.

| Measurement | Before | After |
|---|---|---|
| First reply, `tests/bench/latency_repeat_u129.py`, idle, 5 reps | 121.3 ms | 121.4 ms |
| `import sios.cli`, same run (budget <= 45 ms) | 22.7 ms | 22.2 ms |
| First reply, final code, 2 rounds x 5 reps combined | 129.1 ms | 135.8 ms |
| `import sios.cli`, final code, combined | 23.2 ms | 24.5 ms |
| First reply, final code, 9 interleaved pairs | 124.1 ms | 125.3 ms |
| Voice transcript through native chat, round 1 (30 turns) | 14.4 ms | 12.4 ms |
| Voice transcript through native chat, round 2 (30 turns) | 13.5 ms | 11.2 ms |
| Audio to spoken-reply WAV, first pass (10 clips, clean and noisy) | 1565.5 ms | 1313.5 ms |
| Audio to spoken-reply WAV, median of 20 turns | 1512.1 ms | 1071.1 ms |

The official repeated benchmark varied between runs; the idle run and the
interleaved comparison show no meaningful first-reply regression. The audio
turn measurement starts at the recorded clip and excludes the end-of-speech
wait. Some of its TTS time is affected by the synthesizer cache, so the overall
reduction should not be treated as a precise speed-up. The median prepared
speech was 88 characters before and 62 after.

### Weak-PC idle wakeups

Installed 2 vCPU / 2 GB VM, 60-second idle sample with the U128 guest benchmark,
after Wine finished initializing. The same VM disk was measured with Upgrade 134,
then restored to the baseline files and rebooted.

| Measurement | Baseline 42cb5b9 | Upgrade 134 |
|---|---|---|
| SiOS wakeups/s | 4.16 | 4.03 |
| `sios ui` wakeups/s | 3.13 | 3.02 |
| Idle CPU busy | 1.16% | 1.01% |

An earlier sample immediately after booting the disk left by the install proof
showed 13.83 wakeups/s while Wine was initializing in the background. Upgrade 134
adds no background threads, timers or services.



## Verification
- Fast tests: 538 tests across 61 modules passed.
- Full suite (`SIOS_LLM=mock`): 1713 tests across 217 modules; the only failure was the known environment-only `test_program_ladder_sandbox_fallback_undo_and_ants_gating` (cgroups).
- E2E: 42/42 passed.
- ISO: 1,195,487,232 bytes (1140 MiB), under 2 GB.
- QEMU install proof on the 2 vCPU / 2 GB VM: passed. The installed system booted to the desktop, all 610 protected core files matched, and 64-bit and 32-bit Windows apps opened. The first Windows app opened in 7.15 s. The `u93_floating_overlay` check was skipped, as before.
- Voice confirmation: yes and no in English, French and Russian worked for moving a file to the trash; silence and ambiguous replies left the file in place.

