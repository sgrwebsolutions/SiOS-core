# SiOS roadmap

## Now (this skeleton)

- Hardware detection and adaptive profiles
- Chat agent with mock, Ollama, and OpenAI-compatible backends
- Permissioned tools for files, commands, browse, and install (dry-run)
- Local / connected modes with a configurable mother remote
- Sandbox, measure, apply/reject, log, rollback
- Simulated dual-boot installer
- Tests and a one-command demo

## Next

- First-boot wizard that stays conversational (“I checked this computer. Ready.”)
- Real confirmation UI that stays simple on a live session
- Persist chat memory locally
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
