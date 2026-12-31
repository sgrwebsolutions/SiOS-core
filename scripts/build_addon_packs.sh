#!/usr/bin/env bash
# Build optional SiOS add-on packs (Upgrade 126 / ADR 0199).
#
# Produces, in $SIOS_ADDON_OUT_DIR (default /workspace/sios-addons):
#   sios-addon-wine-support.tar   wine64 core: tar of the wine/wine64 .deb closure
#                                 (only packages missing from the base ISO), fetched
#                                 in the background after install
#   sios-addon-wine32.tar         tar of the wine32:i386 .deb closure (i386 packages),
#                                 fetched only when a 32-bit .exe is opened
#   sios-addons.json              manifest listing packs with SHA-256 and size
#   SHA256SUMS                    checksums for the packs and the manifest
#
# The .deb files are already compressed, so the tar is stored uncompressed.
# Prepared base prefixes are NOT shipped: the base squashfs measured ~332 MiB
# (win64) while local wineboot -i takes ~12-14 s, so SiOS initialises the base
# locally in the background after installing the core pack.
#
# SIOS_BASE_ISO: base ISO whose package list decides which dependencies the
# target already has (default /workspace/sios-iso/sios-0.2.0-stage5-amd64.iso).
#
# Publishing (not done by this script): attach these files to the GitHub release
# that carries the ISO (e.g. v0.2.3-beta).
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
OUT_DIR="${SIOS_ADDON_OUT_DIR:-}"
WORK="${SIOS_ADDON_WORK_DIR:-}"
BASE_ISO="${SIOS_BASE_ISO:-}"
[ -n "$OUT_DIR" ] || OUT_DIR=/workspace/sios-addons
[ -n "$WORK" ] || WORK=/tmp/sios-addon-work
[ -n "$BASE_ISO" ] || BASE_ISO=/workspace/sios-iso/sios-0.2.0-stage5-amd64.iso
VERSION="$(python3 -c "import sys; sys.path.insert(0, '$REPO_ROOT/src'); import sios; print(sios.__version__)")"

rm -rf "$WORK"
mkdir -p "$WORK/debs64" "$WORK/debs32" "$OUT_DIR"

echo "==> Resolving Wine dependency closures (no recommends)..."
if ! dpkg --print-foreign-architectures | grep -qx i386; then
  echo "i386 architecture must be enabled on the build host" >&2
  exit 1
fi
resolve() {
  apt-cache depends --recurse --no-recommends --no-suggests --no-conflicts \
    --no-breaks --no-replaces --no-enhances "$@" \
    | awk '!/^ / && !/^</ {print}' | sort -u
}
resolve wine wine64 > "$WORK/closure64.txt"
resolve wine32:i386 > "$WORK/closure32.txt"

echo "==> Reading base ISO package list..."
: > "$WORK/base_pkgs.txt"
if [ -f "$BASE_ISO" ]; then
  mkdir -p "$WORK/iso"
  7z e -y -o"$WORK/iso" "$BASE_ISO" live/filesystem.squashfs >/dev/null
  unsquashfs -q -f -d "$WORK/iso/root" "$WORK/iso/filesystem.squashfs" var/lib/dpkg/status >/dev/null
  python3 - "$WORK/iso/root/var/lib/dpkg/status" "$WORK/base_pkgs.txt" <<'PY'
import sys
iso = set()
for blk in open(sys.argv[1], errors="replace").read().split("\n\n"):
    d = {}
    for ln in blk.splitlines():
        if ":" in ln and not ln.startswith(" "):
            k, v = ln.split(":", 1)
            d[k] = v.strip()
    if d.get("Package") and "installed" in d.get("Status", ""):
        iso.add(d["Package"])
# Wine itself is an add-on, never part of the base.
iso -= {"wine", "wine64", "wine32", "libwine"}
open(sys.argv[2], "w").write("\n".join(sorted(iso)) + "\n")
print(len(iso), "base packages")
PY
else
  echo "WARNING: base ISO $BASE_ISO not found; keeping only Wine packages in the core pack" >&2
fi

python3 - "$WORK" <<'PY'
import subprocess, sys
from pathlib import Path
work = Path(sys.argv[1])
base = set((work / "base_pkgs.txt").read_text().split())
def real(names):
    out = []
    for n in names:
        if subprocess.run(["apt-cache", "show", n], capture_output=True, text=True).stdout.strip():
            out.append(n)
    return out
wine_names = {"wine", "wine64", "wine32", "libwine"}
c64 = real((work / "closure64.txt").read_text().split())
core = [n for n in c64 if n.split(":")[0] not in base or n.split(":")[0] in wine_names]
c32 = real((work / "closure32.txt").read_text().split())
# 32-bit support: every i386 package of the wine32 closure (the base ISO has no i386 libs),
# plus any non-i386 wine32 dependency missing from the base and from the core pack.
w32 = [n for n in c32 if n.endswith(":i386")]
w32 += [n for n in c32 if not n.endswith(":i386") and n.split(":")[0] not in base and n not in core]
(work / "core.txt").write_text("\n".join(sorted(set(core))) + "\n")
(work / "w32.txt").write_text("\n".join(sorted(set(w32))) + "\n")
print(len(set(core)), "core packages;", len(set(w32)), "wine32 packages")
PY

echo "==> Downloading .deb files..."
(cd "$WORK/debs64" && xargs -a "$WORK/core.txt" apt-get download -qq)
(cd "$WORK/debs32" && xargs -a "$WORK/w32.txt" apt-get download -qq)

pack() {  # pack <debdir> <stagedir> <outfile>
  local debdir="$1" stage="$2" out="$3"
  rm -rf "$stage"; mkdir -p "$stage/debs"
  cp "$debdir"/*.deb "$stage/debs/"
  tar -C "$stage" --owner=0 --group=0 --numeric-owner -cf "$out" debs
}
echo "==> Creating pack archives..."
pack "$WORK/debs64" "$WORK/core" "$OUT_DIR/sios-addon-wine-support.tar"
pack "$WORK/debs32" "$WORK/w32" "$OUT_DIR/sios-addon-wine32.tar"

python3 - "$OUT_DIR" "$VERSION" <<'PY'
import hashlib, json, sys
from pathlib import Path
out, version = Path(sys.argv[1]), sys.argv[2]
def info(name, fname, desc):
    p = out / fname
    return {"name": name, "file": fname, "sha256": hashlib.sha256(p.read_bytes()).hexdigest(),
            "size": p.stat().st_size, "format": "deb-tar", "description": desc}
manifest = {"schema": 1, "version": version, "packs": [
    info("wine-support", "sios-addon-wine-support.tar",
         "Windows app support core (Wine 64-bit .deb packages); base prefix initialised locally"),
    info("wine32", "sios-addon-wine32.tar",
         "32-bit Windows app support (wine32 and i386 .deb packages), fetched on first 32-bit program"),
]}
(out / "sios-addons.json").write_text(json.dumps(manifest, indent=2) + "\n")
PY
(cd "$OUT_DIR" && sha256sum sios-addon-wine-support.tar sios-addon-wine32.tar sios-addons.json > SHA256SUMS)
ls -l "$OUT_DIR"
cat "$OUT_DIR/SHA256SUMS"
