#!/usr/bin/env bash
# Repeatable Real End-to-End Proof runner for SiOS Stage 7 (ADR 0023).
# Builds/reuses a minimal Debian 13 (trixie) rootfs under /workspace/sios-e2e
# and runs all 5 real-execution Goal Engine scenarios inside a fresh chroot copy.
# Skips cleanly (exit 0) if chroot/mmdebstrap capability is unavailable.

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
E2E_DIR="${SIOS_E2E_DIR:-/workspace/sios-e2e}"
BASE_ROOTFS="$E2E_DIR/base-rootfs"
RUN_ROOTFS="$E2E_DIR/run-rootfs"
RESULTS_DIR="$REPO_ROOT/tests/e2e/results"
OUT_TMP="$E2E_DIR/out-latest"

if ! command -v chroot >/dev/null 2>&1 && [ ! -x /usr/sbin/chroot ]; then
  echo "[E2E] SKIP: chroot is not available on this host."
  exit 0
fi

if [ "$(id -u)" -ne 0 ] && ! sudo -n true 2>/dev/null; then
  echo "[E2E] SKIP: passwordless sudo/root required to mount clean Debian 13 chroot."
  exit 0
fi

SUDO=""
if [ "$(id -u)" -ne 0 ]; then
  SUDO="sudo"
fi

if [ ! -f "$BASE_ROOTFS/etc/debian_version" ]; then
  if ! command -v mmdebstrap >/dev/null 2>&1; then
    echo "[E2E] SKIP: mmdebstrap not installed and no base rootfs at $BASE_ROOTFS."
    exit 0
  fi
  echo "[E2E] Bootstrapping clean Debian 13 (trixie) base rootfs..."
  mkdir -p "$E2E_DIR"
  $SUDO rm -rf "$BASE_ROOTFS"
  $SUDO mmdebstrap --variant=minbase --include=python3,python3-cryptography,python3-seccomp,ca-certificates,bubblewrap,debconf-utils,procps,iproute2 trixie "$BASE_ROOTFS" http://deb.debian.org/debian
fi

cleanup() {
  set +e
  for mp in "$RUN_ROOTFS/e2e-out" "$RUN_ROOTFS/sios" "$RUN_ROOTFS/dev/pts" "$RUN_ROOTFS/dev" "$RUN_ROOTFS/sys" "$RUN_ROOTFS/proc" "$RUN_ROOTFS"; do
    if mountpoint -q "$mp" 2>/dev/null; then
      $SUDO umount -lf "$mp" 2>/dev/null || true
    fi
  done
}
trap cleanup EXIT

echo "[E2E] Cloning fresh clean rootfs from $BASE_ROOTFS..."
$SUDO rm -rf "$OUT_TMP"
mkdir -p "$OUT_TMP" "$RESULTS_DIR"
$SUDO mkdir -p "$RUN_ROOTFS"
$SUDO rsync -a --delete "$BASE_ROOTFS/" "$RUN_ROOTFS/"

# Copy DNS resolver and mount virtual filesystems + repo read-only
$SUDO cp /etc/resolv.conf "$RUN_ROOTFS/etc/resolv.conf"
$SUDO mkdir -p "$RUN_ROOTFS/sios" "$RUN_ROOTFS/e2e-out"
# Make $RUN_ROOTFS a mountpoint so Bubblewrap (bwrap) can MS_SLAVE / cleanly inside chroot
$SUDO mount --bind "$RUN_ROOTFS" "$RUN_ROOTFS"
$SUDO mount -t proc proc "$RUN_ROOTFS/proc"
$SUDO mount -t sysfs sys "$RUN_ROOTFS/sys"
$SUDO mount --bind /dev "$RUN_ROOTFS/dev"
$SUDO mount --bind /dev/pts "$RUN_ROOTFS/dev/pts"
$SUDO mount --bind -o ro "$REPO_ROOT" "$RUN_ROOTFS/sios"
$SUDO mount --bind "$OUT_TMP" "$RUN_ROOTFS/e2e-out"

echo "[E2E] Executing real Goal Engine scenarios inside clean Debian 13..."
set +e
$SUDO /usr/sbin/chroot "$RUN_ROOTFS" /usr/bin/env -i   PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin   HOME=/root   LANG=C.UTF-8   PYTHONPATH=/sios/src   SIOS_GOALS_SIMULATE=0   SIOS_HEADLESS=1   python3 /sios/tools/e2e/harness.py --out /e2e-out
RC=$?
set -e

if [ -f "$OUT_TMP/latest.json" ]; then
  cp "$OUT_TMP/latest.json" "$RESULTS_DIR/latest.json"
  cp "$OUT_TMP/latest.md" "$RESULTS_DIR/latest.md"
  echo "[E2E] Results saved to $RESULTS_DIR/latest.json and $RESULTS_DIR/latest.md"
fi

exit $RC
