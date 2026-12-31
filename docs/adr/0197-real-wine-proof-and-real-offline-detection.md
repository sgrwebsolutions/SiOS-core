# ADR 0197: Real Wine proof and real offline detection (Upgrade 124)

## Status

Accepted.

## Context

Upgrade 123 (ADR 0196) raised the simulated Open Anything bench to 38/38, but three
gaps remained:

1. **No real Wine execution proof:** Open Anything had only been verified against
   `SimulatedSystem`, never running real Windows `.exe` binaries through the real
   `Opener` + `RealSystem` + bubblewrap + per-app Wine prefix path inside the
   QEMU-installed ISO.
2. **Flag-only offline detection:** `is_offline()` only checked `SIOS_OFFLINE=1`
   and `OfflineSettings.offline_mode`, so a PC with disconnected Wi-Fi/Ethernet or
   no default route still tried to download Wine.
3. **Awkward Wine-missing reply:** When Wine was missing and automatic app installs
   were turned off, the reply ended with `"Should I leave it until then? You can say
   yes later."` to satisfy punctuation assertions in the frozen U123 bench.

Testing real Wine GUI binaries inside bubblewrap on Xvfb also exposed a real
sandbox bug: `Opener._bwrap()` hid `/tmp`, `/home`, and `/run/user/$UID` with
`--tmpfs` and bound `/tmp/.X11-unix`, but did not bind `$XAUTHORITY`, causing
X11 authorization failures (`"Authorization required, but no authorization
protocol specified"`) for sandboxed Wine GUI windows.

## Decision

1. **Real offline detection (`src/sios/offline/connectivity.py`):**
   - Check explicit overrides first: `SIOS_OFFLINE` env var (`1/true/yes/on` ->
     offline, `0/false/no/off` -> online) and `OfflineSettings.offline_mode`.
   - Cache results briefly (5 s TTL) so repeated UI and opener calls are instant.
   - Query local NetworkManager state via `nmcli -t -f STATE general` when
     available (no outbound traffic).
   - Fall back to the kernel routing table (`/proc/net/route`, <1 ms, zero
     subprocesses) and `/sys/class/net` operstate.
   - **Local mode privacy:** in Local mode, zero outbound network probes are ever
     made. Only when Connected mode is enabled and a default route exists (and NM
     did not already decide) does SiOS perform a short TCP connect check (<= 250 ms)
     to the configured mother repository host (default `github.com:443`).
   - Total check latency is bounded <= 300 ms. All probes are dependency-injected
     via `ConnectivityProbes` and `with_connectivity_probes()` with no test-mode
     branches in `src/`.
   - `sios.opener.reliability.is_offline()` delegates to
     `sios.offline.connectivity.is_offline()`.
2. **Bubblewrap `XAUTHORITY` fix (`src/sios/opener/resolve.py`):**
   - `Opener._bwrap()` read-only binds `$XAUTHORITY` when it points to an
     existing file so sandboxed Wine GUI apps can open windows on X11/XWayland.
3. **Natural Wine-missing reply (`src/sios/opener/resolve.py`):**
   - Replaced the awkward closing with: `"Once you turn it on, ask me to open
     <name> again and I'll set up Wine and run it for you."`
   - Kept `tests/bench/open_anything_bench_u123.py` frozen untouched and created
     bench v2 (`tests/bench/open_anything_bench_u124.py`, frozen before
     implementation) checking meaning rather than punctuation plus real-offline
     probe scenarios.
4. **Real Wine QEMU proof (`tools/e2e/qemu_iso_proof.py`):**
   - Added `_u124_real_wine_and_offline_probe`, which cross-compiles tiny x86-64
     Windows console and GUI `.exe` programs at test time with `mingw-w64`
     (never committed), transfers them into the installed QEMU VM, installs Wine
     through the real approved `sios-priv-helper app-install` path, runs both
     binaries plus a pinned-SHA-256 open-source portable Windows binary (`jq`
     1.7.1, SHA-256 `7451fbbf37feffb9bf262bd97c54f0da558c63f0748e64152dd87b0a07b6d6ab`)
     through real `Opener(system=RealSystem())`, and verifies route, per-app
     prefix, stdout capture, real GUI window via `xdotool`, undo journal, and
     timings/prefix sizes.

## Safety

- No `sudo`, `shell=True`, `eval`, or `exec` in `src/`.
- No outbound network probes in Local mode.
- No binaries committed to the repository; test `.exe` files are compiled in
  temporary directories at test time and external downloads verify a pinned
  SHA-256 before execution.

## Consequences

- Bench v2 (`tests/bench/open_anything_bench_u124.py`): 2/15 before, 15/15 after.
- Untouched frozen U123 bench: 37/38 (expected drop of 1 on
  `wine_missing_permission_off_asks`, which demanded literal `"?"` and `"yes"`).
- Real Wine GUI windows now display properly inside bubblewrap when `XAUTHORITY`
  is active.
