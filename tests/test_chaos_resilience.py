"""Unit tests for ADR 0069: Chaos, Power-Loss, Disk-Full & 30-Day Offline Resilience."""
from __future__ import annotations

import errno
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from sios.brain.manager import brain_state_path, load_brain_state, save_brain_state
from sios.core.atomic import (
    DiskFullError,
    cleanup_stale_locks_and_parts,
    disk_full_message,
    read_json_with_recovery,
    recover_jsonl_tail,
    write_atomic_json,
)
from sios.family.profiles import FamilyStore
from sios.offline import classify_connection, prepare_offline_plan, run_catchup
from sios.rewind.store import RewindStore
from sios.self_improve.journal import ImproveSettings, load_improve_settings, save_improve_settings, settings_path


class ChaosResilienceTests(unittest.TestCase):
    def test_atomic_backup_recovery_on_truncated_primary(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "state.json"
            write_atomic_json(p, {"v": 1})
            write_atomic_json(p, {"v": 2})
            p.write_text('{"v": 2, "trun', encoding="utf-8")
            data, recovered = read_json_with_recovery(p, default={})
            self.assertTrue(recovered)
            self.assertEqual(data, {"v": 1})
            # Auto-healed primary now parses cleanly
            data2, recovered2 = read_json_with_recovery(p, default={})
            self.assertFalse(recovered2)
            self.assertEqual(data2, {"v": 1})

    def test_enospc_preserves_prior_state_and_leaves_no_tmp(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "important.json"
            write_atomic_json(p, {"keep": "yes"})
            with patch("os.fsync", side_effect=OSError(errno.ENOSPC, "No space left")):
                with self.assertRaises(DiskFullError) as ctx:
                    write_atomic_json(p, {"keep": "overwrite"}, lang="ru")
            self.assertIn("закончилось место", ctx.exception.user_message.lower())
            self.assertIn("disk is full", disk_full_message("en").lower())
            self.assertIn("disque est plein", disk_full_message("fr").lower())
            val, _ = read_json_with_recovery(p)
            self.assertEqual(val, {"keep": "yes"})
            self.assertEqual(list(Path(td).glob(".*.tmp")), [])

    def test_stateful_stores_recover_from_corruption_and_stale_locks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            old = os.environ.get("SIOS_HOME")
            os.environ["SIOS_HOME"] = str(root)
            try:
                save_improve_settings(ImproveSettings(paused=True, max_cycles_per_hour=2))
                save_improve_settings(ImproveSettings(paused=True, max_cycles_per_hour=3))
                settings_path().write_text("{bad", encoding="utf-8")
                self.assertTrue(load_improve_settings().paused)

                save_brain_state({"active_model": "llama-3b"})
                save_brain_state({"active_model": "llama-8b"})
                brain_state_path().write_text("{bad", encoding="utf-8")
                self.assertEqual(load_brain_state()["active_model"], "llama-3b")

                rw = RewindStore(root / "rewind")
                (root / "a.txt").write_text("hi", encoding="utf-8")
                s1 = rw.create_snapshot({"home": root}, trigger="manual", label="s1")
                rw.create_snapshot({"home": root}, trigger="manual", label="s2")
                rw.index_path.write_text("[{bad", encoding="utf-8")
                self.assertTrue(any(s.id == s1.id for s in rw.load_index()))

                ps = FamilyStore(root / "family", create_unix_users=False)
                ps.add_profile("Owner", role="owner", pin="1111")
                ps.add_profile("Guest", role="guest", pin="2222")
                ps.path.write_text("{bad", encoding="utf-8")
                self.assertIsNotNone(ps.get("Owner"))

                jl = root / "log.jsonl"
                jl.write_text('{"a":1}\n{"a":2}\n{"broken', encoding="utf-8")
                rep = recover_jsonl_tail(jl)
                self.assertEqual(rep["kept"], 2)
                self.assertEqual(rep["dropped"], 1)

                dead = root / "dead.lock"
                dead.write_text("99999999", encoding="utf-8")
                alive = root / "alive.lock"
                alive.write_text(str(os.getpid()), encoding="utf-8")
                part = root / "model.gguf.part"
                part.write_bytes(b"123")
                cl = cleanup_stale_locks_and_parts(root)
                self.assertFalse(dead.exists())
                self.assertTrue(alive.exists())
                self.assertFalse(part.exists())
                self.assertGreaterEqual(len(cl["removed_locks"]), 1)
                self.assertGreaterEqual(len(cl["removed_parts"]), 1)
            finally:
                if old is None:
                    os.environ.pop("SIOS_HOME", None)
                else:
                    os.environ["SIOS_HOME"] = old

    def test_30_day_offline_catchup_bounded_metered(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            old = os.environ.get("SIOS_HOME")
            os.environ["SIOS_HOME"] = td
            try:
                plan = prepare_offline_plan(30)
                self.assertTrue(plan.summary)
                rep = run_catchup(classify_connection(online=True, metered=True, bandwidth_kbps=4000.0))
                self.assertTrue(rep.ok)
            finally:
                if old is None:
                    os.environ.pop("SIOS_HOME", None)
                else:
                    os.environ["SIOS_HOME"] = old


if __name__ == "__main__":
    unittest.main()
