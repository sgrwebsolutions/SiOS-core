"""Upgrade 75 (ADR 0151): End-to-end runtime cohesion tests for recent features."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from sios.core.app_goal_concierge import execute_app_goal, open_ready_app_goal, plan_app_goal
from sios.core.boot_safety_sentinel import get_improvement_ledger, verify_improvement_ledger
from sios.core.chat_router import route_chat_message
from sios.core.continuity_engine import (
    execute_resume_item,
    get_resume_summary,
    record_activity,
)
from sios.core.human_orchestrator import run_orchestrated_request
from sios.core.model_lifecycle_transfer import (
    execute_model_swap,
    recommend_local_model,
)
from sios.core.offline_catchup_receipt import (
    build_weekly_privacy_receipt,
    execute_catchup_item,
    get_catchup_plan,
    sync_connectivity_state,
)
from sios.core.old_os_migration import plan_optional_import
from sios.ui.web_shell import BreathShellServer


def _http_json(
    url: str,
    *,
    method: str = "GET",
    payload: dict | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict]:
    hdrs = {"Accept": "application/json"}
    if headers:
        hdrs.update(headers)
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(body)
        except json.JSONDecodeError:
            parsed = {"raw": body}
        return exc.code, parsed


class TestRuntimeCohesionU75(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sios-u75-")
        self.home = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    # 1. Continuity fills itself in automatically (and never breaks callers, respects opt-out)
    def test_01_continuity_auto_records_from_chat_and_orchestrator(self) -> None:
        res_ro = route_chat_message("show my hardware pre-flight check", base_dir=self.home, record_continuity=True)
        self.assertTrue(res_ro.handled)
        res = route_chat_message("take a note check ProjectAlpha hardware", base_dir=self.home, record_continuity=True)
        self.assertTrue(res.handled)
        summary = get_resume_summary(limit=10, sios_home=self.home)
        self.assertGreaterEqual(len(summary["items"]), 1)
        self.assertTrue(any("projectalpha" in it["title"].lower() for it in summary["items"]))

        orch = run_orchestrated_request("check my pc health", execute_readonly=True, sios_home=self.home)
        self.assertTrue(orch["ok"])
        summary2 = get_resume_summary(limit=10, sios_home=self.home)
        self.assertGreaterEqual(len(summary2["items"]), 2)

    def test_01b_continuity_hook_failure_does_not_break_caller(self) -> None:
        with patch("sios.core.continuity_engine.record_activity", side_effect=RuntimeError("disk full")):
            res = route_chat_message("show my hardware pre-flight check", base_dir=self.home)
        self.assertTrue(res.handled)

    def test_01c_continuity_respects_privacy_opt_out(self) -> None:
        (self.home / "config.json").write_text(json.dumps({"continuity_enabled": False}), encoding="utf-8")
        rec = record_activity("file", "ProjectAlpha Notes", target="/tmp/projectalpha.txt", sios_home=self.home)
        self.assertTrue(rec["ok"])
        self.assertFalse(rec["recorded"])
        self.assertEqual(rec["reason"], "privacy_opt_out")

    # 2. Resume actually resumes (unconfirmed executes nothing, confirmed runs pipeline)
    def test_02_resume_requires_confirm_and_executes_when_confirmed(self) -> None:
        doc = self.home / "ProjectAlpha.txt"
        doc.write_text("hello", encoding="utf-8")
        rec = record_activity("file", "ProjectAlpha.txt", target=str(doc), sios_home=self.home)
        item_id = rec["item"]["id"]

        called: list[str] = []

        def fake_open(target: str, confirm=None):
            called.append(target)
            return SimpleNamespace(ok=True, reply=f"Opened {target}", strategy="installed")

        unconf = execute_resume_item(item_id, confirm=False, sios_home=self.home, open_fn=fake_open)
        self.assertFalse(unconf["executed"])
        self.assertTrue(unconf["requires_confirm"])
        self.assertEqual(called, [])

        conf = execute_resume_item(item_id, confirm=True, sios_home=self.home, open_fn=fake_open)
        self.assertTrue(conf["ok"])
        self.assertTrue(conf["executed"])
        self.assertEqual(called, [str(doc)])

        # Chat confirmed resume path
        with patch("sios.opener.resolve.open_anything", side_effect=fake_open):
            chat_res = route_chat_message(f"confirm resume {item_id}", base_dir=self.home)
        self.assertTrue(chat_res.handled)
        self.assertEqual(chat_res.intent, "continuity_resume_execute")
        self.assertTrue(chat_res.data["executed"])

    # 3. App goals actually install and open (with heavy warning & human_errors on failure)
    def test_03_app_goal_install_and_open_handoff(self) -> None:
        plan = plan_app_goal("I want to watch a video with VLC", save=True, tier_override="standard", free_gb_override=40.0, sios_home=self.home)
        self.assertTrue(plan["ok"])
        gid = plan["id"]

        calls: list[str] = []

        def fake_open_ok(target: str, confirm=None):
            calls.append(target)
            return SimpleNamespace(ok=True, reply=f"Prepared {target}", strategy="native_package")

        # Unconfirmed executes nothing
        no_conf = execute_app_goal(gid, confirm=False, sios_home=self.home, open_fn=fake_open_ok)
        self.assertFalse(no_conf["executed"])
        self.assertTrue(no_conf["requires_confirm"])
        self.assertEqual(calls, [])

        # Failure reports through human_errors and does NOT mark ready
        def fake_open_fail(target: str, confirm=None):
            return SimpleNamespace(ok=False, reply="package mirror unreachable", strategy="native_package")

        failed = execute_app_goal(gid, confirm=True, sios_home=self.home, open_fn=fake_open_fail)
        self.assertFalse(failed["ok"])
        self.assertFalse(failed["executed"])
        self.assertEqual(failed["status"], "planned")
        self.assertIn("friendly_error", failed)

        # Confirmed success marks ready and gives exact handoff prompt
        ok_res = execute_app_goal(gid, confirm=True, sios_home=self.home, open_fn=fake_open_ok)
        self.assertTrue(ok_res["ok"])
        self.assertTrue(ok_res["ready_to_open"])
        self.assertEqual(ok_res["status"], "ready")
        self.assertIn("Everything is ready", ok_res["handoff_prompt"])

        # Confirmed open opens the ready app
        open_res = open_ready_app_goal(gid, confirm=True, sios_home=self.home, open_fn=fake_open_ok)
        self.assertTrue(open_res["ok"])
        self.assertTrue(open_res["executed"])
        self.assertGreaterEqual(len(calls), 2)

    def test_03b_heavy_app_goal_warns_first(self) -> None:
        plan = plan_app_goal("I want to play Cyberpunk", save=True, tier_override="weak", free_gb_override=120.0, sios_home=self.home)
        self.assertTrue(plan["ok"])
        self.assertEqual(plan["hardware_fit"], "heavy_for_this_pc")
        warn = execute_app_goal(plan["id"], confirm=True, acknowledge_heavy=False, sios_home=self.home)
        self.assertFalse(warn["executed"])
        self.assertTrue(warn["heavy_warning"])

    # 4. Web API confirmed execution for Migration, Continuity, App Goals, Catch-Up, Model Swap
    def test_04_web_api_requires_confirmation_and_executes_when_approved(self) -> None:
        old_drive = self.home / "old_pc"
        (old_drive / "Documents").mkdir(parents=True)
        (old_drive / "Documents" / "report.txt").write_text("ProjectAlpha report", encoding="utf-8")
        dest_dir = self.home / "imported"

        mig_plan = plan_optional_import(str(old_drive), dest_root=str(dest_dir), save=True, sios_home=self.home)
        self.assertTrue(mig_plan["ok"])
        plan_id = mig_plan["plan_id"]

        server = BreathShellServer(host="127.0.0.1", port=0, base_dir=self.home, user_root=self.home, approval_verifier=SimpleNamespace(verify=lambda **kw: SimpleNamespace(approved=True, backend="test", reason="ok")))
        host, port = server.start()
        base_url = f"http://{host}:{port}"
        try:
            origin = {"Origin": base_url, "X-SiOS-Token": server.session_token}

            # Unconfirmed migration execute returns 403 and copies nothing
            st_no, body_no = _http_json(
                f"{base_url}/api/migration/execute",
                method="POST",
                payload={"plan_id": plan_id},
                headers=origin,
            )
            self.assertEqual(st_no, 403)
            self.assertFalse(body_no.get("executed"))
            self.assertFalse((dest_dir / "Documents" / "report.txt").exists())

            # Issue & approve single-use confirmation token via real WebConfirmationStore endpoints
            st_ch, ch = _http_json(
                f"{base_url}/api/confirm/challenge",
                method="POST",
                payload={
                    "action": "old_os_migration_import",
                    "target": plan_id,
                    "summary": "Import safe files from old drive",
                },
                headers=origin,
            )
            self.assertEqual(st_ch, 200)
            st_ap, ap = _http_json(
                f"{base_url}/api/confirm/approve",
                method="POST",
                payload={"challenge_id": ch["challenge_id"]},
                headers={**origin, "X-SiOS-Confirm": "1"},
            )
            self.assertEqual(st_ap, 200)
            token = ap["approval_token"]

            st_ex, body_ex = _http_json(
                f"{base_url}/api/migration/execute",
                method="POST",
                payload={"plan_id": plan_id, "confirm_token": token},
                headers=origin,
            )
            self.assertEqual(st_ex, 200)
            self.assertTrue(body_ex["ok"])
            self.assertEqual(body_ex["copied_count"], 1)
            self.assertTrue(Path(body_ex["copied_files"][0]).is_file())
            # Unified receipt also recorded for older importer API
            self.assertTrue((self.home / "old_os_import_receipts.json").is_file())

            # Unconfirmed resume, app install, catchup, model swap all return 403
            for ep, pl in (
                ("/api/continuity/resume", {"item_id": "ct-missing"}),
                ("/api/apps/goals/install", {"goal_id": "ag-missing"}),
                ("/api/apps/goals/open", {"goal_id": "ag-missing"}),
                ("/api/catchup/execute", {"item_id": "cu-missing"}),
                ("/api/model/swap-execute", {"target_model": "qwen2.5:3b"}),
            ):
                st, b = _http_json(f"{base_url}{ep}", method="POST", payload=pl, headers=origin)
                self.assertEqual(st, 403, f"Expected 403 for unconfirmed {ep}, got {st}: {b}")
                self.assertFalse(b.get("executed"))
        finally:
            server.stop()

    # 5. Self-improvement ledger records real cycles & Boot-Safety Sentinel blocks unsafe apply
    def test_05_improvement_loop_sentinel_gate_and_ledger(self) -> None:
        from sios.self_improve.loop import SelfImprovementLoop
        from sios.self_improve.measure import evaluate_trials
        from sios.self_improve.propose import ImprovementCandidate
        from sios.self_improve.sandbox_test import IsolationResult

        old_home = os.environ.get("SIOS_HOME")
        os.environ["SIOS_HOME"] = str(self.home)
        try:
            loop = SelfImprovementLoop(root=self.home, home=self.home)
            cand = ImprovementCandidate(
                id="cand-u75-1",
                kind="config_tune",
                title="Tune local response pacing",
                why="Observed slow response",
                fingerprint="fp-u75-1",
                source="local",
            )
            fake_iso = IsolationResult(passed=True, backend="mock", reason="sandbox ok")
            fake_meas = evaluate_trials(
                [100.0, 100.0, 100.0],
                [70.0, 70.0, 70.0],
                metric_name="latency_ms",
                higher_is_better=False,
            )

            # 5a. Sentinel reports attention_needed -> refuses to apply and records rejected cycle
            with patch("sios.self_improve.loop.test_candidate_in_isolation", return_value=fake_iso), patch.object(
                loop, "_measure_candidate", return_value=fake_meas
            ), patch(
                "sios.core.boot_safety_sentinel.run_boot_safety_sentinel",
                return_value={"verdict": "attention_needed", "can_talk_to_user": False},
            ), patch("sios.self_improve.loop.apply_candidate_with_watchdog") as mock_apply:
                res_blocked = loop.evaluate_and_apply(cand, approved=True)
            self.assertEqual(res_blocked.status, "rejected")
            self.assertIn("Boot-Safety Sentinel", res_blocked.reason)
            mock_apply.assert_not_called()

            # 5b. Sentinel safe -> applies and records applied cycle with real rollback_ref
            fake_outcome = SimpleNamespace(
                applied=True,
                auto_rolled_back=False,
                what_changed="tuned pacing",
                reason="watchdog green",
                snapshot_id="snap-u75-real",
                shared_via_ants=False,
                to_dict=lambda: {"applied": True, "snapshot_id": "snap-u75-real"},
            )
            with patch("sios.self_improve.loop.test_candidate_in_isolation", return_value=fake_iso), patch.object(
                loop, "_measure_candidate", return_value=fake_meas
            ), patch(
                "sios.core.boot_safety_sentinel.run_boot_safety_sentinel",
                return_value={"verdict": "all_safe", "can_talk_to_user": True},
            ), patch("sios.self_improve.loop.apply_candidate_with_watchdog", return_value=fake_outcome):
                res_ok = loop.evaluate_and_apply(cand, approved=True)
            self.assertEqual(res_ok.status, "applied")

            ledger = get_improvement_ledger(limit=10, sios_home=self.home)
            self.assertEqual(ledger["total_entries"], 2)
            outcomes = [e["outcome"] for e in ledger["entries"]]
            self.assertIn("rejected", outcomes)
            self.assertIn("applied", outcomes)
            self.assertTrue(any(e.get("rollback_ref") == "snap-u75-real" for e in ledger["entries"]))
            self.assertTrue(verify_improvement_ledger(sios_home=self.home)["valid"])
        finally:
            if old_home is None:
                os.environ.pop("SIOS_HOME", None)
            else:
                os.environ["SIOS_HOME"] = old_home

    # 6. Offline catch-up tracks connectivity transitions, auto-queues offline app installs, executes only when confirmed
    def test_06_offline_catchup_connectivity_and_confirmed_execution(self) -> None:
        t1 = sync_connectivity_state(online_override=False, sios_home=self.home)
        self.assertFalse(t1["online"])
        self.assertEqual(t1["transition"], "went_offline")

        # Offline app install auto-queues into offline_catchup_receipt
        plan = plan_app_goal("I want to edit a video", save=True, tier_override="standard", free_gb_override=40.0, sios_home=self.home)
        off_res = execute_app_goal(plan["id"], confirm=True, online_override=False, sios_home=self.home)
        self.assertTrue(off_res.get("offline_queued"))
        q_item_id = off_res["queue_item"]["id"]

        # Unconfirmed catch-up executes nothing
        no_conf = execute_catchup_item(q_item_id, confirm=False, online_override=True, sios_home=self.home)
        self.assertFalse(no_conf["executed"])
        self.assertTrue(no_conf["requires_confirm"])

        # Back online + confirmed executes through pipeline and removes from pending queue
        ran: list[str] = []
        res_run = execute_catchup_item(
            q_item_id,
            confirm=True,
            online_override=True,
            sios_home=self.home,
            executors={"app_install": lambda it: (ran.append(it["id"]) or {"ok": True, "message": "Installed after reconnect"})},
        )
        self.assertTrue(res_run["ok"])
        self.assertTrue(res_run["executed"])
        self.assertEqual(ran, [q_item_id])
        self.assertEqual(get_catchup_plan(sios_home=self.home)["queue_count"], 0)

    # 7. Model fit feeds scout_models and confirmed model swap exports/verifies knowledge bundle
    def test_07_model_fit_in_scout_and_confirmed_swap(self) -> None:
        from sios.brain.manager import scout_models
        from sios.hardware import HardwareProfile

        hw = HardwareProfile(hostname="alex-pc", os_name="Linux", os_version="6.8", kernel="6.8", arch="x86_64", cpu_model="Generic CPU", cpu_cores=4, cpu_threads=8, ram_mb=8192, ram_available_mb=6144, storage_total_gb=256.0, storage_free_gb=60.0)
        old_home = os.environ.get("SIOS_HOME")
        os.environ["SIOS_HOME"] = str(self.home)
        try:
            scouted = scout_models(hw=hw)
            self.assertIsNotNone(scouted.get("lifecycle_recommendation"))
            self.assertIn("recommended_model", scouted["lifecycle_recommendation"])
        finally:
            if old_home is None:
                os.environ.pop("SIOS_HOME", None)
            else:
                os.environ["SIOS_HOME"] = old_home

        # Unconfirmed swap executes nothing
        swapped_models: list[str] = []

        def fake_switch(model_id: str) -> dict:
            swapped_models.append(model_id)
            return {"status": "switched", "active_model": model_id, "message": f"Switched to {model_id}"}

        unconf = execute_model_swap("qwen2.5:3b", confirm=False, sios_home=self.home, switch_fn=fake_switch)
        self.assertFalse(unconf["executed"])
        self.assertTrue(unconf["requires_confirm"])
        self.assertEqual(swapped_models, [])

        conf = execute_model_swap(
            "qwen2.5:3b",
            confirm=True,
            sios_home=self.home,
            switch_fn=fake_switch,
            context_fn=lambda m: f"Applied verified context for {m}",
        )
        self.assertTrue(conf["ok"])
        self.assertTrue(conf["executed"])
        self.assertTrue(conf["bundle_verified"])
        self.assertTrue(conf["knowledge_context_applied"])
        self.assertEqual(swapped_models, ["qwen2.5:3b"])

    # 8. Honest claims: privacy receipt & glitch_free_guarantee reflect real checks
    def test_08_honest_claims_reflect_real_state(self) -> None:
        # Clean local home: all guarantees honestly True
        clean_rec = build_weekly_privacy_receipt(days=7, sios_home=self.home)
        self.assertTrue(clean_rec["guarantees"]["zero_cloud_telemetry"])
        self.assertTrue(clean_rec["guarantees"]["secret_paths_never_indexed"])
        self.assertTrue(clean_rec["guarantees"]["manual_approval_required_for_network_catchup"])

        # Enable cloud telemetry & auto-run -> guarantees honestly flip to False
        (self.home / "config.json").write_text(
            json.dumps({"telemetry_enabled": True, "auto_run_catchup": True}),
            encoding="utf-8",
        )
        dirty_rec = build_weekly_privacy_receipt(days=7, sios_home=self.home)
        self.assertFalse(dirty_rec["guarantees"]["zero_cloud_telemetry"])
        self.assertFalse(dirty_rec["guarantees"]["manual_approval_required_for_network_catchup"])

        # Inject a secret path into continuity_state.json -> secret_paths_never_indexed flips to False
        (self.home / "continuity_state.json").write_text(
            json.dumps({"items": [{"id": "ct-bad", "target": "/home/alex/.ssh/id_rsa", "title": "key"}]}),
            encoding="utf-8",
        )
        leaked_rec = build_weekly_privacy_receipt(days=7, sios_home=self.home)
        self.assertFalse(leaked_rec["guarantees"]["secret_paths_never_indexed"])

        # Tight disk headroom -> glitch_free_guarantee honestly flips to False
        tight = recommend_local_model(ram_gb_override=8.0, cores_override=4, free_disk_gb_override=0.5, sios_home=self.home)
        self.assertFalse(tight["disk_ok"])
        self.assertFalse(tight["glitch_free_guarantee"])
        self.assertFalse(tight["headroom_verified"])

        # Comfortable headroom -> glitch_free_guarantee is honestly True
        comfy = recommend_local_model(ram_gb_override=8.0, cores_override=4, free_disk_gb_override=50.0, sios_home=self.home)
        self.assertTrue(comfy["disk_ok"])
        self.assertTrue(comfy["glitch_free_guarantee"])
        self.assertTrue(comfy["headroom_verified"])


if __name__ == "__main__":
    unittest.main()
