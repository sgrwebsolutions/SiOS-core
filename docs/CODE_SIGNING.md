# SiOS End-to-End Code Signing & Trust

Everything SiOS ships—from the USB Maker installer to Secure Boot drivers, updates, App Maker shared apps, recipes, and models—is cryptographically verified end to end.

## 1. USB Maker (`tools/usb-maker/`)
- **Windows:** Authenticode-signed with `osslsigncode` + RFC 3161 timestamping (`tools/usb-maker/sign.sh`).
- **macOS (Intel `darwin/amd64` only; M-series skipped):** Hardened runtime `codesign` + `xcrun notarytool` (`tools/usb-maker/sign_macos.sh`).
- **Linux:** Detached `minisign` signatures on binaries + `SHA256SUMS.txt` (plus optional keyless `cosign`).
- **Image self-verification:** Before writing any USB drive, `usb-maker` checks SHA-256 and Ed25519 detached signatures (`verify.go`) and refuses tampered images.

## 2. Secure Boot & Per-Device MOK (`src/sios/hw_autopilot/mok.py`)
- SiOS boots with Debian's distro-signed `shim` and stock signed kernel (never a custom kernel).
- Out-of-tree DKMS drivers installed by `hw_autopilot` (e.g. NVIDIA) are signed locally with a per-device RSA-2048 MOK enrolled via a friendly 8-digit one-time PIN (`mokutil --import`).

## 3. Packages, Provenance & Reproducible Builds (`src/sios/trust/`)
- **TUF + SLSA v1.0:** All update units (packages, App Maker apps, recipes, model manifests) use TUF k-of-n metadata plus signed SLSA v1.0 provenance attestations.
- **Reproducible builds:** Go binaries use `-trimpath -buildvcs=false -ldflags="-s -w -buildid="`; `compare_reproducible_builds()` verifies bit-for-bit equality across independent builds.
- **Plain-English verification:** Run `sios trust verify <file|bundle|image|.exe|.provenance.json>`.
