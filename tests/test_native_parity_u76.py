"""Upgrade 76 (ADR 0152) tests: native GTK4 desktop chat parity, natural yes/no
confirmations, single-use/expiry/ambiguity/high-risk guards, and single import flow."""

from __future__ import annotations

import json
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from sios.core.chat_router import route_chat_message
from sios.core.continuity_engine import get_resume_summary, record_activity_safe
from sios.core.pending_confirm import (
    ALLOWED_CHAT_CONFIRM_ACTIONS,
    PendingProposal,
    classify_confirmation_reply,
    clear_pending_proposal,
    consume_pending_proposal,
    execute_pending_proposal,
    get_pending_proposal,
    set_pending_proposal,
    strip_internal_ids,
)
from sios.ui.native_chat import handle_native_chat


class _FakeTurn:
    def __init__(self, reply: str, tools_used: list[str] | None = None) -> None:
        self.reply = reply
        self.tools_used = tools_used or []
        self.backend = "mock"


class _FakeAgent:
    def __init__(self, reply: str = "Hello from Alex's local assistant.", fail: Exception | None = None) -> None:
        self._reply = reply
        self._fail = fail
        self.seen: list[str] = []

    def handle(self, text: str) -> _FakeTurn:
        self.seen.append(text)
        if self._fail is not None:
            raise self._fail
        return _FakeTurn(self._reply)


class TestNaturalConfirmationsU76(unittest.TestCase):
    def setUp(self) -> None:
        self._td = TemporaryDirectory(prefix="sios-u76-")
        self.home = Path(self._td.name)
        clear_pending_proposal(self.home)

    def tearDown(self) -> None:
        clear_pending_proposal(self.home)
        self._td.cleanup()

    def test_classify_natural_phrases(self) -> None:
        for phrase in ("yes", "yeah", "go ahead", "do it", "sure", "Yes!", "go ahead."):
            self.assertEqual(classify_confirmation_reply(phrase), "yes", phrase)
        for phrase in ("no", "not now", "cancel", "nope", "No thanks!"):
            self.assertEqual(classify_confirmation_reply(phrase), "no", phrase)
        for phrase in ("maybe", "hmm", "not sure", "wait?", "idk"):
            self.assertEqual(classify_confirmation_reply(phrase), "ambiguous", phrase)
        for phrase in ("open vlc-setup.exe", "weekly privacy receipt", "what was I working on"):
            self.assertEqual(classify_confirmation_reply(phrase), "other", phrase)

    def test_strip_internal_ids(self) -> None:
        cleaned = strip_internal_ids("Prepared goal ag-1234abcd for item cnt-9988 and oc_7766.")
        self.assertNotIn("ag-1234abcd", cleaned)
        self.assertNotIn("cnt-9988", cleaned)
        self.assertNotIn("oc_7766", cleaned)

    def test_resume_natural_yes_and_single_use(self) -> None:
        sample = self.home / "ProjectAlpha.txt"
        sample.write_text("hello", encoding="utf-8")
        record_activity_safe("file", str(sample), intent="open_file", sios_home=self.home)

        r1 = route_chat_message("pick up where I left off", base_dir=self.home)
        self.assertTrue(r1.handled)
        self.assertEqual(r1.intent, "continuity_resume")
        self.assertNotRegex(r1.reply, r"\b(?:cnt|ct)-[a-z0-9_-]+\b")
        self.assertIn("yes", r1.reply.lower())
        self.assertIsNotNone(get_pending_proposal(self.home))

        with patch("sios.core.continuity_engine.execute_resume_item") as mock_exec:
            mock_exec.return_value = {"ok": True, "executed": True, "message": "Opened ProjectAlpha.txt."}
            r2 = route_chat_message("go ahead", base_dir=self.home)
            self.assertTrue(r2.handled)
            self.assertEqual(r2.intent, "continuity_resume_execute")
            self.assertTrue(mock_exec.called)
            self.assertIn("ProjectAlpha.txt", r2.reply)

            # Single-use: a second "yes" must NOT re-execute.
            mock_exec.reset_mock()
            r3 = route_chat_message("yes", base_dir=self.home)
            self.assertFalse(mock_exec.called)
            self.assertFalse(r3.handled)

    def test_natural_no_cancels_without_executing(self) -> None:
        sample = self.home / "notes.txt"
        sample.write_text("notes", encoding="utf-8")
        record_activity_safe("file", str(sample), intent="open_file", sios_home=self.home)

        r1 = route_chat_message("pick up where I left off", base_dir=self.home)
        self.assertTrue(r1.handled)
        with patch("sios.core.continuity_engine.execute_resume_item") as mock_exec:
            r2 = route_chat_message("not now", base_dir=self.home)
            self.assertTrue(r2.handled)
            self.assertEqual(r2.intent, "pending_confirm_cancelled")
            self.assertIn("Nothing was changed", r2.reply)
            self.assertFalse(mock_exec.called)
            self.assertIsNone(get_pending_proposal(self.home))

    def test_ambiguous_reply_asks_again_without_executing(self) -> None:
        sample = self.home / "draft.txt"
        sample.write_text("draft", encoding="utf-8")
        record_activity_safe("file", str(sample), intent="open_file", sios_home=self.home)

        route_chat_message("pick up where I left off", base_dir=self.home)
        with patch("sios.core.continuity_engine.execute_resume_item") as mock_exec:
            r_amb = route_chat_message("maybe", base_dir=self.home)
            self.assertTrue(r_amb.handled)
            self.assertEqual(r_amb.intent, "pending_confirm_clarify")
            self.assertFalse(mock_exec.called)
            # Proposal is still active for a follow-up clear "no"
            self.assertIsNotNone(get_pending_proposal(self.home))
            r_no = route_chat_message("cancel", base_dir=self.home)
            self.assertEqual(r_no.intent, "pending_confirm_cancelled")
            self.assertFalse(mock_exec.called)

    def test_unrelated_request_clears_pending_proposal(self) -> None:
        sample = self.home / "report.txt"
        sample.write_text("report", encoding="utf-8")
        record_activity_safe("file", str(sample), intent="open_file", sios_home=self.home)

        route_chat_message("pick up where I left off", base_dir=self.home)
        self.assertIsNotNone(get_pending_proposal(self.home))

        r_other = route_chat_message("weekly privacy receipt", base_dir=self.home)
        self.assertTrue(r_other.handled)
        self.assertEqual(r_other.intent, "weekly_privacy_receipt")
        self.assertIsNone(get_pending_proposal(self.home))

        with patch("sios.core.continuity_engine.execute_resume_item") as mock_exec:
            route_chat_message("yes", base_dir=self.home)
            self.assertFalse(mock_exec.called)

    def test_expired_proposal_refuses_yes(self) -> None:
        now = time.time()
        set_pending_proposal(
            self.home,
            action="continuity_resume",
            target_id="cnt-expired1",
            summary="resume old file",
            ttl_s=5.0,
            now=now - 30.0,
        )
        with patch("sios.core.continuity_engine.execute_resume_item") as mock_exec:
            r = route_chat_message("yes", base_dir=self.home)
            self.assertTrue(r.handled)
            self.assertEqual(r.intent, "pending_confirm_expired")
            self.assertIn("expired", r.reply.lower())
            self.assertFalse(mock_exec.called)

    def test_high_risk_actions_cannot_use_conversational_yes(self) -> None:
        for forbidden in ("delete_file", "wipe_memory", "install_disk", "firewall_change", "privileged_exec", "rollback_os"):
            self.assertNotIn(forbidden, ALLOWED_CHAT_CONFIRM_ACTIONS)
            with self.assertRaises(ValueError):
                set_pending_proposal(
                    self.home,
                    action=forbidden,
                    target_id="x",
                    summary="dangerous",
                )
        # Even a hand-constructed PendingProposal with a high-risk action is blocked at execution time
        fake = PendingProposal(
            action="delete_file",
            target_id="/etc/passwd",
            summary="delete",
            created_at=time.time(),
            expires_at=time.time() + 60.0,
        )
        res = execute_pending_proposal(fake, self.home)
        self.assertFalse(res["ok"])
        self.assertEqual(res["intent"], "pending_confirm_blocked")
        self.assertIn("approval dialog", res["reply"].lower())

        # NativeApprovalVerifier remains wired for privileged/high-risk approvals
        from sios.ui.approval_dialog import NativeApprovalVerifier

        self.assertTrue(callable(NativeApprovalVerifier))

    def test_app_goal_install_then_ready_open_handoff(self) -> None:
        r1 = route_chat_message("I want to edit a PDF", base_dir=self.home)
        self.assertTrue(r1.handled)
        self.assertEqual(r1.intent, "app_goal_concierge")
        self.assertNotRegex(r1.reply, r"\bag-[a-z0-9]+\b")
        prop = get_pending_proposal(self.home)
        self.assertIsNotNone(prop)
        self.assertEqual(prop.action, "app_goal_install")

        with patch("sios.core.app_goal_concierge.execute_app_goal") as mock_inst, patch(
            "sios.core.app_goal_concierge.open_ready_app_goal"
        ) as mock_open:
            mock_inst.return_value = {
                "ok": True,
                "executed": True,
                "ready_to_open": True,
                "app_name": "LibreOffice Draw",
                "message": "Prepared LibreOffice Draw.",
            }
            mock_open.return_value = {
                "ok": True,
                "executed": True,
                "message": "Opened LibreOffice Draw.",
            }
            r2 = route_chat_message("sure", base_dir=self.home)
            self.assertTrue(r2.handled)
            self.assertEqual(r2.intent, "app_goal_concierge_execute")
            self.assertIn("do you want to open", r2.reply.lower())
            self.assertTrue(mock_inst.called)

            prop2 = get_pending_proposal(self.home)
            self.assertIsNotNone(prop2)
            self.assertEqual(prop2.action, "app_goal_open")

            r3 = route_chat_message("yeah", base_dir=self.home)
            self.assertTrue(r3.handled)
            self.assertEqual(r3.intent, "app_goal_concierge_open")
            self.assertTrue(mock_open.called)
            self.assertIsNone(get_pending_proposal(self.home))


class TestNativeDesktopChatParityU76(unittest.TestCase):
    def setUp(self) -> None:
        self._td = TemporaryDirectory(prefix="sios-u76-native-")
        self.home = Path(self._td.name)
        clear_pending_proposal(self.home)

    def tearDown(self) -> None:
        clear_pending_proposal(self.home)
        self._td.cleanup()

    def test_native_chat_covers_all_core_capabilities_and_records_continuity(self) -> None:
        # 1. Mode switching (Manual / Hybrid / Talk)
        r_man = handle_native_chat("I wanna use the pc manually", base_dir=self.home)
        self.assertTrue(r_man["ok"])
        self.assertEqual(r_man["action"], "switch_manual")
        self.assertEqual(r_man["interface_mode"], "manual")

        r_hyb = handle_native_chat("hybrid mode", base_dir=self.home)
        self.assertTrue(r_hyb["ok"])
        self.assertEqual(r_hyb["action"], "switch_hybrid")
        self.assertEqual(r_hyb["interface_mode"], "hybrid")

        r_talk = handle_native_chat("back to breath", base_dir=self.home)
        self.assertTrue(r_talk["ok"])
        self.assertEqual(r_talk["action"], "switch_breath")
        self.assertEqual(r_talk["interface_mode"], "talk")

        # 2. Open Anything
        r_oa = handle_native_chat("open vlc-setup.exe", base_dir=self.home)
        self.assertTrue(r_oa["ok"])
        self.assertEqual(r_oa["handled_by"], "chat_router")

        # 3. Weekly Privacy Receipt
        r_pr = handle_native_chat("weekly privacy receipt", base_dir=self.home)
        self.assertTrue(r_pr["ok"])
        self.assertEqual(r_pr["intent"], "weekly_privacy_receipt")

        # 4. Offline Catch-Up
        r_cu = handle_native_chat("show my offline catch-up queue", base_dir=self.home)
        self.assertTrue(r_cu["ok"])
        self.assertEqual(r_cu["intent"], "offline_catchup_plan")

        # 5. Optional Old-OS Import
        r_mig = handle_native_chat("bring my windows files over", base_dir=self.home)
        self.assertTrue(r_mig["ok"])
        self.assertEqual(r_mig["intent"], "old_os_migration_status")

        # 6. Undo last change
        r_undo = handle_native_chat("undo my last change", base_dir=self.home)
        self.assertTrue(r_undo["ok"])
        self.assertEqual(r_undo["handled_by"], "chat_router")

        # 6b. Record a meaningful resumable action (status queries stay out of resume noise)
        r_note = handle_native_chat("take a note review ProjectAlpha milestones", base_dir=self.home)
        self.assertTrue(r_note["ok"])

        # 7. Automatic continuity recording populated from meaningful native chat!
        summary = get_resume_summary(limit=10, sios_home=self.home)
        self.assertGreater(len(summary.get("items") or []), 0)

        # 8. Resume where I left off
        r_res = handle_native_chat("pick up where I left off", base_dir=self.home)
        self.assertTrue(r_res["ok"])
        self.assertEqual(r_res["intent"], "continuity_resume")
        self.assertNotRegex(r_res["reply"], r"\b(?:cnt|ct)-[a-z0-9_-]+\b")

    def test_native_chat_agent_fallback_extracts_reply_and_translates_errors(self) -> None:
        fake_agent = _FakeAgent(reply="All set, Alex.")
        res = handle_native_chat("tell me a short friendly greeting about ProjectAlpha", base_dir=self.home, agent=fake_agent)
        self.assertTrue(res["ok"])
        self.assertEqual(res["reply"], "All set, Alex.")
        self.assertNotIn("AgentTurn(", res["reply"])

        broken_agent = _FakeAgent(fail=PermissionError("raw /secret/path denied"))
        err_res = handle_native_chat("tell me something unusual about ProjectAlpha", base_dir=self.home, agent=broken_agent)
        self.assertFalse(err_res["ok"])
        self.assertEqual(err_res["intent"], "friendly_error")
        self.assertNotIn("PermissionError", err_res["reply"])
        self.assertNotIn("Traceback", err_res["reply"])

    def test_single_user_facing_import_card_in_web_ui(self) -> None:
        html = Path("src/sios/ui/web/index.html").read_text(encoding="utf-8")
        self.assertIn('id="cc-import-card" hidden aria-hidden="true"', html)
        self.assertIn('id="cc-old-os-migration-card"', html)
        # Ensure the visible card uses the calm unified title
        mig_idx = html.index('id="cc-old-os-migration-card"')
        self.assertIn("Optional Old-OS Import", html[mig_idx : mig_idx + 220])


if __name__ == "__main__":
    unittest.main()
