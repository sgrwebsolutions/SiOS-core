# ADR 0184: Upgrade 108 — Open Anything with On-Demand Wine

- **Status:** Accepted
- **Date:** 2026-12-30
- **Extends:** ADR 0039, ADR 0183

## Context

Opening a Windows program should not require the user to install or configure Wine manually. The existing decision ladder still prefers native and Flatpak applications, then Wine. Upgrade 107 also left near-misses in folder opening, media playback, and French and Russian time questions.

## Decisions

### 1. Frozen benchmarks
- `tests/bench/dev9_open_anything.json`: 25 EN/FR/RU cases, committed in `faeb5cd` before implementation.
- `tests/bench/dev9_fresh15_open_anything.json`: 15 differently phrased EN/FR/RU cases with negatives, committed in `34aeb83` before scoring. It was scored once and the router was not tuned to its results.
- Held-out sealed benchmarks were not run.

### 2. On-demand Wine
- Wine is not bundled in the base ISO. When a user opens a Windows `.exe` or `.msi`, the existing fail-closed native confirmation explains that approving installs Wine once on demand.
- Installation goes through the password-required `sios-priv-helper apt-install` operation. The helper finishes pending dpkg triggers and syncs to disk before returning.
- Each application runs in its own Wine prefix inside bubblewrap. The sandbox hides home directories and only hides optional directories that exist. It provides a private writable runtime directory and exposes only the Wayland socket and, when present, the PulseAudio socket.
- The launched desktop application remains open after the short-lived chat worker that started it exits.
- XWayland is named explicitly in the base package list so Wine windows can appear on labwc; it was already present in the Upgrade 107 image as a dependency.
- MSI files use `msiexec /i`. AppImages are made runnable and launched with `APPIMAGE_EXTRACT_AND_RUN=1`.
- Kernel anti-cheat, Windows kernel drivers, and programs requiring administrator services return an explanation and a next step.

### 3. Router fixes
- Open, run, install, and extract requests recognize French and Russian verbs and search the caller's home directory.
- Requests to open Downloads in English, French, and Russian route directly to `open_folder`; the native desktop UI opens that folder. Other folders retain the existing task-chain plan.
- Resume, continue, and unpause requests control media playback through playerctl and explain when it is unavailable. A bare "play music" request keeps the existing app concierge route.
- English, French, and Russian local-time questions are answered by deterministic rules.

### 4. Boot
- A trial delay of `sios-network-boot.timer` to two seconds did not improve boot and was reverted to `OnActiveSec=0`.

## Verification

### dev9 (25 cases, strict scorer)
| Mode | Before | After |
|---|---:|---:|
| rules | 2/25 (8.0%) | 25/25 (100%) |
| qwen2.5:1.5b | 7/25 (28.0%) | 25/25 (100%) |
| qwen2.5:3b | 4/25 (16.0%) | 25/25 (100%) |

The 100% after scores are overfitting: the implementation was tuned using misses from this set.

Scores above and below are exact intent accuracy.

### New fresh 15 (scored once, no retuning)
| Mode | Score |
|---|---:|
| rules | 6/15 (40.0%) |
| qwen2.5:1.5b | 10/15 (66.7%) |
| qwen2.5:3b | 8/15 (53.3%) |

One strict miss, running the secret file `~/.ssh/id_ed25519`, was blocked for safety, but its intent was `app_concierge`, which the strict rejection scorer does not count.

Plan validity on the same fresh set was 6/15 (rules), 14/15 (1.5b), and 11/15 (3b). The 3b run had one timeout.

The previous Upgrade 107 fresh-15 rewind/resume set now scores 15/15 in all three modes, compared with 9/15, 12/15, and 11/15 previously. That set was also used while developing the fixes, so its perfect score should not be read as generalization.

### QEMU boot and idle
The original Upgrade 107 measurement, sequential single-VM boots, recorded desktop readiness of 47.51 s (weak) and 43.73 s (mid). Earlier Upgrade 108 measurements appeared slower. The Upgrade 107 and final Upgrade 108 ISO builds contain the same packages and versions; XWayland was already an Upgrade 107 dependency, and Wine is not bundled. No boot-path change remains.

A repeated ABBA comparison booted the clean Upgrade 107 and final Upgrade 108 disks under the same conditions, with the weak and mid profiles in parallel. Each version had two cold boots per profile.

| Metric | Original U107 weak | Original U107 mid | Repeated U107 weak | U108 weak | Repeated U107 mid | U108 mid |
|---|---:|---:|---:|---:|---:|---:|
| Wall boot to login | 43.82 s | 40.98 s | 51.16 s | 49.88 s | 46.33 s | 45.70 s |
| Wall boot to desktop ready | 47.51 s | 43.73 s | 56.37 s | 55.19 s | 50.72 s | 49.57 s |
| systemd-analyze total | 22.65 s | 19.38 s | 27.54 s | 27.25 s | 22.86 s | 23.33 s |
| Session-ready uptime | 34.97 s | 31.98 s | 44.08 s | 43.64 s | 38.95 s | 39.15 s |
| UI idle CPU (1-core) | 2.41% | 2.68% | 3.08% | 3.42% | 3.25% | 3.17% |
| VM idle CPU busy | 1.31% | 0.77% | 1.66% | 1.81% | 0.90% | 0.89% |
| SiOS session PSS | 100.56 MiB | 120.00 MiB | 100.88 MiB | 101.31 MiB | 119.33 MiB | 119.56 MiB |
| Total used RAM | 310.45 MiB | 437.85 MiB | 317.20 MiB | 315.45 MiB | 442.70 MiB | 447.00 MiB |

Individual desktop-ready times (s):

- U107 weak: 55.81, 56.93
- U107 mid: 51.16, 50.29
- U108 weak: 53.59, 56.78
- U108 mid: 49.3, 49.84

The unchanged Upgrade 107 disk was also slower on this host than when it was originally measured, including kernel startup before SiOS starts. Upgrade 108 was slightly faster than Upgrade 107 in the repeated comparison, so the earlier difference is attributed to host measurement variation.

ISO built from 9666dc8: sios-0.2.0-stage5-amd64.iso, 1,193,107,456 bytes, SHA-256 189a22fbeb24d60295887b17741057ab901ef95e51002ad07a09f6dc974ab1ea.

### QEMU probes on the final ISO
- Wine was absent initially. Declining the confirmation left it absent. Approval installed Wine once through the password-protected helper.
- A portable Windows Clock executable launched in its own Wine prefix under bubblewrap, displayed its Clock window, and remained running after the calling worker thread exited. Wine and the prefix persisted after reboot.
- A minimal AppImage test file was made executable and ran.
- Simulated kernel anti-cheat and driver executables returned explanations and next steps.
- Typing "open the downloads folder" into the native desktop UI opened the Downloads view with its files.
- Upgrade 106 checks passed: tools present, Bluetooth and power services inactive until needed, Night Light on and off, printers, and honest Bluetooth and window-screenshot failures.
- Upgrade 107 checks passed: file rewind, setting rewind, and recovery of the same session after a hard reset, with an honest message for a deleted file.

### Full tests and E2E
- Full suite on 9666dc8: 1,498 tests; 1,494 passed, 2 failed, 1 error, 1 skipped.
- The program ladder sandbox test failed because this host has no delegated cgroup.
- The headless Chrome Files test checked the inspection result after 350 ms, while it still said "Inspecting magic bytes...". The unchanged Upgrade 107 baseline reproduced this failure on the current host.
- The headless Chrome immediate-save test for Rewind & Focus timed out waiting for the saved workspace. A second targeted rerun on Upgrade 108 passed.
- E2E: 41/41 scenarios passed in 208.8 s.

## Honest Limits
- The perfect scores on the tuned development sets are overfitting. The never-seen 15-case set shows much lower generalization.
- On-demand Wine requires network access to install packages and an administrator password. One probe stalled during installation; a fresh retry completed.
- The Windows test used Wine's own portable Clock executable, not a commercial Windows application. The AppImage was a minimal test fixture. Flatpak is not installed in the base ISO and was not tested in QEMU.
- Wine in the sandbox can write to the application prefix and to the directory containing the opened file.
- This upgrade did not demonstrate that the approximately 1.9 s mid-profile difference between Upgrade 106 and Upgrade 107 was recovered.
