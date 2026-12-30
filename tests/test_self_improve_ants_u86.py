"""Upgrade 86 tests: Actionable Self-Improvement, Ants P2P Privacy Proof, and Borrow Power (ADR 0162)."""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from sios.ants import settings as ants_settings
from sios.core.chat_router import route_chat_message
from sios.core.pending_confirm import clear_pending_proposal, get_pending_proposal
from sios.core.privacy_receipt import _inspect_ants_status
from sios.power.config import load_power_settings
from sios.self_improve.journal import JournalEntry, append_journal, load_improve_settings
from sios.ui.native_chat import NativeConfirmBridge, handle_native_chat


class _FakeConfirmBridge(NativeConfirmBridge):
    """Deterministic NativeConfirmBridge stand-in for testing fail-closed native approval."""

    def __init__(self, decision: bool) -> None:
        super().__init__()
        self._decision = decision
        self.prompts: list[str] = []

    def _verify_high_risk(self, prompt: str) -> bool:
        self.prompts.append(prompt)
        return self._decision


class TestSelfImproveAntsU86(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sios-u86-")
        self.home = Path(self._tmp.name) / "sios"
        self.home.mkdir(parents=True, exist_ok=True)
        self._env = mock.patch.dict(
            os.environ,
            {
                "SIOS_HOME": str(self.home),
                "HOME": str(Path(self._tmp.name) / "userhome"),
                "SIOS_NO_HIVE_PROMPT": "1",
            },
        )
        self._env.start()
        clear_pending_proposal(self.home)

    def tearDown(self) -> None:
        clear_pending_proposal(self.home)
        self._env.stop()
        self._tmp.cleanup()

    def test_01_self_improve_status_pause_resume_and_sandbox_cycle(self) -> None:
        # Read-only status when nothing has changed yet
        r0 = handle_native_chat("what did you improve lately?", base_dir=self.home)
        self.assertEqual(r0["intent"], "self_improve_status")
        self.assertFalse(r0["data"].get("mutated"))
        self.assertIn("nothing has been changed yet", r0["reply"].lower())

        # Pause & resume persist via self_improve.journal
        rp = handle_native_chat("pause self-improvement", base_dir=self.home)
        self.assertEqual(rp["intent"], "self_improve_paused")
        self.assertTrue(rp["data"].get("mutated"))
        self.assertTrue(load_improve_settings().paused)

        rr = handle_native_chat("resume self-improvement", base_dir=self.home)
        self.assertEqual(rr["intent"], "self_improve_resumed")
        self.assertTrue(rr["data"].get("mutated"))
        self.assertFalse(load_improve_settings().paused)

        # Two-step sandboxed check: turn 1 strictly non-mutating
        r_prop = handle_native_chat("run a self-improvement check", base_dir=self.home)
        self.assertEqual(r_prop["intent"], "self_improve_run_proposal")
        self.assertTrue(r_prop["data"].get("read_only"))
        self.assertFalse(r_prop["data"].get("mutated"))
        self.assertTrue(r_prop["pending_proposal"])
        self.assertIn("sandbox", r_prop["reply"].lower())

        # Turn 2 "yes" runs the real sandboxed cycle cleanly
        r_exec = handle_native_chat("yes", base_dir=self.home)
        self.assertEqual(r_exec["intent"], "self_improve_run_execute")
        self.assertFalse(r_exec["pending_proposal"])

        # "improve yourself" also creates a non-mutating proposal, and "no" cancels cleanly
        r_prop2 = handle_native_chat("improve yourself", base_dir=self.home)
        self.assertEqual(r_prop2["intent"], "self_improve_run_proposal")
        self.assertFalse(r_prop2["data"].get("mutated"))
        r_no = handle_native_chat("no", base_dir=self.home)
        self.assertEqual(r_no["intent"], "pending_confirm_cancelled")
        self.assertIsNone(get_pending_proposal(self.home))

    def test_02_self_improve_history_summarizes_real_entries_and_rollback(self) -> None:
        snap_id = "snap-u86-demo"
        (self.home / "improve" / "snapshots" / snap_id).mkdir(parents=True, exist_ok=True)
        append_journal(
            JournalEntry(
                id="imp-u86-1",
                timestamp="2026-12-28T18:00:00+00:00",
                kind="skill_patch",
                title="Faster file search index",
                why="Observed slow search",
                what_changed="Tuned index cache",
                decision="applied",
                reason="Measured faster",
                snapshot_id=snap_id,
            )
        )
        r = handle_native_chat("show self-improvement history", base_dir=self.home)
        self.assertEqual(r["intent"], "self_improve_status")
        self.assertFalse(r["data"].get("mutated"))
        self.assertIn("Faster file search index", r["reply"])
        self.assertIn("roll back self-improvement", r["reply"].lower())

    def _confirm_with_dialog_timeout(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        """Deliver an immediate timeout to the real approval verifier instead of waiting 90 s."""
        original_run = subprocess.run
        timeouts: list[float] = []

        def run(cmd: Any, *a: Any, **kw: Any) -> Any:
            if isinstance(cmd, (list, tuple)) and list(cmd[1:3]) == ["-m", "sios.ui.approval_dialog"]:
                timeout = kw.get("timeout")
                self.assertIsNotNone(timeout)
                timeouts.append(timeout)
                raise subprocess.TimeoutExpired(cmd, timeout)
            return original_run(cmd, *a, **kw)

        with mock.patch("sios.ui.approval_dialog.subprocess.run", side_effect=run):
            result = handle_native_chat(*args, **kwargs)
        return result

    def test_03_ants_privacy_proof_and_fail_closed_consent(self) -> None:
        for q in ("what did Ants send?", "verify Ants privacy", "check Ants privacy proof"):
            r = handle_native_chat(q, base_dir=self.home)
            self.assertEqual(r["intent"], "ants_privacy_proof", q)
            self.assertFalse(r["data"].get("mutated"), q)
            self.assertIn("off", r["reply"].lower(), q)
            self.assertIn("nothing has left your pc", r["reply"].lower(), q)
            self.assertIn("0 personal-data", r["reply"].lower(), q)

        # Turn 1 never mutates; defaults to least-privilege receive mode
        r1 = handle_native_chat("turn on Ants", base_dir=self.home)
        self.assertEqual(r1["intent"], "ants_enable_requires_approval")
        self.assertFalse(r1["data"].get("mutated"))
        self.assertEqual(r1["data"].get("target_level"), "receive")
        self.assertEqual(ants_settings.get_level(), "off")

        # Turn 2 denied via NativeConfirmBridge -> fails closed
        deny = _FakeConfirmBridge(False)
        r_deny = handle_native_chat("yes", base_dir=self.home, confirm_fn=deny.confirm)
        self.assertEqual(r_deny["intent"], "ants_mode_denied")
        self.assertFalse(r_deny["data"].get("mutated"))
        self.assertEqual(ants_settings.get_level(), "off")
        self.assertEqual(len(deny.prompts), 1)

        # Turn 1 full sharing + Turn 2 confirm_fn=None -> fails closed (no UI approval)
        r_full = handle_native_chat("enable full Ants sharing", base_dir=self.home)
        self.assertEqual(r_full["intent"], "ants_enable_requires_approval")
        self.assertEqual(r_full["data"].get("target_level"), "full")
        self.assertEqual(ants_settings.get_level(), "off")

        r_noui = self._confirm_with_dialog_timeout("yes", base_dir=self.home, confirm_fn=None)
        self.assertEqual(r_noui["intent"], "ants_mode_denied")
        self.assertFalse(r_noui["data"].get("mutated"))
        self.assertEqual(ants_settings.get_level(), "off")

        # Turn 1 + Turn 2 approved NativeConfirmBridge -> enables requested mode
        r_recv = handle_native_chat("receive fixes from Ants", base_dir=self.home)
        self.assertEqual(r_recv["data"].get("target_level"), "receive")
        allow = _FakeConfirmBridge(True)
        r_ok = handle_native_chat("yes", base_dir=self.home, confirm_fn=allow.confirm)
        self.assertEqual(r_ok["intent"], "ants_mode_enabled")
        self.assertTrue(r_ok["data"].get("mutated"))
        self.assertEqual(ants_settings.get_level(), "receive")
        self.assertEqual(len(allow.prompts), 1)

        # Privacy proof reflects updated Ants mode
        r_proof2 = handle_native_chat("what did Ants send?", base_dir=self.home)
        self.assertIn("receive only", r_proof2["reply"].lower())

        # Turn off Ants is immediate (1 step)
        r_off = handle_native_chat("turn off Ants", base_dir=self.home)
        self.assertEqual(r_off["intent"], "ants_disabled")
        self.assertTrue(r_off["data"].get("mutated"))
        self.assertEqual(ants_settings.get_level(), "off")

    def test_04_borrow_power_status_fail_closed_consent_and_disable(self) -> None:
        r_st = handle_native_chat("borrow power status", base_dir=self.home)
        self.assertEqual(r_st["intent"], "borrow_power_status")
        self.assertFalse(r_st["data"].get("mutated"))
        self.assertFalse(load_power_settings(base_dir=self.home / "power").borrow_enabled)

        r_can = handle_native_chat("can I borrow power?", base_dir=self.home)
        self.assertEqual(r_can["intent"], "borrow_power_status")
        self.assertFalse(r_can["data"].get("mutated"))

        # Turn 1 non-mutating proposal
        r1 = handle_native_chat("turn on borrow power", base_dir=self.home)
        self.assertEqual(r1["intent"], "borrow_power_enable_proposal")
        self.assertFalse(r1["data"].get("mutated"))
        self.assertTrue(r1["pending_proposal"])
        self.assertFalse(load_power_settings(base_dir=self.home / "power").borrow_enabled)

        # Denied -> fails closed
        deny = _FakeConfirmBridge(False)
        r_deny = handle_native_chat("yes", base_dir=self.home, confirm_fn=deny.confirm)
        self.assertEqual(r_deny["intent"], "borrow_power_denied")
        self.assertFalse(r_deny["data"].get("mutated"))
        self.assertFalse(load_power_settings(base_dir=self.home / "power").borrow_enabled)

        # No UI (confirm_fn=None) -> fails closed
        r2 = handle_native_chat("borrow power from the network", base_dir=self.home)
        self.assertEqual(r2["intent"], "borrow_power_enable_proposal")
        r_noui = self._confirm_with_dialog_timeout("yes", base_dir=self.home, confirm_fn=None)
        self.assertEqual(r_noui["intent"], "borrow_power_denied")
        self.assertFalse(load_power_settings(base_dir=self.home / "power").borrow_enabled)

        # Approved -> enables and syncs with Privacy Receipt inspection
        r3 = handle_native_chat("enable borrow power", base_dir=self.home)
        self.assertEqual(r3["intent"], "borrow_power_enable_proposal")
        allow = _FakeConfirmBridge(True)
        r_ok = handle_native_chat("yes", base_dir=self.home, confirm_fn=allow.confirm)
        self.assertEqual(r_ok["intent"], "borrow_power_enabled")
        self.assertTrue(r_ok["data"].get("mutated"))
        self.assertTrue(load_power_settings(base_dir=self.home / "power").borrow_enabled)
        self.assertTrue(_inspect_ants_status(self.home)["borrow_power_enabled"])

        # Immediate 1-step turn off
        r_off = handle_native_chat("stop borrowing power", base_dir=self.home)
        self.assertEqual(r_off["intent"], "borrow_power_disabled")
        self.assertTrue(r_off["data"].get("mutated"))
        self.assertFalse(load_power_settings(base_dir=self.home / "power").borrow_enabled)

    def test_05_router_precedence_no_hijack(self) -> None:
        r_prof = route_chat_message("what's my power profile?", base_dir=self.home)
        self.assertNotIn("borrow_power", r_prof.intent)

        r_pwr = route_chat_message("power off the pc", base_dir=self.home)
        self.assertEqual(r_pwr.intent, "everyday_control_shutdown_proposal")
        clear_pending_proposal(self.home)

        r_tmr = route_chat_message("pause the timer", base_dir=self.home)
        self.assertNotIn("self_improve", r_tmr.intent)

        r_res = route_chat_message("resume my last session", base_dir=self.home)
        self.assertNotIn("self_improve", r_res.intent)

        r_wifi = route_chat_message("turn off wi-fi", base_dir=self.home)
        self.assertEqual(r_wifi.intent, "everyday_control_wifi_off_proposal")
        clear_pending_proposal(self.home)

        r_rb = route_chat_message("roll back self-improvement", base_dir=self.home)
        self.assertEqual(r_rb.intent, "self_improve_rollback_preview")

        r_chain = route_chat_message("ants blockchain", base_dir=self.home)
        self.assertEqual(r_chain.intent, "hive_chain_status")

        r_cred = route_chat_message("borrow power credits", base_dir=self.home)
        self.assertEqual(r_cred.intent, "hive_chain_status")

    def test_06_settings_drawer_has_self_improve_ants_and_borrow_power(self) -> None:
        app_src = (Path(__file__).resolve().parents[1] / "src" / "sios" / "ui" / "app.py").read_text(encoding="utf-8")
        self.assertIn("def _append_ants_settings_section", app_src)
        self.assertIn("def _append_borrow_power_settings_section", app_src)
        self.assertIn("def _append_self_improve_settings_section", app_src)
        self.assertIn('label="Enable Borrow Power"', app_src)
        self.assertIn('label="Self-improvement:"', app_src)


if __name__ == "__main__":
    unittest.main()
