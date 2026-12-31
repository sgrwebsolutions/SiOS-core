# SiOS

SiOS is a chat-first operating system layer. You talk to it. It looks at the
machine, adapts itself, and can improve its own code when you allow that.

You should almost never need to think about technical details.

**Wondering about safety and privacy?** Read [Is SiOS safe?](docs/IS_IT_SAFE.md), a two-minute explanation of self-improvement and the optional sharing network.

**Current public beta:** [SiOS 0.2.3 beta](https://github.com/sgrwebsolutions/SiOS-core/releases/tag/v0.2.3-beta). Download the USB maker for Windows, Intel Mac or Linux there. It downloads and checks the image for you. See [how to test](docs/TESTING.md).

## Try SiOS as an App on Existing Linux PCs

Want to try SiOS and Undo-for-Everything on your current Linux PC without wiping a disk or using `sudo`?

```bash
./scripts/install_linux_app.sh      # installs ~/.local/bin/sios-app and ~/.local/share/applications/sios.desktop
sios-app                            # launches the local SiOS web shell with authenticated session bootstrap
./scripts/uninstall_linux_app.sh    # cleanly removes both files
```

Use `--dry-run` or `--prefix DIR` to preview or install into a custom user directory.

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

`sios bench` also reports the 66-goal unseen stress test (ADR 0034). For an
honest generalisation check there is a frozen held-out benchmark of 120
independent goals, 84 for tuning and 36 sealed (ADR 0035):

```bash
PYTHONPATH=src python3 -m sios bench --heldout --split tuning --llm sim
PYTHONPATH=src python3 -m sios bench --heldout --split tuning --llm real --model qwen2.5:3b
```

The sealed split is meant to be run once for a final report, never tuned on.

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

## Ants — collective learning network (optional)

Ants lets SiOS computers learn from each other like an ant colony (tested
recipes and fixes reinforce each other through proof of verification). It is
**off by default**, never shares your files or chats, and lets you audit
everything your computer ever published.

```bash
PYTHONPATH=src python3 -m sios ants intro                  # explanation & consent screen
PYTHONPATH=src python3 -m sios ants level full|receive|off # switch level in one command
PYTHONPATH=src python3 -m sios ants shared                 # "What I shared" privacy screen
PYTHONPATH=src python3 -m sios ants audit                  # independent privacy self-check
PYTHONPATH=src python3 -m sios ants impact                 # honey points, rank, Genesis Ant
PYTHONPATH=src python3 -m sios ants simulate               # multi-mirror swarm simulation
```

See [docs/ANTS.md](docs/ANTS.md). (`sios hive ...` remains an alias.)

## No-lag mode

SiOS keeps part of your machine free so the AI never causes glitches:

```bash
PYTHONPATH=src python3 -m sios comfort                     # plain-words status
PYTHONPATH=src python3 -m sios comfort quiet|balanced|turbo
```

See [docs/NO_LAG.md](docs/NO_LAG.md).

## Bootable USB installer

SiOS builds a hybrid BIOS + UEFI Secure Boot live/install ISO (~792 MB, under
GitHub's 2 GB release cap) with a bundled tiny offline AI (`qwen2.5:0.5b`),
smart "alongside" repartitioning (BitLocker, Fast Startup, and low-space
safety checks; only-shrink-never-delete; 2-entry boot menu `SiOS` /
`Your old OS`; Btrfs snapshot rollback), and a cross-platform **SiOS USB Maker**
app (`tools/usb-maker/`) for Windows, macOS, and Linux.

```bash
sudo ./scripts/build_iso.sh                    # build hybrid SiOS ISO (< 2 GB)
cd tools/usb-maker && ./build.sh               # cross-compile USB Maker binaries
PYTHONPATH=src python3 -m sios install --interactive
PYTHONPATH=src python3 -m sios model fetch     # first-boot pinned Hugging Face model
```

See [docs/INSTALLER.md](docs/INSTALLER.md) and [ADR 0015](docs/adr/0015-bootable-usb-installer-and-maker.md).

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
| `sios comfort [quiet|balanced|turbo]` | No-lag mode: comfort budget status and setting |
| `sios ants ...` | Ants network: opt-in sharing & verification of improvements (`sios hive` alias) |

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

## What is simulated vs. real

We keep an explicit boundary between what has been verified on real runtimes and what is only simulated or unit-tested:

- **Verified on real runtimes:**
  - **Fresh ISO install & desktop boot in QEMU/KVM:** real Debian-based ISO built, installed to a virtual disk, booted into `labwc` + GTK4 Breath shell, with real QEMU `sendkey meta_l-spc` raising the floating Ask SiOS overlay over another Wayland app (`foot`) and `Esc` returning focus.
  - **Clean Debian 13 chroot E2E (`tools/e2e/run.sh`):** 38 of 41 scenarios execute real filesystem, sandbox (`bwrap`), and CLI operations inside a fresh chroot (3 scenarios use dry-run/simulate for external game stores or GUI apps).
  - **Local LLM planner benches (`tests/bench/dev_followups_bench.py`):** run against real local Ollama models (`qwen2.5:1.5b`, `qwen2.5:3b`) including blind slang/typo sets (`dev3_blind.json`, ADR 0171).
  - **Headless Chrome UI tests:** real Chromium rendering and DOM/CSP/XSS checks against the live local web shell.
- **Simulated or mocked in tests:**
  - **Unit test suite (`scripts/test.sh`):** runs with `SIOS_LLM=mock` by default; 6 voice test files stub STT/wake spotters, 23 test files pass synthetic `HardwareProfile` specs, and 13 test files use `simulate=True`/`dry_run=True`.
  - **In-VM voice/wake probes (`qemu_iso_proof.py`):** QEMU has no physical microphone, so the installed-VM wake probe feeds a synthetic audio stream to verify packaging and wiring, not real acoustics.
- **Not yet verified (requires real hardware or outside testers):**
  - Bare-metal USB booting (UEFI/Secure Boot/CSM), live dual-boot resizing of real Windows/Linux partitions, real NVIDIA/AMD/Intel GPU and Wi-Fi/Bluetooth drivers, and weak-PC thermal/RAM behavior under local AI load.
  - **Real-Hardware Field Kit (`sios field-report`, ADR 0173):** now built into the live USB, Welcome UI, and chat (`"check this PC"`) to collect read-only, privacy-scrubbed evidence on firmware, GPU/Wayland, Wi-Fi/Bluetooth, audio/mic, battery/suspend, disks/dual-boot, input/display, and kernel missing-firmware logs. Its results on real bare-metal PCs are what will settle these claims.
  - Real microphone acoustics and wake-word false-accept/false-reject rates in noisy rooms.
  - Multi-machine Ants P2P / Borrow Power over the public internet and independent external security audits.

See [docs/audit/self-audit-u96.md](docs/audit/self-audit-u96.md) for the full evidence-based self-audit.

## Docs

- [ARCHITECTURE.md](ARCHITECTURE.md) — how the pieces fit
- [docs/MODELS.md](docs/MODELS.md) — local models and offline import
- [docs/TESTING.md](docs/TESTING.md) — how to test the SiOS 0.2.3 beta (USB, install, field report)
- [docs/INSTALLER.md](docs/INSTALLER.md) — USB installer concept and ISO path
- [docs/OPEN_ANYTHING.md](docs/OPEN_ANYTHING.md) — open anything
- [docs/NO_LAG.md](docs/NO_LAG.md) — no-lag comfort-budget resource scheduler
- [docs/ANTS.md](docs/ANTS.md) — Ants: collective learning with proof of verification
- [docs/adr/](docs/adr/) — decisions
- [ROADMAP.md](ROADMAP.md) — what comes next

## Stage 5 — Breath evolved UI, Offline Voice & "Need a hand?" Helper

- **Breath evolved shell (`sios ui`, ADR 0016):** fullscreen daylight frosted-glass Wayland shell (`labwc` + GTK4 + Cairo) with a wide rounded coral→periwinkle pebble light form (breathes when idle, shimmers when listening, fills from the bottom with a clear fill line while working, blooms when ready), main bar ("What do you want to do today?"), hidden desktop, and Manual Mode with original SiOS SVG folder and file icons.
- **Crash-safe session (`sios-session`):** first boot lands in Breath evolved; auto-restarts on crash and falls back to plain TTY `sios chat` after 3 crashes in 60 s so the user can always talk to SiOS.
- **Offline voice (`sios voice`, ADR 0017):** Supertonic 3 primary TTS — Male default (`M5` @ 0.95) and Female (`2×F3 + 1×F5` @ 0.88) fetched post-install with pinned SHA-256 hashes (`sios model fetch-voice`); clean-licensed Piper fallback (`en_US-joe-medium` CC0, `en_US-kristin-medium` Public Domain) bundled in the ISO for instant offline speech and weak PCs. Push-to-talk offline STT (`faster-whisper` `tiny.en`/`base.en`, Vosk fallback); wake word optional and off by default.
- **"Need a hand?" helper (`sios helper`, ADR 0018):** 100% local struggle detector (failed app/.exe launches, error dialogs, repeated failed commands, 3× repeated actions, settings wandering) with fullscreen/game/call suppression, cooldown, exponential back-off on "No thanks", per-task mute, global off switch, explicit intent + plan confirmation, and undo-backed execution.
