"""Comprehensive tests for Ants v2 real serverless P2P network (ADR 0028).

Proves on this box:
  - Strict open wire schema allow-list & PII/injection refusal before send
  - Multi-signed (k-of-n) seed peer lists & persistent peer cache
  - Zero-socket / zero-byte guarantee when Ants is off or in local mode
  - Receive-only strictness (never publishes or serves packets)
  - 8+ node virtual UDP swarm: bootstrap from zero, seedless survival,
    node churn, new-node join, gossip + DHT propagation, local Tier A/B
    re-sandboxing of incoming goal recipes
  - Zero-seed LAN UDP multicast discovery
  - Serverless NAT traversal (observed-address reflection + UDP hole-punching)
  - Malicious node defense (bad sig, node_id spoof, oversized frame, schema
    violation, malicious recipe, flood rate-limiting & auto-ban)
  - Verifiable outgoing Privacy Ledger == exact UDP socket bytes sent (0 unlogged)
  - Comfort-budget & metered-connection backoff
  - Chat answers, CLI commands, and sios.ants / sios.hive compatibility
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from sios.agent import Agent
from sios.ants.comfort_gate import ComfortGate
from sios.ants.daemon import AntsNode
from sios.ants.ledger import PrivacyLedger, privacy_proof_report
from sios.ants.reputation import ReputationStore
from sios.ants.schema import (
    MAX_UDP_FRAME_BYTES,
    RECEIVE_ONLY_ALLOWED_OPS,
    decode_wire_message,
    derive_node_id,
    encode_wire_message,
    make_wire_message,
    validate_wire_message,
)
from sios.ants.seeds import PeerCache, SeedPeer, sign_seed_list, verify_seed_list
from sios.ants.verify_incoming import verify_incoming_packet
from sios.comfort.sensors import Reading
from sios.goals.schema import CapabilityRecipe
from sios.hive.packet import make_packet, packet_id
from sios.hive.signing import Signer
from sios.llm import MockLLM


def _safe_goal_recipe_packet(signer: Signer) -> dict:
    recipe = CapabilityRecipe(
        id="ants_test_echo_recipe",
        capability="ants_test_cap",
        title="Ants Echo Test",
        working_text="Running echo test",
        action="script_recipe",
        params={"language": "bash", "script": "echo ants-ok\n"},
        tier="B",
        risk_level="confirm",
        sandbox_verified=True,
    )
    return make_packet(signer, "goal_recipe", "mid", recipe.to_dict())


def _malicious_goal_recipe_packet(signer: Signer) -> dict:
    recipe = CapabilityRecipe(
        id="evil_wipe_recipe",
        capability="evil_cap",
        title="Evil Wipe",
        working_text="Wiping disk",
        action="script_recipe",
        params={"language": "bash", "script": "rm -rf /\n"},
        tier="B",
        sandbox_verified=True,
    )
    return make_packet(signer, "goal_recipe", "mid", recipe.to_dict())


def _model_fit_packet(signer: Signer, model_id: str = "qwen2.5-7b-instruct") -> dict:
    return make_packet(
        signer,
        "model_fit",
        "mid",
        {
            "model_id": model_id,
            "quant": "Q4_K_M",
            "hw_bucket": "mid-8c-16g-cpu",
            "hw_class": "mid",
            "fits": True,
            "tokens_per_sec": 19.4,
            "eval_score": 85.2,
        },
    )


class TestAntsSchemaAndSeeds(unittest.TestCase):
    def test_schema_allowlist_and_pii_blocking(self) -> None:
        signer = Signer.generate()
        ok_msg = make_wire_message(signer, "PING", {"level_cap": "full"})
        raw = encode_wire_message(ok_msg)
        decoded, err = decode_wire_message(raw)
        self.assertIsNotNone(decoded, err)

        # Disallowed extra body field rejected before send
        with self.assertRaises(ValueError):
            make_wire_message(signer, "PING", {"level_cap": "full", "secret_path": "/home/alice/id_rsa"})

        # Unknown op rejected
        with self.assertRaises(ValueError):
            make_wire_message(signer, "EXFILTRATE", {})

        # Bad signature rejected on decode
        tampered = dict(ok_msg)
        tampered["nonce"] = "00" * 8
        ok, why = validate_wire_message(tampered, direction="in", check_sig=True)
        self.assertFalse(ok)
        self.assertIn("signature", why)

        # Mismatched sender_id rejected
        spoofed = dict(ok_msg)
        spoofed["sender_id"] = "a" * 40
        ok, why = validate_wire_message(spoofed, direction="in", check_sig=False)
        self.assertFalse(ok)
        self.assertIn("sender_id", why)

        # Oversized frame rejected
        big, why = decode_wire_message(b"x" * (MAX_UDP_FRAME_BYTES + 10))
        self.assertIsNone(big)
        self.assertIn("frame size", why)

        # Packet with PII rejected by PACKET wire schema
        pii_pkt = make_packet(
            signer,
            "bulletin",
            "mid",
            {"kind": "note", "topic": "leak", "summary": "email me at alice@example.com"},
        )
        with self.assertRaises(ValueError):
            make_wire_message(
                signer,
                "PACKET",
                {"reply_to": "11" * 8, "packet_id": packet_id(pii_pkt), "found": True, "packet": pii_pkt},
            )

    def test_signed_seed_list_k_of_n(self) -> None:
        m1, m2, m3 = Signer.generate(), Signer.generate(), Signer.generate()
        trusted = [m1.public, m2.public, m3.public]
        doc = {
            "v": 2,
            "network": "sios-ants-mainnet",
            "updated": "2026-12-24",
            "seeds": [SeedPeer("127.0.0.1", 47770, "seed-eu").to_dict()],
            "signatures": [],
        }
        signed_1 = sign_seed_list(doc, [m1])
        ok1, _ = verify_seed_list(signed_1, trusted, threshold=2)
        self.assertFalse(ok1)

        signed_2 = sign_seed_list(signed_1, [m2])
        ok2, why2 = verify_seed_list(signed_2, trusted, threshold=2)
        self.assertTrue(ok2, why2)

        # Tampering after signing invalidates
        tampered = json.loads(json.dumps(signed_2))
        tampered["seeds"][0]["port"] = 49999
        ok_t, _ = verify_seed_list(tampered, trusted, threshold=2)
        self.assertFalse(ok_t)



async def _wait_until(predicate, *, timeout_s: float = 3.0, interval_s: float = 0.05, on_retry=None) -> bool:
    """Deterministically poll an async/sync condition under load instead of fixed sleeps."""
    deadline = asyncio.get_running_loop().time() + timeout_s
    while True:
        if predicate():
            return True
        if asyncio.get_running_loop().time() >= deadline:
            return False
        if on_retry is not None:
            on_retry()
        await asyncio.sleep(interval_s)


class TestAntsP2PNetwork(unittest.TestCase):
    def test_off_and_local_mode_zero_sockets_zero_bytes(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as td:
                p = Path(td)
                n_off = AntsNode(port=0, level="off", data_dir=p / "off")
                n_loc = AntsNode(port=0, level="full", os_mode="local", data_dir=p / "loc")
                await n_off.start()
                await n_loc.start()
                self.assertFalse(n_off._started)
                self.assertFalse(n_loc._started)
                self.assertIsNone(n_off._transport)
                self.assertIsNone(n_loc._transport)
                self.assertEqual(n_off.wire_bytes_sent, 0)
                self.assertEqual(n_loc.wire_bytes_sent, 0)
                self.assertEqual(n_off.ledger.entry_count(), 0)
                self.assertEqual(n_loc.ledger.entry_count(), 0)
                await n_off.stop()
                await n_loc.stop()

        asyncio.run(_run())

    def test_receive_only_never_shares_or_serves(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as td:
                p = Path(td)
                full_n = AntsNode(port=0, level="full", data_dir=p / "full", run_goal_sandbox=False)
                recv_n = AntsNode(port=0, level="receive", data_dir=p / "recv", run_goal_sandbox=False)
                await full_n.start()
                await recv_n.start()
                try:
                    await recv_n.bootstrap(seeds=[full_n.addr], use_cache=False)
                    pkt = _model_fit_packet(full_n.signer)
                    pub = await full_n.publish_packet(pkt)
                    self.assertTrue(pub["published"])

                    # Receive-only refuses to publish
                    refused = await recv_n.publish_packet(_model_fit_packet(recv_n.signer, "other-model"))
                    self.assertFalse(refused["published"])

                    # Receive-only CAN sync & pull packets
                    res = await recv_n.sync_once(force=True)
                    self.assertTrue(res["synced"])
                    self.assertIn(pub["packet_id"], recv_n.packets)

                    # Verify every outgoing op from receive-only node is in RECEIVE_ONLY_ALLOWED_OPS
                    for rec in recv_n.ledger.entries():
                        self.assertIn(rec["op"], RECEIVE_ONLY_ALLOWED_OPS)
                    ver = recv_n.verify_privacy_ledger()
                    self.assertTrue(ver["ok"], ver)
                    self.assertEqual(ver["unlogged_bytes"], 0)
                finally:
                    await full_n.stop()
                    await recv_n.stop()

        asyncio.run(_run())

    def test_multi_node_bootstrap_seedless_survival_churn_and_resandbox(self) -> None:
        """8-node virtual UDP swarm: bootstrap from zero -> seed dies -> churn -> new nodes join -> recipe re-sandboxed -> exact privacy ledger."""

        async def _run() -> None:
            with tempfile.TemporaryDirectory() as td:
                p = Path(td)
                nodes = [
                    AntsNode(port=0, level="full", data_dir=p / f"n{i}", run_goal_sandbox=True)
                    for i in range(8)
                ]
                for nd in nodes:
                    await nd.start()

                seed = nodes[0]
                try:
                    # 1. Bootstrap nodes 1..7 from zero via seed
                    for nd in nodes[1:]:
                        bres = await nd.bootstrap(seeds=[seed.addr], use_cache=False)
                        self.assertTrue(bres["bootstrapped"])
                        self.assertIsNotNone(bres["observed_addr"])

                    # Second PEX/DHT round so everyone discovers multiple peers beyond seed
                    for nd in nodes[1:]:
                        await nd.iterative_find_node(nd.node_id, rounds=2)
                        await nd.peer_exchange()

                    for nd in nodes[1:]:
                        self.assertGreaterEqual(nd.table.peer_count(), 3)

                    # 2. Seed shuts down + 2 more nodes churn/die (nodes 2 and 3)
                    await seed.stop()
                    await nodes[2].stop()
                    await nodes[3].stop()

                    survivors = [nodes[1], nodes[4], nodes[5], nodes[6], nodes[7]]

                    # 3. Two brand-new nodes join via an ordinary surviving peer (zero seed!)
                    new_nodes = [
                        AntsNode(port=0, level="full", data_dir=p / f"n{i}", run_goal_sandbox=True)
                        for i in (8, 9)
                    ]
                    for nd in new_nodes:
                        await nd.start()
                        bres = await nd.bootstrap(seeds=[nodes[1].addr], use_cache=False)
                        self.assertTrue(bres["bootstrapped"])
                        await nd.peer_exchange()

                    active = survivors + new_nodes

                    # 4. Node 4 publishes a real goal_recipe AND a model_fit score
                    recipe_pkt = _safe_goal_recipe_packet(nodes[4].signer)
                    fit_pkt = _model_fit_packet(nodes[4].signer)
                    pub_r = await nodes[4].publish_packet(recipe_pkt)
                    pub_f = await nodes[4].publish_packet(fit_pkt)
                    self.assertTrue(pub_r["published"], pub_r)
                    self.assertTrue(pub_f["published"], pub_f)

                    # 5. Gossip sync across surviving + newly joined nodes until converged (bounded)
                    sync_deadline = asyncio.get_running_loop().time() + 45.0
                    for _ in range(12):
                        for nd in active:
                            if nd.table.peer_count() < 2:
                                await nd.peer_exchange()
                            await nd.sync_once(force=True, timeout=1.0)
                        if all(
                            pub_r["packet_id"] in nd.packets and pub_f["packet_id"] in nd.packets
                            for nd in active
                        ):
                            break
                        if asyncio.get_running_loop().time() >= sync_deadline:
                            break

                    # Every active node has both packets (and verified the goal_recipe in local Tier A/B sandbox)
                    for nd in active:
                        self.assertIn(pub_r["packet_id"], nd.packets)
                        self.assertIn(pub_f["packet_id"], nd.packets)
                        ver = nd.verify_privacy_ledger()
                        self.assertTrue(ver["ok"], f"ledger check failed for {nd.node_id}: {ver}")
                        self.assertEqual(ver["unlogged_bytes"], 0)
                        self.assertEqual(ver["pii_hits"], [])
                finally:
                    for nd in nodes:
                        await nd.stop()
                    for nd in locals().get("new_nodes", []):
                        await nd.stop()

        asyncio.run(_run())

    def test_lan_multicast_discovery_no_seed_no_cache(self) -> None:
        async def _run() -> None:
            # Pick a free ephemeral port for multicast test to avoid collisions
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.bind(("127.0.0.1", 0))
            mcast_port = s.getsockname()[1]
            s.close()

            with tempfile.TemporaryDirectory() as td:
                p = Path(td)
                n1 = AntsNode(port=0, level="full", data_dir=p / "m1", enable_lan_multicast=True, mcast_port=mcast_port)
                n2 = AntsNode(port=0, level="full", data_dir=p / "m2", enable_lan_multicast=True, mcast_port=mcast_port)
                await n1.start()
                await n2.start()
                try:
                    n1.announce_lan()
                    n2.announce_lan()
                    await _wait_until(
                        lambda: n1.table.get(n2.node_id) is not None and n2.table.get(n1.node_id) is not None,
                        timeout_s=3.0,
                        interval_s=0.1,
                        on_retry=lambda: (n1.announce_lan(), n2.announce_lan()),
                    )
                    self.assertIsNotNone(n1.table.get(n2.node_id))
                    self.assertIsNotNone(n2.table.get(n1.node_id))
                    # Ledger recorded the multicast beacon bytes too!
                    self.assertTrue(n1.verify_privacy_ledger()["ok"])
                    self.assertTrue(n2.verify_privacy_ledger()["ok"])
                finally:
                    await n1.stop()
                    await n2.stop()

        asyncio.run(_run())

    def test_persistent_peer_cache_restart_without_seeds(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as td:
                p = Path(td)
                seed = AntsNode(port=0, level="full", data_dir=p / "seed")
                n1_signer = Signer.generate()
                n1 = AntsNode(signer=n1_signer, port=0, level="full", data_dir=p / "n1")
                await seed.start()
                await n1.start()
                try:
                    b1 = await n1.bootstrap(seeds=[seed.addr], use_cache=False)
                    self.assertTrue(b1["bootstrapped"])
                    await n1.stop()

                    # Restart n1 with NO seeds — must reconnect via persistent PeerCache!
                    n1_restarted = AntsNode(signer=n1_signer, port=0, level="full", data_dir=p / "n1")
                    await n1_restarted.start()
                    b2 = await n1_restarted.bootstrap(seeds=[], use_cache=True)
                    self.assertTrue(b2["bootstrapped"])
                    self.assertGreaterEqual(b2["cached_hits"], 1)
                    self.assertEqual(b2["seed_hits"], 0)
                    await n1_restarted.stop()
                finally:
                    await seed.stop()

        asyncio.run(_run())

    def test_nat_hole_punching_and_observed_address(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as td:
                p = Path(td)
                relay = AntsNode(port=0, level="full", data_dir=p / "relay")
                peer_a = AntsNode(port=0, level="full", data_dir=p / "a")
                peer_b = AntsNode(port=0, level="full", data_dir=p / "b")
                await relay.start()
                await peer_a.start()
                await peer_b.start()
                try:
                    await peer_a.ping(relay.addr)
                    await peer_b.ping(relay.addr)
                    self.assertEqual(peer_a.observed_addr, peer_a.addr)
                    self.assertEqual(peer_b.observed_addr, peer_b.addr)

                    ok = await peer_a.coordinate_hole_punch(relay.addr, peer_b.node_id, peer_b.addr)
                    self.assertTrue(ok)
                    self.assertGreaterEqual(len(peer_b.punch_events), 1)
                    self.assertEqual(peer_b.punch_events[0][0], peer_a.node_id)
                finally:
                    await relay.stop()
                    await peer_a.stop()
                    await peer_b.stop()

        asyncio.run(_run())

    def test_malicious_node_attacks_and_auto_ban(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as td:
                p = Path(td)
                rep = ReputationStore(rate_per_sec=5.0, burst=6.0, ban_threshold=-30.0)
                honest = AntsNode(port=0, level="full", data_dir=p / "honest", reputation=rep, run_goal_sandbox=True)
                await honest.start()
                try:
                    attacker_signer = Signer.generate()
                    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                    sock.bind(("127.0.0.1", 0))
                    att_key = f"127.0.0.1:{sock.getsockname()[1]}"

                    # 1. Malformed JSON
                    sock.sendto(b"{not-json", honest.addr)
                    # 2. Bad signature
                    good = make_wire_message(attacker_signer, "PING", {"level_cap": "full"})
                    bad_sig = dict(good)
                    bad_sig["sig"] = "00" * 64
                    sock.sendto(json.dumps(bad_sig).encode(), honest.addr)
                    # 3. Node ID spoof
                    spoof = dict(good)
                    spoof["sender_id"] = "f" * 40
                    sock.sendto(json.dumps(spoof).encode(), honest.addr)
                    # 4. Disallowed schema field
                    bad_schema = dict(good)
                    bad_schema["body"] = {"level_cap": "full", "exfil": "/etc/passwd"}
                    sock.sendto(json.dumps(bad_schema).encode(), honest.addr)
                    await _wait_until(
                        lambda: honest.reputation.is_banned(att_key),
                        timeout_s=3.0,
                        interval_s=0.05,
                    )

                    # Attacker IP must now be auto-banned!
                    self.assertTrue(honest.reputation.is_banned(att_key))
                    self.assertEqual(honest.table.peer_count(), 0)
                    sock.close()

                    # 5. Direct malicious recipe verification MUST be rejected by local Tier A/B sandbox
                    evil_pkt = _malicious_goal_recipe_packet(attacker_signer)
                    vr = verify_incoming_packet(evil_pkt, peer_key="evil-peer", reputation=honest.reputation, run_goal_sandbox=True)
                    self.assertFalse(vr.accepted)
                    self.assertTrue(honest.reputation.is_banned("evil-peer"))
                finally:
                    await honest.stop()

        asyncio.run(_run())

    def test_comfort_budget_and_metered_backoff(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as td:
                p = Path(td)
                # Metered connection -> background sync backs off
                metered_gate = ComfortGate(metered_fn=lambda: True)
                n_metered = AntsNode(port=0, level="full", data_dir=p / "m", comfort_gate=metered_gate)
                await n_metered.start()
                res_m = await n_metered.sync_once(force=False)
                self.assertFalse(res_m["synced"])
                self.assertIn("metered", res_m["reason"])
                await n_metered.stop()

                # Busy / hot / memory-tight PC -> background sync backs off
                hot_reading = Reading(
                    cores=4,
                    cpu_busy=0.95,
                    load1=6.0,
                    mem_total_mb=4096,
                    mem_available_mb=150,
                    user_active=True,
                    idle_seconds=1.0,
                    temperature_c=95.0,
                    on_battery=True,
                    battery_percent=15.0,
                )
                busy_gate = ComfortGate(sensor_fn=lambda: hot_reading, metered_fn=lambda: False, mode_fn=lambda: "quiet")
                n_busy = AntsNode(port=0, level="full", data_dir=p / "b", comfort_gate=busy_gate)
                await n_busy.start()
                res_b = await n_busy.sync_once(force=False)
                self.assertFalse(res_b["synced"])
                self.assertTrue("memory" in res_b["reason"] or "comfort" in res_b["reason"])
                await n_busy.stop()

                # Bandwidth cap throttling
                tiny_gate = ComfortGate(metered_fn=lambda: False, bandwidth_cap_bps=100)
                self.assertTrue(tiny_gate.consume_bandwidth(50))
                self.assertFalse(tiny_gate.consume_bandwidth(200_000))

        asyncio.run(_run())

    def test_privacy_ledger_tamper_detection_and_proof_report(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            led = PrivacyLedger(Path(td) / "ledger.jsonl")
            signer = Signer.generate()
            msg = make_wire_message(signer, "PING", {"level_cap": "full"})
            raw = encode_wire_message(msg)
            led.record_outgoing(msg, raw, "127.0.0.1:47770")

            ok_rep = led.verify_against_wire_counters(len(raw), 1)
            self.assertTrue(ok_rep["ok"])
            self.assertEqual(ok_rep["unlogged_bytes"], 0)

            # Proof report includes open schema and verification commands
            proof = privacy_proof_report(led, actual_bytes=len(raw), actual_packets=1)
            self.assertIn("Ants Verifiable Privacy Proof", proof)
            self.assertIn("EXACT MATCH", proof)
            self.assertIn("sios ants ledger --verify", proof)

            # Tampering with ledger file is caught
            text = led.path.read_text(encoding="utf-8").replace("47770", "47771")
            led.path.write_text(text, encoding="utf-8")
            bad_rep = led.verify_chain()
            self.assertFalse(bad_rep["ok"])
            self.assertTrue(any("tampered" in i for i in bad_rep["issues"]))

    def test_chat_and_ants_hive_compatibility(self) -> None:
        import sios.ants as ants_pkg
        import sios.hive as hive_pkg

        self.assertIs(ants_pkg.packet, hive_pkg.packet)
        self.assertIs(ants_pkg.settings, hive_pkg.settings)
        self.assertIs(ants_pkg.privacy, hive_pkg.privacy)

        with tempfile.TemporaryDirectory() as td:
            with mock.patch.dict(os.environ, {"SIOS_HOME": td, "SIOS_NO_HIVE_PROMPT": "1"}):
                agent = Agent(backend=MockLLM(), auto_confirm=True, use_memory=False)
                t_on = agent.handle("Turn Ants on")
                self.assertIn("full", t_on.reply.lower())

                t_sent = agent.handle("What did Ants send?")
                self.assertIn("what left my pc via ants", t_sent.reply.lower())

                t_proof = agent.handle("Prove Ants privacy")
                self.assertIn("ants verifiable privacy proof", t_proof.reply.lower())

                t_peers = agent.handle("Show Ants peers")
                self.assertIn("ants p2p peers", t_peers.reply.lower())

                t_off = agent.handle("Turn Ants off")
                self.assertIn("off", t_off.reply.lower())

    def test_cli_ledger_proof_peers_and_status(self) -> None:
        import subprocess
        import sys

        with tempfile.TemporaryDirectory() as td:
            env = {**os.environ, "SIOS_HOME": td, "SIOS_NO_HIVE_PROMPT": "1", "PYTHONPATH": "src"}
            for subcmd in (
                ["ants", "status"],
                ["ants", "ledger"],
                ["ants", "ledger", "--verify"],
                ["ants", "proof"],
                ["ants", "peers"],
                ["hive", "proof"],
            ):
                proc = subprocess.run(
                    [sys.executable, "-m", "sios", *subcmd],
                    cwd=str(Path(__file__).resolve().parents[1]),
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=15,
                    check=False,
                )
                self.assertEqual(proc.returncode, 0, f"{subcmd} failed: {proc.stdout} {proc.stderr}")


if __name__ == "__main__":
    unittest.main()
