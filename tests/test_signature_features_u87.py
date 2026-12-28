"""Upgrade 87 (ADR 0163) — Unified Continuity, Offline Catch-Up & Weekly Privacy Receipt tests."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from sios.core.chat_router import route_chat_message
from sios.ui.native_chat import NativeConfirmBridge, handle_native_chat
from sios.core.continuity_engine import execute_resume_item, record_activity
from sios.core.offline_catchup_receipt import (
    build_weekly_privacy_receipt,
    get_catchup_plan,
    queue_offline_item,
    verify_privacy_receipt,
)
from sios.core.pending_confirm import clear_pending_proposal, get_pending_proposal
from sios.core.privacy_receipt import generate_privacy_receipt
from sios.core.session_continuity import capture_moment
from sios.power.config import load_power_settings, save_power_settings


class _FakeConfirmBridge:
    def __init__(self, decision: bool) -> None:
        self.decision = decision
        self.prompts: list[str] = []

    def confirm(self, prompt: str) -> bool:
        self.prompts.append(prompt)
        return self.decision


class TestSignatureFeaturesU87(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sios-u87-")
        self.root = Path(self._tmp.name)
        self.home = self.root / "sios_home"
        self.user_home = self.root / "user_home"
        self.home.mkdir(parents=True, exist_ok=True)
        self.user_home.mkdir(parents=True, exist_ok=True)
        self._prev_sios_home = os.environ.get("SIOS_HOME")
        self._prev_home = os.environ.get("HOME")
        os.environ["SIOS_HOME"] = str(self.home)
        os.environ["HOME"] = str(self.user_home)

    def tearDown(self) -> None:
        clear_pending_proposal(self.home)
        if self._prev_sios_home is None:
            os.environ.pop("SIOS_HOME", None)
        else:
            os.environ["SIOS_HOME"] = self._prev_sios_home
        if self._prev_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = self._prev_home
        self._tmp.cleanup()

    def test_01_continuity_capture_preview_and_natural_yes_restore(self) -> None:
        # Natural capture phrases
        r_save = route_chat_message("save where I am as ProjectAlpha", base_dir=self.home)
        self.assertTrue(r_save.handled)
        self.assertEqual(r_save.intent, "session_continuity_capture")
        self.assertTrue(r_save.data.get("mutated"))

        r_spot = route_chat_message("remember this spot", base_dir=self.home)
        self.assertTrue(r_spot.handled)
        self.assertEqual(r_spot.intent, "session_continuity_capture")

        # Turn 1 resume must be strictly non-mutating and hide internal IDs
        for phrase in ("pick up where I left off", "what was I working on?", "resume my last session"):
            r1 = route_chat_message(phrase, base_dir=self.home)
            self.assertTrue(r1.handled, phrase)
            self.assertEqual(r1.intent, "session_continuity_resume", phrase)
            self.assertTrue(r1.data.get("read_only"), phrase)
            self.assertFalse(r1.data.get("mutated"), phrase)
            self.assertNotRegex(r1.reply, r"\b(?:mom_|cnt-|ct-|snap-)[a-z0-9_-]+\b")
            self.assertIn("yes or no", r1.reply.lower())
            prop = get_pending_proposal(self.home)
            self.assertIsNotNone(prop)
            assert prop is not None
            self.assertEqual(prop.action, "session_continuity_restore")

        # Turn 2 natural "yes" restores cleanly (no apps -> no native dialog needed)
        r_yes = handle_native_chat("yes", base_dir=self.home)
        self.assertEqual(r_yes["intent"], "session_continuity_restore")
        self.assertTrue(r_yes["data"].get("mutated"))

    def test_02_continuity_apps_require_fail_closed_native_approval_and_secret_block(self) -> None:
        capture_moment(label="Alex coding", apps=["firefox"], sios_home=self.home)

        r1 = route_chat_message("pick up where I left off", base_dir=self.home)
        self.assertEqual(r1.intent, "session_continuity_resume")
        self.assertTrue(r1.data.get("read_only"))

        # Denied native approval -> fail-closed
        deny = _FakeConfirmBridge(False)
        r_no = handle_native_chat("yes", base_dir=self.home, confirm_fn=deny.confirm)
        self.assertEqual(r_no["intent"], "session_continuity_restore")
        self.assertFalse(r_no["data"].get("mutated"))
        self.assertTrue(r_no["data"].get("blocked"))
        self.assertEqual(len(deny.prompts), 1)

        # Approved native approval -> restores
        route_chat_message("pick up where I left off", base_dir=self.home)
        allow = _FakeConfirmBridge(True)
        r_ok = handle_native_chat("yes", base_dir=self.home, confirm_fn=allow.confirm)
        self.assertEqual(r_ok["intent"], "session_continuity_restore")
        self.assertTrue(r_ok["data"].get("mutated"))
        self.assertEqual(len(allow.prompts), 1)

        # Workspace resume via continuity_engine.execute_resume_item passes confirm_token properly
        cap = capture_moment(label="London notes", apps=[], sios_home=self.home)
        mid = cap["moment"]["id"]
        rec = record_activity(
            "workspace",
            "London notes",
            metadata={"moment_id": mid},
            sios_home=self.home,
        )
        ws_res = execute_resume_item(rec["item"]["id"], confirm=True, sios_home=self.home)
        self.assertTrue(ws_res.get("ok"), ws_res)
        self.assertTrue(ws_res.get("executed"), ws_res)

        # Secret path blocked fail-closed
        rec_sec = record_activity("file", "Open report", target="/tmp/safe_report.txt", sios_home=self.home)
        # Tamper target directly to test defense-in-depth at execute time
        from sios.core import continuity_engine as ce

        st = ce._load_state(self.home)
        for it in st.get("items", []):
            if it["id"] == rec_sec["item"]["id"]:
                it["target"] = str(self.user_home / ".ssh" / "id_rsa")
        ce._save_state(st, self.home)
        sec_res = execute_resume_item(rec_sec["item"]["id"], confirm=True, sios_home=self.home)
        self.assertFalse(sec_res.get("ok"))
        self.assertEqual(sec_res.get("error"), "secret_path_blocked")

    def test_03_offline_catchup_summary_approval_and_clear_flow(self) -> None:
        # Empty queue honesty
        for phrase in ("I'm back online", "catch up", "what's queued for when I'm online?"):
            r_empty = route_chat_message(phrase, base_dir=self.home)
            self.assertTrue(r_empty.handled, phrase)
            self.assertEqual(r_empty.intent, "offline_catchup_plan", phrase)
            self.assertTrue(r_empty.data.get("read_only"))
            self.assertFalse(r_empty.data.get("mutated"))
            self.assertIn("no offline catch-up items", r_empty.reply.lower())

        # Queue an item requiring native approval (network/mutating kind)
        queue_offline_item("app_install", "Install Tokyo Notes", sios_home=self.home)
        queue_offline_item("update_check", "Check weekly updates", sios_home=self.home)

        r_back = route_chat_message("I'm back online", base_dir=self.home)
        self.assertEqual(r_back.intent, "offline_catchup_plan")
        self.assertTrue(r_back.data.get("read_only"))
        self.assertFalse(r_back.data.get("mutated"))
        self.assertIn("2 items", r_back.reply)
        self.assertIn("yes or no", r_back.reply.lower())
        self.assertNotRegex(r_back.reply, r"\b(?:oc_|cu-)[a-z0-9_-]+\b")

        # Denied native approval keeps queue intact
        deny = _FakeConfirmBridge(False)
        r_deny = handle_native_chat("yes", base_dir=self.home, confirm_fn=deny.confirm)
        self.assertEqual(r_deny["intent"], "offline_catchup_execute")
        self.assertTrue(r_deny["data"].get("blocked"))
        self.assertFalse(r_deny["data"].get("mutated"))
        self.assertEqual(len(get_catchup_plan(sios_home=self.home).get("items") or []), 2)

        # Clear offline queue two-step flow: turn 1 preview -> "no" keeps -> preview -> "yes" clears
        r_clr1 = route_chat_message("clear offline queue", base_dir=self.home)
        self.assertEqual(r_clr1.intent, "offline_catchup_clear_preview")
        self.assertTrue(r_clr1.data.get("read_only"))
        self.assertFalse(r_clr1.data.get("mutated"))

        r_clr_no = handle_native_chat("no", base_dir=self.home)
        self.assertEqual(r_clr_no["intent"], "pending_confirm_cancelled")
        self.assertEqual(len(get_catchup_plan(sios_home=self.home).get("items") or []), 2)

        route_chat_message("drop queued offline items", base_dir=self.home)
        r_clr_yes = handle_native_chat("yes", base_dir=self.home)
        self.assertEqual(r_clr_yes["intent"], "offline_catchup_clear")
        self.assertTrue(r_clr_yes["data"].get("mutated"))
        self.assertEqual(len(get_catchup_plan(sios_home=self.home).get("items") or []), 0)

    def test_04_weekly_privacy_receipt_consistency_and_markdown_export(self) -> None:
        # Both modules agree when defaults are off
        w1 = build_weekly_privacy_receipt(days=7, sios_home=self.home)
        p1 = generate_privacy_receipt(base_dir=self.home, home_dir=self.user_home)
        self.assertTrue(verify_privacy_receipt(w1)["valid"])
        self.assertEqual(w1["ants_p2p"]["enabled"], p1["ants_p2p"]["enabled"])
        self.assertEqual(w1["ants_p2p"]["borrow_power_enabled"], p1["ants_p2p"]["borrow_power_enabled"])
        self.assertEqual(w1["ants_p2p"]["outbound_packets"], p1["ants_p2p"]["outbound_packets"])
        self.assertEqual(w1["ants_p2p"]["outbound_bytes"], p1["ants_p2p"]["outbound_bytes"])

        # Enable Borrow Power -> both modules reflect it consistently
        pst = load_power_settings(base_dir=self.home / "power")
        pst.borrow_enabled = True
        save_power_settings(pst, base_dir=self.home / "power")
        w2 = build_weekly_privacy_receipt(days=7, sios_home=self.home)
        p2 = generate_privacy_receipt(base_dir=self.home, home_dir=self.user_home)
        self.assertTrue(w2["ants_p2p"]["borrow_power_enabled"])
        self.assertTrue(p2["ants_p2p"]["borrow_power_enabled"])

        # Plain-English replies omit raw 64-hex hash dumps unless requested
        r_wk = route_chat_message("weekly privacy receipt", base_dir=self.home)
        self.assertEqual(r_wk.intent, "weekly_privacy_receipt")
        self.assertNotRegex(r_wk.reply, r"[0-9a-f]{64}")
        self.assertIn("Borrow Power is on", r_wk.reply)

        r_sh = route_chat_message("show my privacy receipt", base_dir=self.home)
        self.assertEqual(r_sh.intent, "privacy_receipt")
        self.assertNotRegex(r_sh.reply, r"[0-9a-f]{64}")
        self.assertIn("Borrow Power is on", r_sh.reply)

        # Explicit hash request includes digest
        r_hash = route_chat_message("weekly privacy receipt hash", base_dir=self.home)
        self.assertRegex(r_hash.reply, r"[0-9a-f]{64}")

        # Export Markdown receipt to isolated temp HOME/Documents
        r_exp = route_chat_message("export my weekly privacy receipt", base_dir=self.home)
        self.assertTrue(r_exp.handled)
        self.assertEqual(r_exp.intent, "privacy_receipt_export")
        self.assertTrue(r_exp.data.get("ok"))
        self.assertTrue(r_exp.data.get("mutated"))
        exported = Path(r_exp.data["exported_path"])
        self.assertTrue(exported.is_file())
        self.assertEqual(exported.parent, self.user_home / "Documents")
        self.assertRegex(exported.name, r"^SiOS-Privacy-Receipt-\d{4}-\d{2}-\d{2}\.md$")
        content = exported.read_text(encoding="utf-8")
        self.assertIn("# SiOS Weekly Privacy Receipt", content)
        self.assertIn("Outbound packets / bytes", content)
        self.assertIn(str(exported), r_exp.reply)

    def test_05_non_hijack_and_routing_safety(self) -> None:
        r_tmr = route_chat_message("pause the timer", base_dir=self.home)
        self.assertNotIn("continuity", r_tmr.intent)
        self.assertNotIn("offline_catchup", r_tmr.intent)

        r_wifi = route_chat_message("turn off wi-fi", base_dir=self.home)
        self.assertEqual(r_wifi.intent, "everyday_control_wifi_off_proposal")
        clear_pending_proposal(self.home)

        r_ants = route_chat_message("what did Ants send?", base_dir=self.home)
        self.assertNotEqual(r_ants.intent, "privacy_receipt")
        self.assertNotEqual(r_ants.intent, "weekly_privacy_receipt")

        r_pwr = route_chat_message("power off the pc", base_dir=self.home)
        self.assertEqual(r_pwr.intent, "everyday_control_shutdown_proposal")
        clear_pending_proposal(self.home)

        r_si = route_chat_message("run a self-improvement check", base_dir=self.home)
        self.assertIn("self_improve", r_si.intent)
        clear_pending_proposal(self.home)

        r_open = route_chat_message("open my report", base_dir=self.home)
        self.assertNotIn("continuity", r_open.intent)
        self.assertNotIn("offline_catchup", r_open.intent)
        self.assertNotIn("privacy_receipt", r_open.intent)

    def test_06_gtk4_ui_wiring_home_cues_and_settings_privacy_row(self) -> None:
        app_path = Path(__file__).resolve().parents[1] / "src" / "sios" / "ui" / "app.py"
        app_src = app_path.read_text(encoding="utf-8")
        self.assertIn("def _get_home_continuity_cue", app_src)
        self.assertIn("def _build_home_cue_row", app_src)
        self.assertIn("def _refresh_home_cues", app_src)
        self.assertIn("def _append_privacy_receipt_settings_section", app_src)
        self.assertIn('label="Pick up where you left off"', app_src)
        self.assertIn('label="Weekly privacy receipt:"', app_src)
        self.assertIn('label="View receipt"', app_src)
        self.assertIn('label="Save copy"', app_src)

        # Verify cue helpers return None/0 when empty and populate when saved/queued
        from sios.ui.app import _BreathAppMixin

        dummy = object.__new__(_BreathAppMixin)
        dummy._continuity_pill_dismissed = False
        dummy._offline_cue_dismissed = False
        self.assertIsNone(_BreathAppMixin._get_home_continuity_cue(dummy))
        self.assertEqual(_BreathAppMixin._get_home_offline_catchup_count(dummy), 0)

        capture_moment(label="ProjectAlpha", sios_home=self.home)
        cue = _BreathAppMixin._get_home_continuity_cue(dummy)
        self.assertIsNotNone(cue)
        assert cue is not None
        self.assertEqual(cue["label"], "ProjectAlpha")

        queue_offline_item("backup_sync", "Sync docs", sios_home=self.home)
        self.assertEqual(_BreathAppMixin._get_home_offline_catchup_count(dummy), 1)


if __name__ == "__main__":
    unittest.main()
