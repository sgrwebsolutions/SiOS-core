# SiOS Launch Key Ceremony Runbook

Real production keys and certificates are generated **only** at the launch key ceremony (deferred by the owner). Until then, all CI and local tests run with ephemeral dev/test keys and `DEFAULT_RELEASE_ROOT_KEYS = {}`.

## 1. Key Hierarchy (Offline Root + k-of-n Threshold)
- **Root keys (`k=2` of `n=3` Ed25519):** Stored **offline** on air-gapped hardware (YubiKey / HSM or encrypted air-gapped USBs in separate physical locations). Never placed on GitHub Actions or any internet-connected PC.
- **Targets / Snapshot / Timestamp keys:** Delegated by `root.v1.json`; rotated regularly with short expiries (30d / 7d / 24h) per ADR 0040.
- **Platform Release Certificates (USB Maker):**
  - Windows: EV/OV Authenticode code-signing cert (HSM/cloud KMS or `SIOS_WIN_CERT_P12` + RFC 3161 `SIOS_TSA_URL`).
  - macOS Intel (`darwin/amd64` only; Apple Silicon skipped): Apple Developer ID Application cert + Notarytool credentials.
  - Linux: `minisign` release keypair (plus optional keyless `cosign` OIDC).

## 2. Rehearsing Before Launch
Run the built-in rehearsal at any time with zero risk:
```bash
sios release ceremony --dry-run --k 2 --n 3
```
This generates ephemeral test keys, signs `root.v1.json`, signs a sample bundle + SLSA v1.0 provenance, executes an atomic `v1 -> v2` root rotation, and runs a compromise/revocation drill confirming the revoked key is excluded.

## 3. One-Command Production Swap-In (At Launch)
1. On an air-gapped machine, generate the `n` offline maintainer keys (`sios release keygen`) and sign `root.v1.json` with `k` of them.
2. Pin the resulting public keys in `src/sios/updates/tuf.py` (`DEFAULT_RELEASE_ROOT_KEYS`) and `tools/usb-maker/verify.go` (`ReleaseImagePubKeyHex`).
3. Populate GitHub Actions secrets (`SIOS_WIN_CERT_P12`, `SIOS_WIN_CERT_PASS`, `SIOS_TSA_URL`, `SIOS_MINISIGN_KEY`, `SIOS_MINISIGN_PUB`, `APPLE_DEVELOPER_ID`, `APPLE_ID`, `APPLE_TEAM_ID`, `APPLE_APP_PASSWORD`) and move `tools/usb-maker/ci/usb-maker-sign.yml` into `.github/workflows/`.

## 4. Rotation, Revocation & Compromise Drill
- **Routine rotation:** Generate replacement key(s), run `rotate_root_metadata()` signed by **both** `k` old root keys and `k` new root keys, increment `version` by 1, and publish `root.v(N+1).json`.
- **Compromise response:** Immediately revoke the compromised key by rotating `root` without it (requires `k` surviving root keys), re-sign `targets.json` with fresh online keys, and publish a revocation notice. Never reuse a revoked key ID.
