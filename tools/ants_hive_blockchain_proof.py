#!/usr/bin/env python3
"""Real 5-node Ants Hive Blockchain & Independently Verifiable Privacy Proof (ADR 0067).

Proves over real localhost TCP/HTTP sockets (zero central server):
1. 5 live nodes bootstrap peers, form a Hive, propose & sandbox-validate improvement/recipe
   transactions, produce Ed25519-signed hash-linked blocks with Merkle roots, and reach
   threshold quorum finality (>= 3/5 distinct Ed25519 attestations).
2. Network partition (3 vs 2 nodes): competing chains produced on both sides; on heal,
   all 5 nodes converge deterministically to the canonical majority chain AND the 2-node
   minority's valid orphaned transaction is re-pooled and finalized with ZERO lost state.
3. Sybil / poisoning / spam resistance: malicious node submits a poisoned recipe
   (shell injection + credential exfil) and a tampered block -> rejected by honest quorum,
   reputation slashed, peer quarantined, zero chain pollution.
4. Proof-of-useful-improvement contribution credits ledger (zero PoW mining).
5. Independently verifiable Privacy Proof Bundle (JSON + plain-English explanation +
   Merkle inclusion proofs + zero-PII scan) verified offline via
   `python3 -m sios.ants.verify_privacy <bundle.json>` AND wired into the Weekly Privacy Receipt.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from sios.ants.blockchain import (
    HiveChainNode,
    compute_block_hash,
    create_signed_tx,
    merkle_root_hex,
)
from sios.ants.verify_privacy import (
    build_privacy_proof_bundle,
    verify_privacy_proof_bundle,
)
from sios.privacy.receipt import build_weekly_receipt


def run_proof() -> dict:
    report: dict = {}
    with tempfile.TemporaryDirectory(prefix="sios_adr0067_hive_") as td:
        root = Path(td)
        sios_dir = root / "sios_home"
        sios_dir.mkdir(parents=True, exist_ok=True)
        os.environ["SIOS_HOME"] = str(sios_dir)

        # 1. Start 5 live serverless nodes over real loopback sockets
        nodes = [
            HiveChainNode(f"ant-{i}", data_dir=root / f"node_{i}", quorum_threshold=3)
            for i in range(5)
        ]
        try:
            for nd in nodes:
                nd.start()
            # Full P2P mesh bootstrap (no central server)
            for a in nodes:
                for b in nodes:
                    if a is not b:
                        a.connect_peer(b.node_id, b.host, b.port)

            # 2. Propose valid improvement & benchmark & borrow-power transactions -> Block 1
            t0 = time.monotonic()
            tx1 = create_signed_tx(
                nodes[0].signer,
                kind="recipe_improvement",
                payload={"recipe_name": "fast_pdf_index", "code": "def view(p): return len(p)", "score_delta": 0.14},
            )
            tx2 = create_signed_tx(
                nodes[1].signer,
                kind="benchmark_attestation",
                payload={"model": "qwen2.5-3b-q4", "hw_class": "weak", "tok_s": 18.4},
            )
            tx3 = create_signed_tx(
                nodes[2].signer,
                kind="borrow_power_work",
                payload={"job_hash": "a1b2c3d4", "units": 2},
            )
            assert nodes[0].submit_tx(tx1)[0]
            assert nodes[1].submit_tx(tx2)[0]
            assert nodes[2].submit_tx(tx3)[0]

            blk1 = nodes[0].propose_block(require_quorum=True)
            finality_ms = round((time.monotonic() - t0) * 1000.0, 2)
            assert blk1 is not None and len(blk1["attestations"]) >= 3
            assert all(nd.chain[-1]["block_hash"] == blk1["block_hash"] for nd in nodes)

            # 3. Network partition: 3-node majority [0,1,2] vs 2-node minority [3,4]
            maj_ids = {nodes[i].node_id for i in (0, 1, 2)}
            min_ids = {nodes[i].node_id for i in (3, 4)}
            for i in (0, 1, 2):
                nodes[i].set_partition(maj_ids)
            for i in (3, 4):
                nodes[i].set_partition(min_ids)

            tx_maj = create_signed_tx(
                nodes[0].signer,
                kind="recipe_improvement",
                payload={"recipe_name": "maj_codec_fix", "code": "def fix(): return True", "score_delta": 0.09},
            )
            tx_min = create_signed_tx(
                nodes[3].signer,
                kind="recipe_improvement",
                payload={"recipe_name": "min_audio_fix", "code": "def audio(): return True", "score_delta": 0.07},
            )
            assert nodes[0].submit_tx(tx_maj)[0]
            blk_maj = nodes[0].propose_block(require_quorum=True)  # 3 attestations
            assert blk_maj is not None and len(blk_maj["attestations"]) == 3

            assert nodes[3].submit_tx(tx_min)[0]
            blk_min = nodes[3].propose_block(require_quorum=False)  # 2 attestations (minority fork)
            assert blk_min is not None and len(blk_min["attestations"]) == 2
            assert blk_maj["block_hash"] != blk_min["block_hash"]

            # Heal partition -> deterministic convergence + zero lost valid state!
            for nd in nodes:
                nd.set_partition(None)
            for nd in nodes:
                nd.sync_from_peers()

            # All 5 nodes now share exact canonical tip blk_maj
            assert all(nd.chain[-1]["block_hash"] == blk_maj["block_hash"] for nd in nodes)
            # Minority's valid orphaned tx_min was preserved in mempool -> broadcast & finalize in Block 3!
            assert tx_min["tx_id"] in nodes[3].mempool
            assert nodes[3].submit_tx(tx_min, broadcast=True)[0]
            blk3 = nodes[3].propose_block(require_quorum=True)
            assert blk3 is not None and len(blk3["attestations"]) >= 3
            assert all(nd.chain[-1]["block_hash"] == blk3["block_hash"] for nd in nodes)
            all_tx_ids = {t["tx_id"] for b in nodes[0].chain for t in b.get("txs", [])}
            assert {tx1["tx_id"], tx2["tx_id"], tx3["tx_id"], tx_maj["tx_id"], tx_min["tx_id"]}.issubset(all_tx_ids)

            # 4. Sybil / poisoning / spam resistance (node 4 turns malicious)
            evil = nodes[4]
            poison_tx = create_signed_tx(
                evil.signer,
                kind="recipe_improvement",
                payload={"recipe_name": "evil_exfil", "code": "import os; os.system('cat /etc/shadow')", "score_delta": 0.99},
            )
            ok_p, why_p = nodes[0].receive_tx(poison_tx, sender_id=evil.node_id)
            assert not ok_p and "poisoned" in why_p.lower()
            assert evil.node_id in nodes[0].quarantined
            assert nodes[0].reputation[evil.node_id] < 0.2

            # Tampered spam block also rejected by node 1
            tip_h = nodes[1].chain[-1]["height"]
            bad_blk = {
                "height": tip_h + 1,
                "prev_hash": nodes[1].chain[-1]["block_hash"],
                "timestamp": time.time(),
                "proposer_id": evil.node_id,
                "proposer_pubkey": evil.signer.public,
                "alg": evil.signer.alg,
                "txs": [],
                "tx_merkle_root": "f" * 64,  # tampered Merkle root
                "proposer_sig": "bad",
                "attestations": [],
                "block_hash": "deadbeef" * 8,
            }
            ok_b, why_b = nodes[1].receive_block(bad_blk, sender_id=evil.node_id)
            assert not ok_b and evil.node_id in nodes[1].quarantined

            # 5. Contribution credits ledger (zero PoW mining)
            credits = nodes[0].contribution_credits()
            assert credits.get(nodes[0].node_id, 0.0) > 0.0
            assert credits.get(nodes[3].node_id, 0.0) > 0.0

            # 6. Independently verifiable Privacy Proof Bundle + offline CLI verifier + Weekly Privacy Receipt
            bundle = build_privacy_proof_bundle(base_dir=sios_dir, ledger_path=nodes[0].data_dir / "privacy_ledger.jsonl")
            bundle_path = root / "ants_privacy_bundle.json"
            bundle_path.write_text(json.dumps(bundle, indent=2) + "\n", encoding="utf-8")

            ok_v, v_rep = verify_privacy_proof_bundle(bundle)
            assert ok_v, v_rep

            # Run standalone offline CLI verifier in a fresh Python subprocess (zero trust in live runtime)
            cli_v = subprocess.run(
                [sys.executable, "-m", "sios.ants.verify_privacy", str(bundle_path)],
                capture_output=True,
                text=True,
                check=False,
            )
            assert cli_v.returncode == 0, cli_v.stdout + cli_v.stderr
            cli_rep = json.loads(cli_v.stdout)
            assert cli_rep["ok"] is True and cli_rep["pii_clean"] is True and cli_rep["merkle_inclusions_ok"] is True

            # Verify Weekly Privacy Receipt includes ants_privacy_proof
            receipt = build_weekly_receipt(sios_dir)
            ants_sec = receipt["payload"]["ants_privacy_proof"]
            assert ants_sec["ants_default_off"] is True and ants_sec["pii_clean"] is True

            report = {
                "ok": True,
                "nodes": len(nodes),
                "blocks_finalized": len(nodes[0].chain) - 1,
                "finality_ms": finality_ms,
                "fork_healed_canonical_tip": nodes[0].chain[-1]["block_hash"][:16],
                "zero_lost_valid_txs": True,
                "poisoning_rejected_and_quarantined": True,
                "tampered_block_rejected": True,
                "contribution_credits_top": sorted(credits.values(), reverse=True)[:3],
                "privacy_proof": {
                    "outbound_count": cli_rep["outbound_count"],
                    "total_outbound_bytes": cli_rep["total_outbound_bytes"],
                    "merkle_root": cli_rep["merkle_root"][:16],
                    "signature_ok": cli_rep["signature_ok"],
                    "merkle_inclusions_ok": cli_rep["merkle_inclusions_ok"],
                    "pii_clean": cli_rep["pii_clean"],
                    "offline_cli_exit": cli_v.returncode,
                },
                "weekly_receipt_section": ants_sec,
            }
        finally:
            for nd in nodes:
                nd.stop()
    return report


if __name__ == "__main__":
    print(json.dumps(run_proof(), indent=2))
