#!/usr/bin/env bash
# Sign and notarize SiOS USB Maker for macOS Intel (darwin/amd64 only; Apple Silicon skipped per owner).
# Runs on a macOS CI runner with Apple Developer ID credentials, or with --dry-run on Linux for testing.
set -euo pipefail

BIN="${1:-}"
DRY_RUN="${DRY_RUN:-0}"
if [[ "${2:-}" == "--dry-run" || "${1:-}" == "--dry-run" ]]; then
  DRY_RUN=1
fi

if [[ -z "$BIN" || "$BIN" == "--dry-run" ]]; then
  BIN="/tmp/sios-usb-maker-macos-intel"
fi

IDENTITY="${APPLE_DEVELOPER_ID:-Developer ID Application: SiOS Release Signing (PLACEHOLDER)}"
APPLE_ID_VAL="${APPLE_ID:-release@sios.invalid}"
TEAM_ID="${APPLE_TEAM_ID:-PLACEHOLDER}"

run_cmd() {
  if [[ "$DRY_RUN" == "1" || "$(uname -s)" != "Darwin" ]]; then
    echo "[macos-sign dry-run] $*"
  else
    "$@"
  fi
}

echo "=== macOS Intel codesign + notarization (darwin/amd64 only; M-series skipped) ==="
run_cmd codesign --force --options runtime --timestamp --sign "$IDENTITY" "$BIN"
run_cmd codesign --verify --deep --strict --verbose=2 "$BIN"
ZIP_PATH="${BIN}.zip"
run_cmd ditto -c -k --keepParent "$BIN" "$ZIP_PATH"
run_cmd xcrun notarytool submit "$ZIP_PATH" --apple-id "$APPLE_ID_VAL" --team-id "$TEAM_ID" --password "${APPLE_APP_PASSWORD:-REDACTED}" --wait
run_cmd spctl -a -vv -t exec "$BIN"
echo "=== macOS Intel signing workflow complete (dry_run=$DRY_RUN) ==="
