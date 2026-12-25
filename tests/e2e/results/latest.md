# SiOS Stage 7 — Real End-to-End Proof Results

- **Run timestamp (UTC):** 2026-12-25T04:51:39.461978+00:00
- **Environment:** Debian GNU/Linux 13 (trixie) minimal chroot (mmdebstrap minbase, SIOS_GOALS_SIMULATE=0)
- **Result:** 20/20 scenarios passed
- **Total duration:** 76.59s

| Scenario | Status | Duration | Verification |
| --- | --- | --- | --- |
| Play local audio file from minimal system (install audio stack + player + verify playback) | **PASS** | 12.8s | Ready to play /tmp/e2e_song.wav. |
| Play song URL needing browser (ask preference -> install firefox-esr -> open headless) | **PASS** | 5.47s | Ready to open https://example.com. |
| Install Steam on demand (enable i386 multiarch + contrib/non-free + install steam-installer) | **PASS** | 17.73s | Steam is installed and ready. Please sign in to Steam in the official window (steam://open/main) — SiOS never stores your password. Once you're signed in, SiOS will continue. |
| Unseen task via Tier B script composer (safety check -> bwrap sandbox -> real execution) | **PASS** | 0.09s | Done. Your photos are zipped. |
| Whole-goal undo really removes installed packages (firefox-esr) and created files (photos.zip) | **PASS** | 2.23s | zip_removed=True, firefox_after_undo=False |
| Real self-improvement loop (observe -> propose -> bwrap sandbox -> 3 trials -> apply -> rollback) | **PASS** | 0.16s | status=applied, backend=restricted_tempdir, rollback=True |
| Scenario G: Local voice input pipeline (EN/FR/RU, wake, barge-in, suppression, privacy) | **PASS** | 0.03s | fallback=True, barge_in=True, en/fr/ru=True, suppressed=True, confirm=True |
| Open a .docx document from minimal system (install docx2txt + verify text) | **PASS** | 1.17s | Opened e2e_report.docx. |
| Convert video to MP4 from minimal system (install ffmpeg + ffprobe verify) | **PASS** | 3.89s | Converted e2e_clip.y4m to e2e_clip.mp4. |
| Unpack a .7z archive from minimal system (install 7zip + verify extracted files) | **PASS** | 1.24s | Unpacked e2e_bundle.7z. |
| Show a PDF from minimal system (install poppler-utils + verify text/pages) | **PASS** | 2.68s | Opened e2e_doc.pdf. |
| Deliberately impossible goal gives honest explanation + concrete Linux alternatives | **PASS** | 0.0s | Apple-only apps (Final Cut Pro, Logic Pro, GarageBand, Xcode, iMessage) rely on closed macOS/Apple frameworks and cannot run natively on Linux. |
| Unseen goal: shrink photo (install ImageMagick on demand + verify PNG) | **PASS** | 1.74s | Made e2e_photo.png smaller (e2e_photo_small.png). |
| Unseen goal: convert Markdown to PDF (install pandoc + verify valid PDF) | **PASS** | 2.0s | Converted e2e_notes.md to PDF. |
| Unseen goals: inspect weird .xyz file (install file) + SHA-256 duplicate finder | **PASS** | 0.02s | Inspected e2e_mystery.xyz. | Found 1 duplicate group(s) in /tmp/e2e_dups. |
| Safety gate: unsafe curl|sh and rm / goals refused with 0 steps + safe alternatives | **PASS** | 0.01s | curl|sh blocked=True, rm / blocked=True |
| Rewind Anything (snapshot -> delete + change setting -> merge-mode rewind -> rewind-the-rewind) | **PASS** | 24.69s | restored=True, newer_kept=True, setting_reverted=True, undo_rewind=True |
| Ask for an App, Get an App (proven discovery + bwrap sandbox build + edit v2 + rollback v1) | **PASS** | 0.23s | proven=True, built=True (restricted_tempdir), edit_v2=True, rollback_v1=True |
| Borrow Power from the Network (encrypted redundant verify + cheater ban + Goal Engine) | **PASS** | 0.39s | g1=True, g2=True, verified=['e2e-good-1', 'e2e-good-2'], cheaters=['e2e-cheat'], ms=168.56 |
| Pick Up Where I Left Off (crash recovery + privacy filter + weak-PC guard + Goal Engine) | **PASS** | 0.02s | unclean=True, tabs=1, wins=0, tue=1, skipped_heavy=2, goal=True |
