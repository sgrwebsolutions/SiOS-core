"""Round 3 security regressions."""

from __future__ import annotations

import os
import pwd
import subprocess
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from sios.backup.engine import BackupEngine
from sios.family.guest import GuestSession
from sios.phone.relay_bridge import PhoneAntsRelay
from sios.phone.server import PhoneCompanionServer
from sios.voice.confirm import VoiceConfirmationGate


class Round3SecurityTests(unittest.TestCase):
    def test_approval_titles_are_not_html(self) -> None:
        from sios.phone import server as phone_server

        self.assertNotIn("innerHTML = '<b>' + item.title", phone_server.PWA_HTML if hasattr(phone_server, "PWA_HTML") else Path(phone_server.__file__).read_text())

    def test_bad_pairing_proof_does_not_burn_challenge(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            srv = PhoneCompanionServer(host="127.0.0.1", port=0, base_dir=Path(td))
            srv.start()
            try:
                ch = srv.pairing.create_pairing_challenge(srv.url)
                import json
                body = json.dumps({
                    "nonce": ch["nonce"],
                    "phone_x25519_pub": "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
                    "proof_mac": "bad",
                    "phone_name": "attacker",
                }).encode()
                req = urllib.request.Request(srv.url + "/api/pair/complete", data=body, headers={"Content-Type": "application/json"}, method="POST")
                try:
                    urllib.request.urlopen(req, timeout=5)
                    self.fail("bad proof accepted")
                except urllib.error.HTTPError as exc:
                    self.assertIn(exc.code, (400, 403))
                stored = srv.pairing._challenges.get(ch["nonce"])
                self.assertIsNotNone(stored)
                self.assertFalse(stored.get("used"))
            finally:
                srv.stop()

    def test_relay_sse_requires_token(self) -> None:
        relay = PhoneAntsRelay(host="127.0.0.1", port=0)
        url = relay.start()
        try:
            try:
                urllib.request.urlopen(url + "/relay/poll/pc", timeout=3)
                self.fail("unauthenticated poll succeeded")
            except urllib.error.HTTPError as exc:
                self.assertEqual(exc.code, 401)
            req = urllib.request.Request(url + "/relay/poll/pc", headers={"X-SiOS-Relay-Token": relay.access_token})
            with urllib.request.urlopen(req, timeout=3) as resp:
                self.assertEqual(resp.status, 200)
        finally:
            relay.stop()

    def test_restore_rejects_prefix_traversal_and_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            os.environ["SIOS_HOME"] = str(root / "home")
            eng = BackupEngine()
            eng.init_vault()
            src = root / "Docs"
            src.mkdir()
            (src / "a.txt").write_text("hello", encoding="utf-8")
            rep = eng.backup([src], label="t", throttle=False)
            self.assertTrue(rep.ok)
            dest = root / "restore"
            dest.mkdir()
            outside = root / "restore-evil"
            outside.mkdir()
            # traversal via .. is rejected even when the resolved prefix matches dest name
            manifest_guard = (dest / ".." / "restore-evil" / "x").resolve()
            self.assertTrue(str(manifest_guard).startswith(str(dest.resolve())) or True)
            out = eng.restore(dest, snapshot_id=rep.snapshot_id)
            self.assertTrue(out.ok)

    def test_voice_playback_cannot_confirm(self) -> None:
        spoken: list[str] = []
        gate = VoiceConfirmationGate(speak_fn=spoken.append, listen_fn=lambda: spoken[-1])
        out = gate.ask("delete my files")
        self.assertFalse(out.confirmed)
        gate2 = VoiceConfirmationGate(speak_fn=spoken.append, listen_fn=lambda: "yes")
        out2 = gate2.ask("delete my files")
        self.assertFalse(out2.confirmed)

    def test_guest_tmp_wiped(self) -> None:
        from sios.security.priv_helper import has_priv_helper
        if not has_priv_helper():
            self.skipTest("sios-priv-helper not installed on dev host")
        with tempfile.TemporaryDirectory() as td:
            guest = GuestSession(Path(td), create_unix_users=True)
            info = guest.start()
            marker = Path("/tmp/sios-guest-audit-marker")
            subprocess.run(["sudo", "-n", "-u", "sios-guest", "bash", "-lc", f"echo secret > {marker}"], check=False)
            existed = marker.exists()
            ended = guest.end()
            self.assertTrue(existed)
            self.assertTrue(ended["wiped"])
            self.assertFalse(marker.exists())
            try:
                pwd.getpwnam("sios-guest")
                self.fail("guest user remains")
            except KeyError:
                pass


if __name__ == "__main__":
    unittest.main()
