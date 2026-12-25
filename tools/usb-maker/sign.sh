#!/usr/bin/env bash
# Build, sign, and verify SiOS USB Maker artifacts for Windows, Linux, and macOS Intel.
# Use --dev for ephemeral dev/test keys; omit --dev in production with ceremony keys/env vars.
set -euo pipefail
cd "$(dirname "$0")"

OUT_DIR="${1:-/tmp/sios-usb-maker-signed}"
DEV_MODE=0
for arg in "$@"; do
  [[ "$arg" == "--dev" ]] && DEV_MODE=1
done
mkdir -p "$OUT_DIR"

# Reproducible build flags: -trimpath, -buildvcs=false, -ldflags="-s -w -buildid="
targets=(
  "linux amd64 sios-usb-maker-linux-amd64"
  "linux arm64 sios-usb-maker-linux-arm64"
  "windows amd64 sios-usb-maker-windows-amd64.exe"
  "darwin amd64 sios-usb-maker-macos-intel"
)

for t in "${targets[@]}"; do
  read -r goos goarch bin <<< "$t"
  echo "[build] $bin ($goos/$goarch)"
  CGO_ENABLED=0 GOOS="$goos" GOARCH="$goarch"     go build -trimpath -buildvcs=false -ldflags="-s -w -buildid=" -o "$OUT_DIR/$bin" .
done

# 1) Windows Authenticode signing via osslsigncode
WIN_BIN="$OUT_DIR/sios-usb-maker-windows-amd64.exe"
WIN_SIGNED="$OUT_DIR/sios-usb-maker-windows-amd64-signed.exe"
if command -v osslsigncode >/dev/null 2>&1; then
  if [[ "$DEV_MODE" == "1" ]]; then
    DEV_KEY="$OUT_DIR/.dev-win-key.pem"
    DEV_CERT="$OUT_DIR/.dev-win-cert.pem"
    openssl req -x509 -newkey rsa:2048 -nodes       -keyout "$DEV_KEY" -out "$DEV_CERT" -days 7       -subj "/CN=SiOS Dev Authenticode Test/O=SiOS Dev"       -addext "keyUsage=digitalSignature"       -addext "extendedKeyUsage=codeSigning" >/dev/null 2>&1
    osslsigncode sign -certs "$DEV_CERT" -key "$DEV_KEY"       -n "SiOS USB Maker (Dev)" -i "https://sios.invalid"       -h sha256 -in "$WIN_BIN" -out "$WIN_SIGNED" >/dev/null
    osslsigncode verify -CAfile "$DEV_CERT" -in "$WIN_SIGNED" >/dev/null
    mv "$WIN_SIGNED" "$WIN_BIN"
    echo "[sign] Windows Authenticode OK (dev cert verified with osslsigncode)"
  elif [[ -n "${SIOS_WIN_CERT_P12:-}" ]]; then
    TSA_ARGS=()
    [[ -n "${SIOS_TSA_URL:-}" ]] && TSA_ARGS=(-ts "$SIOS_TSA_URL")
    osslsigncode sign -pkcs12 "$SIOS_WIN_CERT_P12" -pass "${SIOS_WIN_CERT_PASS:-}"       -n "SiOS USB Maker" -i "https://sios.invalid"       -h sha256 "${TSA_ARGS[@]}" -in "$WIN_BIN" -out "$WIN_SIGNED"
    osslsigncode verify -in "$WIN_SIGNED"
    mv "$WIN_SIGNED" "$WIN_BIN"
    echo "[sign] Windows Authenticode OK (production cert)"
  fi
fi

# 2) SHA256SUMS.txt + Linux detached signatures via minisign (and optional cosign)
(cd "$OUT_DIR" && sha256sum sios-usb-maker-* > SHA256SUMS.txt)
if command -v minisign >/dev/null 2>&1; then
  if [[ "$DEV_MODE" == "1" ]]; then
    MS_SEC="$OUT_DIR/.dev-minisign.key"
    MS_PUB="$OUT_DIR/dev-minisign.pub"
    rm -f "$MS_SEC" "$MS_PUB"
    minisign -G -W -s "$MS_SEC" -p "$MS_PUB" >/dev/null
    for f in "$OUT_DIR/SHA256SUMS.txt" "$OUT_DIR/sios-usb-maker-linux-amd64" "$OUT_DIR/sios-usb-maker-linux-arm64"; do
      minisign -S -s "$MS_SEC" -m "$f" -t "SiOS dev signature" >/dev/null
      minisign -V -p "$MS_PUB" -m "$f" >/dev/null
    done
    echo "[sign] Linux + SHA256SUMS minisign OK (dev key verified)"
  elif [[ -n "${SIOS_MINISIGN_KEY:-}" ]]; then
    for f in "$OUT_DIR/SHA256SUMS.txt" "$OUT_DIR/sios-usb-maker-linux-amd64" "$OUT_DIR/sios-usb-maker-linux-arm64"; do
      minisign -S -s "$SIOS_MINISIGN_KEY" -m "$f"
      minisign -V -p "${SIOS_MINISIGN_PUB}" -m "$f"
    done
    echo "[sign] Linux + SHA256SUMS minisign OK (production key)"
  fi
fi

if [[ "${SIOS_COSIGN:-0}" == "1" ]] && command -v cosign >/dev/null 2>&1; then
  cosign sign-blob --yes --output-signature "$OUT_DIR/SHA256SUMS.txt.cosign.sig"     --output-certificate "$OUT_DIR/SHA256SUMS.txt.cosign.pem" "$OUT_DIR/SHA256SUMS.txt"
fi

# 3) macOS Intel (darwin/amd64) signing dry-run on non-macOS hosts
bash ./sign_macos.sh "$OUT_DIR/sios-usb-maker-macos-intel" --dry-run
echo "=== USB Maker signing complete: $OUT_DIR ==="
