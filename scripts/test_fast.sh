#!/usr/bin/env bash
# Fast, change-related test run for use WHILE building an upgrade.
# Selects test modules related to files changed since a git base (default HEAD,
# i.e. uncommitted + untracked changes) plus a fixed smoke set.
# The full suite (scripts/test.sh) remains the gate at the end of every upgrade.
#
# Usage:
#   bash scripts/test_fast.sh [--base REF] [--jobs N] [--show]
#   bash scripts/test_fast.sh --all [--jobs N]     # every module, parallel
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

BASE="HEAD"
JOBS="${SIOS_TEST_JOBS:-1}"
SHOW=0
ALL=0
while [ $# -gt 0 ]; do
  case "$1" in
    --base) BASE="$2"; shift 2 ;;
    --jobs) JOBS="$2"; shift 2 ;;
    --show) SHOW=1; shift ;;
    --all) ALL=1; shift ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done

if [ "$ALL" -eq 1 ]; then
  MODULES="$(cd tests && ls test_*.py | sed 's/\.py$//')"
  echo "Running all $(echo "$MODULES" | wc -l) modules with $JOBS job(s)"
else
  python3 tools/pipeline/select_tests.py --base "$BASE"
  if [ "$SHOW" -eq 1 ]; then exit 0; fi
  MODULES="$(python3 tools/pipeline/select_tests.py --base "$BASE" --list)"
fi

printf '%s\n' "$MODULES" | python3 tools/pipeline/run_modules.py --jobs "$JOBS"
