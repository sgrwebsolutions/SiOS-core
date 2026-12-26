"""Tests for Encrypted P2P Ants Hive Delta Sync & Multi-Node Bubblewrap Borrow Power (ADR 0078)."""

from __future__ import annotations

import base64
import hashlib
import json
import shutil
import tempfile
import unittest
import urllib.request
from pathlib import Path
from typing import Any

from sios.ants.blockchain import create_signed_tx
from sios.ants.sync import (
    AntsSyncNode,
    SyncPolicyError,
    get_ants_live_status,
)
from sios.power.config import PowerSettings, save_power_settings
from sios.power.network_exec import (
    NetworkPowerClient,
    NetworkPowerWorker,
    PowerPolicyError,
    get_power_live_status,
    sha256_file,
)
from sios.privacy.receipt import build_weekly_receipt
from sios.ui.web_shell import BreathShellServer


def _make_sample_tx(node: AntsSyncNode, idx: int) -> dict[str, Any]:
    return create_signed_tx(
        node.signer,
        kind="recipe_improvement",
        payload={
            "recipe_name": f"ProjectAlpha recipe #{idx}",
            "code": f"def helper_{idx}(x): return x + {idx}",
            "score_delta": 0.12,
        },
    )


class TestAntsEncryptedDeltaSync(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="sios-sync-test-"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_two_node_encrypted_delta_sync_with_interruption_and_resume(self) -> None:
        node_a = AntsSyncNode(self.tmp / "node_a", mode="online", ants_enabled=True)
        node_b = AntsSyncNode(self.tmp / "node_b", mode="online", ants_enabled=True)

        # Node A advances 5 blocks while Node B is offline
        for i in range(1, 6):
            node_a.append_signed_block([_make_sample_tx(node_a, i)])
        self.assertEqual(node_a.tip_height, 5)
        self.assertEqual(node_b.tip_height, 0)

        host, port = node_a.start()
        try:
            # First sync interrupted after 1 chunk of 2 blocks
            partial = node_b.sync_from_peer(host, port, chunk_size=2, max_chunks=1)
            self.assertTrue(partial.ok)
            self.assertFalse(partial.completed)
            self.assertEqual(partial.reason, "interrupted_partial_sync")
            self.assertEqual(partial.blocks_synced, 2)
            self.assertEqual(node_b.tip_height, 2)

            # Re-instantiate node_b from disk to prove atomic persistence + seamless resume
            node_b_reloaded = AntsSyncNode(self.tmp / "node_b", mode="online", ants_enabled=True)
            self.assertEqual(node_b_reloaded.tip_height, 2)

            resumed = node_b_reloaded.sync_from_peer(host, port, chunk_size=2)
            self.assertTrue(resumed.ok)
            self.assertTrue(resumed.resumed)
            self.assertTrue(resumed.completed)
            self.assertEqual(resumed.blocks_synced, 3)
            self.assertEqual(node_b_reloaded.tip_height, 5)
            self.assertEqual(node_b_reloaded.chain[-1]["block_hash"], node_a.chain[-1]["block_hash"])

            # Verify reputation rewarded
            rep = node_b_reloaded.reputation.get(node_a.node_id)
            self.assertFalse(rep.quarantined)
            self.assertEqual(rep.valid_blocks, 5)
            self.assertGreater(rep.score, 1.0)
        finally:
            node_a.stop()

    def test_tampered_block_and_bad_signature_quarantine_malicious_peer(self) -> None:
        def tamper_sig(blk: dict[str, Any]) -> dict[str, Any]:
            bad = dict(blk)
            bad["proposer_sig"] = "00" * 64
            return bad

        evil_a = AntsSyncNode(
            self.tmp / "evil_a",
            mode="online",
            ants_enabled=True,
            tamper_block_fn=tamper_sig,
        )
        evil_a.append_signed_block([_make_sample_tx(evil_a, 1)])
        honest_b = AntsSyncNode(self.tmp / "honest_b", mode="online", ants_enabled=True)

        host, port = evil_a.start()
        try:
            res = honest_b.sync_from_peer(host, port, chunk_size=2)
            self.assertFalse(res.ok)
            self.assertEqual(res.quarantined_peer, evil_a.node_id)
            self.assertIn("signature", res.reason)
            self.assertEqual(honest_b.tip_height, 0)
            self.assertTrue(honest_b.reputation.is_quarantined(evil_a.node_id))

            # Subsequent attempt immediately refuses quarantined peer
            res2 = honest_b.sync_from_peer(host, port, chunk_size=2)
            self.assertFalse(res2.ok)
            self.assertEqual(res2.reason, "peer_quarantined")
        finally:
            evil_a.stop()

    def test_tampered_merkle_root_quarantines_peer(self) -> None:
        def tamper_merkle(blk: dict[str, Any]) -> dict[str, Any]:
            bad = dict(blk)
            bad["tx_merkle_root"] = "f" * 64
            return bad

        evil = AntsSyncNode(
            self.tmp / "evil_m",
            mode="online",
            ants_enabled=True,
            tamper_block_fn=tamper_merkle,
        )
        evil.append_signed_block([_make_sample_tx(evil, 1)])
        honest = AntsSyncNode(self.tmp / "honest_m", mode="online", ants_enabled=True)

        host, port = evil.start()
        try:
            res = honest.sync_from_peer(host, port)
            self.assertFalse(res.ok)
            self.assertEqual(res.quarantined_peer, evil.node_id)
            self.assertIn("merkle", res.reason)
            self.assertTrue(honest.reputation.is_quarantined(evil.node_id))
        finally:
            evil.stop()

    def test_local_mode_and_ants_off_refusal_fail_closed(self) -> None:
        local_node = AntsSyncNode(self.tmp / "local_node", mode="local", ants_enabled=True)
        with self.assertRaises(SyncPolicyError):
            local_node.start()
        with self.assertRaises(SyncPolicyError):
            local_node.sync_from_peer("127.0.0.1", 65500)

        off_node = AntsSyncNode(self.tmp / "off_node", mode="online", ants_enabled=False)
        with self.assertRaises(SyncPolicyError):
            off_node.start()
        with self.assertRaises(SyncPolicyError):
            off_node.sync_from_peer("127.0.0.1", 65500)


class TestMultiNodeSandboxedBorrowPower(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="sios-power-net-test-"))
        self.artifact = self.tmp / "model_weights.bin"
        self.artifact.write_bytes(b"ProjectAlpha-deterministic-weight-tensor-v1" * 128)
        self.expected_weight_sha = sha256_file(self.artifact)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_live_bwrap_offload_attestation_signature_and_credits(self) -> None:
        worker = NetworkPowerWorker(
            self.tmp / "worker",
            lend_enabled=True,
            mode="online",
            artifact_path=self.artifact,
        )
        client_home = self.tmp / "client_home"
        save_power_settings(PowerSettings(borrow_enabled=True, lend_enabled=False), client_home)
        client = NetworkPowerClient(client_home, borrow_enabled=True, mode="online")

        host, port = worker.start()
        try:
            raw_in = b"ProjectAlpha-input-payload"
            res = client.dispatch_job(
                host,
                port,
                job_kind="hash_rounds",
                payload={"input_b64": base64.b64encode(raw_in).decode("ascii"), "rounds": 25},
                expected_weight_sha256=self.expected_weight_sha,
                spot_check=True,
                credit_cost=3.0,
            )
            self.assertTrue(res.ok, f"Expected ok, got reason={res.reason}")
            self.assertEqual(res.sandbox_backend, "bwrap")
            self.assertEqual(res.weight_sha256, self.expected_weight_sha)
            self.assertEqual(len(res.attestation_sha256), 64)
            self.assertIsNotNone(res.receipt)
            self.assertEqual(res.worker_id, worker.worker_id)

            # Verify deterministic hash rounds result
            expected = raw_in
            for _ in range(25):
                expected = hashlib.sha256(expected).digest()
            self.assertEqual(res.output_bytes, expected.hex().encode("ascii"))

            # Check honest live status
            live = get_power_live_status(client_home)
            self.assertEqual(live["completed_jobs"], 1)
            self.assertEqual(live["rejected_jobs"], 0)
            self.assertEqual(live["verified_credits"], 3.0)
            self.assertTrue(live["active_worker_attestation"]["verified"])
            self.assertEqual(live["active_worker_attestation"]["sandbox_backend"], "bwrap")
        finally:
            worker.stop()

    def test_cheating_workers_rejected_penalized_and_quarantined(self) -> None:
        for mode_name, expected_reason_sub in (
            ("output", "spot_check"),
            ("signature", "signature"),
            ("attestation", "attestation"),
        ):
            with self.subTest(tamper_mode=mode_name):
                sub_dir = self.tmp / f"cheat_{mode_name}"
                worker = NetworkPowerWorker(
                    sub_dir / "worker",
                    lend_enabled=True,
                    mode="online",
                    artifact_path=self.artifact,
                    tamper_mode=mode_name,
                )
                client = NetworkPowerClient(sub_dir / "client", borrow_enabled=True, mode="online")
                host, port = worker.start()
                try:
                    res = client.dispatch_job(
                        host,
                        port,
                        job_kind="canary",
                        payload={"n": 42},
                        expected_weight_sha256=self.expected_weight_sha,
                        spot_check=True,
                    )
                    self.assertFalse(res.ok)
                    self.assertTrue(res.cheated)
                    self.assertIn(expected_reason_sub, res.reason)
                    self.assertTrue(client.ledger.is_banned(worker.worker_id))

                    # Subsequent attempt refuses banned worker immediately
                    res2 = client.dispatch_job(
                        host,
                        port,
                        job_kind="canary",
                        payload={"n": 42},
                        spot_check=True,
                    )
                    self.assertFalse(res2.ok)
                    self.assertEqual(res2.reason, "worker_banned")
                finally:
                    worker.stop()

    def test_borrow_power_policy_refusal_local_mode_and_disabled(self) -> None:
        w_local = NetworkPowerWorker(self.tmp / "w_local", lend_enabled=True, mode="local", allow_local_lan_override=False)
        with self.assertRaises(PowerPolicyError):
            w_local.start()

        c_local = NetworkPowerClient(self.tmp / "c_local", borrow_enabled=True, mode="local", allow_local_lan_override=False)
        with self.assertRaises(PowerPolicyError):
            c_local.dispatch_job("127.0.0.1", 65501)

        c_off = NetworkPowerClient(self.tmp / "c_off", borrow_enabled=False, mode="online")
        with self.assertRaises(PowerPolicyError):
            c_off.dispatch_job("127.0.0.1", 65501)


class TestLiveTelemetryAndKeySealing(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="sios-live-api-test-"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_web_shell_live_endpoints_and_zero_plaintext_keys(self) -> None:
        # Populate real Ants sync state + Power state inside base_dir
        sync_dir = self.tmp / "ants" / "sync"
        node = AntsSyncNode(sync_dir, mode="online", ants_enabled=True)
        node.append_signed_block([_make_sample_tx(node, 1)])
        node.append_signed_block([_make_sample_tx(node, 2)])

        save_power_settings(PowerSettings(borrow_enabled=True, lend_enabled=False), self.tmp)
        worker = NetworkPowerWorker(self.tmp / "ext_worker", lend_enabled=True, mode="online")
        client = NetworkPowerClient(self.tmp, borrow_enabled=True, mode="online")
        w_host, w_port = worker.start()
        try:
            job_res = client.dispatch_job(w_host, w_port, job_kind="canary", payload={"n": 7}, credit_cost=2.0)
            self.assertTrue(job_res.ok)
        finally:
            worker.stop()

        shell = BreathShellServer(base_dir=self.tmp, host="127.0.0.1", port=0)
        s_host, s_port = shell.start()
        url = f"http://{s_host}:{s_port}"
        try:
            req_a = urllib.request.Request(f"{url}/api/ants/live", headers={"X-SiOS-Token": shell.session_token})
            with urllib.request.urlopen(req_a, timeout=5) as r:
                self.assertEqual(r.status, 200)
                ants_live = json.loads(r.read().decode("utf-8"))
            self.assertTrue(ants_live["ok"])
            self.assertEqual(ants_live["chain_height"], 2)
            self.assertEqual(ants_live["block_count"], 3)
            self.assertEqual(ants_live["sync_cursor"]["height"], 2)
            self.assertEqual(ants_live["quarantined_peers_count"], 0)

            req_p = urllib.request.Request(f"{url}/api/power/live", headers={"X-SiOS-Token": shell.session_token})
            with urllib.request.urlopen(req_p, timeout=5) as r:
                self.assertEqual(r.status, 200)
                power_live = json.loads(r.read().decode("utf-8"))
            self.assertTrue(power_live["ok"])
            self.assertTrue(power_live["borrow_enabled"])
            self.assertEqual(power_live["completed_jobs"], 1)
            self.assertEqual(power_live["rejected_jobs"], 0)
            self.assertEqual(power_live["verified_credits"], 2.0)
            self.assertTrue(power_live["active_worker_attestation"]["verified"])
        finally:
            shell.stop()

        # Verify Weekly Privacy Receipt reports zero plaintext keys remaining
        receipt = build_weekly_receipt(self.tmp)
        ks = receipt["payload"]["key_sealing"]
        self.assertEqual(ks["plaintext_keys_remaining"], 0)
        self.assertTrue(ks["all_keys_sealed"])

        # Sanity check direct helper matches API
        self.assertEqual(get_ants_live_status(self.tmp)["chain_height"], 2)
        self.assertEqual(get_power_live_status(self.tmp)["completed_jobs"], 1)


if __name__ == "__main__":
    unittest.main()
