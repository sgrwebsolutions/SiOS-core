# ADR 0051 — Weekly Privacy Receipt (Verifiable Outbound Proof & Egress Observer)

- **Status:** Accepted
- **Date:** 2026-12-25

## Context
Privacy claims mean nothing if users cannot independently verify them. Privacy-conscious users (including crypto users) want cryptographic proof of what actually left their computer, zero silent background network calls, and instant controls to shut off any sharing source.

## Decision
Implement **Weekly Privacy Receipt** (`src/sios/privacy/`):

1. **Single Outbound Choke Point (`UnifiedPrivacyLedger`):** Every outbound-capable SiOS feature (`power`, `apps_share`, `resume_handoff`, `offline_lan`, `updates`, `ants`) routes through `check_egress_allowed()` + `record_egress()`, writing an append-only SHA-256 hash-chained JSONL ledger (`$SIOS_HOME/privacy/egress_ledger.jsonl`).
2. **Independent Egress Observer (`EgressObserver`):** Cross-checks observed outbound bytes per `(process, destination)` against logged ledger bytes (with configurable tolerance), flags any unlogged transfer loudly (`UNEXPLAINED ...`), and optionally auto-blocks offending processes.
3. **Tamper-Evident Signed Receipt & Reproducible Proof:** `build_weekly_receipt()` computes both the hash-chain head and a deterministic SHA-256 Merkle root over all entries, signs the canonical payload with the device key (`Signer`, Ed25519 when available), and optionally anchors ONLY the Merkle root hash to Ants so history cannot be silently rewritten. Anyone can run `sios privacy verify` to reproduce the full proof.
4. **One-Tap Controls & Plain-Language UX:** Exportable HTML (printable to PDF) + JSON, Breath evolved GTK4 receipt card with Ants Kill Switch, per-source disable, per-app block, `"Explain this line"`, and a weekly systemd user timer (`sios-privacy-receipt.timer`).

## Consequences
- Users can audit every byte leaving their PC in plain language or cryptographic detail.
- Silent regressions or rogue processes cannot hide from the cross-check observer.
