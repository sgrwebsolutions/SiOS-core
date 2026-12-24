"""Comprehensive tests for the SiOS real end-to-end self-improvement loop (ADR 0029)."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from sios.agent import Agent
from sios.ants.comfort_gate import ComfortGate
from sios.ants.ledger import PrivacyLedger
from sios.config import update_config
from sios.hive import settings as ants_settings
from sios.llm import MockLLM
from sios.paths import project_root
from sios.self_improve.apply import rollback_last_improvement
from sios.self_improve.guard import check_target_path, check_tuning_keys
from sios.self_improve.journal import (
    format_improvement_journal,
    load_improve_settings,
    load_pending,
    parse_improve_intent,
    read_journal,
    update_improve_settings,
)
from sios.self_improve.loop import SelfImprovementLoop
from sios.self_improve.measure import evaluate_trials
from sios.self_improve.observe import SIGNAL_TYPES, TelemetryStore, redact_text
from sios.self_improve.propose import ImprovementCandidate, propose_from_pain_points


class _FakeBusyGate(ComfortGate):
    def can_run_background(self) -> bool:
        return False


class _FakeIdleGate(ComfortGate):
    def can_run_background(self) -> bool:
        return True


class SelfImproveLoopTests(unittest.TestCase):
    def setUp(self) -> None:
        self._orig_home = os.environ.get("SIOS_HOME")
        self._tmp = tempfile.TemporaryDirectory(prefix="sios-si-test-")
        self.home = Path(self._tmp.name) / "sios_home"
        self.home.mkdir(parents=True, exist_ok=True)
        os.environ["SIOS_HOME"] = str(self.home)

    def tearDown(self) -> None:
        if self._orig_home is None:
            os.environ.pop("SIOS_HOME", None)
        else:
            os.environ["SIOS_HOME"] = self._orig_home
        self._tmp.cleanup()

    # ------------------------------------------------------------------
    # 1. Observe: redaction, bounded store, pain point detection
    # ------------------------------------------------------------------

    def test_telemetry_redaction_and_bounds(self) -> None:
        store = TelemetryStore(self.home / "telemetry" / "events.jsonl", max_events=15, max_bytes=4096)
        for sig in sorted(SIGNAL_TYPES):
            store.record(sig, f"comp.{sig}", duration_ms=100.0, ok=True)

        # Sensitive data must be redacted
        ev = store.record(
            "goal_failure",
            "goal.backup",
            ok=False,
            error_code="Failed on /home/alex/private.pdf for user@example.com from 192.168.1.42 token=ghp_123456789012345678901234567890",
            meta={
                "url": "https://example.com/file?secret=abc123",
                "password": "super-secret-password",
                "raw_prompt": "my private prompt",
                "win": r"C:\Users\alex\Desktop\tax.xlsx",
            },
        )
        raw = store.path.read_text(encoding="utf-8")
        self.assertNotIn("alex", raw)
        self.assertNotIn("user@example.com", raw)
        self.assertNotIn("192.168.1.42", raw)
        self.assertNotIn("ghp_123456789012345678901234567890", raw)
        self.assertNotIn("super-secret-password", raw)
        self.assertNotIn("my private prompt", raw)
        self.assertNotIn("secret=abc123", raw)
        self.assertIn("/home/[USER]", ev.error_code)

        # Ring-buffer bounds enforced
        for i in range(40):
            store.record("slow_step", f"step.{i}", duration_ms=2500.0)
        events = store.read_events(limit=100)
        self.assertLessEqual(len(events), 15)
        self.assertLessEqual(store.path.stat().st_size, 4096)

    # ------------------------------------------------------------------
    # 2. Protected-core guard: boot, chat, voice, UI, recovery, loop
    # ------------------------------------------------------------------

    def test_protected_core_cannot_be_modified(self) -> None:
        root = project_root()
        forbidden = [
            "/boot/grub/grub.cfg",
            "/efi/EFI/debian/grubx64.efi",
            "/etc/fstab",
            "/etc/default/grub",
            "/etc/grub.d/40_custom",
            "/etc/systemd/system/sios.service",
            "src/sios/agent.py",
            "src/sios/cli.py",
            "src/sios/voice/tts.py",
            "src/sios/ui/app.py",
            "src/sios/core/recovery.py",
            "src/sios/install/grub.py",
            "src/sios/protected.py",
            "src/sios/improve.py",
            "src/sios/self_improve/loop.py",
            "../outside.py",
            str(self.home / "snapshots" / "snap1" / "manifest.json"),
        ]
        for path in forbidden:
            ok, reason = check_target_path(path, root=root, home=self.home)
            self.assertFalse(ok, f"Expected protected path to be blocked: {path}")
            self.assertTrue(reason)

        # Allowed paths
        for path in [
            "src/sios/lab/workload.py",
            "src/sios/skills/demo_skill.py",
            str(self.home / "tuning.json"),
            str(self.home / "recipes" / "learned" / "fix_zip.json"),
        ]:
            ok, reason = check_target_path(path, root=root, home=self.home)
            self.assertTrue(ok, f"Expected allowlisted path to pass: {path} ({reason})")

        # Unsafe tuning keys blocked
        ok_bad, _ = check_tuning_keys({"mode": "connected"})
        self.assertFalse(ok_bad)
        ok_good, _ = check_tuning_keys({"cache_ttl_s": 300})
        self.assertTrue(ok_good)

        # End-to-end loop also rejects protected-core candidate before touching anything
        loop = SelfImprovementLoop(home=self.home, comfort_gate=_FakeIdleGate())
        evil = ImprovementCandidate(
            id="evil-core",
            kind="lab_patch",
            title="Touch chat core",
            why="test",
            fingerprint="evil:core",
            files={"src/sios/agent.py": "# broken\n"},
        )
        res = loop.evaluate_and_apply(evil)
        self.assertEqual(res.status, "rejected")
        self.assertEqual(res.isolation.backend, "guard-blocked")

    # ------------------------------------------------------------------
    # 3. Synthetic failure scenario: observe -> propose -> bwrap -> measure -> apply -> rollback
    # ------------------------------------------------------------------

    def test_synthetic_failure_loop_end_to_end(self) -> None:
        store = TelemetryStore(self.home / "telemetry" / "events.jsonl")
        fix_script = "import json\nprint(json.dumps({'ok': True, 'count': 4}))\n"
        for _ in range(3):
            store.record(
                "goal_failure",
                "opener.archive",
                ok=False,
                error_code="missing extractor",
                meta={"suggested_script": fix_script, "interpreter": "python3"},
            )

        loop = SelfImprovementLoop(home=self.home, telemetry=store, comfort_gate=_FakeIdleGate(), trials=3)
        res = loop.run_once()
        self.assertEqual(res.status, "applied", res.reason)
        self.assertIsNotNone(res.isolation)
        self.assertTrue(res.isolation.passed)
        self.assertIsNotNone(res.measurement)
        self.assertTrue(res.measurement.passed)
        self.assertEqual(res.measurement.trials, 3)

        learned = self.home / "recipes" / "learned" / "opener_archive.json"
        self.assertTrue(learned.is_file())

        # Journal has human-readable entry
        jtxt = format_improvement_journal(limit=5, lang="en")
        self.assertIn("opener.archive", jtxt)
        self.assertIn("Applied", jtxt)

        # One-command rollback removes newly created recipe
        rb_ok, rb_msg = rollback_last_improvement(lang="en")
        self.assertTrue(rb_ok, rb_msg)
        self.assertFalse(learned.exists())

    # ------------------------------------------------------------------
    # 4. Synthetic slowness scenario: observe -> config_tweak -> repeated trials -> apply
    # ------------------------------------------------------------------

    def test_synthetic_slowness_config_tweak(self) -> None:
        store = TelemetryStore(self.home / "telemetry" / "events.jsonl")
        for _ in range(3):
            store.record("slow_step", "goal.open_web", duration_ms=2600.0, ok=True)

        pain = store.detect_pain_points(min_count=2, slow_threshold_ms=1500.0)
        self.assertEqual(len(pain), 1)
        cands = propose_from_pain_points(pain)
        self.assertEqual(len(cands), 1)
        cand = cands[0]
        self.assertEqual(cand.kind, "config_tweak")

        # Attach deterministic latency probes (2400 ms -> 600 ms)
        cand.baseline_probe = lambda _r: 2400.0
        cand.candidate_probe = lambda _r: 600.0

        loop = SelfImprovementLoop(home=self.home, telemetry=store, comfort_gate=_FakeIdleGate(), trials=3)
        res = loop.run_once(candidates=[cand])
        self.assertEqual(res.status, "applied", res.reason)
        tuning = json.loads((self.home / "tuning.json").read_text(encoding="utf-8"))
        self.assertEqual(tuning.get("cache_ttl_s"), 300)

    # ------------------------------------------------------------------
    # 5. Bad candidate rejection (regression, noisy, secondary regression, unsafe script)
    # ------------------------------------------------------------------

    def test_bad_candidates_rejected(self) -> None:
        # Primary regression
        r_reg = evaluate_trials([0.8, 0.8, 0.8], [0.5, 0.5, 0.5], metric_name="score", higher_is_better=True)
        self.assertFalse(r_reg.passed)
        self.assertTrue(r_reg.regression_detected)

        # Insignificant / noisy
        r_noise = evaluate_trials([1.0, 2.0, 3.0], [1.1, 2.1, 3.1], metric_name="score", higher_is_better=True)
        self.assertFalse(r_noise.passed)
        self.assertFalse(r_noise.significant)

        # Secondary regression (faster latency, but breaks success rate)
        r_sec = evaluate_trials(
            [1000.0, 1000.0, 1000.0],
            [400.0, 400.0, 400.0],
            metric_name="latency_ms",
            higher_is_better=False,
            secondary_baseline=[1.0, 1.0, 1.0],
            secondary_candidate=[0.5, 0.5, 0.5],
            secondary_higher_is_better=True,
        )
        self.assertFalse(r_sec.passed)
        self.assertTrue(r_sec.regression_detected)

        # Unsafe script blocked by Tier A static safety checker
        loop = SelfImprovementLoop(home=self.home, comfort_gate=_FakeIdleGate())
        bad_script = ImprovementCandidate(
            id="bad-rm",
            kind="recipe",
            title="Dangerous script",
            why="test",
            fingerprint="bad:rm",
            script_recipe={"script": "rm -rf /\n", "interpreter": "bash", "allow_network": False},
        )
        res = loop.evaluate_and_apply(bad_script)
        self.assertEqual(res.status, "rejected")
        self.assertIn("safety", res.reason.lower())

    # ------------------------------------------------------------------
    # 6. Watchdog auto-rollback when post-apply health check fails
    # ------------------------------------------------------------------

    def test_watchdog_auto_rollback_on_health_failure(self) -> None:
        tuning_path = self.home / "tuning.json"
        original_content = json.dumps({"cache_ttl_s": 10}, indent=2, sort_keys=True) + "\n"
        tuning_path.write_text(original_content, encoding="utf-8")

        cand = ImprovementCandidate(
            id="breaks-health",
            kind="config_tweak",
            title="Tweak that breaks runtime health",
            why="synthetic health failure",
            fingerprint="health:fail",
            tuning_patch={"cache_ttl_s": 999},
            metric_name="latency_ms",
            higher_is_better=False,
            baseline_probe=lambda _r: 2000.0,
            candidate_probe=lambda _r: 500.0,
        )
        loop = SelfImprovementLoop(home=self.home, comfort_gate=_FakeIdleGate(), trials=3)
        res = loop.evaluate_and_apply(
            cand,
            extra_health_check=lambda: (False, "simulated post-apply crash"),
        )
        self.assertEqual(res.status, "auto_rolled_back")
        self.assertTrue(res.apply.auto_rolled_back)
        # File must be restored byte-for-byte to original
        self.assertEqual(tuning_path.read_text(encoding="utf-8"), original_content)
        entries = read_journal(limit=5)
        self.assertEqual(entries[-1].decision, "auto_rolled_back")

    # ------------------------------------------------------------------
    # 7. Modes, pause, approval-required, rate-limit, ComfortGate
    # ------------------------------------------------------------------

    def test_controls_pause_approval_gate_mode_ratelimit(self) -> None:
        cand = ImprovementCandidate(
            id="ctrl-tune",
            kind="config_tweak",
            title="Safe cache tweak",
            why="slow launches",
            fingerprint="ctrl:tune",
            tuning_patch={"cache_ttl_s": 120},
            metric_name="latency_ms",
            higher_is_better=False,
            baseline_probe=lambda _r: 1500.0,
            candidate_probe=lambda _r: 500.0,
        )

        # Busy ComfortGate defers automatic cycle
        busy_loop = SelfImprovementLoop(home=self.home, comfort_gate=_FakeBusyGate(), trials=3)
        r_busy = busy_loop.run_once(candidates=[cand])
        self.assertEqual(r_busy.status, "deferred")
        self.assertIn("ComfortGate", r_busy.reason)

        # Paused defers automatic cycle
        update_improve_settings(paused=True)
        idle_loop = SelfImprovementLoop(home=self.home, comfort_gate=_FakeIdleGate(), trials=3)
        r_paused = idle_loop.run_once(candidates=[cand])
        self.assertEqual(r_paused.status, "deferred")
        self.assertIn("paused", r_paused.reason.lower())

        # Local mode rejects automatic Ants candidate
        update_improve_settings(paused=False)
        update_config(mode="local")
        ants_cand = ImprovementCandidate(
            id="ants-1",
            kind="ants_fix",
            title="Remote Ants fix",
            why="peer",
            fingerprint="ants:1",
            source="ants",
            tuning_patch={"cache_ttl_s": 240},
        )
        r_local = idle_loop.evaluate_and_apply(ants_cand)
        self.assertEqual(r_local.status, "rejected")
        self.assertIn("Local mode", r_local.reason)

        # Approval-required queues candidate without touching live tuning.json
        update_improve_settings(approval_required=True)
        r_pend = idle_loop.run_once(candidates=[cand])
        self.assertEqual(r_pend.status, "pending_approval")
        self.assertFalse((self.home / "tuning.json").exists())
        self.assertEqual(len(load_pending()), 1)

        # User approves pending candidate -> applied cleanly
        r_app = idle_loop.approve_pending(cand.id)
        self.assertEqual(r_app.status, "applied")
        self.assertTrue((self.home / "tuning.json").is_file())
        self.assertEqual(len(load_pending()), 0)

        # Rate limit blocks another cycle in the same hour
        update_improve_settings(approval_required=False, max_cycles_per_hour=1)
        cand2 = ImprovementCandidate(
            id="ctrl-tune-2",
            kind="config_tweak",
            title="Second tweak",
            why="test",
            fingerprint="ctrl:tune2",
            tuning_patch={"opener_timeout_s": 10},
            metric_name="latency_ms",
            higher_is_better=False,
            baseline_probe=lambda _r: 1500.0,
            candidate_probe=lambda _r: 500.0,
        )
        r_rate = idle_loop.run_once(candidates=[cand2])
        self.assertEqual(r_rate.status, "deferred")
        self.assertIn("rate limit", r_rate.reason.lower())

    # ------------------------------------------------------------------
    # 8. EN / FR / RU chat intents & opt-in Ants sharing
    # ------------------------------------------------------------------

    def test_multilingual_chat_intents_and_ants_opt_in(self) -> None:
        self.assertEqual(parse_improve_intent("what did you improve?"), ("show_journal", "en"))
        self.assertEqual(parse_improve_intent("qu'as-tu amélioré ?"), ("show_journal", "fr"))
        self.assertEqual(parse_improve_intent("что ты улучшил?"), ("show_journal", "ru"))
        self.assertEqual(parse_improve_intent("undo last improvement"), ("undo_last", "en"))
        self.assertEqual(parse_improve_intent("annule la dernière amélioration"), ("undo_last", "fr"))
        self.assertEqual(parse_improve_intent("отмени последнее улучшение"), ("undo_last", "ru"))

        # Opt-in Ants sharing: off by default -> ledger stays empty
        cand = ImprovementCandidate(
            id="ants-share-test",
            kind="config_tweak",
            title="Faster cache lookup",
            why="slow launches",
            fingerprint="share:1",
            tuning_patch={"cache_ttl_s": 180},
            metric_name="latency_ms",
            higher_is_better=False,
            baseline_probe=lambda _r: 1800.0,
            candidate_probe=lambda _r: 400.0,
        )
        loop = SelfImprovementLoop(home=self.home, comfort_gate=_FakeIdleGate(), trials=3)
        r1 = loop.evaluate_and_apply(cand)
        self.assertEqual(r1.status, "applied")
        self.assertFalse(r1.apply.shared_via_ants)
        self.assertEqual(len(PrivacyLedger().entries()), 0)

        # Turn on opt-in sharing + Ants full -> recorded in PrivacyLedger with valid hash chain
        update_improve_settings(share_via_ants=True)
        ants_settings.set_level("full", confirm=True)
        cand2 = ImprovementCandidate(
            id="ants-share-test-2",
            kind="config_tweak",
            title="Faster opener timeout",
            why="slow opener",
            fingerprint="share:2",
            tuning_patch={"opener_timeout_s": 12},
            metric_name="latency_ms",
            higher_is_better=False,
            baseline_probe=lambda _r: 1800.0,
            candidate_probe=lambda _r: 400.0,
        )
        r2 = loop.evaluate_and_apply(cand2)
        self.assertEqual(r2.status, "applied")
        self.assertTrue(r2.apply.shared_via_ants)
        ledger = PrivacyLedger()
        self.assertEqual(len(ledger.entries()), 1)
        chain_res = ledger.verify_chain()
        self.assertTrue(chain_res.get('ok'), chain_res)

        # Chat agent responds in EN, FR, RU and undoes the last improvement
        agent = Agent(backend=MockLLM(), auto_confirm=True, use_memory=False)
        t_en = agent.handle("what did you improve?")
        self.assertIn("Faster opener timeout", t_en.reply)
        t_fr = agent.handle("qu'as-tu amélioré ?")
        self.assertIn("Appliqué", t_fr.reply)
        t_ru = agent.handle("что ты улучшил?")
        self.assertIn("Применено", t_ru.reply)

        t_undo = agent.handle("undo last improvement")
        self.assertIn("Undid last improvement", t_undo.reply)
        tuning = json.loads((self.home / "tuning.json").read_text(encoding="utf-8"))
        self.assertNotIn("opener_timeout_s", tuning)
        self.assertEqual(tuning.get("cache_ttl_s"), 180)



    # ------------------------------------------------------------------
    # 9. Isolated worktree test for lab_patch + clean rollback
    # ------------------------------------------------------------------

    def test_worktree_lab_patch_and_rollback(self) -> None:
        from sios.improve import DEMO_PATCH_WORKLOAD

        root = project_root()
        workload_path = root / "src" / "sios" / "lab" / "workload.py"
        original = workload_path.read_text(encoding="utf-8")
        try:
            cand = ImprovementCandidate(
                id="lab-norm",
                kind="lab_patch",
                title="Improve lab display-name normalization",
                why="baseline workload quality was low",
                fingerprint="lab:norm",
                files={"src/sios/lab/workload.py": DEMO_PATCH_WORKLOAD},
                metric_name="workload_quality",
                higher_is_better=True,
                min_abs_delta=0.1,
            )
            loop = SelfImprovementLoop(root=root, home=self.home, comfort_gate=_FakeIdleGate(), trials=3)
            res = loop.evaluate_and_apply(cand)
            self.assertEqual(res.status, "applied", res.reason)
            self.assertEqual(res.isolation.backend, "worktree")
            self.assertGreater(res.measurement.candidate.median, res.measurement.baseline.median)

            # One-command rollback restores original file byte-for-byte
            ok, msg = rollback_last_improvement(lang="en")
            self.assertTrue(ok, msg)
            self.assertEqual(workload_path.read_text(encoding="utf-8"), original)
        finally:
            workload_path.write_text(original, encoding="utf-8")

    # ------------------------------------------------------------------
    # 10. CLI flags for self-improvement loop
    # ------------------------------------------------------------------

    def test_cli_improve_controls(self) -> None:
        from sios.cli import main as cli_main

        self.assertEqual(cli_main(["improve", "--pause"]), 0)
        self.assertTrue(load_improve_settings().paused)
        self.assertEqual(cli_main(["improve", "--resume"]), 0)
        self.assertFalse(load_improve_settings().paused)
        self.assertEqual(cli_main(["improve", "--ask-first", "on"]), 0)
        self.assertTrue(load_improve_settings().approval_required)
        self.assertEqual(cli_main(["improve", "--ask-first", "off"]), 0)
        self.assertFalse(load_improve_settings().approval_required)
        self.assertEqual(cli_main(["improve", "--status"]), 0)
        self.assertEqual(cli_main(["improve", "--journal"]), 0)
        self.assertEqual(cli_main(["improve", "--loop", "--now"]), 0)

    # ------------------------------------------------------------------
    # 11. Connected mode proposes verified Ants packets (receive/full)
    # ------------------------------------------------------------------

    def test_connected_mode_ants_proposal(self) -> None:
        from sios.hive.packet import Signer, make_packet

        update_config(mode="connected")
        ants_settings.set_level("receive", confirm=True)
        signer = Signer.generate()
        pkt = make_packet(
            signer,
            "improvement",
            "mid",
            {"title": "Peer cache speedup", "files": {"src/sios/skills/peer_tip.py": "TIP = 'fast'\n"}},
        )
        cands = propose_from_pain_points([], incoming_ants_packets=[(pkt, "peer-1")])
        self.assertEqual(len(cands), 1)
        self.assertEqual(cands[0].kind, "ants_fix")
        self.assertEqual(cands[0].source, "ants")


if __name__ == "__main__":
    unittest.main()
