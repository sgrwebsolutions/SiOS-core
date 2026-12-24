#!/usr/bin/env bash
# Run the local Hive swarm simulation (7 bees, shared folder, no network).
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
export PYTHONPATH="$ROOT/src${PYTHONPATH:+:$PYTHONPATH}"
export SIOS_HOME="${SIOS_HOME:-$(mktemp -d /tmp/sios-hive-sim-home-XXXX)}"
export SIOS_LLM=mock
cd "$ROOT"
python3 -m sios hive simulate "$@"
