"""Unit tests for SiOS Rewind Anything (ADR 0046)."""

from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path

from sios import journal
from sios.goals.engine import GoalEngine
from sios.goals.system import SimulatedGoalSystem, make_profile
from sios.helper.detector import HelperOffer
from sios.helper.planner import guess_intent, recent_change_rewind_guess
from sios.rewind import (
    RetentionPolicy,
    RewindBootWatchdog,
    RewindEngine,
    RewindStore,
    build_timeline,
    parse_rewind_request,
    prune_snapshots,
    resolve_target_snapshot,
    select_retention_keepers,
)
from sios.rewind.cli import cmd_rewind
from sios.cli import build_parser


class RewindAnythingTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sios-rewind-test-")
        self.tmp = Path(self._tmp.name)
        self.old_home = os.environ.get("SIOS_HOME")
        self.old_rw_home = os.environ.get("SIOS_REWIND_HOME")
        self.sios_home = self.tmp / "sios_home"
        self.sios_home.mkdir()
        self.user_home = self.tmp / "user_home"
        (self.user_home / "Documents").mkdir(parents=True)
        (self.user_home / "Projects").mkdir(parents=True)
        self.cfg_path = self.sios_home / "config.json"
        self.cfg_path.write_text(
            json.dumps({"quick_settings": {"display_scale": 1.0, "default_browser": "firefox-esr"}}),
            encoding="utf-8",
        )
        os.environ["SIOS_HOME"] = str(self.sios_home)
        os.environ["SIOS_REWIND_HOME"] = str(self.user_home)

        self.store = RewindStore(self.sios_home / "rewind")
        self.engine = RewindEngine(
            store=self.store,
            roots={"home": self.user_home},
            settings_file=self.cfg_path,
        )

    def tearDown(self) -> None:
        if self.old_home is None:
            os.environ.pop("SIOS_HOME", None)
        else:
            os.environ["SIOS_HOME"] = self.old_home
        if self.old_rw_home is None:
            os.environ.pop("SIOS_REWIND_HOME", None)
        else:
            os.environ["SIOS_REWIND_HOME"] = self.old_rw_home
        self._tmp.cleanup()

    def test_01_deleted_file_restore_and_versions(self) -> None:
        f = self.user_home / "Documents" / "thesis.md"
        f.write_text("Version 1: introduction", encoding="utf-8")
        s1 = self.engine.snapshot(trigger="manual", label="Before edit", epoch_override=time.time() - 3600)
        self.assertIsNotNone(s1)

        f.write_text("Version 2: chapter 1", encoding="utf-8")
        s2 = self.engine.snapshot(trigger="hourly", label="After chapter 1", epoch_override=time.time() - 1800)
        self.assertIsNotNone(s2)

        # User deletes the file
        f.unlink()
        self.assertFalse(f.exists())

        # Browse versions of deleted file
        vers = self.engine.file_versions("thesis.md")
        self.assertEqual(len(vers), 2)
        self.assertEqual(vers[0]["snapshot_id"], s2.id)
        self.assertEqual(vers[1]["snapshot_id"], s1.id)

        # Restore single file from s1
        pv = self.engine.preview(s1.id, scope="file", scope_target="thesis.md")
        self.assertEqual(len(pv.files_to_restore), 1)
        res = self.engine.execute(pv)
        self.assertTrue(res.ok)
        self.assertTrue(f.is_file())
        self.assertEqual(f.read_text(encoding="utf-8"), "Version 1: introduction")

    def test_02_bad_install_rewound_and_newer_personal_files_kept(self) -> None:
        doc = self.user_home / "Documents" / "notes.txt"
        doc.write_text("Original notes", encoding="utf-8")
        s0 = self.engine.snapshot(trigger="pre_install", label="Before installing badapp", epoch_override=time.time() - 600)
        self.assertIsNotNone(s0)

        # Simulate a bad install creating an app file and recording an undoable journal entry
        bad_file = self.tmp / "installed_badapp.bin"
        bad_file.write_text("badapp binary", encoding="utf-8")
        journal.record(
            "goal:apt_install",
            "Install badapp",
            undo={"type": "restore_trash", "items": [], "created": [str(bad_file)], "message": "Removed badapp."},
            request="install badapp",
        )
        # User also creates a brand new personal file AFTER the snapshot
        newer_personal = self.user_home / "Documents" / "brand_new_personal.txt"
        newer_personal.write_text("Do NOT lose this!", encoding="utf-8")
        doc.write_text("Corrupted by badapp", encoding="utf-8")

        pv = self.engine.preview("before I installed badapp", scope="whole_system", keep_newer_files=True)
        self.assertEqual(pv.target_snapshot_id, s0.id)
        self.assertTrue(pv.requires_confirmation)
        self.assertIn("home:Documents/brand_new_personal.txt", pv.files_kept_newer)
        self.assertEqual(len(pv.files_to_delete), 0)
        self.assertEqual(len(pv.apps_to_remove), 1)

        res = self.engine.execute(pv, confirm=lambda _p: True)
        self.assertTrue(res.ok)
        self.assertEqual(doc.read_text(encoding="utf-8"), "Original notes")
        self.assertTrue(newer_personal.is_file(), "Merge mode must keep newer personal files!")
        self.assertEqual(newer_personal.read_text(encoding="utf-8"), "Do NOT lose this!")
        self.assertFalse(bad_file.exists(), "Bad install journal entry must be undone!")

    def test_03_settings_only_rewind_preserves_files(self) -> None:
        doc = self.user_home / "Documents" / "work.txt"
        doc.write_text("v1", encoding="utf-8")
        s0 = self.engine.snapshot(trigger="manual", label="Clean settings", epoch_override=time.time() - 300)
        self.assertIsNotNone(s0)

        # Modify both settings and a user file
        self.cfg_path.write_text(
            json.dumps({"quick_settings": {"display_scale": 1.5, "default_browser": "chromium"}}),
            encoding="utf-8",
        )
        doc.write_text("v2 important work", encoding="utf-8")

        pv = self.engine.preview(s0.id, scope="settings")
        self.assertEqual(len(pv.files_to_restore), 0)
        self.assertIn("quick_settings.display_scale", pv.settings_changed)
        self.assertIn("quick_settings.default_browser", pv.settings_changed)

        res = self.engine.execute(pv)
        self.assertTrue(res.ok)
        cfg_after = json.loads(self.cfg_path.read_text(encoding="utf-8"))
        self.assertEqual(cfg_after["quick_settings"]["display_scale"], 1.0)
        self.assertEqual(cfg_after["quick_settings"]["default_browser"], "firefox-esr")
        self.assertEqual(doc.read_text(encoding="utf-8"), "v2 important work")

    def test_04_rewind_the_rewind(self) -> None:
        f = self.user_home / "Documents" / "draft.txt"
        f.write_text("Morning draft", encoding="utf-8")
        s1 = self.engine.snapshot(trigger="manual", label="Morning", epoch_override=time.time() - 1200)
        self.assertIsNotNone(s1)

        f.write_text("Afternoon masterpiece", encoding="utf-8")
        pv = self.engine.preview(s1.id, scope="home", keep_newer_files=True)
        res = self.engine.execute(pv)
        self.assertTrue(res.ok)
        self.assertEqual(f.read_text(encoding="utf-8"), "Morning draft")
        self.assertTrue(res.pre_rewind_snapshot_id)

        # Oops! Undo the rewind!
        undo_res = self.engine.undo_last_rewind()
        self.assertTrue(undo_res.ok)
        self.assertEqual(f.read_text(encoding="utf-8"), "Afternoon masterpiece")

    def test_05_private_and_encrypted_folders_respected(self) -> None:
        ssh_dir = self.user_home / ".ssh"
        ssh_dir.mkdir()
        key = ssh_dir / "id_ed25519"
        key.write_text("SECRET_PRIVATE_KEY_V1", encoding="utf-8")

        vault = self.user_home / "SecretVault"
        vault.mkdir()
        (vault / ".sios-no-rewind").write_text("", encoding="utf-8")
        secret = vault / "passwords.kdbx"
        secret.write_text("VAULT_V1", encoding="utf-8")

        s0 = self.engine.snapshot(trigger="manual", label="Baseline")
        self.assertIsNotNone(s0)
        man = self.store.load_manifest(s0.id)
        self.assertFalse(any(".ssh" in k or "SecretVault" in k for k in man["files"]))
        self.assertTrue(any(".ssh" in p for p in s0.skipped_private))
        self.assertTrue(any("SecretVault" in p for p in s0.skipped_private))

        # Mutate secrets; rewind must NEVER touch them
        key.write_text("SECRET_PRIVATE_KEY_V2", encoding="utf-8")
        secret.write_text("VAULT_V2", encoding="utf-8")
        pv = self.engine.preview(s0.id, scope="whole_system", keep_newer_files=False)
        self.engine.execute(pv)
        self.assertEqual(key.read_text(encoding="utf-8"), "SECRET_PRIVATE_KEY_V2")
        self.assertEqual(secret.read_text(encoding="utf-8"), "VAULT_V2")

    def test_06_smart_retention_and_disk_budget_pruning(self) -> None:
        now = time.time()
        f = self.user_home / "Documents" / "big.bin"
        # Create snapshots across hours, days, weeks
        snaps = []
        for idx, age_hours in enumerate([24 * 75, 24 * 40, 24 * 39, 24 * 10, 24 * 10 + 2, 5, 4, 1, 0]):
            f.write_bytes(os.urandom(32768))
            s = self.engine.snapshot(
                trigger="hourly",
                label=f"snap-{idx}",
                epoch_override=now - age_hours * 3600,
            )
            self.assertIsNotNone(s)
            snaps.append(s)

        keepers = select_retention_keepers(self.store.load_index(), now_epoch=now)
        # 75-day-old snapshot is outside 60-day weekly window -> dropped
        self.assertNotIn(snaps[0].id, keepers)
        # Newest snapshot is always kept
        self.assertIn(snaps[-1].id, keepers)

        # Enforce a tight disk budget (120 KB) -> must prune oldest snapshots and GC blobs
        rep = prune_snapshots(self.store, now_epoch=now, override_budget_bytes=120 * 1024)
        self.assertGreater(len(rep.deleted_ids), 0)
        self.assertGreater(rep.bytes_freed, 0)
        self.assertLessEqual(rep.store_bytes_after, 120 * 1024)
        self.assertGreaterEqual(len(rep.kept_ids), 1)

    def test_07_staged_boot_watchdog_and_protected_core(self) -> None:
        wd = RewindBootWatchdog(self.sios_home / "rewind" / "test_boot.json")
        st = wd.stage("snap-target", "snap-pre-rewind")
        self.assertEqual(st.status, "staged")
        ok_bad, msg_bad = wd.confirm_boot_healthy(chat_ok=False, voice_ok=True)
        self.assertFalse(ok_bad)
        self.assertIn("snap-pre-rewind", msg_bad)
        self.assertEqual(wd.load().status, "rolled_back")

        wd.stage("snap-target-2", "snap-pre-rewind-2")
        ok_good, _ = wd.confirm_boot_healthy(chat_ok=True, voice_ok=True)
        self.assertTrue(ok_good)
        self.assertEqual(wd.load().status, "confirmed")

    def test_08_multilingual_time_and_scope_parsing_en_fr_ru(self) -> None:
        fixed_now = datetime(2026, 12, 25, 14, 30, tzinfo=timezone.utc)

        p_en = parse_rewind_request("Put my PC back how it was yesterday at 3pm", now=fixed_now)
        self.assertEqual(p_en.lang, "en")
        self.assertEqual(p_en.scope, "whole_system")
        dt_en = datetime.fromtimestamp(p_en.target_epoch, tz=timezone.utc)
        self.assertEqual((dt_en.day, dt_en.hour, dt_en.minute), (24, 15, 0))

        p_fr = parse_rewind_request("Remets mon PC comme hier à 15h", now=fixed_now)
        self.assertEqual(p_fr.lang, "fr")
        dt_fr = datetime.fromtimestamp(p_fr.target_epoch, tz=timezone.utc)
        self.assertEqual((dt_fr.day, dt_fr.hour, dt_fr.minute), (24, 15, 0))

        p_ru = parse_rewind_request("Верни компьютер как вчера в 15:00", now=fixed_now)
        self.assertEqual(p_ru.lang, "ru")
        dt_ru = datetime.fromtimestamp(p_ru.target_epoch, tz=timezone.utc)
        self.assertEqual((dt_ru.day, dt_ru.hour, dt_ru.minute), (24, 15, 0))

        p_set = parse_rewind_request("rewind just my settings to this morning", now=fixed_now)
        self.assertEqual(p_set.scope, "settings")
        self.assertEqual(datetime.fromtimestamp(p_set.target_epoch, tz=timezone.utc).hour, 8)

        p_ev = parse_rewind_request("Put things back before I installed GIMP", now=fixed_now)
        self.assertTrue(p_ev.before_event)
        self.assertIn("gimp", p_ev.event_query)

        p_sios = parse_rewind_request("undo everything SiOS did today", now=fixed_now)
        self.assertEqual(p_sios.scope, "sios_actions")

        p_undo = parse_rewind_request("undo that rewind", now=fixed_now)
        self.assertTrue(p_undo.undo_rewind)

    def test_09_goal_engine_and_helper_integration(self) -> None:
        # Goal Engine EN/FR/RU
        sim = SimulatedGoalSystem(make_profile("fresh_desktop"), persist=False)
        ge = GoalEngine(sim)
        for phrase in (
            "Put my PC back how it was yesterday at 3pm",
            "Remets mon PC comme hier à 15h",
            "Верни компьютер как вчера в 15:00",
            "rewind just my settings to this morning",
        ):
            plan = ge.resolve(phrase)
            self.assertEqual(plan.intent.goal_id, "rewind_system", phrase)
            res = ge.execute(plan, confirm=lambda _m: True)
            self.assertTrue(res.ok, f"Failed for {phrase}: {res.summary}")

        # Helper recent-change rewind offer
        journal.record("goal:apt_install", "Installed BrokenPlugin", {"type": "noop"})
        rw_guess = recent_change_rewind_guess("en")
        self.assertIsNotNone(rw_guess)
        self.assertIn("BrokenPlugin", rw_guess.intent_phrase)
        offer = HelperOffer(
            offer_id="off-1",
            task_key="broken_app",
            event_kind="error_dialog",
            target="broken_app",
            reason="error_dialog",
            detail="crash after update",
        )
        primary, alts = guess_intent(offer)
        all_g = [primary] + list(alts)
        self.assertTrue(any(g.target == "rewind" for g in all_g))

    def test_10_cli_end_to_end_and_weak_pc_performance(self) -> None:
        # Populate 200 files to test weak-PC snapshot speed & dedup
        perf_dir = self.user_home / "Projects" / "many"
        perf_dir.mkdir(parents=True)
        payload = b"SiOS weak-PC performance test content " * 64  # ~2.4 KB each
        for i in range(200):
            (perf_dir / f"file_{i:03d}.txt").write_bytes(payload + str(i).encode())

        s_first = self.engine.snapshot(trigger="manual", label="Perf initial")
        self.assertIsNotNone(s_first)
        self.assertEqual(s_first.file_count, 200)
        self.assertLess(s_first.duration_ms, 5000.0)

        # Modify only 2 files -> incremental stat-cached snapshot should be ultra-fast & tiny
        (perf_dir / "file_000.txt").write_bytes(b"changed-0")
        (perf_dir / "file_001.txt").write_bytes(b"changed-1")
        s_inc = self.engine.snapshot(trigger="hourly", label="Perf incremental")
        self.assertIsNotNone(s_inc)
        self.assertLess(s_inc.duration_ms, 1500.0)
        self.assertLess(s_inc.bytes_added, 4096)

        # CLI status + timeline + preview
        parser = build_parser()
        for argv in (
            ["rewind", "status", "--json"],
            ["rewind", "timeline", "--json"],
            ["rewind", "preview", "previous", "--json"],
        ):
            args = parser.parse_args(argv)
            rc = cmd_rewind(args)
            self.assertEqual(rc, 0, argv)


if __name__ == "__main__":
    unittest.main()
