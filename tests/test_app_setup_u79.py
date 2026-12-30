"""Upgrade 79 (ADR 0155): End-to-end app & game setup, GoalEngine desktop reconnection,
scoped confirmations, non-mutating resume, migration/catchup confirmations, and live privacy replies."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from sios.core.app_goal_concierge import _CATALOG, execute_app_goal, open_ready_app_goal, plan_app_goal
from sios.core.chat_router import route_chat_message
from sios.core.continuity_engine import execute_resume_item, record_activity_safe
from sios.core.offline_catchup_receipt import queue_offline_item
from sios.core.pending_confirm import (
    clear_pending_proposal,
    make_scoped_confirm,
    strip_internal_ids,
)
from sios.core.quick_notes import list_notes
from sios.goals.system import SimulatedGoalSystem, make_profile
from sios.opener.resolve import open_anything
from sios.ui.native_chat import resolve_native_goal_plan


class TestAppSetupU79(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="sios-u79-test-")
        self.home = Path(self._td.name)
        self.sios_home = self.home / ".sios"
        self.sios_home.mkdir(parents=True, exist_ok=True)
        self._old_env = {k: os.environ.get(k) for k in ("HOME", "SIOS_HOME", "SIOS_OPEN", "SIOS_GOAL_SIMULATE")}
        os.environ["HOME"] = str(self.home)
        os.environ["SIOS_HOME"] = str(self.sios_home)
        os.environ["SIOS_OPEN"] = "simulate"
        os.environ["SIOS_GOAL_SIMULATE"] = "1"
        clear_pending_proposal(self.sios_home)

    def tearDown(self) -> None:
        clear_pending_proposal(self.sios_home)
        for k, v in self._old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self._td.cleanup()

    def test_01_goal_id_and_real_router_vlc_and_cyberpunk(self) -> None:
        # VLC with automatic installs off: real router -> yes (install without launch) -> yes (open)
        with patch("sios.security.priv_helper.is_app_install_permission_granted", return_value=False):
            r1 = route_chat_message("install VLC", base_dir=self.sios_home)
        self.assertTrue(r1.handled)
        self.assertEqual(r1.intent, "app_goal_concierge")
        self.assertNotIn("goal-", r1.reply)

        r2 = route_chat_message("yes", base_dir=self.sios_home)
        self.assertTrue(r2.handled)
        self.assertEqual(r2.intent, "app_goal_concierge_execute")
        self.assertTrue(r2.data.get("ok"), r2.reply)
        self.assertNotIn("was not found", r2.reply.lower())

        r3 = route_chat_message("yes", base_dir=self.sios_home)
        self.assertTrue(r3.handled)
        self.assertEqual(r3.intent, "app_goal_concierge_open")
        self.assertTrue(r3.data.get("ok"), r3.reply)

        # Cyberpunk: real router -> yes (GoalEngine) -> yes (launch)
        c1 = route_chat_message("I wanna run Cyberpunk", base_dir=self.sios_home)
        self.assertTrue(c1.handled)
        c2 = route_chat_message("yes", base_dir=self.sios_home)
        self.assertTrue(c2.data.get("ok"), c2.reply)
        self.assertIn("Everything is ready", c2.reply)
        c3 = route_chat_message("yes", base_dir=self.sios_home)
        self.assertTrue(c3.data.get("ok"), c3.reply)

        # Manual goal-xxxx confirmation syntax + internal ID stripping
        p = plan_app_goal("Audacity", save=True, sios_home=self.sios_home)
        self.assertTrue(p["id"].startswith("goal-"))
        self.assertEqual(p["id"], p["goal_id"])
        self.assertNotIn("goal-", strip_internal_ids(f"Prepared app ({p['id']})"))
        m1 = route_chat_message(f"confirm install goal {p['id']}", base_dir=self.sios_home)
        self.assertTrue(m1.data.get("ok"), m1.reply)
        m2 = route_chat_message(f"confirm open goal {p['id']}", base_dir=self.sios_home)
        self.assertTrue(m2.data.get("ok"), m2.reply)

    def test_01b_explicit_install_uses_one_time_permission(self) -> None:
        from sios.core.pending_confirm import get_pending_proposal

        r1 = route_chat_message("install VLC", base_dir=self.sios_home)
        self.assertTrue(r1.handled)
        self.assertEqual(r1.intent, "app_goal_installed", r1.reply)
        self.assertTrue(r1.data.get("ok"), r1.reply)
        self.assertIn("undo", r1.reply.lower())
        self.assertNotIn("goal-", r1.reply)
        self.assertIsNone(get_pending_proposal(self.sios_home))

    def test_02_goal_engine_desktop_resolution_and_no_hijack(self) -> None:
        sim = SimulatedGoalSystem(make_profile("amd_gamer"), persist=False)
        plan = resolve_native_goal_plan("I wanna run Cyberpunk", app_name="Cyberpunk 2077", system=sim)
        self.assertIsNotNone(plan)
        assert plan is not None
        self.assertEqual(plan.intent.goal_id, "play_game")
        self.assertEqual(plan.intent.ready_title, "Everything is ready. You wanna play now?")
        self.assertGreater(len(plan.steps), 0)

        # Unrelated chat must NOT be hijacked by GoalEngine
        self.assertIsNone(resolve_native_goal_plan("how is my memory looking?", system=sim))
        self.assertIsNone(resolve_native_goal_plan("tell me a joke about cats", system=sim))

    def test_03_all_catalog_entries_end_to_end(self) -> None:
        for entry in _CATALOG:
            with self.subTest(catalog_key=entry["key"]):
                with tempfile.TemporaryDirectory(prefix="sios-u79-sub-") as sub_td:
                    sub_home = Path(sub_td)
                    sub_sios = sub_home / ".sios"
                    sub_sios.mkdir()
                    os.environ["HOME"] = str(sub_home)
                    os.environ["SIOS_HOME"] = str(sub_sios)
                    clear_pending_proposal(sub_sios)

                    name = entry["app_name"]
                    req = f"I wanna run {name}" if entry["category"] == "game" else f"install {name}"
                    # Keep the legacy confirmation path covered for users who revoked automatic installs.
                    with patch("sios.security.priv_helper.is_app_install_permission_granted", return_value=False):
                        r1 = route_chat_message(req, base_dir=sub_sios)
                    self.assertTrue(r1.handled, f"{entry['key']} not handled")
                    if entry["key"] == "libreoffice":
                        # Already installed -> ADR 0187 opens immediately with no popup
                        self.assertEqual(r1.intent, "app_goal_opened")
                        self.assertTrue(r1.data.get("act_first"))
                        continue
                    r2 = route_chat_message("yes", base_dir=sub_sios)
                    self.assertTrue(r2.handled)
                    if entry["key"] == "davinci_resolve":
                        self.assertFalse(r2.data.get("ok"))
                        self.assertIn("Blackmagic", r2.reply)
                        self.assertNotIn("Something unexpected got in the way", r2.reply)
                    else:
                        self.assertTrue(r2.data.get("ok"), f"{entry['key']} install failed: {r2.reply}")
                        r3 = route_chat_message("yes", base_dir=sub_sios)
                        self.assertEqual(r3.intent, "app_goal_concierge_open")
                        self.assertTrue(r3.data.get("ok"), f"{entry['key']} open failed: {r3.reply}")

        # Curated Flatpak allowlist must reject arbitrary unknown app IDs
        from sios.opener.system import SimulatedSystem

        ok_bad, why_bad = SimulatedSystem().flatpak_install("com.untrusted.ArbitraryApp")
        self.assertFalse(ok_bad)
        self.assertIn("allowlist", why_bad.lower())

    def test_04_prepare_does_not_launch_and_photoshop_reports_gimp(self) -> None:
        # Prepare VLC with launch=False
        prep = open_anything("vlc", launch=False)
        self.assertTrue(prep.ok)
        self.assertFalse(prep.details.get("launched"))

        # Photoshop installs GIMP, names GIMP honestly, and opens GIMP
        r1 = route_chat_message("install Adobe Photoshop", base_dir=self.sios_home)
        self.assertTrue(r1.handled)
        r2 = route_chat_message("yes", base_dir=self.sios_home)
        self.assertTrue(r2.data.get("ok"), r2.reply)
        self.assertIn("GIMP", r2.reply)
        self.assertEqual(r2.data.get("substitute_name"), "GIMP")
        self.assertNotIn("open Adobe Photoshop now", r2.reply)
        r3 = route_chat_message("yes", base_dir=self.sios_home)
        self.assertTrue(r3.data.get("ok"), r3.reply)
        self.assertIn("gimp", r3.reply.lower())

    def test_05_no_blanket_confirm_lambdas_and_scoped_confirm_fail_closed(self) -> None:
        repo_src = Path(__file__).resolve().parents[1] / "src" / "sios"
        checked_files = [
            repo_src / "core" / "app_goal_concierge.py",
            repo_src / "core" / "continuity_engine.py",
            repo_src / "goals" / "system.py",
            repo_src / "ui" / "app.py",
            repo_src / "helper" / "flow.py",
        ]
        for fpath in checked_files:
            content = fpath.read_text(encoding="utf-8")
            self.assertNotIn("confirm=lambda", content, f"Blanket confirm lambda left in {fpath}")

        # Scoped confirm fails closed without UI for every risky category
        scoped_no_ui = make_scoped_confirm("vlc", fallback_confirm=None, allow_safe_install=True)
        self.assertFalse(scoped_no_ui("setup.exe is a Windows program from a download. May I run it in a protected space?"))
        self.assertFalse(scoped_no_ui("pkg.deb is a software package from a download. May I install it?"))
        self.assertFalse(scoped_no_ui("script.sh is a program from a download. May I run it?"))
        self.assertFalse(scoped_no_ui("Install NVIDIA graphics driver (updates kernel graphics modules)"))
        self.assertFalse(scoped_no_ui("Enable 32-bit (i386) multiarch support"))
        self.assertFalse(scoped_no_ui("Enable contrib and non-free package repositories"))

        # Delegates to fallback_confirm when UI is present
        seen: list[str] = []
        scoped_ui = make_scoped_confirm("vlc", fallback_confirm=lambda p: (seen.append(p) or True), allow_safe_install=False)
        self.assertTrue(scoped_ui("Install NVIDIA graphics driver"))
        self.assertEqual(len(seen), 1)

    def test_06_resume_never_replays_mutations_and_is_honest(self) -> None:
        r_note = route_chat_message("take a note buy milk", base_dir=self.sios_home, record_continuity=True)
        self.assertTrue(r_note.handled)
        self.assertEqual(len(list_notes(sios_home=self.sios_home)["notes"]), 1)

        r_res = route_chat_message("pick up where I left off", base_dir=self.sios_home)
        self.assertTrue(r_res.handled)
        self.assertIn("Note: buy milk", r_res.reply)

        r_yes = route_chat_message("yes", base_dir=self.sios_home)
        self.assertTrue(r_yes.handled)
        self.assertTrue(r_yes.data.get("ok"), r_yes.reply)
        self.assertIn("buy milk", r_yes.reply.lower())
        # Note count MUST still be 1 (never duplicated!)
        self.assertEqual(len(list_notes(sios_home=self.sios_home)["notes"]), 1)

        # Unresumable item must fail honestly instead of claiming "Picked up ... where you left off."
        rec = record_activity_safe("intent", "some completely unknown unroutable gibberish xyz", intent="chat", sios_home=self.sios_home)
        item_id = str((rec.get("item") or {}).get("id") or "")
        bad_res = execute_resume_item(item_id, confirm=True, sios_home=self.sios_home)
        self.assertFalse(bad_res["ok"])
        self.assertFalse(bad_res["executed"])
        self.assertNotIn("Picked up", bad_res["message"])

    def test_07_offline_catchup_and_old_os_migration_confirmations(self) -> None:
        # Offline catch-up: queue item -> ask plan -> yes
        queue_offline_item("note_sync", "Sync project notes", action_hint="sync notes", sios_home=self.sios_home)
        oc1 = route_chat_message("offline catch-up plan", base_dir=self.sios_home)
        self.assertTrue(oc1.handled)
        self.assertIn("Sync project notes", oc1.reply)
        oc2 = route_chat_message("yes", base_dir=self.sios_home)
        self.assertTrue(oc2.handled)
        self.assertEqual(oc2.intent, "offline_catchup_execute")
        self.assertTrue(oc2.data.get("ok"), oc2.reply)

        # Old-OS migration: temp old OS root with safe doc + excluded .env secret
        old_root = self.home / "old_win_drive"
        docs = old_root / "Users" / "Alex" / "Documents"
        docs.mkdir(parents=True)
        (docs / "ProjectAlpha.txt").write_text("hello safe file", encoding="utf-8")
        (docs / ".env").write_text("SECRET_KEY=do_not_copy", encoding="utf-8")

        from sios.core.old_os_migration import get_migration_status as real_get_status

        def _fake_status(*, sios_home=None, extra_roots=None):
            return real_get_status(sios_home=sios_home, extra_roots=[old_root])

        with patch("sios.core.old_os_migration.get_migration_status", side_effect=_fake_status):
            m1 = route_chat_message("bring my windows files over", base_dir=self.sios_home)
            self.assertTrue(m1.handled)
            self.assertIn("yes or no", m1.reply.lower())

        m2 = route_chat_message("yes", base_dir=self.sios_home)
        self.assertTrue(m2.handled)
        self.assertEqual(m2.intent, "old_os_migration_execute")
        self.assertTrue(m2.data.get("ok"), m2.reply)
        self.assertTrue(m2.data.get("executed"))

    def test_08_privacy_replies_reflect_live_state(self) -> None:
        # Clean state first
        pr_ok = route_chat_message("privacy receipt", base_dir=self.sios_home)
        self.assertTrue(pr_ok.handled)
        self.assertIn("Ants network turned off", pr_ok.reply)

        # Simulated degraded trust proof for "is my system safe"
        bad_proof = {
            "ok": True,
            "overall_status": "attention",
            "checks": [
                {"id": "core", "title": "Protected Core Integrity", "status": "warn", "detail": "1 file modified"},
            ],
            "plain_summary": "0/1 trust checks passed; review: Protected Core Integrity",
            "lockdown_active": False,
        }
        with patch("sios.core.trust_center.build_trust_proof", return_value=bad_proof):
            safe_bad = route_chat_message("is my system safe?", base_dir=self.sios_home)
            self.assertTrue(safe_bad.handled)
            self.assertNotIn("Yes — your system looks safe", safe_bad.reply)
            self.assertIn("Protected Core Integrity", safe_bad.reply)

        # Simulated Ants enabled + failed guarantee in weekly privacy receipt
        bad_weekly = {
            "ok": True,
            "period_days": 7,
            "ants_p2p": {"status": "enabled", "enabled": True},
            "local_inventory": {"offline_catchup_queued": 1},
            "guarantees": {
                "zero_cloud_telemetry": True,
                "local_state_chmod_600": False,
                "secret_paths_never_indexed": True,
                "manual_approval_required_for_network_catchup": True,
            },
            "digest_sha256": "deadbeef",
        }
        with patch("sios.core.offline_catchup_receipt.build_weekly_privacy_receipt", return_value=bad_weekly), patch(
            "sios.core.offline_catchup_receipt.verify_privacy_receipt", return_value={"ok": True, "valid": False}
        ):
            wk_bad = route_chat_message("weekly privacy receipt", base_dir=self.sios_home)
            self.assertTrue(wk_bad.handled)
            self.assertNotIn("Nothing was sent off this PC", wk_bad.reply)
            self.assertIn("needs a quick look", wk_bad.reply)


if __name__ == "__main__":
    unittest.main()
