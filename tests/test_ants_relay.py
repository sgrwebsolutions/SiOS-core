"""Tests for Ants v3 opt-in circuit relays & Simulated Symmetric NAT fallback."""

from __future__ import annotations

import asyncio
import base64
import tempfile
import unittest
from pathlib import Path
from typing import Any

from sios.ants.crypto import ANT3_MAGIC
from sios.ants.daemon import AntsNode
from sios.ants.relay_circuit import RelayCircuitManager
from sios.ants.schema import make_wire_message
from sios.hive.packet import make_packet, packet_id
from sios.hive.signing import Signer


class SymmetricNAT:
    """RFC 4787 Symmetric NAT simulator (Address- and Port-Dependent Mapping & Filtering).

    An internal node behind this NAT talks to the outside world through a local
    gateway socket; for EACH distinct external destination (dst_ip, dst_port),
    the NAT allocates a brand-new external UDP port and ONLY forwards inbound
    datagrams that arrive from that exact (dst_ip, dst_port).
    Direct UDP and naive hole-punching between two SymmetricNATs therefore FAIL,
    just like carrier-grade NAT (CGNAT) and strict corporate/mobile routers.
    """

    def __init__(self, internal_node: AntsNode) -> None:
        self.node = internal_node
        self._mappings: dict[tuple[str, int], tuple[asyncio.DatagramTransport, int]] = {}
        self.dropped_inbound: int = 0
        self._orig_sendto: Any = None

    def attach(self) -> None:
        """Intercept the node's outbound UDP sendto to route through Symmetric NAT mappings."""
        assert self.node._transport is not None
        transport = self.node._transport
        self._orig_sendto = transport.sendto
        nat = self

        def _nat_sendto(data: bytes, addr: tuple[str, int]) -> None:
            loop = asyncio.get_running_loop()
            loop.create_task(nat._egress(data, addr))

        transport.sendto = _nat_sendto  # type: ignore[method-assign]

    async def _egress(self, data: bytes, dst: tuple[str, int]) -> None:
        entry = self._mappings.get(dst)
        if entry is None:
            loop = asyncio.get_running_loop()
            nat = self

            class _ExtProto(asyncio.DatagramProtocol):
                def datagram_received(self, rx_data: bytes, rx_addr: tuple[str, int]) -> None:
                    # Symmetric NAT strict filtering: ONLY accept from exact dst!
                    if rx_addr != dst:
                        nat.dropped_inbound += 1
                        return
                    nat.node._on_datagram(rx_data, rx_addr)

            ext_t, _ = await loop.create_datagram_endpoint(
                lambda: _ExtProto(),
                local_addr=("127.0.0.1", 0),
            )
            ext_port = int(ext_t.get_extra_info("socket").getsockname()[1])
            entry = (ext_t, ext_port)
            self._mappings[dst] = entry
        ext_t, _ = entry
        ext_t.sendto(data, dst)

    def external_port_for(self, dst: tuple[str, int]) -> int | None:
        entry = self._mappings.get(dst)
        return entry[1] if entry else None

    def close(self) -> None:
        for ext_t, _ in self._mappings.values():
            ext_t.close()
        self._mappings.clear()


def _sample_recipe_packet(signer: Signer, title: str = "Symmetric NAT relay recipe") -> dict[str, Any]:
    return make_packet(
        signer,
        "recipe",
        "mid",
        {
            "title": title,
            "summary": "Safe recipe transferred end-to-end encrypted through a volunteer relay",
            "category": "media",
            "steps": ["install vlc", "open file"],
        },
    )


class TestAntsCircuitRelay(unittest.TestCase):
    def test_opt_in_relay_disabled_by_default(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as td:
                p = Path(td)
                normal = AntsNode(port=0, level="full", data_dir=p / "normal")  # enable_relay=False default
                client = AntsNode(port=0, level="full", data_dir=p / "client")
                await normal.start()
                await client.start()
                try:
                    self.assertFalse(normal.enable_relay)
                    ok = await client.register_with_relay(normal.addr, timeout=1.0)
                    self.assertFalse(ok)
                finally:
                    await client.stop()
                    await normal.stop()

        asyncio.run(_run())

    def test_symmetric_nat_auto_fallback_e2e_encrypted_relay_and_zero_knowledge(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as td:
                p = Path(td)
                # Public volunteer relay node (opt-in enable_relay=True)
                relay = AntsNode(port=0, level="full", data_dir=p / "relay", enable_relay=True)
                # Peer A & Peer B behind two strict RFC 4787 Symmetric NATs
                node_a = AntsNode(port=0, level="full", data_dir=p / "a", run_goal_sandbox=False)
                node_b = AntsNode(port=0, level="full", data_dir=p / "b", run_goal_sandbox=False)

                await relay.start()
                await node_a.start()
                await node_b.start()

                nat_a = SymmetricNAT(node_a)
                nat_b = SymmetricNAT(node_b)
                nat_a.attach()
                nat_b.attach()

                try:
                    # Both peers discover the relay & B registers as reachable via relay
                    p_a = await node_a.ping(relay.addr, timeout=1.0)
                    self.assertIsNotNone(p_a)
                    self.assertIn(relay.node_id, node_a.known_relays)

                    reg_ok = await node_b.register_with_relay(relay.addr, timeout=1.0)
                    self.assertTrue(reg_ok)

                    # B's external address as seen by relay (behind Symmetric NAT B!)
                    b_ext_port = nat_b.external_port_for(relay.addr)
                    self.assertIsNotNone(b_ext_port)
                    assert b_ext_port is not None
                    b_external_addr = ("127.0.0.1", b_ext_port)

                    # Put a signed packet on Node B
                    secret_title = "UniqueRelayRecipe-987654"
                    pkt = _sample_recipe_packet(node_b.signer, title=secret_title)
                    pid = packet_id(pkt)
                    node_b.packets[pid] = pkt
                    node_b.log.append(pkt)

                    # Direct UDP & hole-punch to B's NAT-mapped external port MUST fail,
                    # and connect_or_relay MUST automatically fall back to the circuit relay!
                    conn = await node_a.connect_or_relay(
                        node_b.node_id, b_external_addr, timeout=0.35
                    )
                    self.assertTrue(conn["connected"], f"relay fallback failed: {conn}")
                    self.assertEqual(conn["mode"], "relay")
                    vaddr = conn["addr"]
                    self.assertTrue(vaddr[0].startswith("relay:"))

                    # Confirm E2E Noise_XX session is established directly between A and B
                    sess_ab = node_a.get_session(vaddr)
                    self.assertIsNotNone(sess_ab)
                    assert sess_ab is not None
                    self.assertEqual(sess_ab.peer_node_id, node_b.node_id)

                    # Exchange encrypted RPCs & fetch the signed packet end-to-end through relay!
                    pong = await node_a.send_rpc("PING", {"level_cap": "full"}, vaddr, timeout=1.5)
                    self.assertIsNotNone(pong)
                    assert pong is not None
                    self.assertEqual(pong[0]["sender_id"], node_b.node_id)

                    pkt_res = await node_a.send_rpc("GET_PACKET", {"packet_id": pid}, vaddr, timeout=1.5)
                    self.assertIsNotNone(pkt_res)
                    assert pkt_res is not None
                    self.assertTrue(pkt_res[0]["body"]["found"])
                    self.assertEqual(pkt_res[0]["body"]["packet"]["body"]["title"], secret_title)

                    # ZERO-KNOWLEDGE PROOF: inspect everything the relay forwarded!
                    rstats = relay.relay_manager.stats()
                    self.assertGreater(rstats["total_frames_forwarded"], 0)
                    self.assertEqual(rstats["rejected_plaintext_frames"], 0)
                    for sample in relay.relay_manager.observed_frame_samples:
                        self.assertTrue(sample.startswith(ANT3_MAGIC), "relay forwarded non-ANT3 frame!")
                        self.assertNotIn(secret_title.encode("utf-8"), sample, "relay saw plaintext!")
                        self.assertNotIn(b"GET_PACKET", sample, "relay saw plaintext RPC op!")

                    # EXACT PRIVACY LEDGER PROOF on all three nodes (0 unlogged bytes!)
                    for n in (node_a, node_b, relay):
                        proof = n.verify_privacy_ledger()
                        self.assertTrue(proof["ok"], f"ledger issues: {proof['issues']}")
                        self.assertEqual(proof["unlogged_bytes"], 0)
                        self.assertTrue(proof["bytes_match"])
                        self.assertTrue(proof["packets_match"])
                finally:
                    nat_a.close()
                    nat_b.close()
                    await node_a.stop()
                    await node_b.stop()
                    await relay.stop()

        asyncio.run(_run())

    def test_relay_rejects_plaintext_and_enforces_rate_limit_and_circuit_cap(self) -> None:
        mgr = RelayCircuitManager(enabled=True, max_circuits=1, rate_bps=100.0, burst_bytes=200.0)
        ok, _, _ = mgr.register("b" * 40, ("127.0.0.1", 5000))
        self.assertTrue(ok)
        circ, err = mgr.open_circuit("a" * 40, ("127.0.0.1", 4000), "b" * 40)
        self.assertIsNotNone(circ, err)
        assert circ is not None

        # Second circuit rejected by max_circuits=1
        circ2, err2 = mgr.open_circuit("c" * 40, ("127.0.0.1", 4001), "b" * 40)
        self.assertIsNone(circ2)
        self.assertIn("capacity", err2)

        # Plaintext frame rejected by relay manager
        plain_b64 = base64.b64encode(b'{"op":"PING"}').decode("ascii")
        ep, rerr = mgr.validate_and_route_frame(circ.circuit_id, "a" * 40, plain_b64)
        self.assertIsNone(ep)
        self.assertIn("plaintext", rerr)
        self.assertEqual(mgr.rejected_plaintext_frames, 1)

        # Schema also refuses plaintext RELAY_DATA before it can ever leave a PC
        signer = Signer.generate()
        with self.assertRaises(ValueError):
            make_wire_message(signer, "RELAY_DATA", {"circuit_id": circ.circuit_id, "frame_b64": plain_b64})

        # Rate limit enforcement
        ant3_frame = base64.b64encode(ANT3_MAGIC + b"\x04" + b"x" * 150).decode("ascii")
        ep1, _ = mgr.validate_and_route_frame(circ.circuit_id, "a" * 40, ant3_frame)
        self.assertIsNotNone(ep1)
        ep2, rerr2 = mgr.validate_and_route_frame(circ.circuit_id, "a" * 40, ant3_frame)
        self.assertIsNone(ep2)
        self.assertIn("rate limit", rerr2)
        self.assertEqual(mgr.rate_limited_frames, 1)

    def test_relay_reputation_and_automatic_failover_to_healthy_relay(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as td:
                p = Path(td)
                bad_relay = AntsNode(port=0, level="full", data_dir=p / "r_bad", enable_relay=True)
                good_relay = AntsNode(port=0, level="full", data_dir=p / "r_good", enable_relay=True)
                node_a = AntsNode(port=0, level="full", data_dir=p / "a")
                node_b = AntsNode(port=0, level="full", data_dir=p / "b")
                await bad_relay.start()
                await good_relay.start()
                await node_a.start()
                await node_b.start()
                try:
                    # A discovers both relays; B registers only on good_relay, then bad_relay dies!
                    await node_a.ping(bad_relay.addr, timeout=1.0)
                    await node_a.ping(good_relay.addr, timeout=1.0)
                    self.assertTrue(await node_b.register_with_relay(good_relay.addr, timeout=1.0))

                    bad_id = bad_relay.node_id
                    bad_score_before = node_a.reputation.score(bad_id)
                    await bad_relay.stop()

                    # Force unreachable direct addr so A must use relay failover
                    conn = await node_a.connect_or_relay(
                        node_b.node_id, ("127.0.0.1", 1), timeout=0.25
                    )
                    self.assertTrue(conn["connected"])
                    self.assertEqual(conn["mode"], "relay")
                    self.assertEqual(conn["relay_addr"], good_relay.addr)
                    # Dead relay was penalized for dropping
                    self.assertLess(node_a.reputation.score(bad_id), bad_score_before)
                finally:
                    await node_a.stop()
                    await node_b.stop()
                    await good_relay.stop()

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
