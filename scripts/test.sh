#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
export PYTHONPATH="$ROOT/src${PYTHONPATH:+:$PYTHONPATH}"
export SIOS_HOME="${SIOS_HOME:-$(mktemp -d /tmp/sios-test-home-XXXX)}"
export SIOS_LLM=mock
export SIOS_COMFORT=off
export SIOS_ROOT="$ROOT"

cd "$ROOT"

# Full suite. Parallel by default; --serial (or SIOS_TEST_SERIAL=1) runs the
# original single-process discovery. SIOS_TEST_JOBS overrides worker count.
SERIAL="${SIOS_TEST_SERIAL:-0}"
JOBS="${SIOS_TEST_JOBS:-}"
while [ $# -gt 0 ]; do
  case "$1" in
    --serial) SERIAL=1; shift ;;
    --jobs) JOBS="${2:?--jobs needs a number}"; shift 2 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done

if [ -z "$JOBS" ]; then
  JOBS="$(python3 -c 'import os; print(min(4, os.cpu_count() or 1))')"
fi
if [ "$SERIAL" = "1" ] || [ "$JOBS" = "1" ]; then
  python3 -m unittest discover -s tests -v
else
  python3 tools/pipeline/run_modules.py --all --jobs "$JOBS"
fi
