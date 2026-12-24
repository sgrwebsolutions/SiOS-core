# SiOS Self-Improvement Loop

SiOS improves itself continuously without ever risking your ability to boot or talk to it.

## Pipeline

```
observe  -->  propose  -->  test in isolation  -->  measure (N>=3 trials)  -->  apply + watchdog  -->  log
                                                                                       |
                                                                           (health check fails)
                                                                                       v
                                                                               auto-rollback
```

## Safety Guarantees

- **Protected Core (hard-blocked & tested):** Boot (`/boot`, `/efi`, `/etc/fstab`, GRUB, initramfs, systemd), chat & CLI (`agent.py`, `cli.py`), voice (`voice/`), UI (`ui/`), installer (`install/`), recovery (`core/`), rollback snapshots, and the improvement loop itself (`improve.py`, `self_improve/`) can **never** be modified.
- **Private Bounded Telemetry:** Local signals live in `$SIOS_HOME/telemetry/events.jsonl`, with automatic redaction of usernames, home paths, emails, IPs, tokens, and query strings, capped at 1,000 events / 512 KB.
- **Idle & Rate-Limited:** Automatic cycles only run when `ComfortGate` reports the PC is idle, capped per hour with per-issue cooldowns.
- **Repeated-Trial Measurement:** Every candidate must beat baseline across repeated trials (default 3) with statistical consistency and zero primary or secondary regressions.
- **Atomic Snapshot + Watchdog Auto-Rollback:** Every apply takes a snapshot first. If post-apply health checks fail, SiOS restores the snapshot automatically.
- **User Control:**
  - **Local mode (default):** Only improves locally when needed or asked; never pulls remote/Ants updates automatically.
  - **Chat (EN / FR / RU):** *"what did you improve?"* / *"qu'as-tu amélioré ?"* / *"что ты улучшил?"* and *"undo last improvement"* / *"annule la dernière amélioration"* / *"отмени последнее улучшение"*.
  - **Settings drawer:** Pause/Resume, Ask-first approval toggle, *What SiOS improved*, and *Undo last*.
  - **CLI:** `sios improve --loop --now`, `--journal`, `--undo`, `--pause`, `--resume`, `--ask-first on|off`, `--status`.
  - **Ants Sharing (opt-in):** Off by default. When enabled alongside Ants `full`, accepted improvements pass through the Ants privacy schema and are recorded in the verifiable `PrivacyLedger`.
