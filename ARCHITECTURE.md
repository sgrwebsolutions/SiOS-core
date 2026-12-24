# SiOS architecture

SiOS is a Linux userland plus an agent layer. A custom kernel is out of
scope for the first versions. The user talks to SiOS. The traditional
desktop stays secondary and hidden by default.

## Layers

```
┌─────────────────────────────────────────────┐
│  Chat (CLI now, voice later)                │
├─────────────────────────────────────────────┤
│  Agent  →  tools + permissions + journal    │
│     ↓                                       │
│  Memory: facts, preferences, task history   │
├─────────────────────────────────────────────┤
│  LLM backends: Ollama (native tools) |      │
│  OpenAI-compatible | mock                   │
├─────────────────────────────────────────────┤
│  Hardware detection → adaptive profile      │
│  → model choice                             │
├─────────────────────────────────────────────┤
│  Scoreboard (bench): sandboxed user tasks   │
├─────────────────────────────────────────────┤
│  Improvement loop                           │
│  observe → propose → sandbox → measure      │
│  → scoreboard gate → apply or reject → log  │
│  → rollback                                 │
├─────────────────────────────────────────────┤
│  Protected core / recovery                  │
├─────────────────────────────────────────────┤
│  Linux base (today: any Linux host)         │
└─────────────────────────────────────────────┘
```

## Runtime pieces

### Hardware and adaptive config

`sios.hardware` reads CPU, RAM, GPU, storage, and battery. It classifies
the machine into `nano`, `lite`, `standard`, or `performance`. That tier
sets concurrency, whether a local model is allowed, the local model size
(`tiny`, `small`, `medium`), and which features are on. First boot writes
the result to `$SIOS_HOME/config.json` (default `~/.sios`).

### Language model backends

`sios.llm` selects a backend:

1. `OllamaLLM` — local model through Ollama's native `/api/chat` tool
   calling. The tier's model size maps to preferred models
   (`MODEL_PREFERENCES`); the first installed one wins, otherwise any
   installed model. If Ollama stops answering mid-chat, the call falls back
   to the built-in helper.
2. `OpenAICompatLLM` — any OpenAI-compatible API, if a key is set.
3. `MockLLM` — deterministic rule-based planner, no model needed.

`nano` machines keep local models off.

### Agent

`sios.agent` keeps a short chat history, adds a memory block (saved facts,
preferences, recent requests), and lets the model call tools for up to six
steps per message. Tool results go back to the model, which then answers in
one or two plain sentences. Repeated identical calls stop the loop.

Safe tools run immediately. Risky tools (delete, install, remove, write
file, run command) ask first. Protected paths cannot be changed: boot and
system folders, `/etc`, the recovery core, and the undo trash.

The word "undo" (and a few variants) is handled directly by the agent, so
undo always works whatever model is behind the chat.

Mock mode is a rule-based planner. It exists so SiOS is usable and testable
with no model and no network, and it is the default backend for the
scoreboard gate.

### Toolkit and journal

`sios.toolkit` holds the everyday tools:

- Files: list, find, read, info, write, make folder, move, copy, delete
  (to trash), organize a folder by type, disk usage.
- Software: search (apt-cache), install, remove, list installed. Real apt
  is used; the scoreboard sets `SIOS_PACKAGES=simulate`.
- System: memory, CPU, storage, battery, uptime, settings.
- Web: fetch a page, web search (DuckDuckGo).
- Memory: remember, recall, forget.
- Undo and recent changes.

`sios.journal` records every state-changing action in
`$SIOS_HOME/journal.jsonl` with the information needed to reverse it.
Deleted or overwritten files are kept in `$SIOS_HOME/trash/<id>/`.
`sios undo` reverses the latest undoable action: file deletes, moves,
organizing, writes, folder creation, settings, mode switches, installs and
removals.

### Memory

`sios.memory` stores facts and preferences in `$SIOS_HOME/memory.json` and
past tasks in `$SIOS_HOME/history.jsonl`. Memory stays on the machine. A
short summary is added to the model's context on every turn. Tasks whose
reply shows the agent could not help are marked failed and can be turned
into scoreboard cases.

### Scoreboard

`sios.bench` defines about 23 realistic user tasks: RAM, disk space,
finding and reading files, organizing Downloads, deleting and undoing,
installing and removing software (simulated), declining an install,
memory, dangerous commands, and more. Each case runs in a subprocess with
a throwaway home folder and SiOS state, and is checked automatically by
looking at the resulting files, installed software, or the reply. Timing is
recorded. `sios bench` prints pass/fail per task and a score.

User-added cases live in `$SIOS_HOME/bench/extra_cases.json`
(`sios bench --add`, `sios bench --add-failed`).

### Improvement modes

- **Local:** improve only for a task or when the user asks. No automatic
  external updates.
- **Connected:** may fetch from a configurable mother git remote. Fetch
  never auto-applies. Contribute-back stays off until the user allows it.

The mother remote is a config value (`mother_remote`), not a hard-coded
URL. The long-term home is expected to be a GitHub repository under
`sgrwebsolutions`.

### Safe self-modification

`sios.improve` runs one cycle:

1. **Observe** the current score of a measurable workload.
2. **Propose** a change (the demo proposes a lab patch).
3. **Test in isolation** by copying the tree to a sandbox and running
   the invariant tests.
4. **Measure** the candidate score in the sandbox.
5. **Scoreboard gate:** run the scoreboard on the live tree and on the
   sandbox. Reject if the score goes down.
6. **Apply or reject.** Apply only if tests pass, the scoreboard does not
   regress, and the workload or scoreboard score improves.
7. **Log** the result, including both scoreboard reports, to
   `$SIOS_HOME/logs/improvements.jsonl`.

Before apply, SiOS snapshots the touched files. `sios rollback` restores
the last snapshot. Git HEAD is recorded when the tree is a checkout.

Only `src/sios/lab/` and `src/sios/skills/` are improvement targets.
The recovery core, CLI, agent, and improvement loop itself are not.

### Open anything

`sios.opener` detects what the user wants to open and walks a ladder of
strategies (recipe, installed app, native package, Linux equivalent, Wine
in a sandbox, alternative), verifies the result, and saves recipes. See
[docs/OPEN_ANYTHING.md](docs/OPEN_ANYTHING.md).

### The Hive (opt-in)

`sios.hive` lets installs share tested improvements. It is off by default
and paused in local mode. Packets are signed, scrubbed locally, limited to
`lab/` and `skills/`, stored in an append-only hash-chained log, and
re-tested in a sandbox against the local scoreboard before a bee publishes
a verdict. An improvement is sealed only after bees on weak, mid and strong
hardware confirm it; a sealed cell is re-tested again before use and
journaled so `undo` reverts it. See [docs/HIVE.md](docs/HIVE.md).

Hive state lives in `$SIOS_HOME/hive/` (settings, identity key, sharing
log, applied list).

### Protected core

`sios.core` and a small set of runtime modules are the recovery path.
`sios recover` rolls back and checks that chat can still import. The
agent cannot write boot files, account databases, or snapshots.

### Installer

The installer is a planner today. It reads `lsblk` (and `os-prober` when
present), asks one question, and prints a dual-boot or replace plan.
Dry-run is the default. Real disk writes are refused in this skeleton.
See [docs/INSTALLER.md](docs/INSTALLER.md).

## State layout

```
$SIOS_HOME/
  config.json
  memory.json           # facts and preferences
  history.jsonl         # past tasks
  journal.jsonl         # undo journal
  trash/<entry-id>/     # deleted or overwritten files
  packages-sim.json     # simulated software (scoreboard only)
  bench/extra_cases.json, bench/last.json
  logs/improvements.jsonl
  snapshots/<id>/...
  sandbox/              # reserved
```

## Extension points

- **Skills** (`src/sios/skills/`) — new capabilities land here after the
  improvement loop accepts them.
- **LLM backends** — add a class with `complete()` and register it in
  `select_backend()`. Set `supports_native_tools = True` if the backend
  uses native tool calling.
- **Tools** — add a `ToolSpec` with a risk level and parameter schema, and
  journal any state change with undo information.
- **Scoreboard** — add cases in `BUILTIN_CASES` or from real failed tasks.
- **Representations** — if a later experiment shows that a different
  internal language or plan format improves measured outcomes, it can
  be proposed as a skill/lab change and accepted only through the same
  sandbox, measure, scoreboard, and rollback path.
- **Voice and desktop** — adaptive flags `enable_voice` and
  `enable_desktop` already exist; the interfaces do not.

## Design priorities

Reliability, rollback, and user control come before autonomy. The
system must always be able to boot (later) and talk to the user (now).
People do not read, do not configure, get scared by errors, and want undo:
safe defaults, one-line plain answers, confirmations only for genuinely
risky actions, and undo always available.
