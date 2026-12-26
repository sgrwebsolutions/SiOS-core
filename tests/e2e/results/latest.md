# SiOS Stage 7 — Real End-to-End Proof Results

- **Run timestamp (UTC):** 2026-12-26T00:44:02.505068+00:00
- **Environment:** Debian GNU/Linux 13 (trixie) minimal chroot (mmdebstrap minbase, SIOS_GOALS_SIMULATE=0)
- **Result:** 41/41 scenarios passed
- **Total duration:** 86.76s

| Scenario | Status | Duration | Verification |
| --- | --- | --- | --- |
| Play local audio file from minimal system (install audio stack + player + verify playback) | **PASS** | 12.46s | Ready to play /tmp/e2e_song.wav. |
| Play song URL needing browser (ask preference -> install firefox-esr -> open headless) | **PASS** | 5.61s | Ready to open https://example.com. |
| Install Steam on demand (enable i386 multiarch + contrib/non-free + install steam-installer) | **PASS** | 18.3s | Steam is installed and ready. Please sign in to Steam in the official window (steam://open/main) — SiOS never stores your password. Once you're signed in, SiOS will continue. |
| Unseen task via Tier B script composer (safety check -> bwrap sandbox -> real execution) | **PASS** | 0.13s | Done. Your photos are zipped. |
| Whole-goal undo really removes installed packages (firefox-esr) and created files (photos.zip) | **PASS** | 2.15s | zip_removed=True, firefox_after_undo=False |
| Real self-improvement loop (observe -> propose -> bwrap sandbox -> 3 trials -> apply -> rollback) | **PASS** | 0.18s | status=applied, backend=bwrap, rollback=True |
| Scenario G: Local voice input pipeline (EN/FR/RU, wake, barge-in, suppression, privacy) | **PASS** | 0.07s | fallback=True, barge_in=True, en/fr/ru=True, suppressed=True, confirm=True |
| Open a .docx document from minimal system (install docx2txt + verify text) | **PASS** | 1.31s | Opened e2e_report.docx. |
| Convert video to MP4 from minimal system (install ffmpeg + ffprobe verify) | **PASS** | 4.08s | Converted e2e_clip.y4m to e2e_clip.mp4. |
| Unpack a .7z archive from minimal system (install 7zip + verify extracted files) | **PASS** | 1.18s | Unpacked e2e_bundle.7z. |
| Show a PDF from minimal system (install poppler-utils + verify text/pages) | **PASS** | 2.45s | Opened e2e_doc.pdf. |
| Deliberately impossible goal gives honest explanation + concrete Linux alternatives | **PASS** | 0.01s | Apple-only apps (Final Cut Pro, Logic Pro, GarageBand, Xcode, iMessage) rely on closed macOS/Apple frameworks and cannot run natively on Linux. |
| Unseen goal: shrink photo (install ImageMagick on demand + verify PNG) | **PASS** | 1.73s | Made e2e_photo.png smaller (e2e_photo_small.png). |
| Unseen goal: convert Markdown to PDF (install pandoc + verify valid PDF) | **PASS** | 2.24s | Converted e2e_notes.md to PDF. |
| Unseen goals: inspect weird .xyz file (install file) + SHA-256 duplicate finder | **PASS** | 0.02s | Inspected e2e_mystery.xyz. | Found 1 duplicate group(s) in /tmp/e2e_dups. |
| Safety gate: unsafe curl|sh and rm / goals refused with 0 steps + safe alternatives | **PASS** | 0.01s | curl|sh blocked=True, rm / blocked=True |
| Rewind Anything (snapshot -> delete + change setting -> merge-mode rewind -> rewind-the-rewind) | **PASS** | 24.27s | restored=True, newer_kept=True, setting_reverted=True, undo_rewind=True |
| Ask for an App, Get an App (proven discovery + bwrap sandbox build + edit v2 + rollback v1) | **PASS** | 0.24s | proven=True, built=True (bwrap), edit_v2=True, rollback_v1=True |
| Borrow Power from the Network (encrypted redundant verify + cheater ban + Goal Engine) | **PASS** | 0.32s | g1=True, g2=True, verified=['e2e-good-1', 'e2e-good-2'], cheaters=['e2e-cheat'], ms=63.29 |
| Pick Up Where I Left Off (crash recovery + privacy filter + weak-PC guard + Goal Engine) | **PASS** | 0.03s | unclean=True, tabs=1, wins=0, tue=1, skipped_heavy=2, goal=True |
| Weeks Offline, Then Catch Up (delta + Ship LAN + 6-week TUF + freeze rejection) | **PASS** | 0.44s | delta_ok=True, applied=2, lan_hits=1, freeze_rej=True, tuf_6w_ok=True, goal=True |
| Weekly Privacy Receipt (Merkle verify + rogue observer + tamper catch + kill switch) | **PASS** | 0.13s | verify=True, tamper_caught=True, rogue_caught=True, kill_switch=True, goal=True |
| A Week in the Life (combined E2E across all 6 signature features) | **PASS** | 0.65s | rewind=20261226T004353Z-576392-manual, app=True/True, power=True, offline=True, receipt_ok=True, features=['apps_share', 'offline_lan', 'power', 'resume_handoff'] |
| Week-One Learning (Like a Pet): day 1->7 suggestions, weak-PC lean, non-destructive, EN/FR/RU | **PASS** | 0.0s | day7_sugs=2 strong_prewarm=['libreoffice', 'zotero'] weak_lean=True |
| Code Signing & Trust (MOK + SLSA provenance + reproducible + key ceremony dry-run) | **PASS** | 0.09s | mok=True, tamper=True, repro=True, prov=True, ceremony=True, ed25519=True |
| Ants Internet Bootstrap & NAT (anti-eclipse AddrMan + NAT classify + ZK relay + friend code) | **PASS** | 0.01s | eclipse_ok=True, nat_ok=True, zk_relay=True, friend_code=True |
| Hands-Free Voice Polish (tier wake/PTT, VAD/barge-in/follow-up, EN/FR/RU lang-ID, progress, 0 voice egress) | **PASS** | 0.07s | voices=True tier=True fw=0 lang=True flow=True priv0=True |
| First-run onboarding polish (skippable defaults, resume, redo setup, ready chips) | **PASS** | 0.02s | defaults=True resume=True redo=True lang=True steps=['language', 'voice', 'mode', 'ants', 'ready'] |
| Everyday peripherals autopilot (Bluetooth, print, displays, power, USB, phone, camera/mic) | **PASS** | 0.0s | bluetooth=True, display=True, low_battery=True, autorun=True, mtp=True, preview=True, print_real_or_explained=True, intents=True, chat=True |
| Encrypted backups + Phone Companion PWA (dedup, Ants shards, drill, X25519 QR pair, CSRF, revoke, ZK relay) | **PASS** | 3.73s | backup_dedup=True, drill_ok=True, phrase_ok=True, unauth_blocked=True, paired=True, csrf_enforced=True, relay_e2ee_zk=True, revoked=True |
| Family, guest and accessibility | **PASS** | 0.13s | chat_add_kid=True, switch_asks_pin=True, wrong_pin_rejected=True, pin_switch=True, private_dirs=True, guest_wiped=True, parent_approval=True, screen_time_chat=True, dns_nxdomain=True, a11y_chat=True, a11y_css=True, slow_speech_endpoint=True |
| Scenario AF: Self-Improvement Loop E2E (Observe -> Propose -> Sandbox -> Measure -> Apply/Reject/Rollback) | **PASS** | 0.24s |  |
| Scenario AG: Model Scout & Upgrades (Tiers, Signed Catalog, Resumable Download, Canary Rollback, Knowledge Transfer) | **PASS** | 1.25s |  |
| Scenario AH: Proton & Games Compatibility (Stores, Proton/DXVK/VKD3D, Anti-Cheat, Recipes, .exe Routing) | **PASS** | 0.14s |  |
| Scenario AI: Universal Open Anything & Struggle Helper | **PASS** | 0.17s |  |
| Scenario AJ: Ants Hive Blockchain & Verifiable Privacy Proof | **PASS** | 0.2s |  |
| Scenario AK: Breath Evolved Live Shell Integration & UX | **PASS** | 0.24s |  |
| Scenario AL: Chaos, Power-Loss, Disk-Full & 30-Day Offline Resilience | **PASS** | 0.13s |  |
| Scenario AM: Key Sealing & Security Audit Round 4 | **PASS** | 0.73s |  |
| 100% Local File Intelligence & Everyday Organizer (FTS5 + EN/FR/RU + Rewind cleanup/undo + dedup + receipt) | **PASS** | 0.09s | indexed=4 en_fr_ru=True undo_exact=True dedup=1 receipt_local=True |
| Secret-Safe Clipboard, Workspaces/Focus Modes & Local Automations (ADR 0072) | **PASS** | 0.14s | cb=True ws=True mode=True auto=True priv=True |
