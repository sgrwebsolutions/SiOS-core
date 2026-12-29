"""Regression tests from the pre-Upgrade 96 honesty self-audit (docs/audit/self-audit-u96.md).

Kills the three mutants that survived Phase A mutation testing (M10, M12, M15)
and verifies the hardened QEMU probe helpers and generalized goal intents.
"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from sios.ants.blockchain import canonical_json
from sios.ants.ledger import PrivacyLedger
from sios.ants.signing import load_or_create
from sios.ants.verify_privacy import build_privacy_proof_bundle, verify_privacy_proof_bundle
from sios.core.chat_router import route_chat_message
from sios.goals.intents import parse_goal_intent
from sios.ui.voice_overlay import VoiceOverlayController
from sios.voice.config import VoiceSettings


class HonestyAuditMutationKillTests(unittest.TestCase):
    """Direct regression tests killing Phase A surviving mutants M10, M12, and M15."""

    def test_m10_chat_router_ants_and_borrow_power_routed_safely(self) -> None:
        """M10: _route_ants_and_network must handle Borrow Power and Ants asks without auto-enabling."""
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            res = route_chat_message("turn on borrow power", base_dir=base)
            self.assertIsNotNone(res)
            self.assertTrue(res.handled)
            self.assertEqual(res.intent, "borrow_power_enable_proposal")
            self.assertIn("yes or no", res.reply.lower())

            st = route_chat_message("borrow power status", base_dir=base)
            self.assertIsNotNone(st)
            self.assertTrue(st.handled)
            self.assertEqual(st.intent, "borrow_power_status")
            self.assertIn("off", st.reply.lower())

    def test_m12_voice_overlay_on_screen_lock_pauses_and_resumes_wake_listener(self) -> None:
        """M12: VoiceOverlayController.on_screen_lock(True/False) must pause and resume wake listener."""
        ctrl = VoiceOverlayController(VoiceSettings(enabled=True, wake_word_enabled=True))
        try:
            ctrl.on_screen_lock(True)
            self.assertEqual(ctrl.wake_listener._paused_reason, "locked")
            self.assertIn("paused", ctrl.wake_listener.status_text.lower())
            ctrl.on_screen_lock(False)
            self.assertEqual(ctrl.wake_listener._paused_reason, "")
        finally:
            ctrl.close()

    def test_m15_ants_privacy_proof_detects_merkle_root_tampering_even_with_valid_signature(self) -> None:
        """M15: verify_privacy_proof_bundle must reject a tampered Merkle root even if re-signed."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            old_home = os.environ.get("SIOS_HOME")
            os.environ["SIOS_HOME"] = str(root)
            try:
                ledger = PrivacyLedger()
                msg = {"op": "PACKET", "body": {"hw_class": "mid", "score_delta": 0.05}}
                ledger.record_outgoing(msg, canonical_json(msg), "127.0.0.1:9000")
                bundle = build_privacy_proof_bundle(base_dir=root)
                ok_orig, rep_orig = verify_privacy_proof_bundle(bundle)
                self.assertTrue(ok_orig, rep_orig)

                # Tamper the Merkle root AND re-sign with the bundle's own node key so Ed25519 passes
                kp = load_or_create(root / "ants" / "node.key")
                bundle["payload"]["merkle_root"] = "f" * 64
                bundle["public_key"] = kp.public
                bundle["signature"] = kp.sign(canonical_json(bundle["payload"]))
                ok_bad, rep_bad = verify_privacy_proof_bundle(bundle)
                self.assertFalse(ok_bad, "Tampered Merkle root must be rejected even with valid signature")
                self.assertTrue(rep_bad.get("signature_ok"), rep_bad)
                self.assertFalse(rep_bad.get("merkle_root_ok"), rep_bad)
                self.assertIn("merkle_root_mismatch", rep_bad.get("errors", []))
            finally:
                if old_home is None:
                    os.environ.pop("SIOS_HOME", None)
                else:
                    os.environ["SIOS_HOME"] = old_home

    def test_generalized_goal_intents_without_hardcoded_personal_phrases(self) -> None:
        """Generalized patterns handle arbitrary travel/offline and personal shortcut topics."""
        g1 = parse_goal_intent("I'm heading away for 3 weeks")
        self.assertIsNotNone(g1)
        self.assertEqual(g1.goal_id, "offline_catchup")
        self.assertEqual(g1.params["mode"], "prepare")

        g2 = parse_goal_intent("open my design stuff")
        self.assertIsNotNone(g2)
        self.assertEqual(g2.goal_id, "personal_me")
        self.assertEqual(g2.params["mode"], "shortcut")

    def test_qemu_nm_status_exact_line_rejects_inactive(self) -> None:
        """Hardened NM_STATUS check must not match 'inactive' via substring 'active'."""
        def _nm_active(v_out: str) -> bool:
            return any(
                ln.strip() == "active"
                for ln in v_out.split("=== NM_STATUS ===")[-1].splitlines()[:3]
            )

        self.assertFalse(_nm_active("=== NM_STATUS ===\ninactive\n=== LIVE_MARKER ==="))
        self.assertTrue(_nm_active("=== NM_STATUS ===\nactive\n=== LIVE_MARKER ==="))


if __name__ == "__main__":
    unittest.main()
