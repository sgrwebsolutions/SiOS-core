"""Tests for Ants Adaptive Proof of Verification & Staged Rollout (ADR 0186 / Upgrade 110)."""

from __future__ import annotations

import asyncio
import os
import tempfile
import unittest
from pathlib import Path

from sios.ants.adaptive_quorum import (
    PHASE_BOOTSTRAP,
    PHASE_GROWING,
    PHASE_MATURE,
    AdaptiveQuorumPolicy,
    BeeRecord,
    NetworkSnapshot,
    QuorumPhaseStateMachine,
    StagedRolloutManager,
    applies_to_tier,
    apply_packet_with_auto_rollback,
    check_verification_privacy,
    evaluate_adaptive_seal,
    in_rollout_cohort,
    rollout_bucket,
    sanitize_verification_metrics,
    sign_maintainer_cosign,
    snapshot_from_bees,
    verify_maintainer_cosign,
)
from sios.ants.daemon import AntsNode
from sios.ants.packet import make_packet, packet_id
from sios.ants.signing import Signer
from sios.ants.verify_privacy import ants_privacy_receipt_section
from sios.privacy.receipt import build_weekly_receipt


def _make_imp(
    signer: Signer,
    tier: str = "mid",
    rel_path: str = "src/sios/lab/u110_sample.py",
    content: str = "VALUE = 2\n",
    title: str = "Faster helper",
) -> dict:
    return make_packet(
        signer,
        "improvement",
        tier,
        {"kind": "lab", "title": title, "summary": "Improves throughput", "files": {rel_path: content}},
    )


def _make_ver(
    signer: Signer,
    tier: str,
    target: str,
    *,
    verdict: str = "pass",
    score_before: float = 0.70,
    score_after: float = 0.85,
    elapsed_ms: float = 120.0,
    harm: bool = False,
    extra: dict | None = None,
) -> dict:
    body = sanitize_verification_metrics(
        {
            "target": target,
            "verdict": verdict,
            "worked": verdict == "pass",
            "score_before": score_before,
            "score_after": score_after,
            "score_delta": score_after - score_before,
            "elapsed_ms": elapsed_ms,
            "harm": harm,
            "stage": "sandbox",
        }
    )
    if extra:
        body.update(extra)
    return make_packet(signer, "verification", tier, body)


async def _wait_until(predicate, *, timeout_s: float = 3.0, interval_s: float = 0.05) -> bool:
    deadline = asyncio.get_running_loop().time() + timeout_s
    while True:
        if predicate():
            return True
        if asyncio.get_running_loop().time() >= deadline:
            return False
        await asyncio.sleep(interval_s)


class AdaptiveQuorumPhaseTests(unittest.TestCase):
    def test_snapshot_filters_age_reputation_and_recency(self) -> None:
        pol = AdaptiveQuorumPolicy(min_bee_age_days=7, min_bee_reputation=0, recent_window_days=14)
        bees = [
            BeeRecord("b1", "weak", "198.51", age_days=10, reputation=2, last_seen_days_ago=1),
            BeeRecord("b1", "weak", "198.51", age_days=10, reputation=2, last_seen_days_ago=0),  # duplicate
            BeeRecord("b2", "mid", "203.0", age_days=3, reputation=5, last_seen_days_ago=1),  # too young
            BeeRecord("b3", "strong", "192.0", age_days=30, reputation=-1, last_seen_days_ago=1),  # neg rep
            BeeRecord("b4", "mid", "198.18", age_days=30, reputation=3, last_seen_days_ago=20),  # stale
            BeeRecord("b5", "strong", "203.0", age_days=14, reputation=1, last_seen_days_ago=2),
        ]
        snap = snapshot_from_bees(bees, policy=pol)
        self.assertEqual(snap.active_bees, 2)
        self.assertEqual(snap.distinct_prefixes, 2)
        self.assertEqual(snap.tiers_present, ("strong", "weak"))

    def test_phase_transitions_hysteresis_and_attack_stepdown(self) -> None:
        pol = AdaptiveQuorumPolicy()
        sm = QuorumPhaseStateMachine(pol)
        self.assertEqual(sm.phase, PHASE_BOOTSTRAP)

        # Still bootstrap below threshold
        ev = sm.evaluate(NetworkSnapshot(active_bees=19, distinct_prefixes=6))
        self.assertEqual(sm.phase, PHASE_BOOTSTRAP)
        self.assertFalse(ev.changed)

        # Promote bootstrap -> growing
        ev = sm.evaluate(NetworkSnapshot(active_bees=20, distinct_prefixes=6))
        self.assertEqual(sm.phase, PHASE_GROWING)
        self.assertTrue(ev.changed)

        # Hysteresis: dipping to 18 bees / 5 prefixes stays growing (no flapping)
        ev = sm.evaluate(NetworkSnapshot(active_bees=18, distinct_prefixes=5))
        self.assertEqual(sm.phase, PHASE_GROWING)
        self.assertFalse(ev.changed)

        # Dropping below step-down floor (14 bees / 4 prefixes) steps down to bootstrap
        ev = sm.evaluate(NetworkSnapshot(active_bees=13, distinct_prefixes=5))
        self.assertEqual(sm.phase, PHASE_BOOTSTRAP)
        self.assertTrue(ev.changed)

        # Grow back, then reach mature (needs sustained diversity too)
        sm.evaluate(NetworkSnapshot(active_bees=25, distinct_prefixes=8))
        self.assertEqual(sm.phase, PHASE_GROWING)

        # Not enough sustained days yet
        sm.evaluate(NetworkSnapshot(active_bees=220, distinct_prefixes=50, sustained_diverse_days=5))
        self.assertEqual(sm.phase, PHASE_GROWING)

        # Sustained diversity reached -> mature
        ev = sm.evaluate(NetworkSnapshot(active_bees=220, distinct_prefixes=50, sustained_diverse_days=14))
        self.assertEqual(sm.phase, PHASE_MATURE)
        self.assertTrue(ev.changed)

        # Hysteresis in mature: 170 bees / 30 prefixes stays mature
        ev = sm.evaluate(NetworkSnapshot(active_bees=170, distinct_prefixes=30, sustained_diverse_days=20))
        self.assertEqual(sm.phase, PHASE_MATURE)
        self.assertFalse(ev.changed)

        # Network shrink below mature floor -> steps down to growing
        ev = sm.evaluate(NetworkSnapshot(active_bees=140, distinct_prefixes=30, sustained_diverse_days=20))
        self.assertEqual(sm.phase, PHASE_GROWING)
        self.assertTrue(ev.changed)

        # Attack or split-view immediately drops to bootstrap (from growing or mature)
        sm.evaluate(NetworkSnapshot(active_bees=250, distinct_prefixes=60, sustained_diverse_days=30))
        self.assertEqual(sm.phase, PHASE_MATURE)
        ev = sm.evaluate(
            NetworkSnapshot(active_bees=250, distinct_prefixes=60, sustained_diverse_days=30, attack_or_split_view_detected=True)
        )
        self.assertEqual(sm.phase, PHASE_BOOTSTRAP)
        self.assertTrue(ev.changed)


class AdaptiveSealAndSybilTests(unittest.TestCase):
    def test_bootstrap_sybil_3_vms_without_cosign_cannot_seal(self) -> None:
        author = Signer.generate()
        vm1, vm2, vm3 = Signer.generate(), Signer.generate(), Signer.generate()
        maintainer = Signer.generate()
        imp = _make_imp(author, tier="mid")
        pid = packet_id(imp)
        verifs = [
            _make_ver(vm1, "weak", pid),
            _make_ver(vm2, "mid", pid),
            _make_ver(vm3, "strong", pid),
        ]
        snap = NetworkSnapshot(active_bees=5, distinct_prefixes=1)

        # No co-sign -> NOT sealed (Sybil blocked)
        res_no_cosign = evaluate_adaptive_seal(
            imp, verifs, phase=PHASE_BOOTSTRAP, snapshot=snap, cosigns=[], trusted_maintainers=[maintainer.public]
        )
        self.assertEqual(res_no_cosign["status"], "pending")
        self.assertEqual(res_no_cosign["sealed_tiers"], [])
        self.assertFalse(res_no_cosign["cosign_verified"])

        # Untrusted co-signer -> NOT sealed
        attacker = Signer.generate()
        bad_cosign = sign_maintainer_cosign(attacker, pid)
        res_bad_cosign = evaluate_adaptive_seal(
            imp, verifs, phase=PHASE_BOOTSTRAP, snapshot=snap, cosigns=[bad_cosign], trusted_maintainers=[maintainer.public]
        )
        self.assertEqual(res_bad_cosign["status"], "pending")
        self.assertFalse(verify_maintainer_cosign(bad_cosign, pid, [maintainer.public])[0])

    def test_bootstrap_per_tier_applicability_and_harm_veto(self) -> None:
        author = Signer.generate()
        b_weak, b_mid, b_strong = Signer.generate(), Signer.generate(), Signer.generate()
        maintainer = Signer.generate()
        imp = _make_imp(author, tier="mid")
        pid = packet_id(imp)
        cosign = sign_maintainer_cosign(maintainer, pid)
        snap = NetworkSnapshot(active_bees=6, distinct_prefixes=3)

        # Only weak + mid verified (+ maintainer co-sign)
        verifs_wm = [_make_ver(b_weak, "weak", pid), _make_ver(b_mid, "mid", pid)]
        res = evaluate_adaptive_seal(
            imp, verifs_wm, phase=PHASE_BOOTSTRAP, snapshot=snap, cosigns=[cosign], trusted_maintainers=[maintainer.public]
        )
        self.assertEqual(res["status"], "sealed")
        self.assertEqual(res["sealed_tiers"], ["mid", "weak"])
        self.assertEqual(res["waiting_tiers"], ["strong"])
        self.assertTrue(applies_to_tier(res, "weak"))
        self.assertTrue(applies_to_tier(res, "mid"))
        self.assertFalse(applies_to_tier(res, "strong"))

        # Once strong verifies, strong joins sealed_tiers
        res_all = evaluate_adaptive_seal(
            imp,
            verifs_wm + [_make_ver(b_strong, "strong", pid)],
            phase=PHASE_BOOTSTRAP,
            snapshot=snap,
            cosigns=[cosign],
            trusted_maintainers=[maintainer.public],
        )
        self.assertEqual(res_all["sealed_tiers"], ["mid", "strong", "weak"])
        self.assertTrue(applies_to_tier(res_all, "strong"))

        # Any harm report blocks sealing
        res_harm = evaluate_adaptive_seal(
            imp,
            verifs_wm + [_make_ver(b_strong, "strong", pid, verdict="fail", harm=True)],
            phase=PHASE_BOOTSTRAP,
            snapshot=snap,
            cosigns=[cosign],
            trusted_maintainers=[maintainer.public],
        )
        self.assertEqual(res_harm["status"], "rejected")
        self.assertEqual(res_harm["harm_reports"], 1)

    def test_growing_phase_requires_all_tiers_and_prefix_diversity(self) -> None:
        author = Signer.generate()
        imp = _make_imp(author)
        pid = packet_id(imp)
        bees = [(Signer.generate(), tier) for tier in ("weak", "weak", "mid", "mid", "strong", "strong")]
        verifs = [_make_ver(s, t, pid) for s, t in bees]
        snap = NetworkSnapshot(active_bees=45, distinct_prefixes=12)

        # All from 1 prefix -> rejected by prefix diversity & cap
        same_pfx = {s.public: "198.51" for s, _ in bees}
        res_same = evaluate_adaptive_seal(imp, verifs, phase=PHASE_GROWING, snapshot=snap, peer_prefixes=same_pfx)
        self.assertEqual(res_same["status"], "pending")

        # Diverse prefixes, missing strong tier -> pending
        diverse_pfx = {s.public: f"198.{50 + i}" for i, (s, _) in enumerate(bees)}
        res_no_strong = evaluate_adaptive_seal(
            imp, [v for v in verifs if v["tier"] != "strong"], phase=PHASE_GROWING, snapshot=snap, peer_prefixes=diverse_pfx
        )
        self.assertEqual(res_no_strong["status"], "pending")

        # All 3 tiers, >= 2 bees per tier, diverse prefixes, 0 harm, NO co-sign needed -> sealed
        res_ok = evaluate_adaptive_seal(imp, verifs, phase=PHASE_GROWING, snapshot=snap, peer_prefixes=diverse_pfx)
        self.assertEqual(res_ok["status"], "sealed")
        self.assertEqual(res_ok["sealed_tiers"], ["mid", "strong", "weak"])

    def test_mature_phase_percentage_quorum_no_cosign_and_per_tier(self) -> None:
        author = Signer.generate()
        imp = _make_imp(author)
        pid = packet_id(imp)
        snap = NetworkSnapshot(active_bees=300, distinct_prefixes=60, sustained_diverse_days=30)

        # 5% of 300 = 15 bees required. 10 bees is not enough.
        bees_16 = [(Signer.generate(), "weak" if i % 2 == 0 else "mid") for i in range(16)]
        verifs_16 = [_make_ver(s, t, pid) for s, t in bees_16]
        prefixes = {s.public: f"203.{i}" for i, (s, _) in enumerate(bees_16)}

        res_10 = evaluate_adaptive_seal(imp, verifs_16[:10], phase=PHASE_MATURE, snapshot=snap, peer_prefixes=prefixes)
        self.assertEqual(res_10["status"], "pending")

        # 16 bees across weak+mid with diverse prefixes, NO co-sign -> sealed for weak+mid only; strong waits
        res_16 = evaluate_adaptive_seal(imp, verifs_16, phase=PHASE_MATURE, snapshot=snap, peer_prefixes=prefixes)
        self.assertEqual(res_16["status"], "sealed")
        self.assertEqual(res_16["sealed_tiers"], ["mid", "weak"])
        self.assertEqual(res_16["waiting_tiers"], ["strong"])
        self.assertFalse(applies_to_tier(res_16, "strong"))

    def test_protected_core_refused_in_all_phases(self) -> None:
        author = Signer.generate()
        maintainer = Signer.generate()
        core_paths = [
            "src/sios/core/chat_router.py",
            "src/sios/cli.py",
            "src/sios/self_improve/apply.py",
            "src/sios/ui/app.py",
        ]
        for rel in core_paths:
            pkt = _make_imp(author, rel_path=rel, content="HACK = True\n")
            pid = packet_id(pkt)
            cosign = sign_maintainer_cosign(maintainer, pid)
            for phase in (PHASE_BOOTSTRAP, PHASE_GROWING, PHASE_MATURE):
                res = evaluate_adaptive_seal(
                    pkt,
                    [],
                    phase=phase,
                    snapshot=NetworkSnapshot(active_bees=300, distinct_prefixes=60, sustained_diverse_days=30),
                    cosigns=[cosign],
                    trusted_maintainers=[maintainer.public],
                )
                self.assertEqual(res["status"], "rejected", f"{rel} must be rejected in {phase}")
                self.assertTrue(any("protected_core_refused" in r for r in res["reasons"]))


class StagedRolloutAndRollbackTests(unittest.TestCase):
    def test_rollout_10pct_cohort_widening_and_auto_rollback(self) -> None:
        author = Signer.generate()
        maintainer = Signer.generate()
        b_w, b_m = Signer.generate(), Signer.generate()
        imp = _make_imp(author, rel_path="src/sios/lab/u110_rollout.py", content="VERSION = 2\n")
        pid = packet_id(imp)
        seal = evaluate_adaptive_seal(
            imp,
            [_make_ver(b_w, "weak", pid), _make_ver(b_m, "mid", pid)],
            phase=PHASE_BOOTSTRAP,
            snapshot=NetworkSnapshot(active_bees=5, distinct_prefixes=2),
            cosigns=[sign_maintainer_cosign(maintainer, pid)],
            trusted_maintainers=[maintainer.public],
        )
        self.assertEqual(seal["status"], "sealed")

        # Roughly 10% of 200 distinct bees are in the initial 10% wave
        in_canary = [f"bee-{i}" for i in range(200) if in_rollout_cohort(f"bee-{i}", pid, 10)]
        not_canary = [f"bee-{i}" for i in range(200) if not in_rollout_cohort(f"bee-{i}", pid, 10)]
        self.assertGreater(len(in_canary), 5)
        self.assertLess(len(in_canary), 38)

        with tempfile.TemporaryDirectory() as td:
            old_home = os.environ.get("SIOS_HOME")
            os.environ["SIOS_HOME"] = str(Path(td) / "sios_home")
            try:
                tree = Path(td) / "tree"
                target_file = tree / "src/sios/lab/u110_rollout.py"
                target_file.parent.mkdir(parents=True, exist_ok=True)
                target_file.write_text("VERSION = 1\n", encoding="utf-8")

                # Healthy canary widens rollout 10% -> 50% -> 100%
                mgr = StagedRolloutManager(AdaptiveQuorumPolicy(rollout_waves=(10, 50, 100), min_canary_reports=1))
                ok_non_canary, _ = mgr.can_apply(pid, bee_id=not_canary[0], tier="mid", seal_result=seal)
                self.assertFalse(ok_non_canary)

                res_good = apply_packet_with_auto_rollback(
                    imp,
                    root=tree,
                    bee_id=in_canary[0],
                    tier="mid",
                    seal_result=seal,
                    rollout=mgr,
                    post_apply_measure=lambda _r: {"worked": True, "score_before": 0.7, "score_after": 0.85, "elapsed_ms": 42.0},
                )
                self.assertTrue(res_good["applied"])
                self.assertFalse(res_good["rolled_back"])
                self.assertEqual(target_file.read_text(encoding="utf-8"), "VERSION = 2\n")
                self.assertEqual(mgr.state(pid, "mid").rollout_pct, 50)

                # Regression case on a fresh tree -> automatic rollback + rollout halted
                tree2 = Path(td) / "tree2"
                target_file2 = tree2 / "src/sios/lab/u110_rollout.py"
                target_file2.parent.mkdir(parents=True, exist_ok=True)
                target_file2.write_text("VERSION = 1\n", encoding="utf-8")

                mgr2 = StagedRolloutManager(AdaptiveQuorumPolicy(rollout_waves=(10, 50, 100), min_canary_reports=1))
                res_bad = apply_packet_with_auto_rollback(
                    imp,
                    root=tree2,
                    bee_id=in_canary[0],
                    tier="mid",
                    seal_result=seal,
                    rollout=mgr2,
                    post_apply_measure=lambda _r: {"worked": False, "score_before": 0.8, "score_after": 0.5, "elapsed_ms": 95.0},
                )
                self.assertFalse(res_bad["applied"])
                self.assertTrue(res_bad["rolled_back"])
                self.assertEqual(target_file2.read_text(encoding="utf-8"), "VERSION = 1\n")
                self.assertTrue(mgr2.state(pid, "mid").halted)
                ok_after_halt, _ = mgr2.can_apply(pid, bee_id=in_canary[1], tier="mid", seal_result=seal)
                self.assertFalse(ok_after_halt)
            finally:
                if old_home is None:
                    os.environ.pop("SIOS_HOME", None)
                else:
                    os.environ["SIOS_HOME"] = old_home


class PrivacyScrubAndReceiptTests(unittest.TestCase):
    def test_verification_privacy_scrub_and_weekly_receipt(self) -> None:
        cleaned = sanitize_verification_metrics(
            {
                "target": "abc123",
                "verdict": "pass",
                "score_before": 0.71,
                "score_after": 0.88,
                "elapsed_ms": 54.3,
                "chat_history": "my secret prompt",
                "user_path": "/home/alex/secret.txt",
                "email": "alex@example.com",
            }
        )
        self.assertEqual(set(cleaned.keys()), {"target", "verdict", "worked", "score_before", "score_after", "elapsed_ms"})
        ok_clean, issues_clean = check_verification_privacy(cleaned)
        self.assertTrue(ok_clean, issues_clean)

        ok_dirty, issues_dirty = check_verification_privacy({"target": "abc", "verdict": "pass", "raw_chat": "hello"})
        self.assertFalse(ok_dirty)
        self.assertTrue(any("disallowed_fields" in x for x in issues_dirty))

        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "home"
            base.mkdir(parents=True, exist_ok=True)
            sec = ants_privacy_receipt_section(base_dir=base)
            self.assertTrue(sec["ants_default_off"])
            self.assertTrue(sec["pii_clean"])
            aq = sec["adaptive_quorum"]
            self.assertEqual(aq["shared_fields_allowlist"], ["test_scores", "timing_ms", "hardware_tier", "worked_verdict"])
            self.assertFalse(aq["personal_data_shared"])
            self.assertFalse(aq["files_or_chats_shared"])
            self.assertTrue(aq["opt_in_default_off"])
            self.assertFalse(aq["protected_core_via_ants"])

            receipt = build_weekly_receipt(base_dir=base)
            self.assertIn("adaptive_quorum", receipt["payload"]["ants_privacy_proof"])


class FiveNodeVirtualUDPSwarmEndToEndTests(unittest.TestCase):
    def test_five_node_udp_swarm_proposal_to_per_tier_seal_and_staged_rollout(self) -> None:
        """5-node local virtual UDP swarm: proposal -> P2P sync -> per-tier adaptive seal -> staged rollout."""

        async def _run() -> None:
            with tempfile.TemporaryDirectory() as td:
                p = Path(td)
                old_home = os.environ.get("SIOS_HOME")
                os.environ["SIOS_HOME"] = str(p / "sios_home")
                try:
                    tiers = ["mid", "weak", "mid", "mid", "strong"]
                    nodes = [
                        AntsNode(port=0, level="full", data_dir=p / f"n{i}", run_goal_sandbox=False)
                        for i in range(5)
                    ]
                    for nd in nodes:
                        await nd.start()

                    try:
                        seed = nodes[0]
                        for nd in nodes[1:]:
                            await nd.bootstrap(seeds=[seed.addr], use_cache=False)

                        # 1. Node 0 (mid) proposes a non-core lab improvement over real local UDP
                        imp = _make_imp(
                            seed.signer,
                            tier=tiers[0],
                            rel_path="src/sios/lab/u110_swarm_demo.py",
                            content="IMPROVED = True\n",
                            title="Swarm U110 demo",
                        )
                        pid = packet_id(imp)
                        pub = await seed.publish_packet(imp)
                        self.assertTrue(pub["published"])

                        # 2. Nodes 1..4 sync the proposal over UDP + Noise_XX
                        for nd in nodes[1:]:
                            await nd.sync_once(force=True)
                        ok_synced = await _wait_until(lambda: all(pid in nd.packets for nd in nodes[1:]), timeout_s=3.0)
                        self.assertTrue(ok_synced, "all 4 peers should receive the improvement packet over UDP")

                        # 3. Node 1 (weak) and Node 2 (mid) verify locally and publish privacy-safe verdicts
                        v1 = _make_ver(nodes[1].signer, "weak", pid, score_before=0.70, score_after=0.86, elapsed_ms=110.0)
                        v2 = _make_ver(nodes[2].signer, "mid", pid, score_before=0.72, score_after=0.89, elapsed_ms=85.0)
                        v1_pub = await nodes[1].publish_packet(v1)
                        v2_pub = await nodes[2].publish_packet(v2)
                        self.assertTrue(v1_pub["published"] and v2_pub["published"])

                        for nd in nodes:
                            await nd.sync_once(force=True)
                        v_ids = {packet_id(v1), packet_id(v2)}
                        ok_verifs = await _wait_until(
                            lambda: all(v_ids.issubset(nd.packets.keys()) for nd in (nodes[3], nodes[4])),
                            timeout_s=3.0,
                        )
                        self.assertTrue(ok_verifs, "verifications should propagate across the 5-node UDP swarm")

                        # 4. Evaluate adaptive quorum in bootstrap phase on Node 3 (mid) & Node 4 (strong)
                        collected = [
                            pkt for pkt in nodes[3].packets.values()
                            if pkt.get("type") == "verification" and pkt.get("body", {}).get("target") == pid
                        ]
                        snap = NetworkSnapshot(active_bees=5, distinct_prefixes=2)
                        maintainer = Signer.generate()

                        # Without maintainer co-sign -> not sealed
                        unsealed = evaluate_adaptive_seal(
                            imp, collected, phase=PHASE_BOOTSTRAP, snapshot=snap, cosigns=[], trusted_maintainers=[maintainer.public]
                        )
                        self.assertEqual(unsealed["status"], "pending")

                        # With maintainer co-sign -> sealed for weak & mid only; strong (Node 4) waits
                        cosign = sign_maintainer_cosign(maintainer, pid)
                        sealed = evaluate_adaptive_seal(
                            imp, collected, phase=PHASE_BOOTSTRAP, snapshot=snap, cosigns=[cosign], trusted_maintainers=[maintainer.public]
                        )
                        self.assertEqual(sealed["status"], "sealed")
                        self.assertEqual(sealed["sealed_tiers"], ["mid", "weak"])
                        self.assertFalse(applies_to_tier(sealed, "strong"))

                        # 5. Staged rollout: canary applies -> healthy post-apply widens wave -> Node 3 (mid) applies; Node 4 (strong) still blocked
                        mgr = StagedRolloutManager(AdaptiveQuorumPolicy(rollout_waves=(10, 100), min_canary_reports=1))
                        canary_id = next(f"canary-{i}" for i in range(500) if rollout_bucket(f"canary-{i}", pid) < 10)
                        node3_id = nodes[3].signer.node_id

                        tree_canary = p / "tree_canary"
                        f_canary = tree_canary / "src/sios/lab/u110_swarm_demo.py"
                        f_canary.parent.mkdir(parents=True, exist_ok=True)
                        f_canary.write_text("IMPROVED = False\n", encoding="utf-8")

                        r_canary = apply_packet_with_auto_rollback(
                            imp,
                            root=tree_canary,
                            bee_id=canary_id,
                            tier="mid",
                            seal_result=sealed,
                            rollout=mgr,
                            post_apply_measure=lambda _r: {"worked": True, "score_before": 0.72, "score_after": 0.89, "elapsed_ms": 60.0},
                        )
                        self.assertTrue(r_canary["applied"])
                        self.assertEqual(mgr.state(pid, "mid").rollout_pct, 100)

                        # Now Node 3 (mid) can apply after wave widened to 100%
                        ok_n3, _ = mgr.can_apply(pid, bee_id=node3_id, tier="mid", seal_result=sealed)
                        self.assertTrue(ok_n3)

                        # Node 4 (strong) is STILL blocked by per-tier applicability
                        ok_n4, why_n4 = mgr.can_apply(pid, bee_id=nodes[4].signer.node_id, tier="strong", seal_result=sealed)
                        self.assertFalse(ok_n4)
                        self.assertIn("not sealed for tier strong", why_n4)

                        # 6. Verify every node's privacy ledger is intact with 0 unlogged bytes
                        for nd in nodes:
                            ver = nd.verify_privacy_ledger()
                            self.assertTrue(ver["ok"], ver)
                            self.assertEqual(ver["unlogged_bytes"], 0)
                    finally:
                        for nd in nodes:
                            await nd.stop()
                finally:
                    if old_home is None:
                        os.environ.pop("SIOS_HOME", None)
                    else:
                        os.environ["SIOS_HOME"] = old_home

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
