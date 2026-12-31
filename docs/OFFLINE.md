# Weeks Offline, Then Catch Up

Designed for weeks at sea or remote travel with no internet — or slow, metered satellite links (ship VSAT, Starlink remote, port Wi-Fi, tethering).

## Workflow
1. **Prepare before leaving:** `sios offline prepare --days 42 --topics cloud,systems --maps` (asks before big downloads).
2. **Work offline:** Local brain, App Maker, Opener, Rewind, and Resume all work offline. Internet goals queue cleanly (`sios offline queue --add "..."`). Nearby SiOS PCs on the ship LAN share cached updates/docs automatically.
3. **Set your satellite budget:** `sios offline budget --mb 2048 --max-kbps 256 --metered` (or say *"I have 2 GB this week"*).
4. **Smart catch-up:** `sios offline catchup` — pulls from Ship LAN first, then security updates -> queued user goals -> small chunked deltas with byte-range resume and full TUF freeze/rollback protection.

## Chat (EN / FR / RU) & UI
- Say *"I'm going to sea for 6 weeks"*, *"I have 2 GB this week"*, *"catch up updates"*, *"je pars en mer pour 6 semaines"*, or *"ухожу в рейс на 6 недель"*.
- UI glass card: `sios ui --demo-screen offline`.

## Real connectivity detection (Upgrade 124, ADR 0197)

`sios.offline.connectivity` checks whether this PC is offline without blocking the UI
(<= 300 ms, cached for 5 s):

1. Explicit overrides always win: `SIOS_OFFLINE=1` (or `0`) and `OfflineSettings.offline_mode`.
2. Local NetworkManager state (`nmcli -t -f STATE general`) when available — zero outbound traffic.
3. Local kernel default route (`/proc/net/route`) fallback — zero subprocesses.
4. **Local mode privacy:** in Local mode, SiOS never sends outbound probes. Only in Connected mode (when a default route exists and NetworkManager did not already decide) does it run a <= 250 ms TCP check to the configured mother repository host.
