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


## End-to-End Proof & Hardening (ADR 0063)

The full loop (`observe -> propose -> test in isolation -> measure -> apply or reject -> log`) is verified end to end both with a live local model (`qwen2.5:3b` via `tools/self_improve_e2e_proof.py`) and deterministically in CI (`tests/test_self_improve_e2e.py` and E2E **Scenario AF**).

### What Is Verified
- **Seccomp-BPF in Goal Sandbox (`sios.goals.sandbox`):** Bubblewrap runs learned Python recipes with `--seccomp <fd>`, `--cap-drop ALL`, and PID/IPC/UTS namespace isolation (`ptrace` verified to fail with `EPERM`).
- **Live Local-LLM Learning (`sios.self_improve.llm_propose`):** On 3 non-pre-coded goals (`markdown_word_stats`, `csv_dedup_sort`, `log_error_summary`), `qwen2.5:3b` generated and adapted Python recipes from sandbox diagnostics, passed `N=3` seccomp sandbox trials, and applied them to `$SIOS_HOME/recipes/learned/` (3/3 applied in 146.58s on CPU).
- **Rejection & Rollback:** Regressing proposals (`0.90 -> 0.40`) are rejected before apply; boot (`/boot/grub/grub.cfg`) and chat (`src/sios/agent.py`) are hard-blocked; failing the post-apply boot+chat canary triggers `auto_rolled_back`; bad applied changes revert cleanly via `rollback_last_improvement()` or chat (`"undo the last improvement"`).
- **Transparency & Recovery:** Chat answers `"what did you improve this week?"` (EN/FR/RU), the signed **Weekly Privacy Receipt** includes a `self_improvement` section, and every successful apply records a **Rewind** checkpoint (`trigger="self_improve"`).
- **Local vs Connected Mode:** Local mode refuses external pulls; Connected mode enforces Ed25519 TUF signed-update verification (`pull_improvements(..., require_signed=True)`) and stages scrubbed, signed opt-in contribution bundles under `$SIOS_HOME/improve/contributions/` only when `allow_contribute=True`.
