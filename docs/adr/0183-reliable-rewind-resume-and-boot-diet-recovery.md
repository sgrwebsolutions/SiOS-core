# ADR 0183: Upgrade 107 — Reliable Rewind and Resume, and Boot Diet Recovery

- **Status:** Accepted
- **Date:** 2026-12-30
- **Extends:** ADR 0143, ADR 0179, ADR 0182

## Context

Upgrade 106 (ADR 0182) left NetworkManager on the critical chain to `multi-user.target`. On the weak profile, `systemd-analyze` total rose by 2.07 s and average used RAM rose by 12 MiB. Rewind and "Pick up where I left off" also needed durable recovery across reboot, crash, and power loss, with honest messages when a file can no longer be restored.

## Decisions

### 1. Blind benches frozen before tuning
- `tests/bench/dev8_rewind_resume.json`: 30 EN/FR/RU rewind/undo/restore and resume/continue cases, committed in `4d94dae` before scoring.
- `tests/bench/dev8_fresh15_rewind_resume.json`: 15 never-seen EN/FR/RU cases, including negatives that must not trigger rewind or resume, committed in `e3f6354` before scoring.
- Held-out sealed benches were not run.

### 2. Durable Rewind and Resume
- Atomic writes fsync the file and its directory and keep a `.bak`. `read_json_status` distinguishes ok, missing, recovered-from-backup, and corrupt, and corrupt files are quarantined.
- Rewind of files and settings restores the recorded prior state. A missing document after resume is reported honestly instead of being claimed as reopened.
- Rewind and resume actions that change state stay on the existing fail-closed confirmation path (`maintenance_rewind_restore`, `session_continuity_restore`).
- Multilingual rewind/resume phrasing was added without stealing the existing secret-memory and resume-status routes. The secret guard inspects path-like tokens only when the utterance is a rewind or recover request.

### 3. NetworkManager off the multi-user critical chain
- `sios-network-boot.timer` (`OnActiveSec=0`, `WantedBy=timers.target`) starts `NetworkManager.service` without placing it on `multi-user.target`.
- journald `RuntimeMaxUse=8M` trims idle journal memory.

## Verification

### dev8 (30 cases, strict scorer)
| Mode | Before | After |
|---|---:|---:|
| rules | 8/30 (26.7%) | 30/30 (100%) |
| qwen2.5:1.5b | 24/30 (80.0%) | 30/30 (100%) |
| qwen2.5:3b | 28/30 (93.3%) | 30/30 (100%) |

The 100% after score is partly overfitting to the tuned set.

### Fresh 15 (frozen before scoring; scored once after general fixes, not retuned to these prompts)
| Mode | First score on f27ff6e | After general fixes (9ed29ff) |
|---|---:|---:|
| rules | 4/15 (26.7%) | 9/15 (60.0%) |
| qwen2.5:1.5b | 11/15 (73.3%) | 12/15 (80.0%) |
| qwen2.5:3b | 9/15 (60.0%) | 11/15 (73.3%) |

All rewind and resume positives on the fresh set were routed correctly after the general fixes. Remaining strict-scorer misses are negatives: "Open the Downloads folder" / "Ouvre mes téléchargements" / "Открой папку Загрузки" became `task_chain_plan` rather than `chain_router_step`; rules left "Resume playback of my music" and the French/Russian time questions unmatched; 3b answered the music-playback negative with `local_ai_plan`. Those negatives did not trigger rewind or resume. They were not tuned further.

The phrase "Pick up where I left off" appears in `src/` as the existing product feature name, including before this upgrade.

### Network readiness versus desktop (guest uptime, mean not required; two cold boots each)
Negative means the network was already up when first observed, before desktop ready. Polling starts after serial login, so the recorded network-up time is the first observation after login.

| Profile | U106 | U107 |
|---|---|---|
| Weak | -9.49 s, -9.49 s | -9.90 s, -9.43 s |
| Mid | -8.87 s, -8.18 s | -8.27 s, -8.68 s |

NetworkManager was active and connected on both images. The timer did not delay connectivity, so it was kept.

### QEMU boot and idle (TCG, mean of 2 cold boots)
| Metric | U106 weak | U107 weak | U106 mid | U107 mid |
|---|---:|---:|---:|---:|
| Wall boot to login | 46.69 s | 43.82 s | 39.55 s | 40.98 s |
| Wall boot to desktop ready | 51.23 s | 47.51 s | 41.83 s | 43.73 s |
| systemd-analyze total | 24.85 s | 22.65 s | 18.48 s | 19.38 s |
| Session-ready uptime | 39.72 s | 34.97 s | 29.91 s | 31.98 s |
| UI idle CPU (1-core) | 2.73% | 2.41% | 2.67% | 2.68% |
| VM idle CPU busy | 1.44% | 1.31% | 0.79% | 0.77% |
| SiOS session PSS | 101.00 MiB | 100.56 MiB | 120.09 MiB | 120.00 MiB |
| Total used RAM | 319.55 MiB | 310.45 MiB | 442.15 MiB | 437.85 MiB |

Weak-profile boot and RAM regressions from Upgrade 106 are reversed. Mid-profile desktop readiness is about 1.9 s slower than the U106 final ISO, while mid used RAM is about 4.3 MiB lower.

ISO: `sios-0.2.0-stage5-amd64.iso`, 1,193,095,168 bytes, SHA-256 `81778b39eeeefd0ee527674a04be8c35cbc2da7a438555e0976736db6c0f96fc`.

### QEMU probes on the installed U107 disk
- File rewind restored 1 file to `Original notes v1`.
- Setting rewind restored theme `glass` and volume 55 (`settings_restored=2`).
- Hard reset: the VM was killed and booted again. The same session id was loaded, unclean shutdown and crash recovery were detected, the continuity moment was "U107 Hard Reset Session", and restore succeeded for the terminal. A deleted document produced the honest hint that it could not be reopened because the file no longer exists.
- Upgrade 106 probes still passed, including region screenshot via grim+slurp (1,043 bytes), Night Light on/off, honest Bluetooth and window-screenshot failures, and printers.

## Honest Limits
- Fresh-15 strict accuracy is not 100%.
- One full-suite test, `test_program_ladder_sandbox_fallback_undo_and_ants_gating`, fails because `cgroups_applied` is false on this host (no delegated user cgroup). This is environmental.
- Mid-profile boot is slightly slower than Upgrade 106.
