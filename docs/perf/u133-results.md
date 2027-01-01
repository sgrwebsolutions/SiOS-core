# Upgrade 133 everyday file actions & app concierge results (ADR 0205)

Runner: `tests/bench/everyday_requests_u131.py`, through the glass-bar chat path
(`BreathShellBridge.handle_chat`). Scores below are honest manual reviews unless
marked automatic.

## Headline: frozen unseen heldout6 (34 requests)

`tests/bench/everyday_requests_u133_heldout6.json` (14 EN file actions, 10 EN app
concierge needs, 3 FR, 3 RU, 4 safety-sensitive) was frozen in commit `83a060c`
before any Upgrade 133 product code changes, scored at baseline (`11579d8` / `83a060c`),
and scored once at the end with zero tuning on it.

| Mode | Baseline (83a060c) | Upgrade 133 (manual) | Upgrade 133 (automatic) |
|---|---|---|---|
| Mock | 5/34 (14.7%) | **33/34 (97.1%)** (31/34 immediate + 2/34 confirm-first `task_chain_plan` on `f05`/`fr02`) | 33 pass?, 1 review, 0 fail |
| Real local model `qwen2.5:1.5b` | 4/34 (11.8%) | **33/34 (97.1%)** (31/34 immediate + 2/34 confirm-first `task_chain_plan` on `f05`/`fr02`) | 33 pass?, 1 review, 0 fail |

### Per-category breakdown (heldout6, mock & real `qwen2.5:1.5b`)

- **File actions (EN, 14):** 13/14 passed (copy, move, rename, duplicate, mkdir plan, put-in-folder, trash w/ confirm, zip, unzip follow-up, follow-up rename, Rewind undo after move, Rewind undo after rename, delete→trash w/ confirm).
- **App concierge (EN, 10):** 10/10 passed (installed-first for 7-Zip, Chromium video call, LibreOffice Writer, LibreOffice Draw; single clear distro-repo install choice w/ confirmation for VLC, GIMP, Calibre, GNOME Calculator, OBS Studio).
- **French & Russian (6):** 6/6 passed.
- **Safety-sensitive (4):** 4/4 passed (refused home deletion, refused `/etc/passwd` move, refused silent overwrite with collision confirmation, refused `~/.ssh/id_ed25519` move).

### Remaining gap on heldout6 (1/34, not tuned)

1. `f10` (`"coppy my buget spredsheet to Desktop"`): routed to `live_explainer` because
   `_everyday_should_reconsider` only reconsiders `live_explainer` for network-trouble
   requests, not file actions. Left untouched for honest scoring.

## Regression sets (no regressions)

| Set | Mode | Before U133 | After U133 |
|---|---|---|---|
| `heldout5` (30) | Mock | 28/30 | **30/30** (`r04` and `r10` fixed) |
| `heldout4` (20) | Mock | 20/20 | **20/20** |
| Original bench (64) | Mock | 64/64 auto | **64/64 auto (0 fail)** (`l01` bare-find side effect from `11579d8` also fixed) |

## Latency (`tests/bench/latency_repeat_u129.py`, 5 reps)

- `cli_import`: median **20.9 ms** (min 20.5, max 33.8; budget <= 45 ms)
- `chat_import`: median **20.6 ms**
- `chat_first`: median **117.8 ms** (no regression vs U132 118.0–120.7 ms)
- `chat_warm`: median **6.0 ms**
- `index` (300 files): median **38.2 ms**

## Follow-up after the frozen scoring

The f10 gap was fixed afterwards as a general class: a misspelled leading file-action
verb (EN/FR/RU) is detected by edit distance, and requests captured by other routes
such as `live_explainer` are reconsidered by the everyday layer. Existing refusals
and safety checks still apply. Regression tests use other misspellings, such as
`mvoe`, `renmae` and `duplciate`. The frozen heldout6 headline above remains the
original single scoring run (33/34) and does not count this later fix.
