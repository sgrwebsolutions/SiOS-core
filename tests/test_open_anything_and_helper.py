"""Unit tests for ADR 0066: Universal Open Anything + Manual Mode Struggle Helper."""
from __future__ import annotations

import os
import plistlib
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path

from sios.helper.detector import StruggleDetector, StruggleEvent, SuppressionContext
from sios.helper.flow import HelpFlowSession, HelpFlowState, helper_privacy_receipt_section
from sios.helper.screen import FocusedWindow, _scrub_text
from sios.opener.ladder import hardened_open
from sios.opener.universal import (
    detect_magic_kind,
    inspect_archive_safe,
    inspect_linux_package_or_portable,
    inspect_macos_dmg_or_pkg,
    synthesize_viewer_for_unknown,
)
from sios.privacy.receipt import build_weekly_receipt


class OpenAnythingAndHelperTests(unittest.TestCase):
    def test_real_dmg_extracts_info_plist_and_resolves_native(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            contents = root / "stage" / "VLC.app" / "Contents"
            contents.mkdir(parents=True)
            (contents / "Info.plist").write_bytes(
                plistlib.dumps(
                    {
                        "CFBundleDisplayName": "VLC",
                        "CFBundleIdentifier": "org.videolan.vlc",
                        "CFBundleShortVersionString": "3.0.21",
                    }
                )
            )
            dmg = root / "VLC.dmg"
            subprocess.run(["7z", "a", "-t7z", str(dmg), "VLC.app"], cwd=str(root / "stage"), check=True, capture_output=True)
            meta = inspect_macos_dmg_or_pkg(dmg)
            self.assertTrue(meta.safety_ok)
            self.assertEqual(meta.app_name, "VLC")
            self.assertEqual(meta.bundle_id, "org.videolan.vlc")
            self.assertEqual(meta.version, "3.0.21")
            self.assertEqual(meta.resolution_priority, "native_linux")

            res = hardened_open(dmg)
            self.assertTrue(res.ok)
            self.assertEqual(res.details.get("bundle_id"), "org.videolan.vlc")
            self.assertEqual(res.details.get("resolution_priority"), "native_linux")

    def test_macos_priority_order_web_darling_guided(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            notion = root / "Notion.dmg"
            notion.write_bytes(b"koly" + b"\x00" * 16)
            self.assertEqual(inspect_macos_dmg_or_pkg(notion, has_darling=False).resolution_priority, "web_pwa")

            obscure = root / "UnknownMacApp.dmg"
            obscure.write_bytes(b"koly" + b"\x00" * 16)
            self.assertEqual(inspect_macos_dmg_or_pkg(obscure, has_darling=True).resolution_priority, "darling")
            self.assertEqual(inspect_macos_dmg_or_pkg(obscure, has_darling=False).resolution_priority, "guided_fallback")

    def test_archive_path_traversal_and_zip_bomb_refused(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            evil = root / "evil.zip"
            with zipfile.ZipFile(evil, "w") as zf:
                zf.writestr("../escape.txt", "bad")
            r1 = inspect_archive_safe(evil)
            self.assertFalse(r1["ok"])
            self.assertIn("traversal", r1["reason"].lower())

            bomb = root / "bomb.zip"
            with zipfile.ZipFile(bomb, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("zeros.bin", b"\x00" * (2 * 1024 * 1024))
            r2 = inspect_archive_safe(bomb, max_ratio=50.0)
            self.assertFalse(r2["ok"])
            self.assertIn("zip_bomb", r2["reason"].lower())

    def test_linux_appimage_fuse_free_and_flatpakref(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ai = root / "Demo.AppImage"
            ai.write_bytes(b"\x7fELF" + b"\x00" * 32)
            r = inspect_linux_package_or_portable(ai, has_fuse=False)
            self.assertTrue(r["ok"])
            self.assertIn("--appimage-extract-and-run", r["command"])
            self.assertEqual(r["env"].get("APPIMAGE_EXTRACT_AND_RUN"), "1")

            fp = root / "vlc.flatpakref"
            fp.write_text("[Flatpak Ref]\nName=org.videolan.VLC\nTitle=VLC\n", encoding="utf-8")
            rf = inspect_linux_package_or_portable(fp)
            self.assertTrue(rf["ok"])
            self.assertEqual(rf["app_id"], "org.videolan.VLC")

    def test_magic_byte_mismatch_and_self_improvement_synthesis(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake = root / "notes.xyz"
            fake.write_bytes(b"%PDF-1.5\nhello\n")
            m = detect_magic_kind(fake)
            self.assertEqual(m["kind"], "pdf")
            self.assertTrue(m["mismatch"])

            unk = root / "sample.qzx"
            unk.write_bytes(b"QZX1payload")
            synth = synthesize_viewer_for_unknown(unk, home=root / "sios_home")
            self.assertTrue(synth["ok"])
            self.assertIn(synth["status"], ("applied", "learned"))

    def test_struggle_helper_privacy_suppression_rewind_and_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            old_home = os.environ.get("SIOS_HOME")
            os.environ["SIOS_HOME"] = str(root)
            try:
                self.assertEqual(SuppressionContext(privacy_mode=True).blocked_reason(), "suppressed:privacy_mode")
                self.assertEqual(
                    SuppressionContext(family_private_boundary=True).blocked_reason(),
                    "suppressed:family_private_boundary",
                )
                scrubbed = _scrub_text("1Password secret@example.com token=abcd1234567890")
                self.assertNotIn("secret@example.com", scrubbed)

                det = StruggleDetector(profile_path=root / "prof.json", log_path=root / "log.jsonl")
                offer = None
                for i in range(4):
                    d = det.observe(StruggleEvent(kind="app_launch_failed", target="file.docx", timestamp=100.0 + i))
                    if d.offer is not None:
                        offer = d.offer
                        break
                self.assertIsNotNone(offer)
                session = HelpFlowSession(det, lang="en")
                t1 = session.start_offer(offer, screen_context=FocusedWindow(title="Files", app_id="nautilus", timestamp=100.0))
                self.assertEqual(t1.state, HelpFlowState.OFFERED)
                t2 = session.accept_offer()
                self.assertEqual(t2.state, HelpFlowState.CONFIRMING)
                t3 = session.execute_selected(dry_run=True)
                self.assertEqual(t3.state, HelpFlowState.DONE)
                self.assertIsNotNone(session.last_result)
                self.assertTrue(session.last_result.details.get("rewind_snapshot_id"))

                receipt = build_weekly_receipt(root)
                sh = receipt["payload"]["struggle_helper"]
                self.assertFalse(sh["screen_data_left_pc"])
                self.assertEqual(sh["cloud_egress_bytes"], 0)
                self.assertGreaterEqual(sh["local_assists_count"], 1)
                self.assertEqual(helper_privacy_receipt_section(root)["local_assists_count"], sh["local_assists_count"])
            finally:
                if old_home is None:
                    os.environ.pop("SIOS_HOME", None)
                else:
                    os.environ["SIOS_HOME"] = old_home


if __name__ == "__main__":
    unittest.main()
