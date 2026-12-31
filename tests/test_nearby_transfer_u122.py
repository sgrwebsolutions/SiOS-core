"""Unit tests for Upgrade 122 (ADR 0195): encrypted nearby file transfer, pairing, discovery & service."""

from __future__ import annotations

import ast
import http.client
import os
import re
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class NearbyTransferU122Test(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home_a = self.root / "home_a"
        self.base_a = self.root / "base_a"
        self.home_b = self.root / "home_b"
        self.base_b = self.root / "base_b"
        for h, b in ((self.home_a, self.base_a), (self.home_b, self.base_b)):
            (h / "Downloads").mkdir(parents=True, exist_ok=True)
            b.mkdir(parents=True, exist_ok=True)
        (self.home_a / "Downloads" / "project_alpha.txt").write_bytes(b"secret-free-project-alpha-payload")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_identity_generation_and_permissions(self) -> None:
        from sios.core import nearby_transfer as nt

        id1 = nt.ensure_device_identity(self.base_a)
        id2 = nt.ensure_device_identity(self.base_a)
        self.assertEqual(id1["fingerprint"], id2["fingerprint"])
        self.assertTrue(nt.valid_fingerprint(id1["fingerprint"]))
        self.assertEqual(stat.S_IMODE(Path(id1["key_path"]).stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(Path(id1["cert_path"]).stat().st_mode), 0o600)

    def test_short_code_pairing_and_encrypted_transfer_end_to_end(self) -> None:
        from sios.core import nearby_transfer as nt
        from sios.core import send_to_people as sp

        port = _free_port()
        nt.set_inbox_config(self.base_b, enabled=True, port=port)
        srv = nt.NearbyTLSServer(self.base_b, self.home_b, host="127.0.0.1", port=port)
        srv.start()
        try:
            # Plain HTTP fails
            with self.assertRaises(Exception):
                c = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
                c.request("POST", "/sios-inbox", body=b"x", headers={"X-SiOS-Filename": "x.txt"})
                c.getresponse()

            # Short-code mutual pairing
            sess = nt.start_pairing("Sam", base_dir=self.base_b, host="127.0.0.1", port=port)
            self.assertRegex(sess["code"], r"^\d{3}-\d{3}$")
            self.assertTrue(Path(sess["qr_svg"]).is_file())
            req = nt.request_pairing("Alex", "127.0.0.1", port, sess["code"], base_dir=self.base_a)
            self.assertTrue(req["ok"], req)
            # Before host confirms, complete_pairing fails closed
            early = nt.complete_pairing(req["session_id"], sess["code"], base_dir=self.base_a)
            self.assertFalse(early["ok"])
            # Host confirms -> initiator completes
            self.assertTrue(nt.confirm_pairing(sess["session_id"], sess["code"], base_dir=self.base_b)["ok"])
            self.assertTrue(nt.complete_pairing(req["session_id"], sess["code"], base_dir=self.base_a)["ok"])

            # Single-use: reusing code fails
            reuse = nt.request_pairing("Alex", "127.0.0.1", port, sess["code"], base_dir=self.base_a)
            self.assertFalse(reuse["ok"])

            # Encrypted transfer succeeds
            dev = (sp.find_contact("Alex", self.base_a) or {}).get("device") or {}
            ok, why = nt.send_file_encrypted(dev, str(self.home_a / "Downloads" / "project_alpha.txt"), base_dir=self.base_a)
            self.assertTrue(ok, why)
            got = self.home_b / "Downloads" / "SiOS Received" / "project_alpha.txt"
            self.assertTrue(got.is_file())
            self.assertEqual(got.read_bytes(), b"secret-free-project-alpha-payload")
            self.assertEqual(stat.S_IMODE(got.stat().st_mode), 0o600)

            # Removing contact revokes access fail-closed
            sp.remove_contact("Sam", self.base_b)
            ok2, _why2 = nt.send_file_encrypted(dev, str(self.home_a / "Downloads" / "project_alpha.txt"), base_dir=self.base_a)
            self.assertFalse(ok2)
        finally:
            srv.stop()

    def test_pairing_lockout_after_bad_guesses(self) -> None:
        from sios.core import nearby_transfer as nt

        port = _free_port()
        srv = nt.NearbyTLSServer(self.base_b, self.home_b, host="127.0.0.1", port=port)
        srv.start()
        try:
            sess = nt.start_pairing("Sam", base_dir=self.base_b, host="127.0.0.1", port=port)
            wrong = "000-000" if sess["code"] != "000-000" else "999-999"
            for _ in range(nt.MAX_PAIRING_ATTEMPTS):
                r = nt.request_pairing("Alex", "127.0.0.1", port, wrong, base_dir=self.base_a)
                self.assertFalse(r["ok"])
            # Even the real code is now locked out
            real_try = nt.request_pairing("Alex", "127.0.0.1", port, sess["code"], base_dir=self.base_a)
            self.assertFalse(real_try["ok"])
        finally:
            srv.stop()

    def test_discovery_opt_in_and_no_auto_pair(self) -> None:
        from sios.core import nearby_transfer as nt
        from sios.core import send_to_people as sp

        self.assertFalse(nt.discovery_enabled(self.base_a))
        self.assertFalse(nt.send_discovery_beacon(self.base_b, target_host="127.0.0.1", udp_port=47999))
        nt.set_discovery_enabled(True, self.base_a)
        nt.set_discovery_enabled(True, self.base_b)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.bind(("127.0.0.1", 0))
            udp_port = int(s.getsockname()[1])
        disc = nt.NearbyDiscovery(self.base_a, bind_host="127.0.0.1", udp_port=udp_port, target_host="127.0.0.1")
        self.assertTrue(disc.start_listener())
        try:
            self.assertTrue(nt.send_discovery_beacon(self.base_b, target_host="127.0.0.1", udp_port=udp_port))
            deadline = time.time() + 2.0
            peers = []
            while time.time() < deadline:
                peers = disc.list_peers()
                if peers:
                    break
                time.sleep(0.05)
            self.assertTrue(peers)
            self.assertEqual(sp.load_contacts(self.base_a), [])
        finally:
            disc.stop()

    def test_static_invariants_and_import_speed(self) -> None:
        for rel in (
            "src/sios/core/nearby_transfer.py",
            "src/sios/core/nearby_service.py",
            "src/sios/core/send_to_people.py",
        ):
            src = (ROOT / rel).read_text(encoding="utf-8")
            self.assertNotIn("shell=True", src)
            self.assertNotIn("sudo", src)
            self.assertIsNone(re.search(r"\b(eval|exec)\(", src))
            tree = ast.parse(src, feature_version=(3, 10))
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    length = (node.end_lineno or node.lineno) - node.lineno + 1
                    self.assertLessEqual(length, 250, f"{rel}:{node.name} is {length} lines")
        # Plain-HTTP HTTPConnection must not exist in send_to_people.py
        sp_src = (ROOT / "src/sios/core/send_to_people.py").read_text(encoding="utf-8")
        self.assertNotIn("HTTPConnection(", sp_src)
        # import sios.cli <= 45 ms
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                "import time; t0=time.perf_counter(); import sios.cli; print((time.perf_counter()-t0)*1000)",
            ],
            env={**os.environ, "PYTHONPATH": str(ROOT / "src")},
            capture_output=True,
            text=True,
            check=True,
        )
        ms = float(proc.stdout.strip())
        self.assertLessEqual(ms, 45.0, f"import sios.cli took {ms:.1f} ms")


if __name__ == "__main__":
    unittest.main()
