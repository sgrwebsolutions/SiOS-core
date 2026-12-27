#!/usr/bin/env bash
# Cleanly uninstalls the user-level SiOS Linux app (ADR 0133). Zero root needed.
set -euo pipefail

DRY_RUN=0
PREFIX="${PREFIX:-${HOME}/.local}"

while [ "$#" -gt 0 ]; do
  case "$1" in
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    --prefix)
      shift
      PREFIX="${1:?missing value for --prefix}"
      shift
      ;;
    --prefix=*)
      PREFIX="${1#--prefix=}"
      shift
      ;;
    -h|--help)
      echo "Usage: $0 [--dry-run] [--prefix DIR]"
      echo "Removes the user-level SiOS Linux app launcher and desktop entry."
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      exit 2
      ;;
  esac
done

LAUNCHER="${PREFIX}/bin/sios-app"
DESKTOP_FILE="${PREFIX}/share/applications/sios.desktop"

if [ "$DRY_RUN" -eq 1 ]; then
  echo "[dry-run] Would remove: ${LAUNCHER}"
  echo "[dry-run] Would remove: ${DESKTOP_FILE}"
  exit 0
fi

rm -f "${LAUNCHER}" "${DESKTOP_FILE}"
echo "Removed SiOS user app from ${PREFIX}."
