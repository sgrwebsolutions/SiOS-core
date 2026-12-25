"""Unit tests for Ants layered bootstrap, anti-eclipse AddrMan, and NAT traversal (ADR 0054)."""

from __future__ import annotations

import json
import socket
import tempfile
import threading
import unittest
from pathlib import Path

from sios.ants.addrman import (
    AddrMan,
    decode_friend_code,
    encode_friend_code,
    netgroup_of,
    parse_signed_dns_txt,
    sign_dns_seed_txt,
)
from sios.ants.nat import attempt_dcutr_upgrade, classify_nat, probe_peer_reflection, try_port_mapping
from sios.ants.signing import Signer
from sios.privacy.ledger import load_privacy_policy, read_egress_entries, save_privacy_policy


class TestAntsBootstrapAndNat(unittest.TestCase):
    def test_01_addrman_anti_eclipse_persistence_and_ipv6_first(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "addrman.json"
            am = AddrMan(p, max_per_netgroup=4)
            # 4 honest peers across 4 distinct /16s + 1 IPv6 peer
            am.add(node_id="honest1", host="198.51.1.10", port=47770, source="seed")
            am.add(node_id="honest2", host="198.52.2.10", port=47770, source="seed")
            am.add(node_id="honest3", host="203.0.113.5", port=47770, source="seed")
            am.add(node_id="honest_v6", host="2001:db8:abcd::1", port=47770, source="seed")
            for h in ("198.51.1.10", "198.52.2.10", "203.0.113.5", "2001:db8:abcd::1"):
                am.record_outcome(h, 47770, ok=True)

            # Eclipse attack: flood 100 attacker IPs from a single /16 (10.99.x.x)
            for i in range(100):
                am.add(node_id=f"evil{i}", host=f"10.99.{i // 250}.{i % 250 + 1}", port=47770, source="pex")
            evil_stored = [e for e in am.entries.values() if e.netgroup == "v4:10.99"]
            self.assertLessEqual(len(evil_stored), 4)

            # Outbound selection: IPv6 first, max 1 per netgroup, honest peers dominate
            out = am.select_outbound(count=5, prefer_ipv6=True, max_per_netgroup=1)
            self.assertTrue(out[0].ipv6)
            self.assertEqual(len({e.netgroup for e in out}), len(out))
            self.assertLessEqual(sum(1 for e in out if e.netgroup == "v4:10.99"), 1)

            # Persistence: reload when all seeds are dead
            am.save()
            am2 = AddrMan(p)
            self.assertEqual(len(am2.entries), len(am.entries))

    def test_02_signed_dns_seeds_and_friend_code(self) -> None:
        s = Signer.generate()
        evil = Signer.generate()
        good_rec = sign_dns_seed_txt("seed1.example.net", 47770, s)
        forged_rec = sign_dns_seed_txt("evil.example.net", 47770, evil)
        parsed = parse_signed_dns_txt([good_rec, forged_rec, "garbage"], {s.public})
        self.assertEqual(parsed, [("seed1.example.net", 47770)])

        code = encode_friend_code("friend-pc-1", "2001:db8::42", 47770, s.public)
        self.assertTrue(code.startswith("SIOS-PEER-"))
        dec = decode_friend_code(code)
        self.assertEqual(dec["host"], "2001:db8::42")
        self.assertEqual(dec["port"], 47770)

    def test_03_nat_classification_reflection_dcutr_and_kill_switch(self) -> None:
        self.assertEqual(classify_nat(("10.0.0.2", 5000), ("1.2.3.4", 5000), ("1.2.3.4", 5000)).nat_type, "port_restricted")
        self.assertEqual(classify_nat(("10.0.0.2", 5000), ("1.2.3.4", 5001), ("1.2.3.4", 5099)).nat_type, "symmetric")
        self.assertEqual(classify_nat(("10.0.0.2", 5000), ("100.64.0.9", 5001), ("100.64.0.9", 5099), cgnat_hint=True).nat_type, "double_nat_cgnat")
        self.assertEqual(classify_nat(("fd00::2", 5000), ("fd00::2", 5000), ("fd00::2", 5000), is_ipv6=True).nat_type, "open_ipv6")
        self.assertEqual(try_port_mapping(47770, opt_in=False).protocol, "disabled")

        # Real UDP reflection + DCUtR punch + PrivacyLedger logging + kill switch
        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td)
            srv = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            srv.bind(("127.0.0.1", 0))
            srv_addr = srv.getsockname()
            stop = threading.Event()
            def serve():
                srv.settimeout(0.2)
                while not stop.is_set():
                    try:
                        data, src = srv.recvfrom(2048)
                        obj = json.loads(data.decode("utf-8"))
                        if obj.get("t") == "REFLECT":
                            srv.sendto(json.dumps({"t": "REFLECTED", "ip": src[0], "port": src[1]}).encode(), src)
                        elif obj.get("t") == "DCUTR_PING":
                            srv.sendto(json.dumps({"t": "DCUTR_PONG"}).encode(), src)
                    except OSError:
                        continue
            th = threading.Thread(target=serve, daemon=True)
            th.start()
            try:
                cli = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                cli.bind(("127.0.0.1", 0))
                obs = probe_peer_reflection(cli, srv_addr, privacy_dir=pdir)
                self.assertEqual(obs, cli.getsockname())
                self.assertTrue(attempt_dcutr_upgrade(cli, srv_addr, privacy_dir=pdir))
                self.assertGreaterEqual(len(read_egress_entries(pdir)), 2)

                # Kill switch stops all Ants UDP egress immediately
                pol = load_privacy_policy(pdir)
                pol.ants_kill_switch = True
                save_privacy_policy(pol, pdir)
                self.assertIsNone(probe_peer_reflection(cli, srv_addr, privacy_dir=pdir))
                cli.close()
            finally:
                stop.set()
                th.join(timeout=1.0)
                srv.close()


if __name__ == "__main__":
    unittest.main()
