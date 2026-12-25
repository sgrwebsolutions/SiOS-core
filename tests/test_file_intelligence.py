"""Unit tests for SiOS 100% Local File Intelligence & Everyday Organizer (ADR 0071)."""
from __future__ import annotations

import os
import struct
import tempfile
import unittest
from pathlib import Path

from sios.files.index import LocalFileIndex, file_intelligence_receipt_section
from sios.files.organizer import (
    apply_batch_rename_by_date,
    apply_folder_cleanup,
    compress_folder_safe,
    deduplicate_to_trash,
    find_duplicates,
    plan_batch_rename_by_date,
    plan_folder_cleanup,
    undo_folder_cleanup,
)
from sios.privacy.receipt import build_weekly_receipt


class TestLocalFileIntelligence(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="sios_test_files_")
        self.root = Path(self._td.name)
        self.base = self.root / "sios_home"
        self.files = self.root / "docs"
        self.files.mkdir(parents=True)

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_01_index_fts5_incremental_and_sensitive_exclusion(self) -> None:
        (self.files / ".siosignore").write_text("secret_*.txt\n", encoding="utf-8")
        (self.files / "secret_notes.txt").write_text("do not index me", encoding="utf-8")
        ssh = self.files / ".ssh"
        ssh.mkdir()
        (ssh / "id_ed25519").write_text("OPENSSH PRIVATE KEY", encoding="utf-8")
        (self.files / "invoice_march.txt").write_text("Invoice #42 Consulting EUR 900", encoding="utf-8")

        # Symlink escaping user root must never be indexed
        outside = self.root / "outside_secret.txt"
        outside.write_text("OUTSIDE SECRET DATA", encoding="utf-8")
        os.symlink(outside, self.files / "escape_link.txt")

        idx = LocalFileIndex(base_dir=self.base)
        s1 = idx.index_directory(self.files)
        self.assertEqual(s1["indexed"], 1)
        self.assertGreaterEqual(s1["excluded"], 2)
        self.assertEqual(oct(idx.db_path.stat().st_mode & 0o777), "0o600")

        # Incremental second pass does zero re-indexing
        s2 = idx.index_directory(self.files)
        self.assertEqual(s2["indexed"], 0)
        self.assertEqual(s2["skipped"], 1)

        # EN/FR/RU search hits invoice_march.txt; secrets never hit
        self.assertTrue(idx.search("find invoice consulting"))
        self.assertTrue(idx.search("trouve ma facture"))
        self.assertTrue(idx.search("найди счёт"))
        self.assertEqual(idx.search("OPENSSH PRIVATE KEY"), [])
        self.assertEqual(idx.search("OUTSIDE SECRET DATA"), [])
        self.assertEqual(idx.search("do not index me"), [])

    def test_02_corrupt_sqlite_auto_recovery(self) -> None:
        idx = LocalFileIndex(base_dir=self.base)
        idx.db_path.parent.mkdir(parents=True, exist_ok=True)
        idx.db_path.write_bytes(b"NOT A VALID SQLITE DATABASE" * 100)
        (self.files / "hello.md").write_text("# Hello SiOS\nLocal index recovery test", encoding="utf-8")
        stats = idx.index_directory(self.files)
        self.assertEqual(stats["indexed"], 1)
        self.assertTrue(idx.search("recovery"))

    def test_03_cleanup_plan_apply_and_rewind_undo(self) -> None:
        dl = self.root / "Downloads"
        dl.mkdir()
        (dl / "report.pdf").write_bytes(b"%PDF-1.4\n")
        (dl / "photo.jpg").write_bytes(b"\xff\xd8\xff\xd9")
        (dl / "app.py").write_text("print('hi')\n", encoding="utf-8")

        plan = plan_folder_cleanup(dl)
        self.assertEqual(plan["count"], 3)
        applied = apply_folder_cleanup(dl, base_dir=self.base)
        self.assertTrue(applied["ok"])
        self.assertTrue((dl / "Documents" / "report.pdf").exists())
        self.assertTrue((dl / "Images" / "photo.jpg").exists())
        self.assertTrue((dl / "Code" / "app.py").exists())

        undone = undo_folder_cleanup(dl, applied["rewind_snapshot_id"], base_dir=self.base)
        self.assertTrue(undone["ok"])
        self.assertTrue((dl / "report.pdf").exists())
        self.assertTrue((dl / "photo.jpg").exists())
        self.assertTrue((dl / "app.py").exists())

    def test_04_duplicates_safe_dedup_and_rename_and_compress(self) -> None:
        (self.files / "a.bin").write_bytes(b"XYZ" * 2048)
        (self.files / "b.bin").write_bytes(b"XYZ" * 2048)
        dups = find_duplicates(self.files)
        self.assertEqual(len(dups["groups"]), 1)
        self.assertEqual(dups["wasted_bytes"], 6144)

        dry = deduplicate_to_trash(self.files, confirm=False, base_dir=self.base)
        self.assertTrue(dry["dry_run"])
        self.assertTrue((self.files / "b.bin").exists())

        real = deduplicate_to_trash(self.files, confirm=True, base_dir=self.base)
        self.assertEqual(real["moved"], 1)
        self.assertFalse((self.files / "b.bin").exists())

        photos = self.root / "Photos"
        photos.mkdir()
        app1 = b"Exif\x00\x002026:10:05 08:15:00\x00"
        jpg = b"\xff\xd8\xff\xe1" + struct.pack(">H", len(app1) + 2) + app1 + b"\xff\xd9"
        (photos / "p1.jpg").write_bytes(jpg)
        (photos / "p2.jpg").write_bytes(jpg)
        rplan = plan_batch_rename_by_date(photos)
        self.assertEqual(len(rplan), 2)
        rapplied = apply_batch_rename_by_date(photos, base_dir=self.base)
        self.assertEqual(rapplied["renamed"], 2)
        names = sorted(p.name for p in photos.iterdir())
        self.assertEqual(names, ["2026-10-05_p1.jpg", "2026-10-05_p2.jpg"])

        arc = compress_folder_safe(photos, self.root / "out.tar.gz", fmt="tar.gz")
        self.assertTrue(arc["ok"])
        self.assertEqual(arc["files"], 2)

    def test_05_privacy_receipt_section(self) -> None:
        (self.files / "note.txt").write_text("hello world", encoding="utf-8")
        LocalFileIndex(base_dir=self.base).index_directory(self.files)
        sec = file_intelligence_receipt_section(self.base)
        self.assertEqual(sec["indexed_files"], 1)
        self.assertTrue(sec["index_local_only"])
        self.assertEqual(sec["cloud_egress_bytes"], 0)
        self.assertTrue(sec["sensitive_dirs_excluded"])
        receipt = build_weekly_receipt(base_dir=self.base)
        self.assertEqual(receipt["payload"]["file_intelligence"]["indexed_files"], 1)


if __name__ == "__main__":
    unittest.main()
