"""Upgrade 81 (ADR 0157) — Actionable Maintenance & Recovery Confirmations."""

from __future__ import annotations

import json
import os
import statistics
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from sios.apps.maker import AppMaker
from sios.core.chat_router import route_chat_message
from sios.core.everyday_controls import (
    adjust_brightness,
    adjust_volume,
    lock_screen,
    set_command_runner,
)
from sios.core.focus_shield import get_focus_status
from sios.core.human_settings import apply_human_setting, get_human_settings
from sios.core.pending_confirm import clear_pending_proposal
from sios.core.task_planner import build_task_plan, execute_plan
from sios.memory.adaptive import AdaptiveMemoryStore
from sios.rewind.store import RewindStore
from sios.ui.approval_dialog import ApprovalDecision
from sios.ui.games_clipboard_api import ClipboardStore
from sios.ui.helper_recipes_api import helper_live_snapshot
from sios.ui.native_chat import NativeConfirmBridge, handle_native_chat

SRC = Path(__file__).resolve().parents[1] / "src"


class _FakeVerifier:
    def __init__(self, approved: bool) -> None:
        self.approved = approved
        self.calls: list[tuple[str, str]] = []

    def verify(self, *, action: str, target: str, summary: str = "") -> ApprovalDecision:
        self.calls.append((action, target))
        return ApprovalDecision(approved=self.approved, method="test_dialog", reason="test_verifier")


class TestMaintenanceActionsU81(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        self.home = self.root / "home"
        self.sios_home = self.root / "sios_home"
        self.home.mkdir(parents=True, exist_ok=True)
        self.sios_home.mkdir(parents=True, exist_ok=True)
        (self.home / "Downloads").mkdir(parents=True, exist_ok=True)
        (self.home / "Documents").mkdir(parents=True, exist_ok=True)
        self._env_patch = mock.patch.dict(
            os.environ,
            {
                "HOME": str(self.home),
                "SIOS_HOME": str(self.sios_home),
            },
            clear=False,
        )
        self._env_patch.start()
        set_command_runner(None)
        clear_pending_proposal(self.sios_home)

    def tearDown(self) -> None:
        set_command_runner(None)
        clear_pending_proposal(self.sios_home)
        self._env_patch.stop()
        self._td.cleanup()

    def _approve_bridge(self, approved: bool = True) -> tuple[NativeConfirmBridge, _FakeVerifier]:
        v = _FakeVerifier(approved)
        return NativeConfirmBridge(approval_verifier=v), v

    def test_01_memory_wipe_preview_deny_stale_failclosed_and_approve(self) -> None:
        store = AdaptiveMemoryStore(base_dir=self.sios_home)
        store.upsert_item("preference", "Lighting", "Alex prefers warm screen lighting")
        store.upsert_item("fact", "ProjectAlpha", "Alex works on ProjectAlpha")
        self.assertEqual(store.stats()["total_items"], 2)

        # Preview is read-only
        p1 = handle_native_chat("wipe my memory", base_dir=self.sios_home)
        self.assertEqual(p1["intent"], "memory_wipe_preview")
        self.assertTrue(p1["data"]["read_only"])
        self.assertFalse(p1["data"]["mutated"])
        self.assertTrue(p1["pending_proposal"])
        self.assertEqual(store.stats()["total_items"], 2)

        # Saying "no" changes nothing
        n1 = handle_native_chat("no", base_dir=self.sios_home)
        self.assertEqual(n1["intent"], "pending_confirm_cancelled")
        self.assertEqual(store.stats()["total_items"], 2)

        # Stale confirmation refused when state changes before yes
        handle_native_chat("wipe my memory", base_dir=self.sios_home)
        store.upsert_item("fact", "Added", "New item added after preview")
        bridge, verifier = self._approve_bridge(True)
        stale = handle_native_chat("yes", base_dir=self.sios_home, confirm_fn=bridge.confirm)
        self.assertTrue(stale["data"].get("stale"))
        self.assertFalse(stale["data"]["mutated"])
        self.assertEqual(store.stats()["total_items"], 3)
        self.assertEqual(verifier.calls, [])

        # Fail-closed when verifier denies
        deny_bridge, deny_v = self._approve_bridge(False)
        denied = handle_native_chat("yes", base_dir=self.sios_home, confirm_fn=deny_bridge.confirm)
        self.assertFalse(denied["data"]["mutated"])
        self.assertEqual(len(deny_v.calls), 1)
        self.assertEqual(store.stats()["total_items"], 3)

        # Approved via NativeConfirmBridge -> executes + creates Rewind checkpoint
        handle_native_chat("wipe my memory", base_dir=self.sios_home)
        ok_bridge, ok_v = self._approve_bridge(True)
        done = handle_native_chat("yes", base_dir=self.sios_home, confirm_fn=ok_bridge.confirm)
        self.assertEqual(done["intent"], "memory_wipe_execute")
        self.assertTrue(done["data"]["mutated"])
        self.assertEqual(len(ok_v.calls), 1)
        self.assertEqual(store.stats()["total_items"], 0)
        self.assertIn("rewind", done["reply"].lower())

        # Empty memory says so plainly and does not propose
        empty = handle_native_chat("wipe my memory", base_dir=self.sios_home)
        self.assertFalse(empty["pending_proposal"])
        self.assertIn("already empty", empty["reply"].lower())

    def test_02_files_cleanup_empty_preview_stale_and_execute(self) -> None:
        dl = self.home / "Downloads"
        # Empty Downloads -> no proposal
        r_empty = handle_native_chat("clean up my downloads", base_dir=self.sios_home)
        self.assertEqual(r_empty["intent"], "files_cleanup_preview")
        self.assertFalse(r_empty["pending_proposal"])

        # Seed files
        (dl / "photo.jpg").write_bytes(b"IMGDATA1")
        (dl / "report.pdf").write_bytes(b"%PDF-1.4 sample")

        prev = handle_native_chat("clean up my downloads", base_dir=self.sios_home)
        self.assertEqual(prev["intent"], "files_cleanup_preview")
        self.assertTrue(prev["data"]["read_only"])
        self.assertFalse(prev["data"]["mutated"])
        self.assertTrue(prev["pending_proposal"])

        # Mutate Downloads -> stale refused
        (dl / "extra.txt").write_text("added later", encoding="utf-8")
        stale = handle_native_chat("yes", base_dir=self.sios_home)
        self.assertTrue(stale["data"].get("stale"))
        self.assertFalse(stale["data"]["mutated"])
        self.assertTrue((dl / "photo.jpg").is_file())

        # Now confirm updated preview -> organizes cleanly
        done = handle_native_chat("yes", base_dir=self.sios_home)
        self.assertEqual(done["intent"], "files_cleanup_execute")
        self.assertTrue(done["data"]["mutated"])
        self.assertFalse((dl / "photo.jpg").exists())
        self.assertTrue(any(dl.rglob("photo.jpg")))

    def test_03_file_recovery_preview_and_restore(self) -> None:
        trash_files = self.home / ".local" / "share" / "Trash" / "files"
        trash_info = self.home / ".local" / "share" / "Trash" / "info"
        trash_files.mkdir(parents=True, exist_ok=True)
        trash_info.mkdir(parents=True, exist_ok=True)
        orig = self.home / "Documents" / "budget.txt"
        (trash_files / "budget.txt").write_text("ProjectAlpha budget 2026", encoding="utf-8")
        (trash_info / "budget.txt.trashinfo").write_text(
            f"[Trash Info]\nPath={orig}\nDeletionDate=2026-12-28T10:00:00\n",
            encoding="utf-8",
        )

        prev = handle_native_chat("I deleted budget.txt by accident, get it back", base_dir=self.sios_home)
        self.assertEqual(prev["intent"], "file_recovery_preview")
        self.assertTrue(prev["pending_proposal"])
        self.assertFalse(orig.exists())

        done = handle_native_chat("yes", base_dir=self.sios_home)
        self.assertEqual(done["intent"], "file_recovery_execute")
        self.assertTrue(done["data"]["mutated"])
        self.assertTrue(orig.is_file())
        self.assertEqual(orig.read_text(encoding="utf-8"), "ProjectAlpha budget 2026")

    def test_04_rewind_restore_preview_approval_and_execute(self) -> None:
        # No snapshot -> no proposal
        r0 = handle_native_chat("rewind my last change", base_dir=self.sios_home)
        self.assertEqual(r0["intent"], "rewind_restore_preview")
        self.assertFalse(r0["pending_proposal"])

        # Seed a Rewind snapshot over a tracked file in sios_home
        tracked = self.sios_home / "notes_track.txt"
        tracked.write_text("version 1", encoding="utf-8")
        store = RewindStore(self.sios_home / "rewind")
        snap = store.create_snapshot({"sios_home": self.sios_home}, label="before_edit")
        tracked.write_text("version 2", encoding="utf-8")

        prev = handle_native_chat("rewind my last change", base_dir=self.sios_home)
        self.assertEqual(prev["intent"], "rewind_restore_preview")
        self.assertTrue(prev["pending_proposal"])
        self.assertEqual(tracked.read_text(encoding="utf-8"), "version 2")

        # Denied in native approval -> fails closed
        deny_bridge, _ = self._approve_bridge(False)
        denied = handle_native_chat("yes", base_dir=self.sios_home, confirm_fn=deny_bridge.confirm)
        self.assertFalse(denied["data"]["mutated"])
        self.assertEqual(tracked.read_text(encoding="utf-8"), "version 2")

        # Approved -> restores
        handle_native_chat("rewind my last change", base_dir=self.sios_home)
        ok_bridge, ok_v = self._approve_bridge(True)
        done = handle_native_chat("yes", base_dir=self.sios_home, confirm_fn=ok_bridge.confirm)
        self.assertEqual(done["intent"], "rewind_restore_execute")
        self.assertTrue(done["data"]["mutated"])
        self.assertEqual(len(ok_v.calls), 1)
        self.assertIn(snap.id, done["reply"])

    def test_05_backup_run_and_clipboard_clear(self) -> None:
        (self.home / "Documents" / "plan.txt").write_text("ProjectAlpha roadmap", encoding="utf-8")

        bp = handle_native_chat("run a backup now", base_dir=self.sios_home)
        self.assertEqual(bp["intent"], "backup_run_preview")
        self.assertTrue(bp["pending_proposal"])
        bd = handle_native_chat("yes", base_dir=self.sios_home)
        self.assertEqual(bd["intent"], "backup_run_execute")
        self.assertTrue(bd["data"]["mutated"])

        # Empty clipboard -> no proposal
        ce = handle_native_chat("clear my clipboard", base_dir=self.sios_home)
        self.assertEqual(ce["intent"], "clipboard_clear_preview")
        self.assertFalse(ce["pending_proposal"])

        # Seed clipboard items (1 unpinned, 1 pinned)
        cstore = ClipboardStore(base_dir=self.sios_home)
        cstore.record("hello world")
        cstore.record("keep this snippet")
        cstore.pin_last()

        cp = handle_native_chat("clear my clipboard", base_dir=self.sios_home)
        self.assertTrue(cp["pending_proposal"])
        cd = handle_native_chat("yes", base_dir=self.sios_home)
        self.assertEqual(cd["intent"], "clipboard_clear_execute")
        self.assertTrue(cd["data"]["mutated"])
        self.assertEqual(cstore.stats()["item_count"], 1)

    def test_06_app_uninstall_named_approval_and_execute(self) -> None:
        # Missing app -> plain message, no proposal
        miss = handle_native_chat("uninstall NonexistentApp", base_dir=self.sios_home)
        self.assertEqual(miss["intent"], "app_delete_preview")
        self.assertFalse(miss["pending_proposal"])

        # Seed a real zero-root AppMaker app
        maker = AppMaker(root=self.sios_home / "apps")
        maker.build_app("Build a simple timer app", use_llm=False, app_id_override="quicktimer")
        self.assertEqual(len(maker.list_apps()), 1)

        prev = handle_native_chat("delete the quicktimer app", base_dir=self.sios_home)
        self.assertEqual(prev["intent"], "app_delete_preview")
        self.assertTrue(prev["pending_proposal"])
        self.assertIn("timer", prev["reply"].lower())

        # Denied -> stays installed
        deny_bridge, _ = self._approve_bridge(False)
        denied = handle_native_chat("yes", base_dir=self.sios_home, confirm_fn=deny_bridge.confirm)
        self.assertFalse(denied["data"]["mutated"])
        self.assertEqual(len(maker.list_apps()), 1)

        # Approved -> uninstalled
        handle_native_chat("uninstall quicktimer", base_dir=self.sios_home)
        ok_bridge, ok_v = self._approve_bridge(True)
        done = handle_native_chat("yes", base_dir=self.sios_home, confirm_fn=ok_bridge.confirm)
        self.assertEqual(done["intent"], "app_delete_execute")
        self.assertTrue(done["data"]["mutated"])
        self.assertEqual(len(ok_v.calls), 1)
        self.assertEqual(len(maker.list_apps()), 0)

    def test_07_offline_sync_local_block_and_connected_execute(self) -> None:
        from sios.offline.queue import OfflineGoalQueue

        q = OfflineGoalQueue(self.sios_home / "offline")
        q.enqueue("sync ProjectAlpha notes")

        # Default local mode -> refused, no proposal
        loc = handle_native_chat("sync the offline queue", base_dir=self.sios_home)
        self.assertEqual(loc["intent"], "offline_sync_preview")
        self.assertFalse(loc["pending_proposal"])
        self.assertIn("local mode", loc["reply"].lower())

        # Connected mode -> proposes & drains on yes
        (self.sios_home / "config.json").write_text(json.dumps({"mode": "connected"}), encoding="utf-8")
        conn = handle_native_chat("sync the offline queue", base_dir=self.sios_home)
        self.assertTrue(conn["pending_proposal"])
        done = handle_native_chat("yes", base_dir=self.sios_home)
        self.assertEqual(done["intent"], "offline_sync_execute")
        self.assertTrue(done["data"]["mutated"])

    def test_08_task_plan_undo_focus_shield_and_helper_toggle(self) -> None:
        # Task plan undo
        plan = build_task_plan("prepare a workspace for ProjectAlpha", base_dir=self.sios_home, persist=True)
        execute_plan(plan.plan_id, confirmed=True, base_dir=self.sios_home)
        up = handle_native_chat("undo my last plan", base_dir=self.sios_home)
        self.assertEqual(up["intent"], "task_plan_undo_preview")
        self.assertTrue(up["pending_proposal"])
        ud = handle_native_chat("yes", base_dir=self.sios_home)
        self.assertEqual(ud["intent"], "task_plan_undo_execute")
        self.assertTrue(ud["data"]["mutated"])

        # Focus shield yes/no
        fp = handle_native_chat("help me focus for 15 minutes", base_dir=self.sios_home)
        self.assertEqual(fp["intent"], "focus_shield_preview")
        self.assertTrue(fp["pending_proposal"])
        fd = handle_native_chat("yes", base_dir=self.sios_home)
        self.assertEqual(fd["intent"], "focus_shield_start")
        self.assertTrue(fd["data"]["mutated"])
        self.assertTrue(get_focus_status(base_dir=self.sios_home).get("active"))

        # Manual helper status -> friendly + offers toggle
        before = bool(helper_live_snapshot(self.sios_home).get("enabled"))
        hp = handle_native_chat("is the screen helper on?", base_dir=self.sios_home)
        self.assertEqual(hp["intent"], "manual_helper_status")
        self.assertNotIn("(read-only)", hp["reply"])
        self.assertTrue(hp["pending_proposal"])
        hd = handle_native_chat("yes", base_dir=self.sios_home)
        self.assertEqual(hd["intent"], "manual_helper_toggle")
        self.assertEqual(bool(helper_live_snapshot(self.sios_home).get("enabled")), not before)

        # Rewind Hub undo
        apply_human_setting("warm_screen", True, base_dir=self.sios_home)
        rhp = handle_native_chat("undo what I just did", base_dir=self.sios_home)
        self.assertEqual(rhp["intent"], "rewind_hub_undo_preview")
        self.assertTrue(rhp["pending_proposal"])
        rhd = handle_native_chat("yes", base_dir=self.sios_home)
        self.assertEqual(rhd["intent"], "rewind_hub_undo_execute")
        self.assertTrue(rhd["data"]["mutated"])
        self.assertFalse(get_human_settings(self.sios_home)["settings"]["warm_screen"])

    def test_09_humanized_status_replies_and_u80_followups(self) -> None:
        for q in (
            "show my profiles",
            "action journal",
            "quick settings",
            "goal recipes",
            "safe recovery",
            "hive chain",
        ):
            r = route_chat_message(q, base_dir=self.sios_home)
            self.assertTrue(r.handled, q)
            self.assertNotIn("(read-only)", r.reply, f"Robotic header left in {q}: {r.reply}")

        # Stateful relative volume & brightness
        state = {"vol": 50, "br": 40}

        def stateful_runner(cmd: list[str]) -> tuple[int, str]:
            if cmd[:2] == ["wpctl", "get-volume"]:
                return 0, f"Volume: {state['vol'] / 100:.2f}"
            if cmd[:2] == ["wpctl", "set-volume"]:
                arg = cmd[3]
                if arg.endswith("%+"):
                    state["vol"] = min(100, state["vol"] + int(arg[:-2]))
                elif arg.endswith("%-"):
                    state["vol"] = max(0, state["vol"] - int(arg[:-2]))
                else:
                    state["vol"] = int(arg.rstrip("%"))
                return 0, ""
            if cmd[:2] == ["brightnessctl", "get"]:
                return 0, str(state["br"])
            if cmd[:2] == ["brightnessctl", "max"]:
                return 0, "100"
            if cmd[:2] == ["brightnessctl", "set"]:
                state["br"] = int(cmd[2].strip("+-").rstrip("%"))
                return 0, ""
            if cmd[0] == "swaylock":
                return 0, ""
            return 0, "ok"

        set_command_runner(stateful_runner)
        self.assertEqual(adjust_volume(action="up", base_dir=self.sios_home)["volume_pct"], 60)
        self.assertEqual(adjust_volume(action="up", base_dir=self.sios_home)["volume_pct"], 70)
        self.assertEqual(adjust_volume(action="down", base_dir=self.sios_home)["volume_pct"], 60)
        self.assertEqual(adjust_brightness(action="up", base_dir=self.sios_home)["brightness_pct"], 55)

        # When live volume probe fails, relative step (10%+) is passed instead of stale stored value
        rel_cmds: list[list[str]] = []

        def no_probe_runner(cmd: list[str]) -> tuple[int, str]:
            rel_cmds.append(list(cmd))
            if cmd[:2] == ["wpctl", "get-volume"] or cmd[:2] == ["pactl", "get-sink-volume"]:
                return 1, "unavailable"
            return 0, ""

        set_command_runner(no_probe_runner)
        r_rel = adjust_volume(action="up", base_dir=self.sios_home)
        self.assertTrue(r_rel["ok"])
        self.assertIn(["wpctl", "set-volume", "@DEFAULT_AUDIO_SINK@", "10%+"], rel_cmds)

        # Wayland lock uses swaylock first
        set_command_runner(stateful_runner)
        with mock.patch.dict(os.environ, {"WAYLAND_DISPLAY": "wayland-1"}, clear=False):
            lk = lock_screen()
            self.assertTrue(lk["ok"])
            self.assertEqual(lk.get("tool"), "swaylock")

        # CLI import fast <= 45 ms
        env = dict(os.environ)
        env["PYTHONPATH"] = str(SRC)
        samples = []
        for _ in range(5):
            t0 = __import__("time").perf_counter()
            subprocess.run([sys.executable, "-c", "import sios.cli"], env=env, check=True)
            samples.append((__import__("time").perf_counter() - t0) * 1000.0)
        self.assertLessEqual(statistics.median(samples), 45.0, f"CLI import median too slow: {samples}")


if __name__ == "__main__":
    unittest.main()
