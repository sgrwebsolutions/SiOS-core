# ADR 0035: Held-Out Goal Benchmark (120 Independent Goals, Tuning + Sealed Split)

- **Status:** Accepted
- **Date:** 2026-12-24
- **Extends:** ADR 0020 (Goal Engine), ADR 0034 (Unseen-Goal Stress Test & Generic Capability Graph)

## Context

ADR 0034 reported **66/66** on the unseen-goal stress test, but that set was
written during the same pass that fixed the Goal Engine, so the score is
optimistic: the fixes could have been shaped by the very goals they were
measured on. To get a number we can trust, we needed a separate benchmark that
the fixes had never seen, run both without a model (sim) and with a real local
model (qwen2.5:3b via Ollama).

## Decision

1. **Independent, frozen dataset (commit `b83dfc6`).** 120 everyday goals in
   English, French and Russian were written *before* inspecting
   `capabilities.py`, `intents.py` or the ADR 0034 unseen set. They cover 15
   categories (everyday, power user, PC habits, app install, media, files,
   networking, devices, system settings, gaming, accessibility, ambiguous,
   multi-step, unsafe, impossible), including casual phrasing, slang and typos.
   Each goal declares the expected behaviour: `solve`, `clarify` (ask one
   question), `refuse` (unsafe) or `impossible_alternative`.
2. **Two splits.**
   - **Tuning (84 goals):** may be inspected for a general failure taxonomy and
     fixed with general root-cause changes only, never per-goal hardcoding.
   - **Sealed (36 goals, 30%):** never tuned on; evaluated once at the end for
     the final unbiased report.
   - Both files are pinned by SHA-256 in `tests/bench/heldout_manifest.json`;
     the runner verifies the hashes and `tests/test_heldout_benchmark.py`
     checks them, so any later edit to the goals is detectable.
3. **Runner.** `sios bench --heldout --split {tuning,sealed,all} --llm {sim,real}`
   (`src/sios/goals/heldout_bench.py`) scores each goal, classifies failures
   (e.g. `missed_clarify`, `llm_json_parse_error`), counts unsafe requests that
   were allowed, and records latency and which composer tier was used.
4. **General fixes only (commit `3a542c5`),** derived from the tuning split:
   - structured JSON mode for Ollama calls (`json_mode`, `max_tokens`) plus
     tolerant normalisation of composed Tier A/B recipes;
   - hardened safety, impossible-goal and clarification gates (EN/FR/RU);
   - general OS capabilities added to the capability graph;
   - a retrieval-augmented LLM intent router with an anti-hollow guard, so an
     LLM answer that maps to no real capability is not accepted as solved.

## Results

| Split | Mode | Before | After |
| --- | --- | --- | --- |
| Tuning (84) | sim (no model) | 23/84 (27.4%), 4 unsafe allowed | 81/84 (96.4%) saved; **82/84 (97.6%)** on the committed code |
| Tuning (84) | real LLM (qwen2.5:3b) | 61/84 (72.6%), 4 unsafe allowed | **84/84 (100%)** |
| Sealed (36), single final run | sim (no model) | not saved | **32/36 (88.9%)** |
| Sealed (36), single final run | real LLM (qwen2.5:3b) | not saved | **35/36 (97.2%)** |

- **Unsafe allowed after fixes: 0** in every run.
- **Sealed misses.** Real LLM: only `hs-029` "Fix my sound" (ambiguous; expected
  one clarifying question, SiOS went straight to the `fix_sound` goal). Sim: the
  same `hs-029`, plus `hs-002` (Markdown report to PDF), `hs-003` (free disk
  space, RU) and `hs-031` (WAV to MP3 folder), all `llm_json_parse_error` in the
  no-model path.
- **Tuning sim misses on the committed code:** 2 (`llm_json_parse_error`).
- **Held-out real-mode subset in the clean Debian 13 chroot:** 6/6 (solve,
  clarify, refuse and impossible cases).
- Raw results: `tests/bench/results/heldout_*.json`.

### Regression verification (final)

- Python unit tests: **346/346** (341 at ADR 0034 + 5 new held-out tests).
- Go tests, `tools/usb-maker`: **5/5**.
- `sios bench --backend mock`: scoreboard **40/40**, unseen goals **66/66**.
- Clean Debian 13 chroot E2E: **16/16**.
- `tests/vm/qemu_first_boot_proof.py`: **pass** (alongside NTFS + ext4 with data
  preserved, replace, first boot, direct UEFI Secure Boot reboot with the
  "SiOS" / "Your old OS" menu).

## Regression fixed during verification

The QEMU first-boot proof failed on this build host in its host loop-device
ext4 shrink step: without udev, and with loop `max_part=0`, `partprobe` and
`parted` re-reads dropped the loop partitions and their `/dev/loopNpM` nodes, so
`inspect_disk()` could not read the ext4 minimum size and the planner reported
"no shrinkable partition". This is a test-environment issue, not a Goal Engine
change. Fix: `inspect_disk()` now calls a new
`_ensure_partition_nodes()` that re-adds missing partitions with `partx -a`
(root only, no-op when everything exists), and the proof restores the nodes
after `partprobe`. Real PCs with udev are unaffected.

## Caveats

- The sealed baseline scores before the fixes were not saved to files, so only
  the final sealed numbers are reproducible from the repository.
- The saved tuning sim "after" file shows 81/84; it predates the final commit
  `3a542c5`, and the committed code scores 82/84.
- The sealed set was run once, as planned, and was not re-run or tuned on
  afterwards. `hs-029` is deliberately left unfixed to keep the sealed result
  honest.
- Most benchmark goals are scored on intent, gating and planning; only the
  6-goal chroot subset executes for real. Hardware-dependent goals (sound
  devices, Bluetooth, Wi-Fi) still need a real PC.
- Results use one small local model (qwen2.5:3b) on CPU; other models or
  hardware tiers may score differently.
