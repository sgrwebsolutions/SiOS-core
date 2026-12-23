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

## Next (milestone 2 ideas)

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
