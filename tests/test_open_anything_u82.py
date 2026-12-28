"""Upgrade 82 (ADR 0158): Reliable Open Anything end-to-end tests."""

from __future__ import annotations

import ast
import io
import os
import shutil
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path

from sios.core.pending_confirm import clear_pending_proposal
from sios.opener.resolve import open_anything
from sios.ui.manual import FileBrowserModel
from sios.ui.native_chat import (
    NativeConfirmBridge,
    handle_native_chat,
    is_high_risk_confirm_prompt,
)

PE = b"MZ" + b"\x00" * 0x3A + (0x40).to_bytes(4, "little") + b"PE\x00\x00" + b"\x64\x86" + b"\x00" * 200
MSI = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1Windows Installer" + b"\x00" * 128
ELF_APPIMAGE = b"\x7fELF" + b"\x02\x01\x01\x00" + b"AI\x02" + b"\x00" * 100
DEB_BYTES = b"!<arch>\ndebian-binary   0           0     0     644     4         `\n2.0\n"
RPM_BYTES = b"\xed\xab\xee\xdb" + b"\x00" * 100
DMG_BYTES = b"\x00" * 2048 + b"koly" + b"\x00" * 508
PKG_BYTES = b"xar!" + b"\x00" * 100
PDF_BYTES = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF\n"
MP4_BYTES = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64


def _make_zip(path: Path, entries: dict[str, bytes]) -> None:
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)


def _make_targz(path: Path, entries: dict[str, bytes]) -> None:
    with tarfile.open(path, "w:gz") as tf:
        for name, data in entries.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))


class TestOpenAnythingU82(unittest.TestCase):
    def setUp(self) -> None:
        self._old_home = os.environ.get("HOME")
        self._old_sios = os.environ.get("SIOS_HOME")
        self._old_open = os.environ.get("SIOS_OPEN")
        self._old_llm = os.environ.get("SIOS_LLM")
        self._old_cwd = os.getcwd()

        self.td = Path(tempfile.mkdtemp(prefix="sios-u82-test-"))
        self.home = self.td / "home"
        self.sios_home = self.home / ".sios"
        self.dl = self.home / "Downloads"
        self.docs = self.home / "Documents"
        self.ssh = self.home / ".ssh"
        for d in (self.home, self.sios_home, self.dl, self.docs, self.ssh):
            d.mkdir(parents=True, exist_ok=True)

        os.environ["HOME"] = str(self.home)
        os.environ["SIOS_HOME"] = str(self.sios_home)
        os.environ["SIOS_OPEN"] = "simulate"
        os.environ["SIOS_LLM"] = "mock"
        os.chdir(self.td)
        clear_pending_proposal(self.sios_home)

        (self.dl / "setup.exe").write_bytes(PE)
        (self.dl / "installer.msi").write_bytes(MSI)
        (self.dl / "Spotify.dmg").write_bytes(DMG_BYTES)
        (self.dl / "MysteryMac.dmg").write_bytes(DMG_BYTES)
        (self.dl / "UnknownTool.pkg").write_bytes(PKG_BYTES)
        (self.dl / "MyApp.AppImage").write_bytes(ELF_APPIMAGE)
        (self.dl / "tool.deb").write_bytes(DEB_BYTES)
        (self.dl / "tool.rpm").write_bytes(RPM_BYTES)
        (self.dl / "sample.flatpakref").write_text("[Flatpak Ref]\nName=org.example.Sample\n", encoding="utf-8")
        _make_zip(self.dl / "Photos.zip", {"trip/beach.txt": b"sunny", "trip/notes.txt": b"notes"})
        _make_zip(self.dl / "evil_slip.zip", {"../../pwned.txt": b"bad"})
        _make_targz(self.dl / "archive.tar.gz", {"proj/readme.txt": b"hi"})
        (self.dl / "budget.pdf").write_bytes(PDF_BYTES)
        _make_zip(self.dl / "report.docx", {"word/document.xml": b"<w:document/>"})
        (self.dl / "clip.mp4").write_bytes(MP4_BYTES)
        (self.dl / "dup.pdf").write_bytes(PDF_BYTES)
        (self.docs / "dup.pdf").write_bytes(PDF_BYTES)
        (self.ssh / "id_rsa").write_text("-----BEGIN OPENSSH PRIVATE KEY-----\nfake\n", encoding="utf-8")

    def tearDown(self) -> None:
        os.chdir(self._old_cwd)
        clear_pending_proposal(self.sios_home)
        shutil.rmtree(self.td, ignore_errors=True)
        for k, v in (
            ("HOME", self._old_home),
            ("SIOS_HOME", self._old_sios),
            ("SIOS_OPEN", self._old_open),
            ("SIOS_LLM", self._old_llm),
        ):
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def test_01_windows_exe_and_msi_confirmation_and_fail_closed(self) -> None:
        # Step 1 asks for confirmation, never runs immediately
        r1 = handle_native_chat("run setup.exe", base_dir=self.sios_home)
        self.assertEqual(r1["intent"], "open_anything_confirm")
        self.assertTrue(r1["pending_proposal"])
        self.assertFalse(r1["data"]["mutated"])

        # Step 2 denied -> does not run
        r_deny = handle_native_chat("yes", base_dir=self.sios_home, confirm_fn=lambda _q: False)
        self.assertEqual(r_deny["intent"], "open_anything_denied")
        self.assertFalse(r_deny["data"]["mutated"])

        # Step 2 without UI/confirm_fn -> fails closed
        handle_native_chat("run setup.exe", base_dir=self.sios_home)
        r_noui = handle_native_chat("yes", base_dir=self.sios_home, confirm_fn=None)
        self.assertEqual(r_noui["intent"], "open_anything_denied")
        self.assertFalse(r_noui["data"]["mutated"])

        # Step 2 approved -> runs via Wine
        handle_native_chat("run setup.exe", base_dir=self.sios_home)
        r_ok = handle_native_chat("yes", base_dir=self.sios_home, confirm_fn=lambda _q: True)
        self.assertEqual(r_ok["intent"], "open_anything_executed")
        self.assertTrue(r_ok["data"]["mutated"])
        self.assertIn("Wine", r_ok["reply"])

        # MSI flow
        m1 = handle_native_chat("run installer.msi", base_dir=self.sios_home)
        self.assertEqual(m1["intent"], "open_anything_confirm")
        m2 = handle_native_chat("yes", base_dir=self.sios_home, confirm_fn=lambda _q: True)
        self.assertEqual(m2["intent"], "open_anything_executed")
        self.assertIn("Wine", m2["reply"])

    def test_02_macos_dmg_and_pkg_honest_alternatives(self) -> None:
        r_known = handle_native_chat("open Spotify.dmg", base_dir=self.sios_home)
        self.assertEqual(r_known["intent"], "open_anything")
        self.assertIn("Mac apps can't run on Linux", r_known["reply"])
        self.assertIn("Spotify", r_known["reply"])

        r_unk = handle_native_chat("open MysteryMac.dmg", base_dir=self.sios_home)
        self.assertIn("Mac apps can't run on Linux", r_unk["reply"])
        self.assertIn("Linux alternative", r_unk["reply"])

        r_pkg = handle_native_chat("open UnknownTool.pkg", base_dir=self.sios_home)
        self.assertIn("Mac apps can't run on Linux", r_pkg["reply"])

    def test_03_appimage_deb_rpm_flatpakref_require_approval(self) -> None:
        # Direct Opener fail-closed when confirm is None
        for fname in ("MyApp.AppImage", "tool.deb", "tool.rpm", "sample.flatpakref"):
            res = open_anything(str(self.dl / fname), confirm=None)
            self.assertFalse(res.ok, f"{fname} must fail closed without confirmation")
            self.assertEqual(res.reply, "Okay, I won't run it.")

        # Through handle_native_chat with approval
        for fname in ("MyApp.AppImage", "tool.deb", "tool.rpm", "sample.flatpakref"):
            r1 = handle_native_chat(f"install {fname}" if not fname.endswith(".AppImage") else f"run {fname}", base_dir=self.sios_home)
            self.assertEqual(r1["intent"], "open_anything_confirm", fname)
            r2 = handle_native_chat("yes", base_dir=self.sios_home, confirm_fn=lambda _q: True)
            self.assertEqual(r2["intent"], "open_anything_executed", f"{fname}: {r2}")

    def test_04_archives_safe_extraction_and_zip_slip_refusal(self) -> None:
        r_zip = handle_native_chat("open Photos.zip", base_dir=self.sios_home)
        self.assertTrue(r_zip["data"]["ok"], r_zip["reply"])
        self.assertIn("Extracted Photos.zip", r_zip["reply"])
        self.assertTrue((self.dl / "Photos" / "trip" / "beach.txt").is_file())

        r_tar = handle_native_chat("open archive.tar.gz", base_dir=self.sios_home)
        self.assertTrue(r_tar["data"]["ok"], r_tar["reply"])
        self.assertIn("Extracted archive.tar.gz", r_tar["reply"])
        self.assertTrue((self.dl / "archive" / "proj" / "readme.txt").is_file())

        # Zip-slip MUST be refused and never write outside destination
        r_evil = handle_native_chat("open evil_slip.zip", base_dir=self.sios_home)
        self.assertFalse(r_evil["data"]["ok"])
        self.assertEqual(r_evil["data"]["strategy"], "refused_safety")
        self.assertFalse((self.home / "pwned.txt").exists())

    def test_05_everyday_files_urls_disambiguation_and_secrets(self) -> None:
        for cmd in ("open budget.pdf", "open report.docx", "open clip.mp4", "open https://example.com"):
            r = handle_native_chat(cmd, base_dir=self.sios_home)
            self.assertEqual(r["intent"], "open_anything", cmd)
            self.assertTrue(r["data"]["ok"], f"{cmd}: {r}")

        # Bare filename disambiguation across Downloads + Documents
        r_dup = handle_native_chat("open dup.pdf", base_dir=self.sios_home)
        self.assertEqual(r_dup["data"]["strategy"], "disambiguate")
        self.assertIn("Downloads/dup.pdf", r_dup["reply"])
        self.assertIn("Documents/dup.pdf", r_dup["reply"])

        # Secret path refused
        r_sec = handle_native_chat("open ~/.ssh/id_rsa", base_dir=self.sios_home)
        self.assertFalse(r_sec["data"]["ok"])
        self.assertTrue(r_sec["data"].get("blocked"))

    def test_06_known_web_flatpak_and_unknown_apps(self) -> None:
        for app_cmd, expected in (
            ("open Notion", "Notion Web"),
            ("open Figma", "Figma Web"),
            ("open WhatsApp", "WhatsApp Web"),
            ("open Telegram", "Telegram"),
            ("open Zoom", "Zoom"),
        ):
            r = handle_native_chat(app_cmd, base_dir=self.sios_home)
            self.assertEqual(r["intent"], "open_anything", app_cmd)
            self.assertTrue(r["data"]["ok"], f"{app_cmd}: {r}")
            self.assertIn(expected, r["reply"])

        r_unk = handle_native_chat("open ZzzUnknownApp99", base_dir=self.sios_home)
        self.assertEqual(r_unk["intent"], "open_anything")
        self.assertFalse(r_unk["data"]["ok"])
        self.assertIn("closest app", r_unk["reply"])
        self.assertNotIn("Something unexpected", r_unk["reply"])

    def test_07_native_confirm_bridge_and_manual_open_entry(self) -> None:
        # High-risk detection covers executables & packages
        for prompt in (
            "setup.exe is a Windows program from a download. May I run it?",
            "MyApp.AppImage is a downloaded Linux program (AppImage). May I make it runnable?",
            "tool.deb is a software package from a download. May I install it?",
        ):
            self.assertTrue(is_high_risk_confirm_prompt(prompt), prompt)

        # NativeConfirmBridge routes high-risk executable prompts to approval_verifier
        calls: list[str] = []

        class _FakeVerifier:
            def __init__(self, allow: bool) -> None:
                self.allow = allow

            def verify(self, **kwargs):
                calls.append(str(kwargs.get("target") or ""))
                return type("Dec", (), {"approved": self.allow})()

        bridge_deny = NativeConfirmBridge(approval_verifier=_FakeVerifier(False))
        ctrl = FileBrowserModel(home_dir=self.home)
        out_deny = ctrl.open_entry(self.dl / "setup.exe", confirm=bridge_deny.confirm)
        self.assertFalse(out_deny["ok"])
        self.assertTrue(out_deny["declined"])
        self.assertEqual(len(calls), 1)

        bridge_ok = NativeConfirmBridge(approval_verifier=_FakeVerifier(True))
        out_ok = ctrl.open_entry(self.dl / "setup.exe", confirm=bridge_ok.confirm)
        self.assertTrue(out_ok["ok"], out_ok["reply"])
        self.assertEqual(len(calls), 2)

        # ManualShellController archive extraction returns extracted_to
        out_zip = ctrl.open_entry(self.dl / "Photos.zip", confirm=bridge_ok.confirm)
        self.assertTrue(out_zip["ok"])
        self.assertTrue(out_zip["extracted_to"])

    def test_08_no_hijack_and_code_quality_guards(self) -> None:
        for phrase in ("open settings", "open files", "open a new note", "run a backup", "I wanna run Cyberpunk", "open source software"):
            r = handle_native_chat(phrase, base_dir=self.sios_home)
            self.assertNotIn(r["intent"], {"open_anything", "open_anything_confirm"}, f"Hijacked: {phrase}")

        # Python 3.10 AST compat and function length <= 250 lines on modified files
        root = Path(__file__).resolve().parent.parent
        for rel in (
            "src/sios/opener/catalog.py",
            "src/sios/opener/detect.py",
            "src/sios/opener/resolve.py",
            "src/sios/core/chat_router.py",
            "src/sios/core/pending_confirm.py",
            "src/sios/ui/native_chat.py",
            "src/sios/ui/manual.py",
            "src/sios/ui/app.py",
        ):
            src_text = (root / rel).read_text(encoding="utf-8")
            tree = ast.parse(src_text, feature_version=(3, 10))
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    length = (node.end_lineno or node.lineno) - node.lineno + 1
                    self.assertLessEqual(length, 250, f"{rel}:{node.name} is {length} lines (>250)")


if __name__ == "__main__":
    unittest.main()
