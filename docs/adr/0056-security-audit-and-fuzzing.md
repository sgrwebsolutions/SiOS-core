# ADR 0056: Security Audit, Mutational Fuzzing & Prompt-Injection Hardening

- **Status:** Accepted
- **Date:** 2026-12-25

## Context
Before beta testing or launch, SiOS's attack surfaces (sandboxes, parsers, wire protocols, TUF, SSRF, shell tools, prompt injection) required an adversarial security audit and mutational fuzzing campaign.

## Decision
1. Fix all 6 real findings discovered during static audit and mutational fuzzing (hardened `bwrap` flags with `--clearenv --cap-drop ALL --new-session`, SSRF & extended shell guards, Rewind `OverflowError` clamp, TUF non-dict guard, DNS port validation, `0o600` key permissions).
2. Add `src/sios/security/guard.py` enforcing prompt-injection detection and an untrusted-content action gate (verified by 30 adversarial cases).
3. Keep `tests/fuzz/run_fuzz.py` + `tests/fuzz/corpus/seeds.json` in CI via `tests/test_security_audit.py`.
4. Document assets, adversaries, findings, and open items honestly in `docs/THREAT_MODEL.md` and `docs/SECURITY_AUDIT_2026-12.md`.
