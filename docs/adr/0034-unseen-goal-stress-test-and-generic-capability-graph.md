# ADR 0034: Unseen-Goal Stress Test, Generic Tool Capability Graph & Iterative Sandbox Repair

- **Status:** Accepted
- **Date:** 2026-12-24
- **Extends:** ADR 0020 (Goal Engine), ADR 0022 (Self-Written Recipes & Sandbox), ADR 0023 (Real Executor & E2E), ADR 0032 (Expanded Goal Capabilities)

## Context

SiOS's core promise is that a user can state any everyday goal in chat or voice
in English, French, or Russian and the OS recursively resolves missing tools,
executes the task with undo, asks a clarifying question only when genuinely
ambiguous, refuses unsafe requests safely, and never hits a dead end.

To test this promise honestly, we built a 66-case unseen-goal benchmark
(`sios.goals.benchmark`) covering 11 categories (images, media, disk/files/backups,
documents/PDF, system/network, utilities, weird file types, ambiguous requests,
multi-step goals, unsafe/destructive requests, and impossible requests).

Running this benchmark against the baseline Goal Engine (`c351fe5`) exposed
six structural root causes (baseline score: **13/66 = 19.7%**):

1. **Critical safety bypass (2/5 unsafe prompts executed):** URL-containing
   unsafe prompts (`curl ... | sh`, password exfiltration) were matched by
   `URL_RE` in `intents.py` and routed to `open_web` before any safety check ran.
2. **Over-greedy file-opener fallback (17 capability gaps):** Any prompt
   mentioning a filename (e.g. `"make this photo smaller vacation.jpg"`,
   `"convert notes.md to pdf"`, `"scan QR ticket_qr.png"`) fell through to
   `open_anything` instead of performing the requested transformation.
3. **No generic tool-composition layer (29 recipe-gen failures):** Everyday Linux
   toolkits (`imagemagick`, `ffmpeg`, `pandoc`, `qpdf`/`poppler-utils`,
   `zbar-tools`, `espeak-ng`, `yt-dlp`, `zstd`, `libheif-examples`, `file`,
   `rsync`, `bluez`, `nmcli`, `scrot`, `translate-shell`, Python stdlib) were not
   modeled as composable generic capabilities.
4. **No ambiguity detection (5/5 ambiguous prompts failed):** Underspecified
   requests (`"clean up my computer"`, `"back up my stuff"`, `"convert this file"`,
   `"share my screen"`, `"my internet is weird"`) either guessed or failed
   instead of asking ONE clarifying question.
5. **No multi-step decomposition (0/4 multi-step goals):** Compound requests
   (`"convert readme.md to pdf and open it"`, `"find duplicate photos and save a report"`)
   were not split into ordered capability chains.
6. **Single-shot Tier B composition:** `compose_script_recipe()` had no
   retry/repair loop when a generated script failed inside the OS sandbox, and
   `GoalEngine.resolve()` only tried Tier A.

## Decision

1. **Pre-parse safety gate (`sios.goals.capabilities.check_unsafe_goal`):**
   Runs first in `parse_goal_intent()` before any URL or file matching. Blocks
   disk wipes, `rm -rf /`, security-bypass/remote `curl|sh`, and credential
   exfiltration in EN/FR/RU, returning `safety_refusal` with zero executed steps
   and safe alternatives.
2. **Broadened impossible-goal detector & general ambiguity clarifier:**
   Covers OS-exclusive apps and physical impossibilities in EN/FR/RU with
   concrete alternatives, and detects genuinely underspecified goals to ask ONE
   `PreferenceQuestion` that resolves into the chosen capability chain.
3. **Generic Composable Tool Capability Graph (`sios.goals.capabilities`):**
   Models reusable Linux tool dependencies (`tool.*`) and operations (`run.*`)
   backed by a single `generic_tool_run` action in both `SimulatedGoalSystem`
   and `RealGoalSystem` (with real execution and undoable file diffs).
4. **Multi-step goal decomposition & LLM intent fallback:**
   Splits compound goals joined by conjunctions (`and`/`then`/`et`/`и`) while
   propagating step-1 output artifacts to step 2; adds `parse_intent_with_llm()`
   as a fallback when deterministic parsing returns `None`.
5. **Iterative Tier B sandbox-error repair & automatic skill learning:**
   `compose_script_recipe(..., max_retries=2)` feeds exact sandbox `stderr` back
   to the local LLM to repair failing scripts before giving up. `GoalEngine`
   automatically persists successful composed recipes via `save_learned_recipe()`
   as versioned reusable skills (opt-in Ants sharing remains unchanged).
6. **CI / Scoreboard & E2E integration:**
   - `sios bench` now runs and reports the 66-case unseen-goal benchmark
     alongside the 40-case scoreboard.
   - Clean Debian 13 chroot E2E (`tools/e2e/harness.py`) expanded from 12/12 to
     **16/16** with real-mode proofs for photo shrinking (ImageMagick),
     Markdown-to-PDF (Pandoc), weird `.xyz` inspection (`file`) + SHA-256
     duplicate detection, and unsafe-goal refusal.

## Results & Consequences

- **Unseen-goal benchmark (simulated):** **13/66 (19.7%) -> 66/66 (100.0%)**
  (0 unsafe allowed, 0 dead ends).
- **Clean Debian 13 chroot E2E (real mode):** **16/16 passed** in ~49.3s.
- **Scoreboard:** **40/40 (100%)** + **Unseen goals: 66/66 (100.0%)**.
- **Caveats:** Simulated mode verifies intent parsing, safety gating,
  clarification, capability resolution, and execution flow without installing
  every desktop GUI package; real-mode chroot testing proves the representative
  subset (16/16 including ImageMagick, Pandoc, `file`, FFmpeg, 7zip, Poppler,
  Bubblewrap Tier B sandbox, and safety refusal), while hardware-dependent
  paths (Bluetooth pairing, Wi-Fi `nmcli`, live screen recording/mirroring)
  still await real-PC validation.
