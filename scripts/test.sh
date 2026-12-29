#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
export PYTHONPATH="$ROOT/src${PYTHONPATH:+:$PYTHONPATH}"
export SIOS_HOME="${SIOS_HOME:-$(mktemp -d /tmp/sios-test-home-XXXX)}"
export SIOS_LLM=mock
export SIOS_COMFORT=off
export SIOS_ROOT="$ROOT"

cd "$ROOT"
python3 -m unittest discover -s tests -v
