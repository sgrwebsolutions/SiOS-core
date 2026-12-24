"""Tests for Ants v3 Noise_XX_25519_ChaChaPoly_SHA256 transport encryption."""

from __future__ import annotations

import asyncio
import json
import socket
import tempfile
import unittest
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

from sios.ants.crypto import (
    NoiseXXHandshake,
    make_identity_binding,
    noise_rekey,
    verify_identity_binding,
    x25519_pub_bytes,
)
from sios.ants.daemon import AntsNode
from sios.ants.reputation import ReputationStore
from sios.ants.schema import encode_wire_message, make_wire_message
from sios.hive.signing import Signer


class TestAntsNoiseCrypto(unittest.TestCase):
    def test_noise_xx_handshake_and_identity_binding(self) -> None:
        s_init = Signer.generate()
        s_resp = Signer.generate()
        x_init = X25519PrivateKey.generate()
        x_resp = X25519PrivateKey.generate()

        hs_i = NoiseXXHandshake(initiator=True, signer=s_init, static_priv=x_init)
        hs_r = NoiseXXHandshake(
            initiator=False, signer=s_resp, static_priv=x_resp, session_id=hs_i.session_id
        )

        m1 = hs_i.write_msg1()
        ok1, err1 = hs_r.read_msg1(m1)
        self.assertTrue(ok1, err1)

        m2 = hs_r.write_msg2()
        ok2, err2 = hs_i.read_msg2(m2)
        self.assertTrue(ok2, err2)

        m3, sess_i = hs_i.write_msg3()
        sess_r, err3 = hs_r.read_msg3(m3)
        self.assertIsNotNone(sess_r, err3)
        assert sess_r is not None

        # Transcript hashes match, keys are complementary, identities verified
        self.assertEqual(sess_i.handshake_hash, sess_r.handshake_hash)
        self.assertEqual(sess_i.peer_pubkey, s_resp.public)
        self.assertEqual(sess_r.peer_pubkey, s_init.public)

        # Bidirectional AEAD encryption
        ct1 = sess_i.encrypt_frame(b"hello responder")
        pt1, err = sess_r.decrypt_frame(ct1)
        self.assertEqual(err, "")
        self.assertEqual(pt1, b"hello responder")

        ct2 = sess_r.encrypt_frame(b"hello initiator")
        pt2, err = sess_i.decrypt_frame(ct2)
        self.assertEqual(err, "")
        self.assertEqual(pt2, b"hello initiator")

    def test_identity_binding_rejects_forgery(self) -> None:
        signer = Signer.generate()
        other = Signer.generate()
        x_priv = X25519PrivateKey.generate()
        x_other = X25519PrivateKey.generate()

        bind = make_identity_binding(signer, x_priv)
        ok, err, _, _ = verify_identity_binding(bind, x25519_pub_bytes(x_priv))
        self.assertTrue(ok, err)

        # Wrong static X25519 key
        ok_x, _, _, _ = verify_identity_binding(bind, x25519_pub_bytes(x_other))
        self.assertFalse(ok_x)

        # Swapped Ed25519 pubkey
        bad_pub = dict(bind)
        bad_pub["pubkey"] = other.public
        ok_p, _, _, _ = verify_identity_binding(bad_pub, x25519_pub_bytes(x_priv))
        self.assertFalse(ok_p)

        # Forged signature
        bad_sig = dict(bind)
        bad_sig["bind_sig"] = "00" * 64
        ok_s, _, _, _ = verify_identity_binding(bad_sig, x25519_pub_bytes(x_priv))
        self.assertFalse(ok_s)

    def test_forward_secrecy_rekeying_replay_and_aead_tamper(self) -> None:
        s_i = Signer.generate()
        s_r = Signer.generate()
        hs_i = NoiseXXHandshake(
            initiator=True, signer=s_i, static_priv=X25519PrivateKey.generate(), rekey_after_messages=3
        )
        hs_r = NoiseXXHandshake(
            initiator=False,
            signer=s_r,
            static_priv=X25519PrivateKey.generate(),
            session_id=hs_i.session_id,
            rekey_after_messages=3,
        )
        hs_r.read_msg1(hs_i.write_msg1())
        hs_i.read_msg2(hs_r.write_msg2())
        m3, sess_i = hs_i.write_msg3()
        sess_r, _ = hs_r.read_msg3(m3)
        assert sess_r is not None

        old_key = sess_i._tx_key
        # Send 3 messages in epoch 0, then 4th triggers automatic rekey to epoch 1
        frames = [sess_i.encrypt_frame(f"msg-{k}".encode()) for k in range(5)]
        self.assertGreaterEqual(sess_i.tx_epoch, 1)
        self.assertGreaterEqual(sess_i.tx_rekeys, 1)
        self.assertNotEqual(sess_i._tx_key, old_key)
        self.assertEqual(sess_i._tx_key, noise_rekey(old_key))

        # Deliver out of order: epoch 0 msg 1, then epoch 1 msg 3 (triggers RX rekey),
        # then late in-flight epoch 0 msg 0 (accepted via grace window!)
        pt1, err = sess_r.decrypt_frame(frames[1])
        self.assertEqual(pt1, b"msg-1")
        pt3, err = sess_r.decrypt_frame(frames[3])
        self.assertEqual(pt3, b"msg-3")
        self.assertEqual(sess_r.rx_epoch, 1)
        pt0, err = sess_r.decrypt_frame(frames[0])
        self.assertEqual(pt0, b"msg-0")

        # Replay of msg-1 MUST be rejected
        pt_rep, err_rep = sess_r.decrypt_frame(frames[1])
        self.assertIsNone(pt_rep)
        self.assertIn("replayed", err_rep)

        # Replay of epoch 1 msg-3 MUST be rejected
        pt_rep3, err_rep3 = sess_r.decrypt_frame(frames[3])
        self.assertIsNone(pt_rep3)
        self.assertIn("replayed", err_rep3)

        # Tampering with 1 byte of ciphertext MUST fail AEAD
        tampered = bytearray(frames[4])
        tampered[-1] ^= 0xFF
        pt_bad, err_bad = sess_r.decrypt_frame(bytes(tampered))
        self.assertIsNone(pt_bad)
        self.assertIn("AEAD", err_bad)

    def test_live_nodes_rekey_downgrade_rejection_and_exact_ledger(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as td:
                p = Path(td)
                rep = ReputationStore(ban_threshold=-30.0)
                n1 = AntsNode(port=0, level="full", data_dir=p / "n1", rekey_after_messages=2)
                n2 = AntsNode(port=0, level="full", data_dir=p / "n2", reputation=rep, rekey_after_messages=2)
                await n1.start()
                await n2.start()
                try:
                    # Multiple PINGs trigger automatic Noise_XX rekeying live over UDP
                    for _ in range(4):
                        peer = await n1.ping(n2.addr, timeout=1.0)
                        self.assertIsNotNone(peer)

                    sess = n1.get_session(n2.addr)
                    self.assertIsNotNone(sess)
                    assert sess is not None
                    self.assertGreaterEqual(sess.tx_epoch, 1)

                    # Downgrade attack: raw plaintext signed PING sent to n2 MUST be rejected & banned
                    att = Signer.generate()
                    plain_ping = encode_wire_message(make_wire_message(att, "PING", {"level_cap": "full"}))
                    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                    sock.bind(("127.0.0.1", 0))
                    att_key = f"127.0.0.1:{sock.getsockname()[1]}"
                    sock.sendto(plain_ping, n2.addr)
                    await asyncio.sleep(0.05)
                    sock.close()

                    self.assertGreaterEqual(n2.downgrade_rejections, 1)
                    self.assertTrue(n2.reputation.is_banned(att_key))

                    # Exact privacy ledger verification on BOTH nodes (0 unlogged bytes!)
                    for node in (n1, n2):
                        proof = node.verify_privacy_ledger()
                        self.assertTrue(proof["ok"], f"ledger issues: {proof['issues']}")
                        self.assertEqual(proof["unlogged_bytes"], 0)
                        self.assertTrue(proof["bytes_match"])
                        self.assertTrue(proof["packets_match"])
                        self.assertGreater(proof["encrypted_entries"], 0)
                finally:
                    await n1.stop()
                    await n2.stop()

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
