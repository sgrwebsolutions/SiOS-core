# ADR 0199: Fast first Windows app (Upgrade 126)

## Status

Accepted (revised 31 Dec 2026: add-on packs instead of shipping Wine in the ISO).

## Context

After Upgrade 125 (ADR 0198), each Windows app used a thin copy-on-write layer
over one shared base prefix, so later launches were fast (about 3 s in the
QEMU-installed ISO). The first-ever Windows app on a fresh install still took
about 249 s in QEMU, because SiOS installed Wine through the approved install
path and initialized the shared base prefix at that moment.

An earlier draft shipped Wine, wine32 and prepared base prefixes inside the ISO.
That grew the ISO from about 1.19 GB to about 1.70 GB. The owner decided that the
ISO carries only necessities, so Wine support is delivered as an optional add-on
pack instead.

## Decision

1. **Lean ISO**: `scripts/build_iso.sh` does not install Wine or prepared bases.
   The ISO stays about 1.19 GB.
2. **Add-on packs** (`scripts/build_addon_packs.sh`): two uncompressed tars of
   `.deb` files (the debs are already compressed, so recompressing the tar does
   not shrink them usefully).
   - `sios-addon-wine-support.tar`: the `wine64` dependency closure minus
     packages already on the slim ISO. About 221 MB.
   - `sios-addon-wine32.tar`: wine32 and its i386 dependencies. About 202 MB.
     Fetched only when the first 32-bit Windows program is opened.
   Prepared base prefixes are not shipped. A win64 base squashfs was about
   332 MB, while local `wineboot -i` took about 12-14 s, so the base is
   initialised locally after the core pack is installed.
   `dpkg-deb -x` does not run maintainer scripts. After extraction SiOS writes
   Debian's `/usr/bin/wine` launcher (a symlink straight to `wine64` fails with
   "could not exec the wine loader") and copies `zlib1.dll` from
   `libz-mingw-w64` the same way libwine's postinst does.
   The build also writes `sios-addons.json` (pack name, file, size, SHA-256) and
   `SHA256SUMS`.
3. **Publishing**: the three files are attached to the same GitHub release as the
   ISO. SiOS looks for them at
   `https://github.com/sgrwebsolutions/SiOS-core/releases/download/v<version>-beta/`
   (override for testing: `SIOS_ADDON_BASE_URL`). Publishing is a manual release
   step; the build script does not upload anything.
4. **Background fetch** (`src/sios/opener/addon_packs.py`,
   `src/sios/opener/wine_ready.py`): shortly after session start a detached
   helper downloads the manifest and the pack only when Connected mode is on, the
   PC is online, "Let SiOS install and set up apps for me" is on, and the comfort,
   weak-tier and low-battery guards allow it. The pack is accepted only if its
   SHA-256 matches the manifest; otherwise it is discarded (fail closed).
   Extraction rejects absolute paths, `..`, hardlinks and symlinks that escape
   the pack, and installs atomically into `$SIOS_HOME/addons/wine-support`.
   The win64 base prefix is then initialised locally inside the add-on sandbox.
5. **Use without root**: when system Wine is absent, the sandbox overlays the
   extracted add-on read-only over `/usr` with bubblewrap. Nothing is installed
   system-wide.
6. **Foreground open**: opening a Windows program first asks the user, joins any
   background preparation, and only then fetches the add-on if it is still
   missing and the same rules allow it.
7. **Honest status**: Control Center and chat ("Is Windows app support ready?")
   show progress such as "Getting Windows app support ready… 60%". When the PC
   is offline, in Local mode, or automatic app installs are off, opening a
   Windows program explains why support is not there yet and what to do next
   (connect later, switch to Connected mode, or turn the setting on). Nothing is
   run in those cases.

## Safety

- Downloads only over https (plain http only to localhost for tests).
- SHA-256 verified before install; mismatches are deleted.
- No download in Local mode, offline, or with automatic app installs off.
- No sudo, shell=True, eval or exec in src; Control Center uses textContent.

## Consequences

- The ISO stays lean; Windows support costs a separate download after install.
- Until the add-on packs are published as release assets, the background fetch
  fails cleanly, and opening a Windows program reports that Windows app support
  could not be fetched ("Nothing was run") instead of installing Wine through apt.
- Users who keep Local mode never get the add-on automatically.

See the upgrade notes for measured sizes and first-launch timings.
