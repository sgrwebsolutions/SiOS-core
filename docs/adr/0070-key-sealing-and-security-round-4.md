# ADR 0070: TPM 2.0 / Passphrase Key Sealing & Security Audit Round 4 (ADRs 0063–0069)

- **Status:** Accepted
- **Date:** 2026-12-25

## Context

SiOS stores sensitive local cryptographic keys (Ants Ed25519 node identity, backup master keys, phone relay tokens, self-improvement signing keys) and added seven major subsystems across ADRs 0063–0069. Keys must be sealed at rest (TPM 2.0 when available, authenticated scrypt + ChaCha20-Poly1305 fallback otherwise), and every new attack surface must pass adversarial security review and high-throughput fuzzing.

## Decision

1. **Unified Key Seal Manager (`src/sios/security/key_sealing.py`):**
   - **TPM 2.0 backend:** Auto-detected when `/dev/tpmrm0` and `tpm2-tools` (`tpm2_createprimary`, `tpm2_create`, `tpm2_load`, `tpm2_unseal`) are present (verified via mock TPM harness on non-TPM hosts).
   - **Passphrase / Machine-Key fallback:** `scrypt` (`N=16384, r=8, p=1`) KDF + `ChaCha20Poly1305` AEAD with purpose/version AAD binding (`sios-key-seal:v1:<purpose>:<key_name>`), `0600` file perms, atomic writes (`src/sios/core/atomic.py`), buffer zeroization, and fail-closed tamper/passphrase rejection.
   - **Migration, Rotation & Receipt:** Seamless legacy plaintext migration with zero-overwrite wipe, Rewind-checkpointed key rotation, and `key_sealing` posture section in the signed Weekly Privacy Receipt.
2. **Security Audit Round 4 (8 Real Findings Fixed — 4 High, 4 Medium):**
   - `SEC-R4-01` (**HIGH**): `opener/universal.py` — `7z`/`dpkg-deb` leading-`-` argument injection (`--` separator + member check) & `Info.plist` XML entity/size hardening.
   - `SEC-R4-02` (**HIGH**): `ants/blockchain.py` — unbounded HTTP `Content-Length` DoS/OOM (capped at 1 MB -> `413`).
   - `SEC-R4-03` (**MEDIUM**): `ants/blockchain.py` — `tx_id` SHA-256 integrity enforcement.
   - `SEC-R4-04` (**MEDIUM**): `ants/blockchain.py` — Merkle inclusion proof depth (`<= 64`) & 64-hex validation.
   - `SEC-R4-05` (**HIGH**): `ui/web_shell.py` — CSRF `Host`/`Origin` enforcement (`403`), `Content-Length` cap (`256 KB`), `X-Frame-Options`/`nosniff` headers, symlink-safe `/assets/`.
   - `SEC-R4-06` (**MEDIUM**): `core/atomic.py` — symlink-safe `.bak` / `.lock` / `.part` handling.
   - `SEC-R4-07` (**HIGH**): `games/recipes.py` — `game_slug` path-traversal sanitization + `launch_options`/`LD_PRELOAD` injection rejection.
   - `SEC-R4-08` (**MEDIUM**): `brain/downloader.py` — SSRF URL scheme/private-IP/metadata blocking + symlinked `.part` refusal.
3. **Fuzzing (`tools/fuzz_round4.py`):** **1,000,000 executions** in `2.11s` (`473,933 execs/sec`) across 5 Round 4 parser/validator families with **0 crashes**.

## Verification
- Fuzzer: `tools/fuzz_round4.py`
- Unit tests: `tests/test_key_sealing_and_security_r4.py`
- Chroot E2E: Scenario AM (`scenario_am_key_sealing_and_security_r4`) in `tools/e2e/harness.py`
