"""Tests for Self-Healing OS Watchdog, Agent Preview-Before-Doing wiring, and Live Telemetry (ADR 0076)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from urllib.request import Request, urlopen

from sios.agent import Agent
from sios.core.preview import PlannedFileOp
from sios.core.watchdog import (
    CpuThermalTelemetry,
    DiskTelemetry,
    MemoryTelemetry,
    SelfHealingWatchdog,
    WatchdogSnapshot,
    collect_cpu_thermal_telemetry,
    collect_disk_telemetry,
    collect_memory_telemetry,
    parse_meminfo_text,
    recommend_step_down_tier,
)
from sios.llm import LLMResponse, MockLLM, ToolCall
from sios.rewind.store import RewindStore
from sios.security.broker import PermissionBroker
from sios.security.key_sealing import KeySealManager
from sios.self_improve.apply import apply_candidate_with_watchdog
from sios.self_improve.measure import evaluate_trials
from sios.self_improve.propose import ImprovementCandidate
from sios.ui.web_shell import BreathShellServer


class _ScriptedLLM(MockLLM):
    def __init__(self, responses: list[LLMResponse]) -> None:
        super().__init__()
        self._responses = list(responses)

    def complete(self, messages: list[dict], tools: list[dict]) -> LLMResponse:
        if self._responses:
            return self._responses.pop(0)
        return LLMResponse(text="Done.")


class WatchdogTelemetryAndHealingTests(unittest.TestCase):
    def test_real_linux_telemetry_collectors(self) -> None:
        mem = collect_memory_telemetry()
        self.assertGreater(mem.total_mb, 0.0)
        self.assertGreaterEqual(mem.available_mb, 0.0)
        self.assertIn(mem.pressure, ("normal", "elevated", "critical"))

        disk = collect_disk_telemetry(Path("/"))
        self.assertGreater(disk.total_gb, 0.0)
        self.assertGreaterEqual(disk.free_gb, 0.0)
        self.assertIn(disk.pressure, ("normal", "elevated", "critical"))

        cpu = collect_cpu_thermal_telemetry()
        self.assertGreaterEqual(cpu.cores, 1)
        self.assertGreaterEqual(cpu.load_1m, 0.0)
        self.assertIn(cpu.pressure, ("normal", "elevated", "critical"))

    def test_meminfo_parsing_and_step_down_tiers(self) -> None:
        critical_text = (
            "MemTotal:        4096000 kB\n"
            "MemAvailable:     256000 kB\n"
            "SwapTotal:       1024000 kB\n"
            "SwapFree:         512000 kB\n"
        )
        mem = parse_meminfo_text(critical_text, source="fixture")
        self.assertEqual(mem.pressure, "critical")
        self.assertEqual(recommend_step_down_tier("3b", mem.pressure), "1.5b")
        self.assertEqual(recommend_step_down_tier("7b", "elevated"), "3b")
        self.assertIsNone(recommend_step_down_tier("3b", "normal"))

    def test_cache_reclaim_protects_user_files_and_respects_cooldown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            cache_file = home / "cache" / "blob.tmp"
            tmp_file = home / "tmp" / "scratch.bin"
            user_file = home / "documents" / "project_alpha.txt"
            key_file = home / "security" / "identity.seal.json"
            for p, data in (
                (cache_file, b"A" * 4096),
                (tmp_file, b"B" * 2048),
                (user_file, b"keep-me"),
                (key_file, b'{"sealed":true}'),
            ):
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(data)

            wd = SelfHealingWatchdog(home=home, cooldown_seconds=300.0)
            ev1 = wd.heal_disk_pressure(now=1000.0)
            self.assertEqual(ev1["status"], "healed")
            self.assertEqual(ev1["details"]["bytes_reclaimed"], 6144)
            self.assertFalse(cache_file.exists())
            self.assertFalse(tmp_file.exists())
            self.assertTrue(user_file.is_file())
            self.assertTrue(key_file.is_file())

            # Immediate retry must be rate-limited by cooldown
            ev2 = wd.heal_disk_pressure(now=1050.0)
            self.assertEqual(ev2["status"], "skipped")
            self.assertIn("cooldown", ev2["summary"])

    def test_synthetic_high_pressure_check_and_heal_and_crash_loop_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home / "cache").mkdir(parents=True, exist_ok=True)
            (home / "cache" / "junk.bin").write_bytes(b"X" * 1024)

            # Seed one known-good Rewind snapshot
            data_dir = home / "improve"
            data_dir.mkdir(parents=True, exist_ok=True)
            (data_dir / "state.txt").write_text("known-good", encoding="utf-8")
            snap_meta = RewindStore(home / "rewind").create_snapshot(
                {"improve": data_dir},
                trigger="manual",
                label="Known good baseline",
            )

            wd = SelfHealingWatchdog(
                home=home,
                cooldown_seconds=60.0,
                crash_loop_threshold=3,
                current_model_tier="3b",
            )
            wd.register_probe("custom_ok", lambda: (True, "ready"))

            # Trigger 3 failures inside crash window
            r1 = wd.record_service_failure("self_improve", "exit 1", now=2000.0)
            r2 = wd.record_service_failure("self_improve", "exit 1", now=2010.0)
            r3 = wd.record_service_failure("self_improve", "exit 1", now=2020.0)
            self.assertFalse(r1["crash_loop"])
            self.assertFalse(r2["crash_loop"])
            self.assertTrue(r3["crash_loop"])

            high_pressure_snap = WatchdogSnapshot(
                timestamp="2026-12-26T00:00:00+00:00",
                overall_status="critical",
                memory=MemoryTelemetry(4096.0, 300.0, 92.7, 1024.0, 512.0, "critical"),
                disks=[DiskTelemetry("sios_home", str(home), 50.0, 0.5, 1.0, "critical")],
                cpu=CpuThermalTelemetry(4, 1.0, 0.8, 0.5, 0.25, 55.0, [], "normal"),
                services=[],
                recommended_model_tier="1.5b",
            )
            res = wd.check_and_heal(heal=True, snapshot=high_pressure_snap, now=2030.0)
            action_types = {a["event_type"]: a for a in res["actions"]}
            self.assertEqual(action_types["disk_reclaim"]["status"], "healed")
            self.assertEqual(action_types["ram_step_down"]["status"], "healed")
            self.assertEqual(action_types["ram_step_down"]["details"]["recommended_model_tier"], "1.5b")
            self.assertEqual(action_types["crash_loop_rollback"]["status"], "healed")
            self.assertEqual(action_types["crash_loop_rollback"]["details"]["target_snapshot_id"], snap_meta.id)

            # Verify append-only events.jsonl persisted
            events = wd.read_events(limit=20)
            self.assertGreaterEqual(len(events), 6)


class AgentPreviewAndSelfImproveWiringTests(unittest.TestCase):
    def test_agent_preview_before_doing_zero_mutation_until_approved(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            target = base / "notes.txt"
            target.write_text("line one\n", encoding="utf-8")
            ops = [PlannedFileOp(op="modify", path=str(target), new_content="line one\nline two\n", reason="append")]

            prompts_seen: list[str] = []

            def deny_cb(prompt: str) -> bool:
                prompts_seen.append(prompt)
                return False

            agent = Agent(backend=MockLLM(), confirm=deny_cb, use_memory=False)
            preview = agent.preview_planned_changes(ops, title="Update ProjectAlpha notes", rewind_base_dir=base)
            self.assertEqual(target.read_text(encoding="utf-8"), "line one\n")
            self.assertIn("+line two", preview.entries[0].unified_diff)
            self.assertTrue(preview.rewind_ready)

            denied = agent.apply_planned_changes(ops, title="Update ProjectAlpha notes", rewind_base_dir=base)
            self.assertFalse(denied.ok)
            self.assertFalse(denied.confirmed)
            self.assertEqual(target.read_text(encoding="utf-8"), "line one\n")
            self.assertTrue(any("Update ProjectAlpha notes" in p for p in prompts_seen))

            # Now approve and verify Rewind snapshot + mutation
            agent_ok = Agent(backend=MockLLM(), confirm=lambda _p: True, use_memory=False)
            applied = agent_ok.apply_planned_changes(ops, title="Update ProjectAlpha notes", rewind_base_dir=base)
            self.assertTrue(applied.ok)
            self.assertTrue(applied.confirmed)
            self.assertIsNotNone(applied.rewind_snapshot_id)
            self.assertEqual(target.read_text(encoding="utf-8"), "line one\nline two\n")

    def test_agent_run_tool_shows_preview_before_write_file_approval(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "alex_todo.txt"
            target.write_text("old\n", encoding="utf-8")
            seen_prompts: list[str] = []

            def capture_deny(prompt: str) -> bool:
                seen_prompts.append(prompt)
                return False

            llm = _ScriptedLLM(
                [
                    LLMResponse(
                        text="",
                        tool_calls=[ToolCall("write_file", {"path": str(target), "content": "new\n"})],
                    ),
                    LLMResponse(text="Understood, cancelled."),
                ]
            )
            agent = Agent(backend=llm, confirm=capture_deny, use_memory=False)
            agent.handle("Update alex_todo.txt")
            self.assertIsNotNone(agent.last_preview)
            self.assertEqual(target.read_text(encoding="utf-8"), "old\n")
            self.assertTrue(seen_prompts)
            self.assertIn("Preview:", seen_prompts[0])
            self.assertIn("rewind=ready", seen_prompts[0])
            self.assertIn("+new", seen_prompts[0])

    def test_self_improve_apply_records_unified_diff_preview(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            home = Path(tmp) / "home"
            root.mkdir()
            home.mkdir()
            cand = ImprovementCandidate(
                id="cand-preview-test",
                kind="config_tweak",
                title="Tune cache TTL for ProjectAlpha",
                why="Benchmark improvement",
                fingerprint="fp-preview-test",
                tuning_patch={"cache_ttl_s": 120},
            )
            report = evaluate_trials(
                [100.0, 101.0, 99.0],
                [80.0, 81.0, 79.0],
                metric_name="latency_ms",
                higher_is_better=False,
            )
            with mock.patch("sios.self_improve.apply.sios_home", return_value=home):
                outcome = apply_candidate_with_watchdog(
                    cand,
                    report,
                    root=root,
                    home=home,
                    extra_health_check=lambda: (True, "healthy"),
                )
            self.assertTrue(outcome.applied, outcome.reason)
            self.assertTrue(outcome.details.get("preview_id", "").startswith("prev-"))
            previews_log = home / "improve" / "previews.jsonl"
            self.assertTrue(previews_log.is_file())
            rows = [json.loads(line) for line in previews_log.read_text(encoding="utf-8").splitlines() if line.strip()]
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["candidate_id"], cand.id)
            self.assertIn("cache_ttl_s", rows[0]["preview"]["entries"][0]["unified_diff"])


class LiveShellTelemetryHttpTests(unittest.TestCase):
    def test_watchdog_privacy_live_and_activity_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            # Populate real data across all 4 activity sources + a sealed key
            KeySealManager(base_dir=base).seal_key("alex_test_key", b"0" * 32, purpose="test")
            broker = PermissionBroker(confirm=lambda _p: True, base_dir=base)
            broker.authorize("write_file", "confirm", {"path": str(base / "a.txt")}, "write a.txt")
            data_dir = base / "improve"
            data_dir.mkdir(parents=True, exist_ok=True)
            (data_dir / "note.txt").write_text("ok", encoding="utf-8")
            RewindStore(base / "rewind").create_snapshot({"improve": data_dir}, trigger="manual", label="Baseline")
            SelfHealingWatchdog(home=base).append_event("health_check", status="healthy", summary="All green")
            (data_dir / "journal.jsonl").write_text(
                json.dumps(
                    {
                        "timestamp": "2026-12-26T00:01:00+00:00",
                        "candidate_id": "cand-1",
                        "decision": "applied",
                        "title": "Faster local index",
                    }
                )
                + "\n",
                encoding="utf-8",
            )

            server = BreathShellServer(host="127.0.0.1", port=0, base_dir=base)
            host, port = server.start()
            try:
                with urlopen(Request(f"http://{host}:{port}/api/watchdog", headers={"X-SiOS-Token": server.session_token}), timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    wd_data = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(wd_data["ok"])
                self.assertGreater(wd_data["snapshot"]["memory"]["total_mb"], 0.0)
                self.assertGreaterEqual(wd_data["snapshot"]["cpu"]["cores"], 1)
                self.assertTrue(len(wd_data["snapshot"]["disks"]) >= 1)
                self.assertTrue(len(wd_data["recent_events"]) >= 1)

                with urlopen(Request(f"http://{host}:{port}/api/privacy/live", headers={"X-SiOS-Token": server.session_token}), timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    priv_data = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(priv_data["ok"])
                self.assertIn(priv_data["mode"], ("local", "connected"))
                self.assertIn("kernel_network", priv_data)
                self.assertEqual(priv_data["key_sealing"]["sealed_envelopes"], 1)
                self.assertEqual(priv_data["key_sealing"]["legacy_plaintext_keys"], 0)

                with urlopen(Request(f"http://{host}:{port}/api/activity?limit=20", headers={"X-SiOS-Token": server.session_token}), timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    act_data = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(act_data["ok"])
                self.assertGreaterEqual(act_data["count"], 4)
                sources_present = {item["source"] for item in act_data["items"]}
                self.assertEqual(
                    sources_present,
                    {"permission_broker", "rewind", "watchdog", "self_improve"},
                )
            finally:
                server.stop()


if __name__ == "__main__":
    unittest.main()
