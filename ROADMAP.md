# SiOS roadmap

## Done (skeleton)

- Hardware detection and adaptive profiles
- Chat agent with mock, Ollama, and OpenAI-compatible backends
- Permissioned tools for files, commands, browse, and install (dry-run)
- Local / connected modes with a configurable mother remote
- Sandbox, measure, apply/reject, log, rollback
- Simulated dual-boot installer
- Tests and a one-command demo

## Done (milestone 1: useful agent + scoreboard)

- Ollama backend with native tool calling; hardware tier picks the model;
  mock and API fallbacks
- Everyday toolkit: find, read, move, copy, delete to trash, organize by
  type, disk usage, apt search/install/remove, system info, settings,
  web fetch and search
- Undo journal and trash: `sios undo`, "undo" in chat
- Persistent memory: facts, preferences, task history
- Scoreboard of 23 sandboxed everyday tasks with automatic checks
- Scoreboard gate in the improvement loop; failed tasks can become cases
- 63 tests

## Done (milestone 2: the Hive v0)

- Opt-in Hive, off by default: `sios hive status|join|leave|preview|share|pull|verify|log`
- Signed (Ed25519), content-addressed improvement packets limited to lab/ and skills/
- Local scrubber, preview of exactly what would be shared, sharing log, delete-my-contributions request
- Append-only hash-chained Merkle log in a folder (works as a git mirror), with tamper detection
- Sandbox re-test of received packets against the local scoreboard; sealed cells applied only if better here, undoable
- Proof-of-verification quorum across weak, mid and strong hardware; reputation and rate limits
- Structured bulletin board (small talk without commands)
- Local swarm simulation `sios hive simulate` / `scripts/hive_sim.sh`; 96 tests
- See [docs/HIVE.md](docs/HIVE.md) and [ADR 0012](docs/adr/0012-hive-proof-of-verification.md)

## Next milestone: comfort budget and resource scheduler (core principle)

**Core principle:** the system must never lag because of the AI, on any PC.

- The local AI uses every resource available: CPU, GPU or integrated GPU,
  NPU, and the SSD (memory-mapped or streamed weights) when RAM is short.
- A resource scheduler applies a **comfort budget**: it always reserves
  headroom for the user, drops AI work to low priority while the user is
  active, and is thermal- and battery-aware.
- On strong hardware it scales up automatically: bigger models,
  parallelism, speculative decoding.
- The scoreboard also measures speed and responsiveness (time to first
  reply, task time, slowdown while the user is active), so SiOS can tune
  these settings per machine through the safe improvement loop.

See [ADR 0011](docs/adr/0011-comfort-budget-resource-scheduler.md).

## After that: Hive v1 (real network transport)

- Pull packets from git/HTTPS mirrors (several mirrors, no single owner), later peer-to-peer
- Compare signed log heads across mirrors to detect split views; witness cosigning
- Stronger Sybil resistance (identity cost or attestation) and real maintainer keys for k-of-n core releases
- Share skill and prompt improvements found by the real model, not only lab changes

## Later milestone ideas


- Run the scoreboard with the real model as a second gate signal, and let
  SiOS propose skill changes from failed scoreboard tasks
- Widen the improvement allowlist to prompts and tool descriptions
  (skills), which are cheap and safe to evolve
- Streaming replies so the chat feels instant on CPU
- Smaller tool catalog per request (pick relevant tools) to cut prompt
  time on weak PCs
- Conversational first boot: "I checked this computer. Ready."
- Friendlier confirmations (yes/no in chat, remembered choices)
- Persist chat sessions across restarts
- Package SiOS as a systemd user service that starts the chat on login
- Container sandbox option in addition to the directory copy
- Apply connected-mode updates only through the same improvement loop

## Installer

- Debian live-build (or similar) ISO
- USB writer instructions for Windows, macOS, and Linux
- Real partitioning behind explicit real-mode flags
- GRUB menu with only `SiOS` and `Your old OS`

## Later

- Voice in and out on machines that can afford it
- Hidden desktop for apps that still need windows
- Richer skills: settings, apps, browsing, software install
- Optional contribute-back as a reviewable pull request
- Stronger measurement: user success, latency, memory, crash rate
- Experiments with better internal representations, accepted only when
  measurement shows a real gain

## Not yet

- Custom kernel
- Unattended self-modification of the recovery core
- Automatic contribute-back
- Silent disk writes
