# Architecture decisions

| ADR | Title |
| --- | --- |
| [0001](0001-linux-userland-python.md) | Linux userland and Python agent |
| [0002](0002-hardware-tiers.md) | Hardware tiers drive adaptation |
| [0003](0003-pluggable-llm-mock-fallback.md) | Pluggable LLM with a mock fallback |
| [0004](0004-user-controlled-improvement-modes.md) | User-controlled local and connected modes |
| [0005](0005-sandbox-measure-rollback.md) | Sandbox, measure, and rollback |
| [0006](0006-installer-dry-run-first.md) | Installer is dry-run first |
| [0007](0007-chat-first-protected-core.md) | Chat first, with a protected recovery core |
| [0008](0008-journal-undo-trash.md) | Every change is journaled; undo is always available |
| [0009](0009-scoreboard-gate.md) | The scoreboard gates self-improvement |
| [0010](0010-hardware-tier-model-choice.md) | The hardware tier picks the local model |
| [0011](0011-comfort-budget-resource-scheduler.md) | Comfort budget and resource scheduler for the local AI |
| [0012](0012-hive-proof-of-verification.md) | The Hive: opt-in sharing of improvements with proof of verification |
| [0013](0013-open-anything.md) | Open anything |
| [0014](0014-ants-v1-integrated.md) | Ants v1 (formerly Hive v1): integrated collective learning network |
| [0015](0015-bootable-usb-installer-and-maker.md) | Bootable USB installer, smart partitioning, and SiOS USB Maker |
- [0016 — "Breath evolved" UI Stack (labwc + GTK4 + Cairo)](0016-breath-evolved-ui-stack.md)
- [0017 — Offline Voice Stack (Supertonic 3 + Piper Fallback + Push-to-Talk STT)](0017-offline-voice-stack.md)
- [0018 — "Need a hand?" Local Struggle Helper](0018-need-a-hand-helper.md)
- [0019 — Liquid-glass form renderer (GPU shader + pre-rendered fallback)](0019-liquid-glass-form-renderer.md)
- [0020 — General Goal Engine (Recursive Capability Resolution)](0020-goal-engine.md)
- [0021 — Model Scout & Evolving Local Brain](0021-model-scout.md)
- [0022 — Self-Written Recipes, Static Safety Checker & OS Sandbox](0022-self-written-recipes-sandbox.md)
- [0023 — Real Goal Engine Executor Backend & Clean Debian 13 End-to-End Proof](0023-real-goal-executor-and-e2e.md)
- [0024 — Any App From a Double-Click (XDG Handler, Per-App Wine, FUSE-Free AppImage, APK/JAR/DMG)](0024-any-app-double-click.md)
- [0025 — Hardware Autopilot (Debian Driver/Firmware Detection & Boot-Safe Rollback)](0025-hardware-autopilot.md)
- [0026 — Screen-Aware "Need a hand?" Helper (Wayland wlr-foreign-toplevel, X11, AT-SPI)](0026-screen-aware-helper.md)
- [0027 — Optional Old-OS File Import (Read-Only, Copy-Only, Resumable, Undoable)](0027-optional-old-os-file-import.md)
- [0028 — Ants v2: Real Serverless P2P Network & Verifiable Privacy Ledger](0028-ants-v2-serverless-p2p.md)
- [0029-real-self-improvement-loop.md](0029-real-self-improvement-loop.md) — Real end-to-end self-improvement loop (observe, propose, isolate, measure, watchdog apply/rollback, multilingual journal & opt-in Ants sharing)
| [0030](0030-local-voice-input.md) | Real local voice input: capture, opt-in wake word, hardware-fit EN/FR/RU STT, barge-in, and voice privacy |
| [0031](0031-ants-v3-noise-encryption-and-relays.md) | Ants v3: Noise_XX transport encryption, zero-knowledge circuit relays, volunteer seeds/DNS TXT & internal hive->ants rename |
| [0032](0032-expanded-goal-capabilities-and-e2e.md) | Expanded Goal Engine capabilities (.docx, video->mp4, .7z/.rar, PDF, impossible-goal alternatives) & 12-scenario clean-chroot E2E |
| [0033](0033-first-boot-experience-and-vm-proof.md) | Complete first-boot experience (NTFS/ext4 smart shrink, glass-form hardware scan, onboarding) & QEMU UEFI Secure Boot VM proof |
| [0034](0034-unseen-goal-stress-test-and-generic-capability-graph.md) | Unseen-goal stress test (66 goals EN/FR/RU), generic composable tool capability graph, pre-parse safety gate & Tier B sandbox repair |
| [0035](0035-held-out-goal-benchmark.md) | Held-out goal benchmark: 120 independent goals (84 tuning + 36 sealed), frozen by SHA-256, sim & real-LLM results |
| [0037](0037-manual-mode-shell-and-helper-polish.md) | Complete Breath evolved Manual Mode shell & "Do you want some help?" helper polish |
| [0038](0038-hardware-autopilot-v2.md) | Hardware Autopilot v2: deep inventory, offline-first fix recipes, reboot watchdog & proactive boot/hot-plug |
| 0039 | [Open Anything Hardened (.exe, .dmg, Odd Formats)](0039-open-anything-hardened.md) | Accepted |
| 0040 | [Stage A: Mother-Repo Signed Updates (TUF + Transparency Log)](0040-signed-updates-tuf-tlog.md) | Accepted |
| 0041 | [Stage B: Ants Chain (Peer-Attested Update Blockchain)](0041-ants-chain-consensus.md) | Accepted |
| 0042 | [Automatic Update Governance Transition (MOTHER_ONLY -> HYBRID -> ANTS_PRIMARY)](0042-update-governance-transition.md) | Accepted |
| 0043 | [Games End-to-End ("I wanna run Cyberpunk")](0043-games-end-to-end.md) | Accepted |
| 0044 | [Real Wine execution through the hardened opener](0044-real-wine-proof.md) | Accepted |
| 0045 | [Real-World Proof Sweep (All 9 Areas)](0045-real-world-proof-sweep.md) | Accepted |
| 0046 | [Rewind Anything — Whole-PC Time Machine](0046-rewind-anything.md) | Accepted |
| 0047 | [Ask for an App, Get an App](0047-ask-for-an-app.md) | Accepted |
- [ADR 0048 — Borrow Power from the Network](0048-borrow-power-from-the-network.md)
- [ADR 0049 — Pick Up Where I Left Off](0049-pick-up-where-i-left-off.md)
- [ADR 0050 — Weeks Offline, Then Catch Up](0050-weeks-offline-then-catch-up.md)
- [ADR 0051 — Weekly Privacy Receipt](0051-weekly-privacy-receipt.md)
- [ADR 0052 — Week-One Learning ("Like a Pet")](0052-week-one-learning-like-a-pet.md)
- [ADR 0053 — End-to-End Code Signing & Trust Pipeline](0053-end-to-end-code-signing.md)
- [ADR 0054 — Ants Real-Internet Bootstrapping & Decentralized NAT Traversal](0054-ants-internet-bootstrap-nat.md)
- [ADR 0055 — Weak-PC Performance Diet & Multi-Tier Hardware Scaling](0055-weak-pc-performance-diet.md)
- [ADR 0056 — Security Audit, Mutational Fuzzing & Prompt-Injection Hardening](0056-security-audit-and-fuzzing.md)
- [ADR 0057 — Hands-Free Voice Polish](0057-hands-free-voice-polish.md)
- [ADR 0058 — Voice Response Latency](0058-voice-response-latency.md)
- [0059 — First-run onboarding polish](0059-first-run-onboarding-polish.md)
