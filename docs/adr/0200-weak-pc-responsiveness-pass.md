# ADR 0200: Weak-PC responsiveness pass (Upgrade 128)

## Status

Accepted (1 Jan 2027).

## Context

SiOS promises that weak PCs must not suffer. Upgrades 102 and 103 (ADR 0178,
ADR 0179) already cut idle CPU and memory. Since then new background pieces were
added: the persistent nearby transfer service (ADR 0195), the Windows add-on
readiness helper (ADR 0199), and more chat routing. This upgrade measures a weak
PC again with a harness frozen before any change, finds the costs, and cuts them
without removing features.

## Measurement

- `tests/bench/weak_pc_bench_u128.py`: host mode and `--guest` mode.
- `tools/e2e/qemu_weak_pc_bench_u128.py`: installs an ISO, then cold-boots the
  installed disk as a weak PC (2 vCPU, 2 GiB) and runs the guest bench over the
  serial console.
- This host cannot open `/dev/kvm`, so every VM run uses TCG software emulation.
  A fixed Python calibration loop runs on host and guest; the guest/host ratio
  (about 19x here) shows how much slower TCG is. Absolute guest times are not
  bare-metal times. Memory and wakeup counts are comparable.
- Results: `docs/perf/u128-results.md`.

## Decision

1. **Nearby service exits when idle.** `sios-nearby.service` used to stay
   resident from login, even with receiving off (about 15 MiB PSS, 2 wakeups/s,
   polling every 0.5 s). Now, when receiving is off, no pairing is in progress
   and no one-time share link is live, the service exits at start, or 10 s after
   the last link is used or expires. It polls every 2 s and wakes early when the
   share-link file changes.
2. **On-demand start.** `ensure_nearby_service_running()` starts the user
   service again after a share link is saved, when receiving is turned on, and
   after a pairing session is created. It only acts on an installed SiOS session
   (the unit file exists); elsewhere the calling process serves links itself, as
   before. If systemd cannot start it, a detached service process is spawned.
3. **Lazy `sios.core` exports.** Importing any `sios.core` submodule loaded
   `sios.core.preview` and, through it, the security broker and HTTP client.
   The preview names are now provided lazily (PEP 562), so long-lived processes
   that only need one core submodule skip that cost. `import sios.cli` stays
   within its 45 ms budget.
4. **Summon signal without fast polling.** The Breath UI polled the labwc summon
   signal file every 250 ms (about 4 wakeups/s). It now watches the directory
   with a GLib file monitor and keeps a slow poll (2 s on the weak tier, 1 s
   otherwise) as a safety net. If monitoring is unavailable, the 250 ms poll
   stays.
5. **Rewind snapshots.** Each new blob did a file fsync and a directory fsync.
   Directory fsyncs are now batched: each touched shard directory and `blobs/`
   is synced once, before the manifest that references the blobs is written, so
   durability ordering is unchanged. `is_core_path` caches the resolved project
   root per `SIOS_ROOT`.
6. `test_10_cli_end_to_end_and_weak_pc_performance` keeps its 5000 ms and
   1500 ms limits.

7. **Nearby service import path.** The installed `sios-nearby.service` unit ran
   `/usr/bin/python3 -m sios.core.nearby_service` without `/opt/sios/src` on the
   Python path. The service failed with `ModuleNotFoundError` and systemd
   restarted it about every 3 seconds. This was already present in the baseline
   and explains the "activating" state in both recorded VM measurements. Both
   unit definitions now set `Environment=PYTHONPATH=/opt/sios/src`. The QEMU
   probe requires the installed unit to have succeeded without restarts.

## Consequences

- Idle SiOS wakeups in the weak VM fell from about 7.7/s to about 4.2/s.
- The nearby service no longer stays resident when nothing needs it.
- Share links and pairing still work after the service has exited, because the
  action that needs it starts it again.
