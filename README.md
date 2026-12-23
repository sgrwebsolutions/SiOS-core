# SiOS

SiOS is a chat-first operating system layer. You talk to it. It looks at the
machine, adapts itself, and can improve its own code when you allow that.

You should almost never need to think about technical details.

## Quick start

You need Python 3.10 or newer. Nothing else is required for the skeleton.

```bash
git clone https://origin.cursor.com/git/cherniuksasha/tmp-31289524bea6f69c.git sios
cd sios
./scripts/test.sh
./scripts/demo.sh
```

The demo detects this machine, chats in mock mode (no AI model needed),
runs one safe self-improvement, then rolls it back.

Talk to SiOS:

```bash
PYTHONPATH=src python3 -m sios chat --mock
```

Or install the command:

```bash
python3 -m pip install -e .
sios chat --mock
```

## What you can say

- `Hello`
- `What hardware am I running on?`
- `List files`
- `What mode are you in?`
- `Switch to connected mode`
- `Improve yourself`
- `Rollback`

Risky actions ask first.

## Improvement modes

SiOS starts in **local** mode. It improves itself only when a task needs it
or when you ask. It does not pull automatic updates.

**Connected** mode can look at a mother git repository. The remote is
configurable:

```bash
PYTHONPATH=src python3 -m sios mode connected
PYTHONPATH=src python3 -m sios remote https://github.com/<owner>/sios.git
PYTHONPATH=src python3 -m sios update
```

Contributing back stays off until you allow it:

```bash
PYTHONPATH=src python3 -m sios contribute --allow
```

The intended long-term mother repository is under the GitHub account
`sgrwebsolutions`. This skeleton does not hard-code that remote.

## Useful commands

| Command | What it does |
| --- | --- |
| `sios chat --mock` | Talk to SiOS without a model |
| `sios hardware` | Show the machine and chosen profile |
| `sios first-boot` | Detect hardware and write the adaptive config |
| `sios mode local` / `sios mode connected` | Switch improvement mode |
| `sios improve` | Run one safe improvement cycle |
| `sios rollback` | Restore the previous version |
| `sios recover` | Minimal recovery path |
| `sios installer --choice dual-boot` | Print an install plan; change no disks |
| `sios demo` | Run the end-to-end demo |

## Language models

SiOS picks a backend automatically:

1. A local Ollama server, if the machine is strong enough and Ollama is running
2. An OpenAI-compatible API, if `SIOS_LLM_API_KEY` is set
3. Mock mode, so everything still works with no model

Force mock mode with `--mock` or `SIOS_LLM=mock`.

## Safety

Self-changes are tested in a sandbox first. SiOS keeps the change only if
tests pass and a measured score improves. Every applied change has a
snapshot. `sios rollback` restores it. The recovery core is not an
improvement target.

## Docs

- [ARCHITECTURE.md](ARCHITECTURE.md) — how the pieces fit
- [docs/INSTALLER.md](docs/INSTALLER.md) — USB installer concept and ISO path
- [docs/adr/](docs/adr/) — decisions
- [ROADMAP.md](ROADMAP.md) — what comes next
