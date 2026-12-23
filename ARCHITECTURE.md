# SiOS architecture

SiOS is a Linux userland plus an agent layer. A custom kernel is out of
scope for the first versions. The user talks to SiOS. The traditional
desktop stays secondary and hidden by default.

## Layers

```
┌─────────────────────────────────────────────┐
│  Chat (CLI now, voice later)                │
├─────────────────────────────────────────────┤
│  Agent  →  tools + permissions              │
│     ↓                                       │
│  LLM backends: mock | Ollama | OpenAI-compat│
├─────────────────────────────────────────────┤
│  Hardware detection → adaptive profile      │
├─────────────────────────────────────────────┤
│  Improvement loop                           │
│  observe → propose → sandbox → measure      │
│  → apply or reject → log → rollback         │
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
sets concurrency, whether a local model is allowed, and which features
are on. First boot writes the result to `$SIOS_HOME/config.json`
(default `~/.sios`).

### Agent

`sios.agent` keeps a short chat history, asks the selected LLM backend
for a reply and optional tool calls, then runs tools through
`sios.tools`. Safe tools run immediately. Risky tools ask for
confirmation. Protected paths cannot be written.

Mock mode is a rule-based planner. It exists so the skeleton is usable
and testable with no model and no network.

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
5. **Apply or reject.** Apply only if tests pass and the score improves.
6. **Log** the result to `$SIOS_HOME/logs/improvements.jsonl`.

Before apply, SiOS snapshots the touched files. `sios rollback` restores
the last snapshot. Git HEAD is recorded when the tree is a checkout.

Only `src/sios/lab/` and `src/sios/skills/` are improvement targets.
The recovery core, CLI, agent, and improvement loop itself are not.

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
  logs/improvements.jsonl
  snapshots/<id>/...
  sandbox/          # reserved
```

## Extension points

These are designed in, not built yet:

- **Skills** (`src/sios/skills/`) — new capabilities land here after the
  improvement loop accepts them.
- **LLM backends** — add a class with `complete()` and register it in
  `select_backend()`.
- **Tools** — add a `ToolSpec` with a risk level.
- **Measurement** — swap `measure_workload()` for task-specific scores,
  latency, memory, or user ratings.
- **Representations** — if a later experiment shows that a different
  internal language or plan format improves measured outcomes, it can
  be proposed as a skill/lab change and accepted only through the same
  sandbox, measure, and rollback path.
- **Voice and desktop** — adaptive flags `enable_voice` and
  `enable_desktop` already exist; the interfaces do not.

## Design priorities

Reliability, rollback, and user control come before autonomy. The
system must always be able to boot (later) and talk to the user (now).
