#!/usr/bin/env bash
# Cross-compile SiOS USB Maker single binaries for Linux, Windows, and macOS.
set -euo pipefail
cd "$(dirname "$0")"
OUT_DIR="${1:-/workspace/sios-iso/usb-maker}"
mkdir -p "$OUT_DIR"

targets=(
  "linux amd64 sios-usb-maker-linux-amd64"
  "linux arm64 sios-usb-maker-linux-arm64"
  "windows amd64 sios-usb-maker-windows-amd64.exe"
  "darwin amd64 sios-usb-maker-macos-intel"
  "darwin arm64 sios-usb-maker-macos-apple-silicon"
)

for t in "${targets[@]}"; do
  read -r goos goarch bin <<< "$t"
  echo "Building $bin ($goos/$goarch)..."
  CGO_ENABLED=0 GOOS="$goos" GOARCH="$goarch" go build -trimpath -ldflags="-s -w" -o "$OUT_DIR/$bin" .
done

(cd "$OUT_DIR" && sha256sum sios-usb-maker-* > SHA256SUMS.txt)
ls -lh "$OUT_DIR"
