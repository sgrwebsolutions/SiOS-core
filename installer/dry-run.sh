#!/usr/bin/env bash
# Simulated SiOS installer. Prints a plan and never changes disks
# unless --real is given. Even then, this skeleton refuses to write.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
export PYTHONPATH="$ROOT/src${PYTHONPATH:+:$PYTHONPATH}"
export SIOS_HOME="${SIOS_HOME:-$ROOT/.sios-state}"

CHOICE=""
REAL=0
UNDERSTAND=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --choice)
      CHOICE="${2:-}"
      shift 2
      ;;
    --real)
      REAL=1
      shift
      ;;
    --i-understand-this-will-modify-disks)
      UNDERSTAND=1
      shift
      ;;
    -h|--help)
      echo "Usage: installer/dry-run.sh [--choice dual-boot|replace] [--real --i-understand-this-will-modify-disks]"
      exit 0
      ;;
    *)
      echo "Unknown argument: $1" >&2
      exit 2
      ;;
  esac
done

if [[ -z "$CHOICE" ]]; then
  echo "SiOS installer"
  echo
  echo "Install SiOS alongside your current OS, or replace everything with SiOS only?"
  echo "  1) Install SiOS alongside your current OS"
  echo "  2) Replace everything with SiOS only"
  echo
  echo "This helper is a dry run. Pass --choice dual-boot or --choice replace."
  python3 -m sios installer
  exit 0
fi

ARGS=(installer --choice "$CHOICE")
if [[ "$REAL" -eq 1 ]]; then
  ARGS+=(--real)
fi
if [[ "$UNDERSTAND" -eq 1 ]]; then
  ARGS+=(--i-understand-this-will-modify-disks)
fi

python3 -m sios "${ARGS[@]}"
