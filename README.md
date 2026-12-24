# SiOS

SiOS is a chat-first operating system layer. You talk to it. It looks at the
machine, adapts itself, and can improve its own code when you allow that.

You should almost never need to think about technical details.

## Quick start

You need Python 3.10 or newer.

```bash
cd sios
./scripts/test.sh     # run the tests
./scripts/demo.sh     # hardware, chat, one safe improvement, rollback
PYTHONPATH=src python3 -m sios chat
```

Just type what you want. SiOS picks the best available brain by itself:
a local AI model (Ollama) if one is installed, otherwise an online API if a
key is set, otherwise a simple built-in helper that needs no model.

To install the `sios` command: `python3 -m pip install -e .`

### Optional: a local AI model

```bash
curl -fsSL https://ollama.com/install.sh | sh
ollama pull qwen2.5:3b      # typical PCs
ollama pull qwen2.5:1.5b    # modest PCs
PYTHONPATH=src python3 -m sios model   # shows what SiOS picked
```

SiOS starts Ollama's models through the local Ollama server
(`ollama serve`). If the Ollama registry is blocked on your network, import
the GGUF files from Hugging Face instead (see
[docs/MODELS.md](docs/MODELS.md)).

## What you can say

- "How much RAM do I have?" / "What's taking up my disk space?"
- "Find the file tax-report" / "Read the file Downloads/notes.txt"
- "Organize my Downloads by type" / "Move Downloads/notes.txt to Documents/"
- "Delete file Downloads/song.mp3"
- "Install VLC" / "Uninstall htop" / "Search for software gimp"
- "Search the web for debian linux" / "Open https://example.com"
- "Remember that my name is Alex" / "What is my name?"
- "undo" — undoes the last change SiOS made
- "What mode are you in?" / "Improve yourself" / "Rollback"

Deleting moves files to the SiOS trash, so "undo" brings them back.
SiOS asks before deleting, installing, removing software, writing files, or
running commands, and refuses commands that could damage the computer.

## Scoreboard

```bash
PYTHONPATH=src python3 -m sios bench                 # 23 everyday tasks, no model needed
PYTHONPATH=src python3 -m sios bench --backend ollama --verbose
```

Every task runs in a throwaway sandbox (fake home folder, simulated
software installs) and is checked automatically. A self-improvement is only
kept if the scoreboard does not go down.

Turn a real request into a new scoreboard task:

```bash
PYTHONPATH=src python3 -m sios bench --add "How much RAM do I have?" --expect-reply "GB"
PYTHONPATH=src python3 -m sios bench --add-failed    # adds tasks that failed in chat
```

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
`sgrwebsolutions`. SiOS does not hard-code that remote.

## Open anything

Say "open this", "run setup.exe" or "I need Photoshop". SiOS finds the best
way by itself: a Linux app, a Linux alternative, or Windows compatibility
(Wine). See [docs/OPEN_ANYTHING.md](docs/OPEN_ANYTHING.md).

```bash
PYTHONPATH=src python3 -m sios open Downloads/setup.exe --explain
```

## The Hive (optional)

The Hive lets SiOS computers share small, tested improvements with each
other. It is off by default and never shares your files or chats.

```bash
PYTHONPATH=src python3 -m sios hive status
PYTHONPATH=src python3 -m sios hive join --yes   # opt in (connected mode)
PYTHONPATH=src python3 -m sios hive preview     # see exactly what would be shared
PYTHONPATH=src python3 -m sios hive leave       # opt out
./scripts/hive_sim.sh                           # local swarm simulation
```

See [docs/HIVE.md](docs/HIVE.md).

## Useful commands

| Command | What it does |
| --- | --- |
| `sios chat` | Talk to SiOS (picks the model automatically) |
| `sios chat --mock` | Talk to SiOS without a model |
| `sios undo` | Undo the last change SiOS made |
| `sios changes` | List recent changes |
| `sios memory` | Show what SiOS remembers about you |
| `sios history` | Show past tasks |
| `sios model` | Show which model SiOS picked for this machine |
| `sios bench` | Run the scoreboard and print a score |
| `sios hardware` | Show the machine and chosen profile |
| `sios first-boot` | Detect hardware and write the adaptive config |
| `sios mode local` / `sios mode connected` | Switch improvement mode |
| `sios improve` | Run one safe improvement cycle |
| `sios rollback` | Restore the previous SiOS version |
| `sios recover` | Minimal recovery path |
| `sios installer --choice dual-boot` | Print an install plan; change no disks |
| `sios demo` | Run the end-to-end demo |
| `sios open <file-or-app>` | Open a file, run a program, or get an app |
| `sios hive ...` | The Hive: opt-in sharing of tested improvements |

## Language models

SiOS picks a backend automatically:

1. A local Ollama model, if Ollama is running and the machine is strong
   enough. The hardware tier picks the size: modest PCs prefer
   `qwen2.5:1.5b`, typical PCs `qwen2.5:3b`, strong PCs `qwen2.5:7b` if
   installed. If the preferred model is missing, SiOS uses the best
   installed one.
2. An OpenAI-compatible API, if `SIOS_LLM_API_KEY` is set
3. The built-in helper (mock mode), so everything still works with no model

Force a backend with `--mock`, `SIOS_LLM=mock|ollama|openai`, or pick a
model with `SIOS_LLM_MODEL`.

## Safety

Self-changes are tested in a sandbox first. SiOS keeps the change only if
tests pass, the scoreboard does not regress, and a measured score improves.
Every applied change has a snapshot. `sios rollback` restores it. Every
change SiOS makes to your files, settings, or software is journaled, and
`sios undo` reverses it where possible. The recovery core is not an
improvement target.

## Docs

- [ARCHITECTURE.md](ARCHITECTURE.md) — how the pieces fit
- [docs/MODELS.md](docs/MODELS.md) — local models and offline import
- [docs/INSTALLER.md](docs/INSTALLER.md) — USB installer concept and ISO path
- [docs/OPEN_ANYTHING.md](docs/OPEN_ANYTHING.md) — open anything
- [docs/HIVE.md](docs/HIVE.md) — the Hive: sharing tested improvements safely
- [docs/adr/](docs/adr/) — decisions
- [ROADMAP.md](ROADMAP.md) — what comes next
