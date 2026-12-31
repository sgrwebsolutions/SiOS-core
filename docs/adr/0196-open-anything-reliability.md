# ADR 0196: Open Anything reliability (Upgrade 123)

## Status

Accepted.

## Context

New beta testers say "open setup.exe" or double-click a download and expect it
to work, or to get one clear next step. A frozen 38-case bench
(`tests/bench/open_anything_bench_u123.py`) showed gaps:

- Android .apk and Java .jar files got a generic "couldn't open" reply in chat.
- Archives that contain a program (zip/7z/rar with setup.exe) were extracted
  silently, without offering to run the program.
- A Windows program disguised as an image was refused without a next step.
- File names with spaces, parentheses or unicode ("My Setup (2).exe") were
  treated as app names in chat.
- When Wine was missing and app installs were turned off, the simulated
  install path did not honour the permission.
- Offline and low-disk situations were not detected before installing Wine or
  extracting.
- "open the installer I just downloaded" was treated as an app request.
- "run the other one" was not understood as a reference.

## Decision

- New helper module `src/sios/opener/reliability.py`: free-disk checks, offline
  detection, archive listing (zip via zipfile, 7z/rar via 7z or bsdtar, listing
  only), recent installer lookup, and lookup of file names with spaces or
  unicode.
- The opener (`resolve.py`) now:
  - explains Android apps and offers Waydroid or a Linux/web version;
  - runs Java programs with Java after asking, or says Java is missing and how
    to get it;
  - explains Windows .bat/.ps1 scripts and does not run them automatically;
  - peeks inside archives and, when they contain a program, extracts safely and
    asks "This archive contains setup.exe — run it?";
  - refuses to install Wine when offline or when "Let SiOS install and set up
    apps for me" is off, and says why;
  - checks free disk space before creating a Wine prefix or extracting;
  - sets the owner executable bit on downloaded AppImages;
  - adds an honest note about what is inside a Mac disk image when it can be
    listed;
  - adds a next step to refusals of disguised programs.
- Chat (`chat_router.py`) resolves "open the installer I just downloaded" to the
  most recent installer in Downloads/Desktop, asks which one when two were
  downloaded recently, and finds files whose names contain spaces, parentheses
  or unicode. These routes still go through the normal safety checks.
- Conversation context (`conversation_context.py`) remembers the program inside
  an extracted archive so "yes" runs it through the normal router, and accepts
  "run the other one" / "run it" as references.

## Safety

- Nothing untrusted runs without the existing checks: archive members are
  opened only through the normal router after "yes", and disguised executables
  are still refused.
- Wine installs still use the approved install path and its permission.
- No sudo, shell=True, eval or exec was added.

## Consequences

Bench: 24/38 before, 38/38 after. Limits: .rar listing depends on 7z/bsdtar;
Mac disk images can be listed only when 7-Zip can read them; Android apps need
Waydroid; real Wine installers and real downloads were not exercised on
hardware.
