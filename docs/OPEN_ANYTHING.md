# Open anything

The user says "open this", "run setup.exe" or "I need Photoshop", and SiOS
finds a way by itself. It does not build a new system to open things: if a
Linux way exists, it uses it; if not, it tries Windows compatibility (Wine)
or a good alternative. It never just says "error": it either opens the
thing or explains the closest option in one friendly sentence.

## How it decides

1. **Detect.** Is it a file or an app name? For files, the content
   (magic bytes) and the extension say what it is: Windows .exe/.msi,
   Mac .dmg/.pkg/.app, AppImage, .deb, Flatpak reference, PDF, text,
   office documents, images, audio, video, archives, folders.
2. **Recipe first.** If SiOS already opened this kind of thing
   successfully, it reuses the saved recipe. If the Hive is on, it also
   looks for a sealed recipe for this target only.
3. **Ladder, cheapest and most native first:**
   - an app already installed (desktop defaults, xdg-open, known native apps);
   - a native package from the official distro repository (apt);
   - a known Linux equivalent (for example Photoshop → GIMP, or the Linux
     version of the same app, such as PuTTY);
   - Wine for Windows programs, in a separate Wine prefix per app;
   - a web version or the closest alternative, explained in one sentence.
4. **Verify.** After starting, SiOS checks that it worked: a new window
   appeared (error windows do not count), the process is still alive after
   a few seconds, or it finished normally. Without a screen, it checks the
   file with a native command-line tool (for example pdftotext). If a
   strategy fails, it tries the next one.
5. **Learn.** A verified success is saved as a local recipe in
   `$SIOS_HOME/opener/recipes.json`: what was detected, the strategy and
   settings, and the hardware class it was verified on.

### Mac files

Apple's license does not allow running macOS on non-Apple hardware, and
the Darling project is not mature enough. For .dmg/.pkg/.app, SiOS looks
for the same app's Linux version (or a Windows version through Wine), or
suggests the best alternative, and says so honestly in one line.

## Safety

- Installs from trusted sources (official distro repository, Wine from the
  distro) happen without asking at every step. Every install and every new
  Wine prefix is journaled, so `sios undo` reverts it.
- A downloaded Windows program asks **once**, in plain words: "setup.exe is
  a Windows program from a download. May I run it in a protected space?"
  Downloaded .deb packages and unknown Linux programs also ask once.
- Windows programs run in a **per-app Wine prefix**. When bubblewrap is
  available, they also run in a bubblewrap sandbox: the system is
  read-only, the home folder (including ~/.ssh) is hidden, and only the
  program's own folder and its SiOS-managed folder are writable.
  `sios open <file> --explain` shows the isolation level reached.
- The existing refusal rules stay in place (for example dangerous shell
  commands are still refused).

Isolation limits: network is still available inside the sandbox, the X
display is shared (needed to show windows), and IPC is shared because Wine
windows use X shared memory. If bubblewrap is missing, only the per-app
Wine prefix is used, and `--explain` says so.

## Hive recipes

Recipes can be shared as a Hive packet of type `recipe`. A recipe is data
only, checked against a declarative schema:

- allowed strategy names only;
- package names must be valid and exist in the repository;
- Wine settings from an allowlist (`arch`, `windows_version`);
- no commands, scripts or extra fields.

Recipe packets go through the same scrubber, signatures, hash-chained log,
verification packets and weak/mid/strong quorum as improvements. Recipes
are only looked up when the user asks to open something, and only for that
target. A sealed recipe lets SiOS skip trial and error; it is still
verified locally when used.

## Use

```bash
sios open Downloads/notes.txt
sios open Downloads/setup.exe --explain
sios open "I need Photoshop"
sios recipes
```

In chat: "open notes.txt", "run setup.exe", "I need Photoshop".

## Real test on the development machine

Debian 13, 8 cores, 15 GB RAM, no GPU, X display available. Wine 10.0 was
installed from apt (plus wine32 for 32-bit programs).

| Request | Result |
| --- | --- |
| `sios open a57d80.txt` | Opened with LibreOffice Writer (window "a57d80.txt — LibreOffice Writer") |
| `sios open sample.pdf` | Opened with Google Chrome, the default PDF app |
| `sios open putty.exe` (official PuTTY 64-bit) | PuTTY has a Linux version, so SiOS installed it from apt and opened "PuTTY Configuration" |
| `sios open HelloSiOS.exe` (64-bit Windows program built with mingw) | Ran through Wine in a bubblewrap sandbox; it wrote its message file and showed its window |
| `sios open 7z-x64.exe` (official 7-Zip 24.09, 32-bit installer) | Ran through Wine in a bubblewrap sandbox; window "7-Zip 24.09 (x64) Setup" appeared |
| `sios open SampleApp.dmg` | "Mac apps can't run on Linux …", with the closest option |
| headless (`DISPLAY=`) .pdf and .txt | Checked with pdftotext / readable text, with a friendly note that there is no screen |

Inside the sandbox, `/home/box` and `/root` were empty, the program's
folder was writable, and `/etc` was read-only.

## Hardened Open-Anything (ADR 0039)

- **Magic-byte & PE/archive inspection:** `src/sios/opener/detect.py` inspects magic bytes (plus optional `libmagic`), PE 32/64/.NET/installer/Authenticode signatures, nested archives, macOS `.dmg`/`.app` `Info.plist`, odd formats (fonts, eBooks, CAD/3D, RAW, HEIC, PSD/XCF, ISO/IMG, torrents, ICS/VCF, subtitles), and unknown binary hexdumps.
- **Safety Gate & Sandboxing:** `src/sios/opener/security.py` blocks zip bombs, ZipSlip path traversal, polyglots, mislabeled executables, and malicious `.lnk`/`.bat`/`.ps1` droppers; untrusted Windows programs run in `bwrap` (hidden `$HOME`, network on-ask) with `systemd-run` cgroups v2 memory/CPU limits.
- **Program Decision Ladder:** `src/sios/opener/ladder.py` walks native Linux/Flatpak -> web app -> sandboxed Wine (auto `winetricks` + Hardware Autopilot DXVK) -> Proton for games -> isolated Bottles prefix -> honest VM fallback, with crash/timeout auto-fallback, local recipe learning (opt-in Ants sharing only), manual `open_with()`, power-user `inspect_wine_prefix()`, and journal prefix undo.

## Real Wine proof (ADR 0044)

`tests/e2e/wine_real.sh` runs real Windows binaries through `hardened_open`. The sandbox recreates usr-merge symlinks, keeps IPC for X11, binds the X11 socket only for GUI programs, and applies cgroup v2 limits even when `systemd-run --user` has no user bus. If Bottles is not installed, a crash falls back to a fresh Wine prefix and says so.

## Universal macOS .dmg, Linux packages, archive safety & Struggle Helper (ADR 0066)

- **macOS `.dmg` / `.pkg` / `.app` (`src/sios/opener/universal.py`):** Lists members via `7z l -slt` with strict path-traversal rejection, extracts `Contents/Info.plist` in a `0700` sandbox, parses bundle name/ID/version via `plistlib`, and resolves in priority order: **(a) native Linux equivalent -> (b) web/PWA fallback -> (c) Darling -> (d) guided fallback**.
- **Linux packages & portables:** `.AppImage` runs safely without FUSE crashes (`--appimage-extract-and-run` + `APPIMAGE_EXTRACT_AND_RUN=1`), alongside `.deb`, `.rpm`, and `.flatpakref`.
- **Archive & magic-byte safety:** Zip/tar path-traversal and zip-bomb caps run before extraction; magic-byte inspection catches extension mismatches; unknown formats can synthesize a sandbox-tested viewer via `SelfImprovementLoop`.
- **Manual Mode Struggle Helper:** Gently asks **"Do you want some help?"** (EN/FR/RU) -> confirms **"<X> — is this what you wanted to do?"** -> executes with a Rewind checkpoint, zero cloud egress, suppression for DND / Privacy Mode / Family boundaries, and a `struggle_helper` section in the signed Weekly Privacy Receipt.

## Reliability improvements (ADR 0196)

- **Archives with programs:** when a .zip, .7z or .rar contains a program such as
  `setup.exe`, SiOS extracts it safely and asks "This archive contains setup.exe —
  run it?". Saying "yes" runs it through the normal safety checks.
- **Android and Java:** .apk files are explained (Waydroid, or a Linux/web
  version). .jar files run with Java after asking; if Java is missing, SiOS says so.
- **Windows scripts:** .bat and .ps1 files are explained and not run automatically.
- **Names:** files with spaces, parentheses or unicode in the name open from chat,
  with or without quotes.
- **"open the installer I just downloaded":** opens the newest installer in
  Downloads or Desktop; if two were downloaded recently, SiOS asks which one.
- **References:** "open it", "run it" and "run the other one" work after a file list.
- **Wine missing:** SiOS installs Wine only through the approved install path. If
  app installs are turned off, or the PC is offline, it says so and installs nothing.
- **Low disk:** before creating a Wine space or extracting an archive, SiOS checks
  free space and explains if there is not enough.
- **AppImage:** a downloaded AppImage without the executable bit is made runnable
  for the owner.
- **Mac files:** when the contents can be listed, SiOS says what is inside and
  whether documents can be unpacked. Mac programs still cannot run on Linux.
- **Disguised programs:** a refusal now includes a next step.

## Real Wine proof and real offline detection (Upgrade 124, ADR 0197)

- **Real Wine execution:** Open Anything is verified end-to-end with real Wine inside
  the QEMU-installed ISO (installing Wine via the real approved `app-install` path,
  running test-time cross-compiled Windows console and GUI `.exe` binaries plus a
  pinned-SHA-256 open-source portable Windows binary through `RealSystem` and
  bubblewrap, verifying per-app prefix, output capture, XWayland GUI window, and undo
  journal).
- **Sandbox X11 auth:** bubblewrap read-only binds `$XAUTHORITY` when present so
  sandboxed Wine GUI windows connect cleanly to X11/XWayland.
- **Real offline detection:** before attempting an on-demand Wine install, SiOS checks
  `sios.offline.connectivity` (explicit overrides, NetworkManager state, kernel
  default route, and — in Connected mode only — a <=250 ms TCP check to the mother
  repository host).
- **Clear permission reply:** when Wine is missing and automatic app installs are
  turned off, SiOS explains how to turn them on in Control Center and asks you to
  open the file again once enabled, without awkward follow-up prompts.

## Lightweight Wine spaces (Upgrade 125, ADR 0198)

- **Shared base + CoW layers:** SiOS initializes one shared read-only Wine base
  prefix per `(arch, wine_version)` under `$SIOS_HOME/opener/wine/_bases/`,
  and gives each Windows app a thin copy-on-write layer (preferring unprivileged
  bubblewrap `overlayfs`, then `reflink` on btrfs/xfs, then a `hardlink`
  farm with `0444` system DLLs and per-app mutable registry copies, else a
  full `copy`). Existing legacy prefixes keep working untouched.
- **Per-app isolation & undo:** Apps cannot modify the shared base or each
  other's files. `sios undo` removes only the app's layer and keeps the base
  and other apps intact.
- **Background pre-warming:** When Wine is installed and the computer is idle
  and comfortable (never on weak PCs while active, never on low battery), SiOS
  can pre-warm the base prefix at `ionice -c 3` and `nice -n 19`.
- **32-bit Windows programs:** PE32 headers are detected automatically; if
  `wine32` is missing, SiOS asks once and installs it through the approved
  `app-install` path (enabling `i386` multiarch), using a separate `win32`
  base prefix.

## Windows app support add-on (Upgrade 126, ADR 0199)

The ISO does not include Wine. After install, SiOS can fetch an optional
Windows app support add-on from the same GitHub release as the ISO.

- The core pack (`sios-addon-wine-support.tar`, about 221 MB) contains the
  wine64 packages that are not already on the ISO. It is checked with SHA-256
  and refused if the checksum does not match.
- The prepared Wine base is created on the computer after the pack is
  installed, instead of being downloaded.
- A 32-bit Windows program fetches a second pack (`sios-addon-wine32.tar`,
  about 202 MB) the first time it is opened.
- Background download happens only in Connected mode, when online, when
  "Let SiOS install and set up apps for me" is on, and when the computer is
  not a weak tier with the user active, and not on low battery. On a small
  machine (2 CPUs or under 4 GB RAM) while someone is using it, SiOS waits.
  Opening a Windows program can still fetch the add-on after the user agrees.
