# SiOS Threat Model (STRIDE)

## 1. Protected Assets
1. **User files & personal model** (`$HOME`, `$SIOS_HOME/personal/`, Resume snapshots, Rewind CAS store).
2. **Cryptographic keys** (per-device MOK `sios-mok.key`, Ants node Ed25519 keys, TUF root/targets keys).
3. **Weekly Privacy Receipt & egress ledger** (`egress_ledger.jsonl`, Merkle hash chain).
4. **Boot & OS integrity** (UEFI Secure Boot + Debian signed shim + stock kernel + protected core paths).

## 2. Adversaries & Trust Boundaries
- **Malicious file / archive / Windows installer:** Untrusted downloads opened by `opener` / Wine -> boundary: `scan_file_safety`, archive traversal/bomb guards, `bwrap` + cgroup sandbox.
- **Malicious Ants peer:** Eclipse floods, malformed wire frames, plaintext relay probing -> boundary: netgroup-bucketed `AddrMan`, Ed25519 signatures, Noise_XX/ANT3 zero-knowledge relay, `PrivacyLedger` kill switch.
- **MITM / update attacker:** Rollback, freeze, forged TUF/DNS records -> boundary: TUF k-of-n signatures, monotonic versions, strict UTC expiry, USB Maker SHA-256 + Ed25519 verification.
- **Malicious App Maker shared app / Borrow Power job:** Sandbox escape, env-var secret exfiltration -> boundary: hardened `bwrap` (`--die-with-parent --new-session --unshare-pid --unshare-ipc --unshare-uts --cap-drop ALL --clearenv --unshare-net`).
- **Prompt injection via web pages / files / app output:** Untrusted content attempting destructive or outbound actions -> boundary: `src/sios/security/guard.py` (`enforce_untrusted_action_gate`, `validate_safe_url`, `detect_prompt_injection`).
- **Local unprivileged process:** Reading private keys on disk -> boundary: `0o600` key file permissions.
