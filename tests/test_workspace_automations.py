"""Unit tests for Secret-Safe Clipboard, Workspaces/Focus Modes & Local Automations (ADR 0072)."""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from sios.privacy.receipt import build_weekly_receipt
from sios.workspace.automations import AutomationEngine, compile_plain_language_rule
from sios.workspace.clipboard import ClipboardStore, is_secret_text
from sios.workspace.modes import ModeController, WorkspaceStore


class TestWorkspaceAndAutomations(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="sios_test_ws_")
        self.root = Path(self._td.name)
        self.base = self.root / "home"
        self.user = self.root / "user"
        (self.user / "Downloads").mkdir(parents=True)
        (self.user / "ProjectAlpha").mkdir(parents=True)

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_01_clipboard_secret_exclusion_and_sealing(self) -> None:
        self.assertTrue(is_secret_text("4532 0151 1283 0366")[0])
        self.assertFalse(is_secret_text("4532 0151 1283 0367")[0])  # invalid Luhn
        self.assertTrue(is_secret_text("-----BEGIN RSA PRIVATE KEY-----")[0])
        self.assertTrue(is_secret_text("ghp_1234567890abcdef1234567890abcdef1234")[0])
        self.assertTrue(is_secret_text("xai-1234567890abcdef12345678")[0])
        self.assertTrue(is_secret_text("AKIAIOSFODNN7EXAMPLE")[0])
        self.assertTrue(is_secret_text("password=MySecret123!")[0])
        self.assertTrue(is_secret_text("hello", source_app="Bitwarden")[0])

        cb = ClipboardStore(base_dir=self.base, ttl_hours=1.0, max_items=5, seal_at_rest=True)
        cb.record("https://sios.local/docs", now=1000.0)
        cb.record("sk-secret-token-1234567890abcdef", now=1001.0)
        self.assertEqual(cb.stats(now=1002.0)["secrets_skipped_count"], 1)
        self.assertEqual(oct(cb.store_path.stat().st_mode & 0o777), "0o600")
        self.assertNotIn("sk-secret-token", cb.store_path.read_text(encoding="utf-8"))
        self.assertTrue(cb.search("quel était ce lien?", now=1002.0))
        self.assertTrue(cb.search("какая была ссылка?", now=1002.0))

        # Clear preserves pinned items
        cb.pin_last(now=1002.0)
        cb.record("ephemeral note", now=1003.0)
        cl = cb.clear(include_pinned=False, now=1004.0)
        self.assertEqual(cl["cleared"], 1)
        self.assertEqual(cl["remaining"], 1)

    def test_02_workspaces_and_focus_gaming_modes(self) -> None:
        ws = WorkspaceStore(base_dir=self.base)
        sv = ws.save_workspace("ProjectAlpha setup", apps=["firefox", "writer"], active_folder=str(self.user / "ProjectAlpha"))
        self.assertTrue(sv["ok"])
        self.assertTrue(sv["workspace"]["resume_snapshot_id"])
        rs = ws.restore_workspace("projectalpha")
        self.assertTrue(rs["ok"])
        self.assertEqual(rs["workspace"]["name"], "ProjectAlpha setup")

        mc = ModeController(base_dir=self.base)
        f = mc.activate_mode("focus", duration_minutes=30, now=1000.0)
        self.assertTrue(f["state"]["flags"]["dnd_enabled"])
        self.assertTrue(f["state"]["flags"]["ants_gossip_paused"])
        self.assertTrue(f["state"]["flags"]["borrow_power_lending_paused"])
        # After 31 min, auto-expires back to normal
        exp = mc.current_state(now=1000.0 + 31 * 60)
        self.assertEqual(exp["active_mode"], "normal")
        self.assertFalse(exp["flags"]["dnd_enabled"])

    def test_03_automations_compile_en_fr_ru_and_safety(self) -> None:
        r_en = compile_plain_language_rule("Every time a PDF lands in Downloads, move it to Documents/PDFs")
        r_fr = compile_plain_language_rule("Chaque fois qu'un PDF arrive dans Downloads, déplace-le vers Documents/PDFs")
        r_ru = compile_plain_language_rule("Каждый раз когда PDF попадает в Downloads, перемести его в Documents/PDFs")
        r_sc = compile_plain_language_rule("Every Friday at 18:00, back up my ProjectAlpha folder")
        for r in (r_en, r_fr, r_ru, r_sc):
            self.assertIsNotNone(r)
        # Shell injection rejected
        self.assertIsNone(compile_plain_language_rule("Every time a PDF lands in Downloads, run bash -c rm -rf /"))
        # Same-folder infinite loop rejected
        self.assertIsNone(compile_plain_language_rule("Every time a PDF lands in Downloads, move it to Downloads"))

    def test_04_automation_run_rewind_undo_symlink_guard_and_receipt(self) -> None:
        eng = AutomationEngine(base_dir=self.base, user_root=self.user)
        (self.user / "Downloads" / "doc.pdf").write_bytes(b"%PDF-1.4\n")
        # Symlink escaping user root must be skipped
        outside = self.root / "outside.pdf"
        outside.write_bytes(b"SECRET")
        os.symlink(outside, self.user / "Downloads" / "link.pdf")

        added = eng.add_rule_from_text("Every time a PDF lands in Downloads, move it to Documents/PDFs")
        self.assertTrue(added["ok"])
        rid = added["rule"]["id"]
        res = eng.run_rule(rid, dry_run=False, now=2000.0)
        self.assertEqual(res["moved"], 1)
        self.assertTrue((self.user / "Documents" / "PDFs" / "doc.pdf").exists())
        self.assertTrue(outside.exists())  # symlink never followed

        undone = eng.undo_last_move_run(rid)
        self.assertTrue(undone["ok"])
        self.assertTrue((self.user / "Downloads" / "doc.pdf").exists())

        rec = build_weekly_receipt(base_dir=self.base)["payload"]["workspace_and_automations"]
        self.assertTrue(rec["clipboard_local_only"])
        self.assertEqual(rec["active_automations"], 1)
        self.assertEqual(rec["cloud_egress_bytes"], 0)


if __name__ == "__main__":
    unittest.main()
