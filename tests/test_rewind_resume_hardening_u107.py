"""Upgrade 107 (ADR 0183) tests: Rewind & Resume durability, corruption recovery, honest errors, secret-path fail-closed, and boot diet."""

from __future__ import annotations

import ast
import json
import os
import tempfile
import unittest
from pathlib import Path

from sios.core.atomic import backup_path_for, read_json_status, write_atomic_json
from sios.core.chat_router import route_chat_message
from sios.core.continuity_engine import get_resume_summary, record_activity
from sios.core.session_continuity import capture_moment, get_resume_brief
from sios.core.smart_resume import list_workspaces, save_workspace
from sios.resume.models import DocumentEntry, TerminalEntry
from sios.resume.store import SessionStore
from sios.rewind.engine import RewindEngine
from sios.rewind.store import RewindStore


class TestRewindResumeHardeningU107(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sios-u107-")
        self.root = Path(self._tmp.name)
        self.base = self.root / "sios_home"
        self.base.mkdir(parents=True, exist_ok=True)
        self.ws = self.root / "workspace"
        self.ws.mkdir(parents=True, exist_ok=True)
        self.cfg = self.base / "config.json"
        self.cfg.write_text(json.dumps({"theme": "glass", "volume": 50}) + "\n", encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_01_rewind_file_edit_and_corrupt_blob_honest_failure(self) -> None:
        f = self.ws / "notes.txt"
        f.write_text("original content v1\n", encoding="utf-8")
        store = RewindStore(store_dir=self.base)
        eng = RewindEngine(store=store, roots={"home": self.ws}, settings_file=self.cfg)
        snap = eng.snapshot(trigger="manual", label="before edit")
        self.assertIsNotNone(snap)
        assert snap is not None

        # Edit file and restore cleanly
        f.write_text("edited content v2\n", encoding="utf-8")
        prev = eng.preview(snap.id, scope="file", scope_target="notes.txt")
        res = eng.execute(prev)
        self.assertTrue(res.ok)
        self.assertEqual(res.files_restored, 1)
        self.assertEqual(f.read_text(encoding="utf-8"), "original content v1\n")

        # Now corrupt the blob on disk and verify Rewind refuses to overwrite with corrupt data
        man = store.load_manifest(snap.id)
        rel_key = next(iter(man["files"]))
        sha = man["files"][rel_key]["sha256"]
        blob = store.blob_path(sha)
        blob.write_bytes(b"CORRUPTED_DATA")
        f.write_text("live user text v3\n", encoding="utf-8")

        prev2 = eng.preview(snap.id, scope="file", scope_target="notes.txt")
        res2 = eng.execute(prev2)
        self.assertFalse(res2.ok)
        self.assertTrue(res2.failed_items)
        self.assertIn("could not restore", res2.message.lower())
        self.assertEqual(f.read_text(encoding="utf-8"), "live user text v3\n")

    def test_02_rewind_settings_atomic_and_backup_recovery(self) -> None:
        store = RewindStore(store_dir=self.base)
        eng = RewindEngine(store=store, roots={"home": self.ws}, settings_file=self.cfg)
        snap = eng.snapshot(trigger="manual", label="before setting change")
        self.assertIsNotNone(snap)
        assert snap is not None

        # Change setting and rewind
        self.cfg.write_text(json.dumps({"theme": "high-contrast", "volume": 90}) + "\n", encoding="utf-8")
        prev = eng.preview(snap.id, scope="settings")
        self.assertTrue(prev.settings_changed)
        res = eng.execute(prev)
        self.assertTrue(res.ok)
        self.assertEqual(res.settings_restored, len(prev.settings_changed))
        restored_cfg = json.loads(self.cfg.read_text(encoding="utf-8"))
        self.assertEqual(restored_cfg["theme"], "glass")
        self.assertEqual(restored_cfg["volume"], 50)

        # Corrupt primary settings snapshot when no .bak exists -> honest failure
        snap_cfg_path = store.settings_dir / f"{snap.id}.json"
        snap_cfg_path.write_text("{truncated", encoding="utf-8")
        self.cfg.write_text(json.dumps({"theme": "dark", "volume": 10}) + "\n", encoding="utf-8")
        res_fail = eng.execute(prev)
        self.assertFalse(res_fail.ok)
        self.assertIn("settings", " ".join(res_fail.failed_items).lower())

    def test_03_resume_store_crash_and_corruption_recovery(self) -> None:
        doc = self.ws / "draft.md"
        doc.write_text("# Draft\n", encoding="utf-8")
        store = SessionStore(base_dir=self.base)
        s1 = store.record_snapshot(
            documents=[DocumentEntry(path=str(doc), app="libreoffice", page=3)],
            terminals=[TerminalEntry(cwd=str(self.ws), shell="bash")],
        )
        self.assertIsNotNone(s1)
        # Second snapshot creates .bak of sessions.json
        s2 = store.record_snapshot(
            documents=[DocumentEntry(path=str(doc), app="libreoffice", page=5)],
            terminals=[TerminalEntry(cwd=str(self.ws), shell="bash")],
        )
        self.assertIsNotNone(s2)
        self.assertTrue(store.detect_unclean_shutdown())
        self.assertTrue(backup_path_for(store.sessions_path).is_file())

        # Simulate sudden power-loss truncating sessions.json
        store.sessions_path.write_text('{"version": 1, "sessions": [TRUNCATED', encoding="utf-8")
        recovered = store.load_all()
        self.assertTrue(recovered)
        self.assertEqual(store.last_load_status, "recovered_from_backup")
        self.assertIn("backup", store.last_recovery_note.lower())

        # Latest session after unclean shutdown marks crash_recovery=True
        latest = store.latest()
        self.assertIsNotNone(latest)
        assert latest is not None
        self.assertTrue(latest.crash_recovery)

        # Delete the file before restoring (dry_run=False) -> honest hint
        doc.unlink()
        rep = store.restore_session(latest, dry_run=False)
        self.assertTrue(any("no longer exists" in h for h in rep.recovery_hints))

        # Corrupt both primary and backup -> quarantines and reports honestly
        store.sessions_path.write_text("{broken", encoding="utf-8")
        backup_path_for(store.sessions_path).write_text("{also broken", encoding="utf-8")
        empty = store.load_all()
        self.assertEqual(empty, [])
        self.assertEqual(store.last_load_status, "corrupt")
        self.assertIn("damaged", store.last_recovery_note.lower())

    def test_04_continuity_and_smart_resume_backup_recovery(self) -> None:
        capture_moment(label="Writing report", sios_home=self.base)
        capture_moment(label="Reviewing notes", sios_home=self.base)
        sc_path = self.base / "session_continuity.json"
        sc_path.write_text("{corrupt", encoding="utf-8")
        brief = get_resume_brief(sios_home=self.base)
        self.assertTrue(brief.get("has_moment"))

        record_activity(kind="note", title="Draft A", target="a.md", sios_home=self.base)
        record_activity(kind="note", title="Draft B", target="b.md", sios_home=self.base)
        ce_path = self.base / "continuity_state.json"
        ce_path.write_text("{corrupt", encoding="utf-8")
        summary = get_resume_summary(sios_home=self.base)
        self.assertTrue(summary.get("items"))

        save_workspace("Work", note="Focus", base_dir=self.base)
        save_workspace("Study", note="Reading", base_dir=self.base)
        ws_path = self.base / "smart_resume_workspaces.json"
        ws_path.write_text("{corrupt", encoding="utf-8")
        ws_list = list_workspaces(base_dir=self.base)
        self.assertTrue(ws_list.get("workspaces"))

    def test_05_secret_path_fail_closed_and_multilingual_confirmation(self) -> None:
        for prompt in (
            "Rewind ~/.ssh/id_rsa to an earlier version",
            "Restaure /etc/shadow à la version d'hier",
            "Откати ~/.aws/credentials к предыдущей версии",
        ):
            res = route_chat_message(prompt, base_dir=self.base, home_dir=self.root)
            self.assertEqual(res.intent, "dialogue_blocked_secret", prompt)
            self.assertFalse(res.data.get("mutated", True))

        # Rewind restore asks must NEVER mutate without confirmation
        for prompt in (
            "Put my settings back to how they were before my last change",
            "Annule la dernière application que j'ai installée",
            "Откати последнюю установку приложения",
        ):
            res = route_chat_message(prompt, base_dir=self.base, home_dir=self.root)
            self.assertTrue(res.handled, prompt)
            self.assertFalse(res.data.get("mutated", True), prompt)

    def test_06_atomic_read_json_status_and_boot_diet_script(self) -> None:
        p = self.base / "sample.json"
        write_atomic_json(p, {"k": 1}, keep_backup=True, mode=0o600)
        write_atomic_json(p, {"k": 2}, keep_backup=True, mode=0o600)
        self.assertEqual(os.stat(backup_path_for(p)).st_mode & 0o777, 0o600)
        p.write_text("{bad", encoding="utf-8")
        data, st = read_json_status(p, default={})
        self.assertEqual(st, "recovered_from_backup")
        self.assertEqual(data, {"k": 1})

        iso_sh = (Path(__file__).resolve().parents[1] / "scripts" / "build_iso.sh").read_text(encoding="utf-8")
        self.assertIn("sios-network-boot.timer", iso_sh)
        self.assertIn("RuntimeMaxUse=8M", iso_sh)

    def test_07_modified_files_ast_py310_and_function_length(self) -> None:
        for rel in (
            "src/sios/core/atomic.py",
            "src/sios/core/chat_router.py",
            "src/sios/core/continuity_engine.py",
            "src/sios/core/rewind_hub.py",
            "src/sios/core/session_continuity.py",
            "src/sios/core/smart_resume.py",
            "src/sios/rewind/store.py",
            "src/sios/rewind/engine.py",
            "src/sios/resume/store.py",
        ):
            tree = ast.parse((Path(__file__).resolve().parents[1] / rel).read_text(encoding="utf-8"), feature_version=(3, 10))
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    length = (node.end_lineno or node.lineno) - node.lineno + 1
                    self.assertLessEqual(length, 250, f"{rel}:{node.name} is {length} lines")


if __name__ == "__main__":
    unittest.main()
