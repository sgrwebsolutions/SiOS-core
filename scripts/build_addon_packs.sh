#!/usr/bin/env bash
# Build optional SiOS add-on packs (Upgrade 126 / ADR 0199).
#
# Produces, in $SIOS_ADDON_OUT_DIR (default /workspace/sios-addons):
#   sios-addon-wine-support.tar   gzip-compressed tar: Wine 64-bit + 32-bit .deb dependency closure extracted
#                                 for unprivileged use, plus sanitized prepared base prefixes
#   sios-addons.json              manifest listing packs with SHA-256 and size
#   SHA256SUMS                    checksums for the pack and the manifest
#
# Publishing (not done by this script): attach these three files to the GitHub release
# that carries the ISO (e.g. v0.2.3-beta). SiOS fetches
#   <release>/sios-addons.json and <release>/sios-addon-wine-support.tar
# and verifies the SHA-256 from the manifest before installing.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
OUT_DIR="${SIOS_ADDON_OUT_DIR:-/workspace/sios-addons}"
WORK="${SIOS_ADDON_WORK_DIR:-/tmp/sios-addon-work}"
VERSION="$(python3 -c "import sys; sys.path.insert(0, '$REPO_ROOT/src'); import sios; print(sios.__version__)")"

rm -rf "$WORK"
mkdir -p "$WORK/debs" "$WORK/stage/root" "$WORK/stage/wine-base" "$OUT_DIR"

echo "==> Resolving Wine dependency closure (wine, wine64, wine32:i386, no recommends)..."
if ! dpkg --print-foreign-architectures | grep -qx i386; then
  echo "i386 architecture must be enabled on the build host" >&2
  exit 1
fi
python3 - "$WORK/closure.txt" <<'PY'
import subprocess, sys
# Walk hard dependencies (including Pre-Depends) so already-installed Wine is included.
out = subprocess.run(
    ["apt-cache", "depends", "--recurse", "--no-recommends", "--no-suggests", "--no-conflicts",
     "--no-breaks", "--no-replaces", "--no-enhances", "wine", "wine64", "wine32:i386"],
    capture_output=True, text=True, check=True,
).stdout
names = set()
for line in out.splitlines():
    if line.startswith(" ") or line.startswith("<"):
        continue
    names.add(line.strip())
real = []
for n in sorted(names):
    if subprocess.run(["apt-cache", "show", n], capture_output=True, text=True).stdout.strip():
        real.append(n)
pkgs = real
open(sys.argv[1], "w").write("\n".join(pkgs) + "\n")
print(len(pkgs), "packages in closure")
PY

echo "==> Downloading .deb files..."
(cd "$WORK/debs" && xargs -a "$WORK/closure.txt" apt-get download -qq)

echo "==> Extracting .deb files into the pack root..."
for deb in "$WORK"/debs/*.deb; do
  dpkg-deb -x "$deb" "$WORK/stage/root"
done
mkdir -p "$WORK/stage/root/usr/bin" "$WORK/stage/root/etc/alternatives"
if [ ! -e "$WORK/stage/root/usr/bin/wine" ]; then
  ln -sf /etc/alternatives/wine "$WORK/stage/root/usr/bin/wine"
fi
if [ -e "$WORK/stage/root/usr/bin/wine-stable" ] || [ -L "$WORK/stage/root/usr/bin/wine-stable" ]; then
  ln -sf /usr/bin/wine-stable "$WORK/stage/root/etc/alternatives/wine"
fi
rm -rf "$WORK/stage/root/usr/share/doc" "$WORK/stage/root/usr/share/man" "$WORK/stage/root/usr/share/lintian"

echo "==> Preparing sanitized base prefixes..."
builder="$(id -un)"
for arch in win64 win32; do
  bdir="$WORK/stage/wine-base/$arch"
  mkdir -p "$bdir"
  WINEPREFIX="$bdir/prefix" WINEARCH="$arch" WINEDEBUG=-all WINEDLLOVERRIDES='mscoree,mshtml=' \
    wineboot -i > "$WORK/wineboot-$arch.log" 2>&1 || true
  wineserver -w >/dev/null 2>&1 || true
  # wineserver rewrites the registry when it exits, which would undo the
  # sanitization below. Wait until the registry files stop changing.
  prev=""
  stable=0
  for _ in $(seq 1 90); do
    cur="$(stat -c '%Y %s' "$bdir/prefix/system.reg" "$bdir/prefix/user.reg" 2>/dev/null || true)"
    if [ -n "$cur" ] && [ "$cur" = "$prev" ]; then
      stable=$((stable + 1))
      [ "$stable" -ge 4 ] && break
    else
      stable=0
    fi
    prev="$cur"
    sleep 2
  done
  for _ in $(seq 1 60); do
    [ -f "$bdir/prefix/system.reg" ] && break
    sleep 2
  done
  if [ ! -f "$bdir/prefix/system.reg" ]; then
    echo "ERROR: base prefix $arch was not created" >&2
    exit 1
  fi
  rm -f "$bdir/prefix/wineserver"
  if [ "$builder" != "sios" ] && [ -d "$bdir/prefix/drive_c/users/$builder" ]; then
    mv "$bdir/prefix/drive_c/users/$builder" "$bdir/prefix/drive_c/users/sios"
  fi
  if [ -d "$bdir/prefix/drive_c/users/sios" ]; then
    find "$bdir/prefix/drive_c/users/sios" -type l -lname "/home/$builder/*" | while IFS= read -r link; do
      tgt="$(readlink "$link")"
      ln -sfn "/home/sios/${tgt#/home/$builder/}" "$link"
    done
  fi
  python3 - "$bdir/prefix" "$builder" <<'PY'
import sys
from pathlib import Path
prefix, builder = Path(sys.argv[1]), sys.argv[2]
for name in ("system.reg", "user.reg", "userdef.reg"):
    p = prefix / name
    if not p.is_file():
        continue
    text = p.read_text(encoding="utf-8", errors="surrogateescape")
    if builder != "sios":
        text = text.replace(f"/home/{builder}/", "/home/sios/")
        text = text.replace(f"\\\\users\\\\{builder}", "\\\\users\\\\sios")
        text = text.replace(f'"{builder}"', '"sios"')
    lines = [ln for ln in text.splitlines(keepends=True) if "sand-box" not in ln]
    p.write_text("".join(lines), encoding="utf-8", errors="surrogateescape")
    check = p.read_text(encoding="utf-8", errors="surrogateescape")
    if "sand-box" in check or (builder != "sios" and ("users\\\\" + builder) in check):
        raise SystemExit(f"sanitization failed for {p}")
PY
  wver="$(wine --version 2>/dev/null | awk '{print $1}')"
  printf '{"arch": "%s", "wine_version": "%s", "ready": true, "source": "addon"}\n' "$arch" "${wver:-wine}" > "$bdir/meta.json"
  chmod -R a+rX,go-w "$bdir"
  du -sh "$bdir"
done

echo "==> Creating pack archive..."
PACK="$OUT_DIR/sios-addon-wine-support.tar"
rm -f "$PACK"
tar -C "$WORK/stage" --owner=0 --group=0 --numeric-owner -cf - root wine-base | gzip -6 -n > "$PACK"
SHA="$(sha256sum "$PACK" | awk '{print $1}')"
SIZE="$(stat -c%s "$PACK")"
python3 - "$OUT_DIR/sios-addons.json" "$VERSION" "$SHA" "$SIZE" <<'PY'
import json, sys
path, version, sha, size = sys.argv[1:5]
manifest = {
    "schema": 1,
    "version": version,
    "packs": [{
        "name": "wine-support",
        "file": "sios-addon-wine-support.tar",
        "sha256": sha,
        "size": int(size),
        "description": "Optional Windows app support (Wine 64-bit and 32-bit, prepared base prefixes)",
    }],
}
open(path, "w").write(json.dumps(manifest, indent=2) + "\n")
PY
(cd "$OUT_DIR" && sha256sum sios-addon-wine-support.tar sios-addons.json > SHA256SUMS)
echo "==> Add-on pack: $PACK ($SIZE bytes)"
cat "$OUT_DIR/SHA256SUMS"
