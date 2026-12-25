"""Unit tests for ADR 0070: TPM 2.0 / Passphrase Key Sealing & Security Audit Round 4."""
from __future__ import annotations

import base64
import http.client
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path

from sios.ants.blockchain import HiveChainNode, create_signed_tx, verify_merkle_inclusion
from sios.brain.downloader import validate_download_url
from sios.core.atomic import write_atomic_json
from sios.games.recipes import GameFixRecipe, game_recipe_path, validate_game_recipe_security
from sios.opener.universal import _is_unsafe_member_path, _parse_info_plist_bytes
from sios.privacy.receipt import build_weekly_receipt
from sios.security.key_sealing import KeySealManager, KeyUnsealError
from sios.ui.web_shell import BreathShellServer


class KeySealingAndSecurityR4Tests(unittest.TestCase):
    def test_passphrase_key_sealing_tamper_migration_and_rotation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            old = os.environ.get("SIOS_HOME")
            os.environ["SIOS_HOME"] = str(root)
            try:
                mgr = KeySealManager(root, passphrase="correct-horse-battery-staple")
                secret = b"ed25519-super-secret-seed-32bytes"
                env_path = mgr.seal_key("ants_node", secret, purpose="ants_ed25519")
                self.assertEqual(stat.S_IMODE(env_path.stat().st_mode), 0o600)
                self.assertEqual(mgr.unseal_key("ants_node", purpose="ants_ed25519"), secret)

                # Wrong purpose (AAD mismatch) -> fail closed
                with self.assertRaises(KeyUnsealError):
                    mgr.unseal_key("ants_node", purpose="backup_master")

                # Wrong passphrase -> fail closed
                wrong = KeySealManager(root, passphrase="wrong-passphrase")
                with self.assertRaises(KeyUnsealError):
                    wrong.unseal_key("ants_node", purpose="ants_ed25519")

                # 1-byte ciphertext tamper -> fail closed
                doc = json.loads(env_path.read_text(encoding="utf-8"))
                ct = bytearray(base64.b64decode(doc["ciphertext_b64"]))
                ct[0] ^= 0x01
                doc["ciphertext_b64"] = base64.b64encode(bytes(ct)).decode("ascii")
                env_path.write_text(json.dumps(doc), encoding="utf-8")
                with self.assertRaises(KeyUnsealError):
                    mgr.unseal_key("ants_node", purpose="ants_ed25519")

                # Legacy plaintext key migration & zero-wipe
                legacy = root / "ants" / "identity.json"
                legacy.parent.mkdir(parents=True, exist_ok=True)
                legacy.write_bytes(b'{"secret":"legacy-key-bytes"}')
                mig = mgr.migrate_plaintext_key(legacy, "ants_migrated", purpose="ants_ed25519")
                self.assertTrue(mig["ok"])
                self.assertFalse(legacy.exists())
                self.assertEqual(mgr.unseal_key("ants_migrated", purpose="ants_ed25519"), b'{"secret":"legacy-key-bytes"}')

                # Rotation creates a Rewind checkpoint
                rot = mgr.rotate_sealed_key("ants_migrated", b"rotated-new-secret", purpose="ants_ed25519")
                self.assertTrue(rot["ok"])
                self.assertTrue(rot["rewind_snapshot_id"])
                self.assertEqual(mgr.unseal_key("ants_migrated", purpose="ants_ed25519"), b"rotated-new-secret")

                # Weekly Privacy Receipt includes key_sealing section
                rec = build_weekly_receipt(root)
                ks = rec["payload"]["key_sealing"]
                self.assertGreaterEqual(ks["sealed_keys_count"], 2)
                self.assertEqual(ks["plaintext_keys_remaining"], 0)
                self.assertTrue(ks["all_keys_sealed"])
            finally:
                if old is None:
                    os.environ.pop("SIOS_HOME", None)
                else:
                    os.environ["SIOS_HOME"] = old

    def test_tpm2_backend_with_mock_tpm_harness(self) -> None:
        calls: list[str] = []
        sealed_store: dict[str, bytes] = {}

        def _mock_tpm(cmd: list[str], stdin_bytes: bytes | None) -> tuple[int, bytes, bytes]:
            calls.append(cmd[0])
            if cmd[0] == "tpm2_create":
                # Simple deterministic XOR seal in mock TPM
                sealed = bytes(b ^ 0x5A for b in (stdin_bytes or b""))
                sealed_store["priv"] = sealed
                return 0, sealed, b""
            if cmd[0] == "tpm2_unseal":
                plain = bytes(b ^ 0x5A for b in (stdin_bytes or b""))
                return 0, plain, b""
            return 0, b"", b""

        with tempfile.TemporaryDirectory() as td:
            mgr = KeySealManager(Path(td), tpm_runner=_mock_tpm)
            self.assertEqual(mgr.backend_name, "tpm2")
            mgr.seal_key("backup_master", b"tpm-protected-master-key", purpose="backup")
            out = mgr.unseal_key("backup_master", purpose="backup")
            self.assertEqual(out, b"tpm-protected-master-key")
            for expected in ("tpm2_createprimary", "tpm2_create", "tpm2_load", "tpm2_unseal"):
                self.assertIn(expected, calls)

    def test_round4_security_fixes_regressions(self) -> None:
        # SEC-R4-01: leading '-' argument injection & XML entity bomb
        self.assertTrue(_is_unsafe_member_path("-o/tmp/pwn"))
        self.assertEqual(_parse_info_plist_bytes(b"<!DOCTYPE plist [<!ENTITY xxe SYSTEM 'file:///etc/passwd'>]><plist/>"), {})

        # SEC-R4-04: Merkle proof depth & hex validation
        self.assertFalse(verify_merkle_inclusion("not-hex", [], "a" * 64))
        self.assertFalse(verify_merkle_inclusion("a" * 64, [{"position": "left", "hash": "b" * 64}] * 65, "a" * 64))

        # SEC-R4-07: Game slug traversal & launch_options / LD_PRELOAD injection
        p = game_recipe_path("../../etc/passwd")
        self.assertNotIn("..", p.parts)
        bad_rec = GameFixRecipe(
            game_slug="cyberpunk",
            game_name="CP",
            proton_version="GE9",
            translator="proton",
            launch_options="%command%; rm -rf /",
            env_vars={"LD_PRELOAD": "/tmp/evil.so"},
        )
        ok_g, _ = validate_game_recipe_security(bad_rec)
        self.assertFalse(ok_g)

        # SEC-R4-08: Downloader SSRF URL blocking
        self.assertFalse(validate_download_url("file:///etc/passwd")[0])
        self.assertFalse(validate_download_url("http://169.254.169.254/latest/meta-data/")[0])
        self.assertFalse(validate_download_url("http://10.0.0.5/model.gguf")[0])
        self.assertTrue(validate_download_url("https://huggingface.co/model.gguf")[0])

        # SEC-R4-05: Breath Shell CSRF cross-origin POST rejected with 403
        with tempfile.TemporaryDirectory() as td:
            srv = BreathShellServer(host="127.0.0.1", port=0, base_dir=Path(td))
            host, port = srv.start()
            try:
                conn = http.client.HTTPConnection(host, port, timeout=5)
                conn.request(
                    "POST",
                    "/api/ants/toggle",
                    body=b'{"enabled":true}',
                    headers={"Content-Type": "application/json", "Origin": "https://evil.attacker.example"},
                )
                resp = conn.getresponse()
                self.assertEqual(resp.status, 403)
                conn.close()
            finally:
                srv.stop()

        # SEC-R4-06: Atomic write refuses symlinked .bak without following it
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            victim = root / "victim.txt"
            victim.write_text("do-not-touch", encoding="utf-8")
            target = root / "cfg.json"
            write_atomic_json(target, {"v": 1})
            bak = root / "cfg.json.bak"
            bak.unlink(missing_ok=True)
            os.symlink(victim, bak)
            write_atomic_json(target, {"v": 2})
            self.assertEqual(victim.read_text(encoding="utf-8"), "do-not-touch")


if __name__ == "__main__":
    unittest.main()
