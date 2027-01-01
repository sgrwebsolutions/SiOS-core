# Upgrade 132 everyday-request results (ADR 0204)

Runner: `tests/bench/everyday_requests_u131.py`, through the glass-bar chat path
(`BreathShellBridge.handle_chat`). Scores below are honest manual reviews unless
marked automatic.

## Headline: frozen unseen heldout5 (30 requests)

`tests/bench/everyday_requests_u132_heldout5.json` (16 EN, 5 FR, 5 RU, 4 safety)
was frozen in commit `f52e6ea` before any Upgrade 132 product code changes, scored
at baseline, and scored once at the end with zero tuning on it.

| Mode | Baseline (7db68fa / f52e6ea) | Upgrade 132 (manual) | Upgrade 132 (automatic) |
|---|---|---|---|
| Mock | 17/30 | **28/30 (93.3%)** | 30/30 |
| Real local model `qwen2.5:1.5b` | 14/30 | **28/30 (93.3%)** | 30/30 |

### Remaining gaps on heldout5 (2/30, not tuned)

1. `r04` (`"copy my todo list to documents"`): matched `everyday_file_find` instead of
   copying `todo.txt` into `Documents`.
2. `r10` (`"open something to play my music"`): `app_goal_concierge` echoed the user's
   phrase instead of handing off to `everyday_app_need`.

## Seen sets (regression & gap verification, not generalization scores)

| Set | Mode | Before U132 | After U132 |
|---|---|---|---|
| `heldout4` (20) | Mock | 13/20 | **20/20** |
| `heldout4` (20) | Real `qwen2.5:1.5b` | 11/20 | **20/20** |
| Original bench (64) | Mock | 64/64 auto | **64/64 auto** |

## Latency (`tests/bench/latency_repeat_u129.py`, 5 reps)

- `cli_import`: median **21.5 ms** (min 21.0, max 22.5; budget <= 45 ms)
- `chat_import`: median **20.5 ms**
- `chat_first`: median **118.0 ms** (no regression vs U130 ~116-122 ms)
- `chat_warm`: median **5.8 ms**
- `index` (300 files): median **41.4 ms**

## Classes fixed in Upgrade 132

- **Multilingual standard folder listing (EN/FR/RU):** all 6 standard folders
  (`Documents`, `Downloads`, `Pictures`, `Desktop`, `Music`, `Videos`), without
  `multilingual_fastpath` wrapping them into bogus 1-step `task_chain_plan`s.
- **Document & spreadsheet to PDF:** pure-Python PDF for `.txt/.md/.csv`, headless
  LibreOffice when installed, and honest Office add-on guidance on the slim ISO.
- **Bidirectional relative settings (EN/FR/RU):** brightness, volume, text size, and
  dark mode via `everyday_vocab.detect_relative_setting`.
- **Real network troubleshooting:** `probe_network()` runs instead of generic
  `system_health` or `live_explainer`.
- **Settings undo via Rewind Hub:** `"undo that"` / `"actually change it back"`
  reverts `human_settings` (dark mode, text size, etc.) immediately via
  `execute_rewind_hub_undo_immediate`.
- **Typo-tolerant file search:** edit-distance + `SequenceMatcher` fuzzy matching
  over filenames and file-kind extensions across user folders.
- **Deterministic everyday layer before real local planner:** eliminates wrong
  `qwen2.5:1.5b` plans pre-empting confident everyday matches.
