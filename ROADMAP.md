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

## Done (milestone 3: open anything)

- "Open this", "run setup.exe", "I need Photoshop": SiOS finds a way by itself
- Detection by magic bytes and extension: Windows .exe/.msi, Mac .dmg/.pkg, AppImage, .deb, documents, media, archives
- Ladder: saved recipe, installed app, native distro package, Linux equivalent, Wine in a per-app prefix inside bubblewrap, then a friendly alternative
- Verification after opening (window, process alive, clean exit, headless check) and fall-through on failure
- Local recipes, reused next time; Hive `recipe` packets (data only) through scrubbing, signing, verification and quorum, fetched on demand
- Trusted installs without step-by-step prompts, journaled for undo; downloaded programs ask once
- `sios open`, `sios recipes`, chat tool `open_anything`; 6 scoreboard tasks; 121 tests
- See [docs/OPEN_ANYTHING.md](docs/OPEN_ANYTHING.md) and [ADR 0013](docs/adr/0013-open-anything.md)

## Done (milestone 4: no-lag mode, comfort-budget resource scheduler)

- Comfort budget from live sensors: CPU load, RAM/swap, PSI, disk IO, temperature, battery/AC, keyboard/mouse idle time
- Reserved headroom for the user; scaled down while typing, hot, on battery or under pressure; quiet / balanced / turbo
- Enforcement: Ollama threads, context, keep-alive, unload when memory is tight; nice/ionice; cgroups v2 or systemd scope when available, graceful fallback
- Background jobs (self-improvement, Hive verification, background scoreboard) wait for a comfortable moment, pause while the user is active, and never delay the chat reply
- Placement per hardware: model, context, threads, GPU layers, SSD memory-mapping; one background job on weak machines, parallel on strong ones
- Smoothness on the scoreboard: `sios bench --smoothness` (first token, tokens/s, user-lag probe), stress comparison `scripts/comfort_stress.py`
- Streaming chat replies; only relevant tools sent to the model (prompt reading 7.7 s -> 2.5 s)
- `sios comfort`; 146 tests
- See [docs/NO_LAG.md](docs/NO_LAG.md) and [ADR 0011](docs/adr/0011-comfort-budget-resource-scheduler.md)

## Done (milestone 5: Ants — Hive v1 built into the OS)

- User-facing rename from "Hive" to **Ants** (ant colony optimization analogy: pheromone trails = recipes reinforced by independent verification; `sios ants`, with `sios hive` alias; internal `src/sios/hive/` rename deferred to avoid breakage)
- Three participation levels: `full` (receive, verify, share), `receive` (pull sealed fixes only; share/publish nothing), `off` (default; fully private and offline), with v0 migration and one-command / one-sentence chat switching
- First-boot consent screen (structured for CLI now and GUI later): equal-weight choices, nothing preselected, real scrubbed example packet on demand, GDPR consent record (timestamp, version, hash), "decide later" asks at most once after 7 days
- "What I shared" privacy screen (`sios ants shared [--raw]`) and independent self-check (`sios ants audit`), plus `sios ants delete`
- Impact & non-transferable **honey points** (no token, no wallet), ranks (`worker -> scout -> soldier -> guardian`), permanent **Genesis Ant** badge, anonymous `applied` acknowledgements for Full ants
- Reputation + honey weighted quorum per hardware tier (one malicious verifier can no longer veto an honest >= 2:1 weighted majority; re-verification/appeals), cheap self-benchmark tier proof, strengthened injection scan, comfort-budget gating
- Real pull-only transport: git mirrors, HTTP(S) mirrors, minimal stdlib reference relay (`POST /submit`), multi-mirror split-view and truncation detection
- Mixed-level multi-mirror swarm simulation (`sios ants simulate`); 156 tests
- See [docs/ANTS.md](docs/ANTS.md) and [ADR 0014](docs/adr/0014-ants-v1-integrated.md)

## Done (milestone 6 / Stage 4: Bootable USB installer & USB Maker)

- Hybrid Debian 13 minbase ISO (~792 MB, well under GitHub's 2 GB cap) with UEFI Secure Boot (`shimx64.efi` + `grubx64.efi`), Legacy BIOS El Torito / isohybrid boot, Ollama CPU/Vulkan runtime, and pre-imported offline fallback AI (`qwen2.5:0.5b`)
- First-boot hardware-matched model downloader from Hugging Face with pinned SHA-256 manifest (`sios model fetch`)
- Smart "alongside" & "replace" installer (`src/sios/install/`): pre-checks for low space, SMART health, AC power, Windows BitLocker, and Windows Fast Startup / hibernation; dry-run `ntfsresize --no-action` first; in-place GPT partition shrink (never deletes existing partitions); reuses existing ESP and preserves `bootmgfw.efi`; 2-entry GRUB menu (`SiOS` and `Your old OS`); Btrfs `@`/`@home`/`@snapshots` with instant rollback
- Cross-platform **SiOS USB Maker** (`tools/usb-maker/`, pure-Go single binaries for Linux, Windows, macOS): lists only removable USB drives, downloads ISO + `.sha256` from GitHub Releases (or local ISO), verifies SHA-256, one elevation prompt, raw write + read-back SHA-256 verification
- End-to-end QEMU verification suite in `tests/vm/` (UEFI Secure Boot, Legacy BIOS, alongside Windows shrink + file checksum integrity, replace + Btrfs rollback, safety aborts, USB Maker loop-device write + QEMU USB boot)
- Note: Apple Silicon (M-series) Macs can run SiOS USB Maker to create sticks for x86_64 PCs, but cannot natively boot x86_64 Linux USBs (VM option planned later)
- See [docs/INSTALLER.md](docs/INSTALLER.md) and [ADR 0015](docs/adr/0015-bootable-usb-installer-and-maker.md)

## Next milestone (Stage 5): Voice, fresh abstract design, hidden desktop & manual-mode helper

1. **Voice, fresh abstract design, and the hidden desktop.** Voice in and out on machines that can afford it; a calm, fresh abstract visual design (living breathing light, no mascots or desktop clutter); a hidden desktop for apps that need windows; and the manual-mode **"Need a hand?"** helper bubble that notices when a user hits trouble (e.g. a failing `.exe` or repeated error), asks once *"You're trying to do X, right?"*, and handles it on one click.
2. **Ants scaling & discovery (v2 → v3):**
   - **v1 (now):** seed list of free mirrors (GitHub/GitLab/Codeberg) as meeting points; anyone can add a mirror.
   - **v2:** direct P2P via libp2p (Kademlia DHT for discovery, NAT hole punching, volunteer relay ants that opt in because they accept connections, mDNS LAN discovery); small table-of-contents index held by everyone, recipe bodies fetched on demand by content hash, multi-signed checkpoints so new nodes start from the latest state.
   - **v3:** sharded storage (~20 random peers per item), light ants keep almost nothing, opt-in archive ants keep everything. (Rough size estimate: ~5 KB per recipe; 1M recipes ≈ 5 GB network-wide; a typical user holds a few MB.)

## Later milestone ideas


- Run the scoreboard with the real model as a second gate signal, and let
  SiOS propose skill changes from failed scoreboard tasks
- Widen the improvement allowlist to prompts and tool descriptions
  (skills), which are cheap and safe to evolve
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

## Stage 5 — Breath evolved UI, Offline Voice & "Need a hand?" Helper — **DONE**
- Breath evolved fullscreen Wayland shell (`labwc` + GTK4 + Cairo) with wide pebble light form, custom SVG folder/file icons, Manual Mode, and comfort-budget motion scaling (ADR 0016).
- Offline TTS (Supertonic 3 M5 @ 0.95 / 2×F3+1×F5 @ 0.88 + pinned manifest; clean-licensed Piper fallback bundled in ISO) and push-to-talk offline STT (ADR 0017).
- Local "Need a hand?" struggle helper with anti-annoyance suppression, back-off, intent/plan confirmation, and undo-backed execution (ADR 0018).
- Rebuilt hybrid UEFI/BIOS live ISO (< 1 GB) verified booting directly into Breath evolved in QEMU UEFI.

## Stage 6 — General Goal Engine & "Just Works" Flows — **IN PROGRESS (Core Done)**
- Recursive **Goal Engine** (ADR 0020): any user sentence becomes a goal with a concrete end state, resolved through capability probes, declarative Ants-shareable provider recipes, and post-step re-probing.
- Preference questions asked only for genuine user choices (browser, music service, video call app) and remembered in `sios.memory`; technical decisions (drivers, firmware, multiarch, Proton versions) handled automatically.
- All system changes journaled with full `sios undo` rollback; risky changes (NVIDIA proprietary driver) require explicit confirmation and preserve a safe fallback boot entry.
- Seven goal packs shipped with simulation tests across hardware profiles (NVIDIA, AMD, Intel iGPU, no GPU, no audio firmware, muted, HDMI vs speakers, Bluetooth headset, low disk, offline):
  - `play_music`, `play_game` (Steam + Proton + hardware fit + store plugin interface for GOG/Epic/Lutris), `open_web`, `fix_sound`, `print_document`, `video_call`, `open_file` (reusing open-anything).
- Breath evolved UI wired for preference question cards, Goal Plan cards, live Working step progress, Ready/Done screen with remembered "Later", and helper suppression during games/calls.
- Next in Stage 6: old-OS file import, helper window-title detection, physical-hardware verification, and rebuilding the USB ISO at the end of Stage 6.

## Stage 6b — Model Scout, Self-Written Recipes & On-Demand Game Stores — **DONE**
- **Model Scout (ADR 0021):** `sios.brain` replaces static Qwen2.5 selection with connected-mode Hugging Face GGUF & Ollama library discovery, Ed25519-signed pinned offline fallback catalog, per-quant RAM/VRAM/GPU-offload fit estimation, private scrubbed tryout harness, safe swap with rollback & retention GC, background semantic memory re-indexing, LoRA interface hook (disabled by default), Ants anonymous `model_fit` sharing, CLI (`sios brain`), chat rollback, and UI Settings drawer controls.
- **Self-Written Recipes (ADR 0022):** Tier A (whitelisted primitives for weak PCs) and Tier B (sandboxed bash/python scripts for >=7B / strong GPU / opt-in) with static safety checker, bubblewrap (`bwrap`) sandbox with network-off default & filesystem diff capture, versioned learned recipes, and Ants sharing with mandatory local re-sandboxing on import.
- **On-Demand Game Store Plugins:** Lightweight GOG/Epic (via Heroic Flatpak) and Lutris plugins installed on demand by the Goal Engine (nothing pre-installed in the ISO), ambiguous-store prompts, and honest anti-cheat explanations with cloud gaming alternatives (e.g. Fortnite -> GeForce NOW).

## Stage 7 — Real-World Core (Real E2E Proof, Double-Click Any App, Hardware Autopilot, Screen-Aware Helper, Optional Old-OS Import) — **DONE**
- **Real Goal Engine Executor & Clean Debian 13 E2E Proof (ADR 0023):** `RealGoalSystem` executes real APT installs (with `dpkg` diff), `i386` multiarch, `contrib`/`non-free` repo updates, PulseAudio/PipeWire null-sink audio startup + verified playback, headless/Xvfb browser launch, Tier B sandbox-first `script_recipe`, and real `undo_goal_step()` (`apt-get purge --auto-remove`, file removal). Repeatable `tools/e2e/run.sh` passes 5/5 scenarios in a clean minimal Debian 13 (`mmdebstrap`) environment, with logs in `tests/e2e/results/`.
- **Any App From a Double-Click (ADR 0024):** `sios open --install-xdg` installs `sios-open.desktop` and registers 11 MIME types. Unified handlers (`sios.opener.handlers`) check Linux-native equivalents first, run `.exe`/`.msi` in isolated per-app Wine prefixes with automatic winetricks PE dependency detection (verified with real Wine64 running a compiled Win64 `.exe`), run `.AppImage` with automatic `--appimage-extract` FUSE fallback, handle `.deb`/`.rpm`/`.flatpakref`, inspect `.dmg` honestly with alternatives, offer Waydroid for `.apk`, auto-install JRE for `.jar`, and delegate unknown types to the Goal Engine.
- **Hardware Autopilot (ADR 0025):** `sios.hw_autopilot` parses `lspci -nnk`, `lsusb`, `dmesg` missing-firmware logs, `lpinfo`, and `scanimage` to plan Debian 13 driver/firmware installs (NVIDIA, AMD/Intel, Wi-Fi/BT, SOF audio, IPP Everywhere/Foomatic printers, SANE AirScan scanners) through the Goal Engine with a strict boot-safety guard requiring verified fallback boot entry + rollback snapshot before any kernel/GPU change.
- **Screen-Aware Helper (ADR 0026):** `sios.helper.screen` reads focused window title, `app_id` (Wayland `wlr-foreign-toplevel` + X11 fallback), and AT-SPI labels into a strictly local in-memory rolling window with sensitive-content redaction, instant off switch, and game/call/fullscreen suppression, offering `"Need a hand?"` -> `"<intent>, is this what you wanted to do?"`.
- **Optional Old-OS File Import (ADR 0027):** `sios.importer` offers a strictly optional, one-time first-boot prompt (`"Want me to bring over your files from <old OS>?"` — Yes / Not now / Never) when installed alongside another OS, always accessible later in Settings, CLI (`sios import-files`), or chat. Mounts NTFS/ext4/APFS strictly read-only, copies only (never moves) Documents/Pictures/Music/Videos/Desktop + Chrome/Edge/Firefox bookmarks, shows a size heads-up first, resumes cleanly, and supports full undo.
