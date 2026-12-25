"""End-to-end deterministic tests for the SiOS Self-Improvement Loop (ADR 0063)."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from sios.agent import Agent
from sios.config import update_config
from sios.goals.sandbox import run_script_in_sandbox
from sios.llm import MockLLM
from sios.modes import contribute_improvements, pull_improvements, set_contribute, set_mode, set_mother_remote
from sios.privacy.receipt import build_weekly_receipt, verify_receipt
from sios.rewind.store import RewindStore
from sios.self_improve.apply import rollback_last_improvement
from sios.self_improve.journal import parse_improve_intent
from sios.self_improve.llm_propose import propose_and_learn_recipe
from sios.self_improve.loop import SelfImprovementLoop
from sios.self_improve.propose import ImprovementCandidate
from sios.updates.tuf import (
    TUFVerifier,
    UpdateUnit,
    generate_maintainer_key,
    make_root_metadata,
    make_snapshot_metadata,
    make_targets_metadata,
    make_timestamp_metadata,
    sign_metadata,
)


class SelfImproveE2ETests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="sios-si-e2e-test-")
        self.root = Path(self._td.name)
        self.home = self.root / "home"
        self.home.mkdir(parents=True, exist_ok=True)
        self._old_home = os.environ.get("SIOS_HOME")
        os.environ["SIOS_HOME"] = str(self.home)

    def tearDown(self) -> None:
        if self._old_home is None:
            os.environ.pop("SIOS_HOME", None)
        else:
            os.environ["SIOS_HOME"] = self._old_home
        self._td.cleanup()

    def test_seccomp_active_in_goals_sandbox(self) -> None:
        res = run_script_in_sandbox(
            "import ctypes\nlibc=ctypes.CDLL('libc.so.6', use_errno=True)\n"
            "print(libc.ptrace(0,0,0,0), ctypes.get_errno())\n",
            language="python",
            allow_network=False,
        )
        self.assertTrue(res.ok, res.stderr)
        if res.sandbox_backend == "bwrap":
            self.assertTrue(res.seccomp_enabled)
            self.assertEqual(res.stdout.strip(), "-1 1")

    def test_propose_adapt_apply_rewind_receipt_and_chat(self) -> None:
        calls = {"n": 0}

        def fake_llm(_prompt: str) -> tuple[str, float]:
            calls["n"] += 1
            if calls["n"] == 1:
                return "```python\nprint('wrong output')\n```", 0.01
            return "```python\nimport json\nprint(json.dumps({'ok': True, 'count': 3}))\n```", 0.01

        def verify(stdout: str) -> tuple[bool, str]:
            try:
                d = json.loads(stdout.strip())
                return (d.get("ok") is True and d.get("count") == 3), "ok"
            except Exception as exc:
                return False, f"invalid json: {exc}"

        res = propose_and_learn_recipe(
            slug="demo_json_summary",
            goal_text="Summarize counts as JSON",
            task_prompt="Print JSON with ok=True and count=3",
            verify_stdout=verify,
            llm_call=fake_llm,
            model="mock-local-3b",
            max_attempts=3,
            trials=3,
            home=self.home,
        )
        self.assertTrue(res["ok"], res)
        self.assertEqual(len(res["attempts"]), 2)
        self.assertTrue(res["rewind_snapshot_id"])
        self.assertTrue((self.home / "recipes" / "learned" / "demo_json_summary.json").exists())

        # Rewind snapshot recorded
        snaps = [s for s in RewindStore(self.home / "rewind").load_index() if s.trigger == "self_improve"]
        self.assertGreaterEqual(len(snaps), 1)

        # Chat natural-language queries (EN/FR/RU)
        self.assertEqual(parse_improve_intent("what did you improve this week?"), ("show_journal", "en"))
        self.assertEqual(parse_improve_intent("qu'as-tu amélioré cette semaine ?"), ("show_journal", "fr"))
        self.assertEqual(parse_improve_intent("что ты улучшил на этой неделе?"), ("show_journal", "ru"))
        turn = Agent(backend=MockLLM()).handle("what did you improve this week?")
        self.assertIn("Applied", turn.reply)
        self.assertIn("demo_json_summary", turn.reply)

        # Privacy receipt includes verified self_improvement section
        receipt = build_weekly_receipt(self.home)
        ok_r, _ = verify_receipt(receipt, self.home)
        self.assertTrue(ok_r)
        si_sec = receipt["payload"].get("self_improvement")
        self.assertIsInstance(si_sec, dict)
        self.assertGreaterEqual(si_sec["counts"]["applied"], 1)
        self.assertEqual(si_sec["shared_via_ants"], 0)

    def test_regression_rejection_guard_canary_and_manual_rollback(self) -> None:
        loop = SelfImprovementLoop(home=self.home, trials=3)
        tuning = self.home / "tuning.json"
        tuning.write_text(json.dumps({"cache_ttl_s": 60}) + "\n", encoding="utf-8")

        # 1. Regression rejected
        reg = loop.evaluate_and_apply(
            ImprovementCandidate(
                id="reg-1",
                kind="config_tweak",
                title="Regressing tweak",
                why="test",
                fingerprint="reg:1",
                tuning_patch={"cache_ttl_s": 999},
                baseline_probe=lambda _p: 0.9,
                candidate_probe=lambda _p: 0.4,
            )
        )
        self.assertEqual(reg.status, "rejected")
        self.assertEqual(json.loads(tuning.read_text(encoding="utf-8"))["cache_ttl_s"], 60)

        # 2. Boot & chat core files hard-blocked
        for bad_path in ("/boot/grub/grub.cfg", "src/sios/agent.py"):
            blocked = loop.evaluate_and_apply(
                ImprovementCandidate(
                    id=f"blk-{bad_path.replace('/', '_')}",
                    kind="lab_patch",
                    title="Touch protected core",
                    why="test",
                    fingerprint=f"blk:{bad_path}",
                    files={bad_path: "broken"},
                    baseline_probe=lambda _p: 0.1,
                    candidate_probe=lambda _p: 1.0,
                )
            )
            self.assertEqual(blocked.status, "rejected")

        # 3. Post-apply canary auto-rollback
        canary = loop.evaluate_and_apply(
            ImprovementCandidate(
                id="canary-1",
                kind="config_tweak",
                title="Fails health gate",
                why="test",
                fingerprint="canary:1",
                tuning_patch={"cache_ttl_s": 777},
                baseline_probe=lambda _p: 0.5,
                candidate_probe=lambda _p: 0.9,
            ),
            extra_health_check=lambda: (False, "canary failed"),
        )
        self.assertEqual(canary.status, "auto_rolled_back")
        self.assertEqual(json.loads(tuning.read_text(encoding="utf-8"))["cache_ttl_s"], 60)

        # 4. Applied change later rolled back manually
        good = loop.evaluate_and_apply(
            ImprovementCandidate(
                id="rb-1",
                kind="config_tweak",
                title="Applied then undone",
                why="test",
                fingerprint="rb:1",
                tuning_patch={"cache_ttl_s": 180},
                baseline_probe=lambda _p: 0.5,
                candidate_probe=lambda _p: 0.9,
            )
        )
        self.assertEqual(good.status, "applied")
        self.assertEqual(json.loads(tuning.read_text(encoding="utf-8"))["cache_ttl_s"], 180)
        rb_ok, _ = rollback_last_improvement()
        self.assertTrue(rb_ok)
        self.assertEqual(json.loads(tuning.read_text(encoding="utf-8"))["cache_ttl_s"], 60)

    def test_local_vs_connected_tuf_signed_pull_and_opt_in_contribute(self) -> None:
        bare = self.root / "mother.git"
        work = self.root / "work"
        subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)
        subprocess.run(["git", "init", str(work)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(work), "config", "user.email", "t@sios.local"], check=True)
        subprocess.run(["git", "-C", str(work), "config", "user.name", "SiOS"], check=True)
        (work / "README.md").write_text("mother\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(work), "add", "README.md"], check=True)
        subprocess.run(["git", "-C", str(work), "commit", "-m", "init"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(work), "branch", "-M", "main"], check=True)
        subprocess.run(["git", "-C", str(work), "remote", "add", "origin", str(bare)], check=True)
        subprocess.run(["git", "-C", str(work), "push", "origin", "main"], check=True, capture_output=True)

        # Local mode refuses remote pull
        set_mode("local")
        self.assertFalse(pull_improvements(root=work)["ok"])

        # Connected mode + TUF signed-update verification
        set_mode("connected")
        set_mother_remote(str(bare))
        update_config(mother_branch="main")

        s1, k1 = generate_maintainer_key("m1")
        s2, k2 = generate_maintainer_key("m2")
        keys = {s1.node_id: k1, s2.node_id: k2}
        roles = {r: {"keyids": [s1.node_id, s2.node_id], "threshold": 2} for r in ("root", "targets", "snapshot", "timestamp")}
        root_meta = sign_metadata(make_root_metadata(version=1, keys=keys, roles=roles), [s1, s2])
        unit = UpdateUnit(name="pack", kind="recipe", version="1.0.0", files={"recipes/learned/demo.json": "{}"})
        targets = sign_metadata(make_targets_metadata(version=1, units=[unit]), [s1, s2])
        snap = sign_metadata(make_snapshot_metadata(version=1, targets_meta=targets), [s1, s2])
        ts = sign_metadata(make_timestamp_metadata(version=1, snapshot_meta=snap), [s1, s2])
        verifier = TUFVerifier(root_meta)

        # Missing bundle rejected
        self.assertFalse(pull_improvements(root=work, tuf_verifier=verifier, tuf_bundle=None, require_signed=True)["ok"])
        # Tampered bundle rejected
        bad_ts = json.loads(json.dumps(ts))
        bad_ts["signed"]["version"] = 999
        self.assertFalse(
            pull_improvements(
                root=work,
                tuf_verifier=verifier,
                tuf_bundle={"timestamp": bad_ts, "snapshot": snap, "targets": targets, "unit": unit},
                require_signed=True,
            )["ok"]
        )
        # Valid signed bundle accepted
        ok_pull = pull_improvements(
            root=work,
            tuf_verifier=verifier,
            tuf_bundle={"timestamp": ts, "snapshot": snap, "targets": targets, "unit": unit},
            require_signed=True,
        )
        self.assertTrue(ok_pull["ok"], ok_pull)
        self.assertTrue(ok_pull["verified_signature"])

        # Opt-in contribution
        set_contribute(False)
        self.assertFalse(contribute_improvements(root=work)["ok"])
        set_contribute(True)
        contrib = contribute_improvements(root=work)
        self.assertTrue(contrib["ok"], contrib)
        self.assertTrue(Path(contrib["bundle_path"]).exists())


if __name__ == "__main__":
    unittest.main()
