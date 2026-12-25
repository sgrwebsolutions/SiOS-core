# ADR 0053: End-to-End Code Signing & Trust Pipeline

- **Status:** Accepted
- **Date:** 2026-12-25

## Context
Users must be able to trust every artifact SiOS ships—USB Maker installers on Windows/Linux/macOS Intel, Secure Boot boot/driver chain, TUF updates, App Maker shared apps, models, and recipes—while deferring real production keys to the launch key ceremony.

## Decision
1. **USB Maker signing & self-verification:** Add `tools/usb-maker/verify.go` (Ed25519 + SHA-256 refusal on tamper), `sign.sh` (`osslsigncode` Windows Authenticode + `minisign` Linux/SHA256SUMS + optional `cosign`), `sign_macos.sh` (Intel `darwin/amd64` only; M-series skipped), and CI template `tools/usb-maker/ci/usb-maker-sign.yml`.
2. **Secure Boot + Per-Device MOK:** Boot with Debian's signed shim + stock kernel; sign out-of-tree DKMS modules via `src/sios/hw_autopilot/mok.py` with a friendly 8-digit PIN enrollment plan.
3. **SLSA v1.0 Provenance, Reproducible Builds & Ceremony:** Add `src/sios/trust/` with `sios trust verify` and `sios release ceremony --dry-run`, plus `docs/KEY_CEREMONY.md` and `docs/CODE_SIGNING.md`.

## Verification
- Go unit tests: `tools/usb-maker` (6/6 incl. tamper refusal)
- Python unit tests: `tests/test_code_signing.py` (4/4)
- Real proof: `tests/real/17_code_signing_real.sh` (reproducible Go build, `osslsigncode` sign/verify/tamper, `minisign`, `usb-maker` tamper refusal, macOS dry-run, MOK sign/verify/tamper, SLSA provenance, ceremony dry-run)
- Clean-chroot E2E Scenario Y (`tools/e2e/harness.py`)
