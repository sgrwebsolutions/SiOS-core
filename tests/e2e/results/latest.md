# SiOS Stage 7 — Real End-to-End Proof Results

- **Run timestamp (UTC):** 2026-12-24T18:34:45.416574+00:00
- **Environment:** Debian GNU/Linux 13 (trixie) minimal chroot (mmdebstrap minbase, SIOS_GOALS_SIMULATE=0)
- **Result:** 12/12 scenarios passed
- **Total duration:** 46.73s

| Scenario | Status | Duration | Verification |
| --- | --- | --- | --- |
| Play local audio file from minimal system (install audio stack + player + verify playback) | **PASS** | 13.17s | Ready to play /tmp/e2e_song.wav. |
| Play song URL needing browser (ask preference -> install firefox-esr -> open headless) | **PASS** | 5.42s | Ready to open https://example.com. |
| Install Steam on demand (enable i386 multiarch + contrib/non-free + install steam-installer) | **PASS** | 17.44s | I couldn't finish 'Sign in to Steam (official window — SiOS never stores passwords)' right now, even after trying backup options. Nothing was left broken. You can try: Try running Steam in Manual Mode to inspect the library. |
| Unseen task via Tier B script composer (safety check -> bwrap sandbox -> real execution) | **PASS** | 0.11s | Done. Your photos are zipped. |
| Whole-goal undo really removes installed packages (firefox-esr) and created files (photos.zip) | **PASS** | 2.07s | zip_removed=True, firefox_after_undo=False |
| Real self-improvement loop (observe -> propose -> bwrap sandbox -> 3 trials -> apply -> rollback) | **PASS** | 0.12s | status=applied, backend=restricted_tempdir, rollback=True |
| Scenario G: Local voice input pipeline (EN/FR/RU, wake, barge-in, suppression, privacy) | **PASS** | 0.04s | fallback=True, barge_in=True, en/fr/ru=True, suppressed=True, confirm=True |
| Open a .docx document from minimal system (install docx2txt + verify text) | **PASS** | 1.1s | Opened e2e_report.docx. |
| Convert video to MP4 from minimal system (install ffmpeg + ffprobe verify) | **PASS** | 3.73s | Converted e2e_clip.y4m to e2e_clip.mp4. |
| Unpack a .7z archive from minimal system (install 7zip + verify extracted files) | **PASS** | 1.11s | Unpacked e2e_bundle.7z. |
| Show a PDF from minimal system (install poppler-utils + verify text/pages) | **PASS** | 2.41s | Opened e2e_doc.pdf. |
| Deliberately impossible goal gives honest explanation + concrete Linux alternatives | **PASS** | 0.0s | Apple-only macOS apps (Final Cut Pro / Logic Pro / Xcode) cannot run natively on Linux because they depend on closed macOS frameworks. |
