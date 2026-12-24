"""Unit tests for Stage 7 Milestone 5: Optional Old-OS File Import (ADR 0027)."""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from sios.importer.bookmarks import collect_bookmarks
from sios.importer.detect import detect_old_os_partitions, find_user_homes
from sios.importer.state import get_first_boot_offer, record_offer_response
from sios.importer.transfer import estimate_import_size, run_file_import, undo_file_import


SAMPLE_LSBLK = json.dumps(
    {
        "blockdevices": [
            {
                "name": "nvme0n1",
                "path": "/dev/nvme0n1",
                "children": [
                    {"name": "nvme0n1p1", "path": "/dev/nvme0n1p1", "fstype": "vfat", "mountpoint": "/boot/efi", "size": 536870912},
                    {"name": "nvme0n1p2", "path": "/dev/nvme0n1p2", "fstype": "ntfs", "label": "Windows", "mountpoint": None, "size": 250000000000},
                    {"name": "nvme0n1p3", "path": "/dev/nvme0n1p3", "fstype": "ext4", "label": "SiOS", "mountpoint": "/", "size": 120000000000},
                ],
            }
        ]
    }
)


class OldOSImportTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._old_home = os.environ.get("SIOS_HOME")
        os.environ["SIOS_HOME"] = str(Path(self._tmp.name) / "sios_home")
        self.old_root = Path(self._tmp.name) / "old_os"
        self.old_user = self.old_root / "Users" / "Alex"
        for cat in ("Documents", "Pictures", "Desktop"):
            (self.old_user / cat).mkdir(parents=True)
        (self.old_user / "Documents" / "thesis.pdf").write_bytes(b"%PDF-1.4" + b"A" * 500)
        (self.old_user / "Pictures" / "sea.jpg").write_bytes(b"\xff\xd8\xff" + b"B" * 300)
        (self.old_user / "Desktop" / "todo.txt").write_text("Buy coffee\n", encoding="utf-8")

        # Chrome bookmarks fixture
        chrome_bm = self.old_user / "AppData/Local/Google/Chrome/User Data/Default/Bookmarks"
        chrome_bm.parent.mkdir(parents=True)
        chrome_bm.write_text(
            json.dumps(
                {
                    "roots": {
                        "bookmark_bar": {
                            "type": "folder",
                            "name": "Bookmarks bar",
                            "children": [{"type": "url", "name": "SiOS", "url": "https://github.com/sgrwebsolutions/SiOS-core"}],
                        }
                    }
                }
            ),
            encoding="utf-8",
        )

        # Firefox places.sqlite fixture
        ff_db = self.old_user / "AppData/Roaming/Mozilla/Firefox/Profiles/abc.default/places.sqlite"
        ff_db.parent.mkdir(parents=True)
        conn = sqlite3.connect(str(ff_db))
        conn.execute("CREATE TABLE moz_places (id INTEGER PRIMARY KEY, url TEXT)")
        conn.execute("CREATE TABLE moz_bookmarks (id INTEGER PRIMARY KEY, type INTEGER, fk INTEGER, title TEXT)")
        conn.execute("INSERT INTO moz_places (id, url) VALUES (1, 'https://www.debian.org')")
        conn.execute("INSERT INTO moz_bookmarks (id, type, fk, title) VALUES (1, 1, 1, 'Debian')")
        conn.commit()
        conn.close()

        self.dest_home = Path(self._tmp.name) / "sios_user_home"
        self.dest_home.mkdir()

    def tearDown(self) -> None:
        if self._old_home is None:
            os.environ.pop("SIOS_HOME", None)
        else:
            os.environ["SIOS_HOME"] = self._old_home
        self._tmp.cleanup()

    def test_first_boot_offer_is_optional_and_shown_once(self) -> None:
        offer1 = get_first_boot_offer("Windows")
        self.assertTrue(offer1.should_show)
        self.assertEqual(offer1.question, "Want me to bring over your files from Windows?")
        self.assertEqual(offer1.options, ["Yes", "Not now", "Never"])

        # Answering "Not now" or "Never" stops future first-boot prompts
        record_offer_response("Not now", "Windows")
        offer2 = get_first_boot_offer("Windows")
        self.assertFalse(offer2.should_show)
        self.assertEqual(offer2.state, "not_now")

    def test_partition_detection_and_user_home_discovery(self) -> None:
        parts = detect_old_os_partitions(SAMPLE_LSBLK)
        self.assertEqual(len(parts), 1)
        self.assertEqual(parts[0].fstype, "ntfs")
        self.assertEqual(parts[0].os_label, "Windows")

        homes = find_user_homes(self.old_root)
        self.assertEqual(homes, [self.old_user])

    def test_bookmarks_chrome_and_firefox_collected(self) -> None:
        bms = collect_bookmarks(self.old_user)
        browsers = {b.browser for b in bms}
        self.assertEqual(browsers, {"Chrome", "Firefox"})
        self.assertEqual(len(bms), 2)

    def test_size_heads_up_copy_resume_and_undo_leaves_old_os_untouched(self) -> None:
        # Pre-existing SiOS file must NEVER be overwritten or deleted on undo
        (self.dest_home / "Documents").mkdir(parents=True)
        preexisting = self.dest_home / "Documents" / "sios_notes.txt"
        preexisting.write_text("Keep me\n", encoding="utf-8")

        heads = estimate_import_size(self.old_user, self.dest_home, ["Documents", "Pictures", "Desktop"])
        self.assertEqual(heads.file_count, 3)
        self.assertEqual(heads.bookmark_count, 2)
        self.assertTrue(heads.fits_on_disk)

        res1 = run_file_import(self.old_user, self.dest_home, ["Documents", "Pictures", "Desktop"])
        self.assertTrue(res1.ok)
        self.assertEqual(res1.copied_count, 3)
        self.assertEqual(res1.bookmarks_imported, 2)
        # Source files untouched (copy, never move!)
        self.assertTrue((self.old_user / "Documents" / "thesis.pdf").is_file())
        self.assertTrue((self.dest_home / "Documents" / "thesis.pdf").is_file())
        self.assertTrue((self.dest_home / "Documents" / "Imported_Bookmarks.html").is_file())

        # Resume run skips already-copied files cleanly
        res2 = run_file_import(self.old_user, self.dest_home, ["Documents", "Pictures", "Desktop"])
        self.assertEqual(res2.copied_count, 0)
        self.assertEqual(res2.skipped_resumed_count, 3)

        # Undo removes all imported files and preserves pre-existing SiOS files
        removed, msg = undo_file_import()
        self.assertGreaterEqual(removed, 4)
        self.assertFalse((self.dest_home / "Documents" / "thesis.pdf").exists())
        self.assertTrue(preexisting.is_file())
        self.assertTrue((self.old_user / "Documents" / "thesis.pdf").is_file())


if __name__ == "__main__":
    unittest.main()
