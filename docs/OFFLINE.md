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
