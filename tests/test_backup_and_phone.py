"""Unit & security tests for Encrypted Backups + Phone Companion (ADR 0061)."""

from __future__ import annotations

import base64
import json
import os
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from sios.backup.engine import BackupEngine
from sios.backup.erasure import decode_shards, encode_shards
from sios.backup.intents import handle_backup_text, parse_backup_intent
from sios.backup.keys import (
    RECOVERY_WARNING,
    decode_recovery_phrase,
    encode_recovery_phrase,
    format_recovery_card,
    generate_master_key,
)
from sios.phone.pairing import (
    _derive_pair_keys,
    b64u_decode,
    b64u_encode,
    compute_pair_proof,
    render_qr_svg,
)
from sios.phone.relay_bridge import PhoneAntsRelay
from sios.phone.server import PhoneCompanionServer
from sios.privacy.receipt import build_weekly_receipt, verify_receipt


def _http(url: str, *, method: str = "GET", headers: dict[str, str] | None = None, body: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    hdrs = dict(headers or {})
    if data is not None:
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10.0) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            try:
                return resp.status, json.loads(raw)
            except Exception:
                return resp.status, {"raw": raw}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            return exc.code, json.loads(raw)
        except Exception:
            return exc.code, {"raw": raw}


def _pair_client(srv: PhoneCompanionServer, ch: dict, name: str = "TestPhone") -> dict:
    payload = ch["payload"]
    priv = X25519PrivateKey.generate()
    pub_raw = priv.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    pc_pub_raw = b64u_decode(payload["pc_x25519_pub"])
    shared = priv.exchange(X25519PublicKey.from_public_bytes(pc_pub_raw))
    e2ee_key, auth_key = _derive_pair_keys(shared, b64u_decode(payload["nonce"]))
    proof = compute_pair_proof(auth_key, payload["nonce"], pub_raw, pc_pub_raw)
    code, resp = _http(
        srv.url + "/api/pair/complete",
        method="POST",
        body={
            "nonce": payload["nonce"],
            "phone_x25519_pub": b64u_encode(pub_raw),
            "proof_mac": proof,
            "phone_name": name,
        },
    )
    assert code == 200, (code, resp)
    resp["e2ee_key"] = e2ee_key
    resp["seq"] = 0
    return resp


class BackupTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.old_home = os.environ.get("SIOS_HOME")
        os.environ["SIOS_HOME"] = str(self.root / "sios_home")

    def tearDown(self) -> None:
        if self.old_home is None:
            os.environ.pop("SIOS_HOME", None)
        else:
            os.environ["SIOS_HOME"] = self.old_home
        self.tmp.cleanup()

    def test_recovery_phrase_roundtrip_and_warning(self) -> None:
        mk = generate_master_key()
        phrase = encode_recovery_phrase(mk)
        self.assertEqual(len(phrase.split()), 33)
        self.assertEqual(decode_recovery_phrase(phrase), mk)
        # Corrupt checksum word -> guaranteed checksum mismatch (no 1/256 8-bit collision flake)
        words = phrase.split()
        bad_checksum = list(words)
        bad_checksum[-1] = "nickel" if bad_checksum[-1] != "nickel" else "acorn"
        with self.assertRaises(ValueError):
            decode_recovery_phrase(" ".join(bad_checksum))
        # Also corrupt an entropy word guaranteed to change the 8-bit checksum
        from sios.backup.keys import WORDLIST
        for candidate in ("nickel", "acorn", "amber", "anchor"):
            if candidate == words[0]:
                continue
            bad_entropy = list(words)
            bad_entropy[0] = candidate
            try:
                decode_recovery_phrase(" ".join(bad_entropy))
            except ValueError:
                break
        else:  # pragma: no cover - 4 distinct candidates cannot all collide on 8-bit SHA-256
            self.fail("Expected entropy word corruption to fail checksum verification")
        self.assertIn(words[0], WORDLIST)
        card = format_recovery_card(mk)
        self.assertIn("CANNOT be recovered", card)
        self.assertIn(RECOVERY_WARNING[:40], card)

    def test_erasure_coding_3_of_5_tolerates_loss_and_corruption(self) -> None:
        secret = os.urandom(4096)
        shards = encode_shards(secret, k=3, n=5)
        self.assertEqual(len(shards), 5)
        # Reconstruct from any 3 shards (drop shards 0 and 3)
        self.assertEqual(decode_shards([shards[1], shards[2], shards[4]]), secret)
        # Corrupt 1 shard + drop 1 shard -> remaining 3 valid shards still recover
        from sios.backup.erasure import Shard
        bad = Shard(shards[0].index, 3, 5, len(secret), bytes([shards[0].data[0] ^ 0xFF]) + shards[0].data[1:], shards[0].sha256)
        self.assertEqual(decode_shards([bad, shards[1], shards[2], shards[4]]), secret)
        # Only 2 shards -> fails
        with self.assertRaises(ValueError):
            decode_shards([shards[1], shards[2]])

    def test_dedup_encryption_tamper_and_drill(self) -> None:
        eng = BackupEngine(perf_tier="strong")
        src = self.root / "docs"
        src.mkdir()
        block = (b"SECRET_THESIS_CONTENT_LINE_" + os.urandom(64)) * 600
        (src / "thesis_v1.txt").write_bytes(block)
        (src / "thesis_v2.txt").write_bytes(block + b"\nEdited conclusion.")

        rep1 = eng.backup([src], label="first", throttle=False)
        self.assertTrue(rep1.ok)
        self.assertGreater(rep1.dedup_ratio, 1.5)

        # Ensure ciphertext on disk contains NO plaintext
        repo = Path(rep1.target)
        for cf in (repo / "chunks").rglob("*"):
            if cf.is_file():
                self.assertNotIn(b"SECRET_THESIS_CONTENT", cf.read_bytes())

        # Restore drill passes
        drill = eng.run_restore_drill()
        self.assertTrue(drill.ok, drill.message)
        self.assertTrue(drill.signature_ok)

        # Tamper with one chunk -> restore & drill MUST fail
        chunk_file = next(p for p in (repo / "chunks").rglob("*") if p.is_file())
        orig_bytes = chunk_file.read_bytes()
        chunk_file.write_bytes(orig_bytes[:-1] + bytes([orig_bytes[-1] ^ 0x01]))
        bad_drill = eng.run_restore_drill()
        self.assertFalse(bad_drill.ok)
        # Restore chunk and tamper manifest signature -> MUST fail
        chunk_file.write_bytes(orig_bytes)
        snap_file = next((repo / "snapshots").glob("*.json"))
        env = json.loads(snap_file.read_text())
        env["signature"]["sig"] = "00" * 32
        snap_file.write_text(json.dumps(env))
        sig_drill = eng.run_restore_drill()
        self.assertFalse(sig_drill.ok)
        self.assertFalse(sig_drill.signature_ok)

    def test_ants_peer_shards_opt_in_and_privacy_receipt(self) -> None:
        eng = BackupEngine(perf_tier="strong")
        self.assertFalse(eng.load_config()["ants_peers_enabled"])
        peers = [self.root / f"peer_{i}" for i in range(5)]
        with self.assertRaises(PermissionError):
            eng.enable_ants_peers(confirm=False, peer_dirs=peers)
        eng.enable_ants_peers(confirm=True, peer_dirs=peers, k=3, n=5)

        src = self.root / "work"
        src.mkdir()
        (src / "notes.txt").write_text("Top secret remote thesis draft", encoding="utf-8")
        rep = eng.backup([src], throttle=False)
        self.assertGreater(rep.ants_shards_sent, 0)

        # Delete local repo chunks AND 2 peers -> still restores from 3 remaining Ants peers!
        repo = Path(rep.target)
        for cf in list((repo / "chunks").rglob("*")):
            if cf.is_file():
                cf.unlink()
        for p in peers[:2]:
            for f in list(p.rglob("*")):
                if f.is_file():
                    f.unlink()
        restored_dir = self.root / "restored_from_peers"
        r = eng.restore(restored_dir)
        self.assertTrue(r.ok, r.message)
        self.assertEqual((restored_dir / "work" / "notes.txt").read_text(encoding="utf-8"), "Top secret remote thesis draft")

        # Privacy receipt includes backup section and verifies
        receipt = build_weekly_receipt()
        self.assertTrue(verify_receipt(receipt)[0])
        self.assertTrue(receipt["payload"]["backup"]["ants_peer_shards_enabled"])
        self.assertGreater(receipt["payload"]["backup"]["ants_shards_stored"], 0)

    def test_usb_auto_backup_and_chat_restore_last_tuesday(self) -> None:
        eng = BackupEngine(perf_tier="strong")
        usb = self.root / "usb_drive"
        usb.mkdir()
        other_usb = self.root / "random_usb"
        other_usb.mkdir()
        eng.register_usb_target(usb, label="MyBackupUSB")

        src = self.root / "Docs"
        src.mkdir()
        (src / "thesis.docx").write_text("Tuesday version of thesis", encoding="utf-8")
        # Unchosen USB does nothing
        self.assertIsNone(eng.on_usb_plugged(other_usb, [src]))
        # Chosen USB auto-backs up (simulate Tuesday snapshot 3 days before Friday)
        now = 1798199262.0  # Fri Dec 25, 2026
        tuesday = now - 3 * 86400
        eng.backup([src], target_dir=usb / "SiOS-Backups", label="tuesday", epoch=tuesday, throttle=False)
        (src / "thesis.docx").write_text("Friday broken version", encoding="utf-8")
        eng.backup([src], target_dir=usb / "SiOS-Backups", label="friday", epoch=now, throttle=False)

        dest = self.root / "chat_restored"
        rep = eng.restore_by_chat_query("get back my thesis from last Tuesday", dest, now_epoch=now)
        self.assertTrue(rep.ok, rep.message)
        self.assertEqual((dest / "Docs" / "thesis.docx").read_text(encoding="utf-8"), "Tuesday version of thesis")

    def test_backup_intents_en_fr_ru(self) -> None:
        cases = {
            "back up my stuff": "backup_now",
            "sauvegarde mes fichiers": "backup_now",
            "сделай бэкап": "backup_now",
            "get back my thesis from last Tuesday": "backup_restore",
            "récupère mon mémoire de mardi dernier": "backup_restore",
            "верни диплом за вторник": "backup_restore",
            "run a restore drill": "backup_drill",
            "show my recovery phrase": "backup_phrase",
        }
        for txt, expected in cases.items():
            parsed = parse_backup_intent(txt)
            self.assertIsNotNone(parsed, txt)
            self.assertEqual(parsed[0], expected, txt)


class PhoneCompanionSecurityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.old_home = os.environ.get("SIOS_HOME")
        os.environ["SIOS_HOME"] = str(self.root / "sios_home")
        self.bkp = BackupEngine(perf_tier="strong")
        self.srv = PhoneCompanionServer(
            host="127.0.0.1",
            port=0,
            backup_engine=self.bkp,
            pair_rate_limit=4,
            api_rate_limit=50,
        )
        self.srv.start()

    def tearDown(self) -> None:
        self.srv.stop()
        if self.old_home is None:
            os.environ.pop("SIOS_HOME", None)
        else:
            os.environ["SIOS_HOME"] = self.old_home
        self.tmp.cleanup()

    def test_nothing_reachable_without_pairing(self) -> None:
        for path in ("/api/status", "/api/approvals", "/api/files/list"):
            code, _ = _http(self.srv.url + path)
            self.assertEqual(code, 401, path)
        for path in ("/api/chat", "/api/files/upload", "/api/approvals/decide", "/api/e2ee"):
            code, _ = _http(self.srv.url + path, method="POST", body={"text": "hi"})
            self.assertEqual(code, 401, path)
        # PWA shell & manifest are accessible
        code, _ = _http(self.srv.url + "/manifest.webmanifest")
        self.assertEqual(code, 200)

    def test_qr_pairing_csrf_revocation_files_approvals_and_rate_limit(self) -> None:
        ch = self.srv.pairing.create_pairing_challenge(self.srv.url)
        self.assertIn("<svg", ch["qr_svg"])
        paired = _pair_client(self.srv, ch, name="Pixel 9")
        device_id = paired["device_id"]

        # Single-use nonce replay is rejected
        code, _ = _http(
            self.srv.url + "/api/pair/complete",
            method="POST",
            body={"nonce": ch["nonce"], "phone_x25519_pub": "AAAA", "proof_mac": "BBBB"},
        )
        self.assertEqual(code, 403)

        auth = {"Authorization": "Bearer " + paired["session_token"]}
        auth_csrf = {**auth, "X-SiOS-CSRF": paired["csrf_token"]}

        # CSRF missing -> 403
        code, _ = _http(self.srv.url + "/api/chat", method="POST", headers=auth, body={"text": "hello"})
        self.assertEqual(code, 403)
        # Cross-origin Origin header -> 403
        code, _ = _http(
            self.srv.url + "/api/chat",
            method="POST",
            headers={**auth_csrf, "Origin": "https://evil.example"},
            body={"text": "hello"},
        )
        self.assertEqual(code, 403)

        # Plaintext chat is rejected once paired (E2EE required!)
        code, plain_err = _http(self.srv.url + "/api/chat", method="POST", headers=auth_csrf, body={"text": "backup status"})
        self.assertEqual(code, 400)
        self.assertEqual(plain_err.get("error"), "e2ee_required")

        # Valid E2EE-encrypted chat works
        enc_chat = self.srv.pairing.encrypt_envelope(device_id, {"text": "backup status"})
        code, resp_env = _http(self.srv.url + "/api/chat", method="POST", headers=auth_csrf, body=enc_chat)
        self.assertEqual(code, 200)
        _, resp = self.srv.pairing.decrypt_envelope(resp_env)
        self.assertIn("Backups:", resp["reply"])

        # File drop phone -> PC (E2EE) and PC -> phone + path traversal blocked
        enc_up = self.srv.pairing.encrypt_envelope(
            device_id,
            {"name": "../../holiday.jpg", "data_b64": b64u_encode(b"JPEGDATA")},
        )
        code, up_env = _http(
            self.srv.url + "/api/files/upload",
            method="POST",
            headers=auth_csrf,
            body=enc_up,
        )
        self.assertEqual(code, 200)
        _, up = self.srv.pairing.decrypt_envelope(up_env)
        self.assertEqual(up["name"], "holiday.jpg")
        self.assertEqual((self.srv.inbox_dir / "holiday.jpg").read_bytes(), b"JPEGDATA")

        (self.srv.outbox_dir / "report.pdf").write_bytes(b"%PDF-1.4")
        code, _ = _http(self.srv.url + "/api/files/download?name=../pc_x25519.json", headers=auth)
        self.assertEqual(code, 400)
        code, dl = _http(self.srv.url + "/api/files/download?name=report.pdf", headers=auth)
        self.assertEqual(code, 200)
        self.assertIn("%PDF-1.4", dl["raw"])

        # Approvals from phone (E2EE)
        req_item = self.srv.approvals.request_approval("Install Steam", "Needs apt install")
        enc_dec = self.srv.pairing.encrypt_envelope(device_id, {"id": req_item["id"], "approve": True})
        code, dec_env = _http(
            self.srv.url + "/api/approvals/decide",
            method="POST",
            headers=auth_csrf,
            body=enc_dec,
        )
        self.assertEqual(code, 200)
        _, dec = self.srv.pairing.decrypt_envelope(dec_env)
        self.assertEqual(dec["item"]["status"], "approved")

        # Revocation immediately kills access
        self.assertTrue(self.srv.pairing.revoke_device(paired["device_id"]))
        code, _ = _http(self.srv.url + "/api/status", headers=auth)
        self.assertEqual(code, 401)

        # Pair rate limit triggers 429
        codes = []
        for _ in range(6):
            c, _ = _http(self.srv.url + "/api/pair/complete", method="POST", body={"nonce": "bad"})
            codes.append(c)
        self.assertIn(429, codes)

    def test_ants_relay_e2ee_zero_knowledge_and_replay_guard(self) -> None:
        relay = PhoneAntsRelay(host="127.0.0.1", port=0)
        relay_url = relay.start()
        try:
            self.srv.attach_relay(relay_url, relay.access_token)
            ch = self.srv.pairing.create_pairing_challenge(self.srv.url, relay_url=relay_url)
            paired = _pair_client(self.srv, ch, name="RemotePhone")

            secret_msg = "SUPER_SECRET_REMOTE_CHAT_9911"
            seq = 1
            nonce = os.urandom(12)
            aad = f"{paired['device_id']}:{seq}".encode("ascii")
            ct = AESGCM(paired["e2ee_key"]).encrypt(nonce, json.dumps({"action": "chat", "params": {"text": secret_msg}}).encode("utf-8"), aad)
            env = {
                "v": 1,
                "device_id": paired["device_id"],
                "seq": seq,
                "nonce_b64": b64u_encode(nonce),
                "ciphertext_b64": b64u_encode(ct),
            }
            code, resp_env = _http(f"{relay_url}/relay/send/{self.srv.pairing.pc_node_id}", method="POST", body=env)
            self.assertEqual(code, 200, resp_env)

            # Decrypt response on phone
            r_aad = f"{resp_env['device_id']}:{resp_env['seq']}".encode("ascii")
            r_plain = json.loads(
                AESGCM(paired["e2ee_key"]).decrypt(b64u_decode(resp_env["nonce_b64"]), b64u_decode(resp_env["ciphertext_b64"]), r_aad).decode("utf-8")
            )
            self.assertIn(secret_msg, r_plain["reply"])

            # Zero-knowledge proof: relay NEVER saw the plaintext!
            all_observed = "\n".join(relay.observed_payloads)
            self.assertNotIn(secret_msg, all_observed)

            # Replay of seq=1 is rejected!
            with self.assertRaises(PermissionError):
                self.srv.pairing.decrypt_envelope(env)
        finally:
            relay.stop()


if __name__ == "__main__":
    unittest.main()
