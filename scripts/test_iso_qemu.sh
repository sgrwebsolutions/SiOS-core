#!/usr/bin/env bash
# Reusable wrapper to build (optional) and prove a SiOS live ISO install->reboot->desktop in QEMU.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
ISO_PATH=""
BUILD_ISO=0
EXTRA_ARGS=()

while [[ $# -gt 0 ]]; do
  case "$1" in
    --build)
      BUILD_ISO=1
      shift
      ;;
    --iso)
      ISO_PATH="$2"
      shift 2
      ;;
    *)
      EXTRA_ARGS+=("$1")
      shift
      ;;
  esac
done

WORKDIR="$(mktemp -d -t sios-iso-qemu-XXXXXX)"
cleanup() {
  rm -f "$WORKDIR"/*.sock 2>/dev/null || true
}
trap cleanup EXIT

if [[ "$BUILD_ISO" -eq 1 ]]; then
  echo "Building SiOS live ISO into $WORKDIR..."
  bash "$REPO_ROOT/scripts/build_iso.sh" "$WORKDIR"
  ISO_PATH="$(find "$WORKDIR" -maxdepth 2 -name '*.iso' | head -n 1)"
fi

if [[ -z "$ISO_PATH" ]]; then
  echo "Usage: bash scripts/test_iso_qemu.sh --iso /path/to/sios.iso [--screenshot out.png] [--keep-disk]" >&2
  echo "   or: bash scripts/test_iso_qemu.sh --build [--screenshot out.png]" >&2
  exit 2
fi

python3 "$REPO_ROOT/tools/e2e/qemu_iso_proof.py" --iso "$ISO_PATH" --workdir "$WORKDIR" "${EXTRA_ARGS[@]}"
