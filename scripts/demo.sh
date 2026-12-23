#!/usr/bin/env bash
# Run the SiOS skeleton demo from a fresh clone. No extra packages required.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
export PYTHONPATH="$ROOT/src${PYTHONPATH:+:$PYTHONPATH}"
export SIOS_HOME="${SIOS_HOME:-$ROOT/.sios-demo}"
export SIOS_LLM="${SIOS_LLM:-mock}"
export SIOS_ROOT="$ROOT"

rm -rf "$SIOS_HOME"
mkdir -p "$SIOS_HOME"

cleanup() {
  # If the demo stopped after applying a patch, put the tree back.
  python3 -m sios rollback >/dev/null 2>&1 || true
}
trap cleanup EXIT

python3 -m sios demo
status=$?
# Demo already rolls back on success; keep the tree clean either way.
python3 -m sios rollback >/dev/null 2>&1 || true
trap - EXIT
exit "$status"
