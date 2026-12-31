# ADR 0198: Lightweight Wine spaces (Upgrade 125)

## Status

Accepted.

## Context

Upgrade 124 (ADR 0197) proved real Windows programs running through Wine in
SiOS, and measured the cost of the original per-app full-prefix design:

- Each Windows app received its own full Wine prefix (~771 MB per app, so
  3 apps consumed ~2.31 GB).
- First launch took 6.56–14.66 s on the host and 77.75–79.51 s in QEMU
  (plus ~235 s when Wine itself had to be installed), largely because
  `wineboot -i` ran from scratch for every app.
- 32-bit Windows programs (PE32) simply failed if `wine32` was missing
  instead of offering the approved one-time install path.
- `test_real_device_sender_roundtrip` flaked once on CI Python 3.12 due to
  hardcoded loopback ports (`47898`/`47899`) and shared `/tmp/sender_a` /
  `/tmp/sender_b` directories.

SiOS must run smoothly on weak PCs with small disks without making them suffer.

## Decision

1. **Shared base prefix + per-app copy-on-write layer (`src/sios/opener/wine_spaces.py`):**
   - Initialize one shared read-only base prefix per `(arch, wine_version)`
     under `$SIOS_HOME/opener/wine/_bases/<arch>-<wine_version>/prefix`,
     guarded by an `fcntl.flock` file lock and marked ready atomically via
     `meta.json`.
   - Give each app a thin per-app layer under `$SIOS_HOME/opener/wine/<slug>/`,
     selecting the strongest CoW backend supported on the filesystem:
     1. `overlay`: unprivileged user-namespace overlayfs via bubblewrap
        (`--overlay-src <base_prefix> --overlay <upper> <work> <prefix>`).
     2. `reflink`: filesystem CoW clone via `cp --reflink=always` (btrfs/xfs).
     3. `hardlink`: hardlink-farm for read-only Windows system binaries/fonts
        (mode `0444`) with independent per-app copies for mutable registry and
        user files (`system.reg`, `user.reg`, `userdef.reg`, `drive_c/users/*`).
     4. `copy`: full copy of the pre-initialized base prefix.
   - Skip redundant per-app `wineboot -i` when backed by an initialized base.
   - Preserve existing legacy full prefixes (those without `space.json`)
     untouched as `legacy`.
   - Keep undo/journal semantics intact: removing an app removes only its
     managed folder (pre-chmodding kernel overlayfs `0000` `work/work`
     subdirectories in `src/sios/journal.py` so `shutil.rmtree` cleans them
     completely), never `_bases/`.
2. **Background idle/low-priority base pre-warming:**
   - `should_prewarm_wine_base()` and `prewarm_wine_base_async()` initialize
     the base prefix in the background under `ionice -c 3` and `nice -n 19`,
     respecting `sios.comfort.budget` and explicitly refusing to run on weak
     hardware tiers (`<= 2` cores or `< 4 GB` RAM) while the user is active
     or when battery is low (`< 20%`).
3. **32-bit Windows programs (PE32 vs PE32+):**
   - Detect PE32 vs PE32+ headers via `detect_pe_arch()`.
   - Add `wine32` and `wine32:i386` to `APP_INSTALL_ALLOWLIST` in
     `src/sios/security/priv_helper.py` and `sios-priv-helper` (`scripts/build_iso.sh`),
     enabling `i386` multiarch (`dpkg --add-architecture i386 && apt-get update`)
     automatically when needed.
   - Ask one-time permission for 32-bit Wine installation (failing closed with a
     clear explanation when offline or when automatic app installs are off) and
     use a separate `win32` shared base prefix.
4. **Flaky test fix (`test_real_device_sender_roundtrip`):**
   - Use ephemeral port `0` with `send_to_people.get_inbox_server_port()`,
     isolated `tempfile.mkdtemp()` sender directories with `addCleanup`,
     thread `join()` in `NearbyTLSServer.stop()`, and a socket handshake
     timeout in `_DynamicTLSHTTPServer.get_request()`.

## Safety

- No `sudo`, `shell=True`, `eval`, or `exec` in `src/`.
- No test-mode branches in `src/`; CoW probes and comfort readings are
  dependency-injected.
- Per-app isolation is preserved across all CoW modes; one app cannot modify
  another app's files or the shared base prefix.
- `wine32` installs only through the existing approved `app-install` path.

## Consequences

- Frozen bench (`tests/bench/wine_spaces_bench_u125.py`): 1/21 before, 21/21 after.
- Real Wine on host (Xvfb, `overlay` mode): per-app unique disk usage dropped
  from ~771 MB to ~0.64 MB (~99.9% reduction); first launch dropped from
  6.56–14.66 s to 0.64–6.13 s (second launch 0.34–6.09 s).
