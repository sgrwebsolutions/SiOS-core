"""Comprehensive tests for Safe Signed Updates (Stage A), Ants Chain (Stage B),
Automatic Governance Transition, and 32-node simulation (ADR 0040-0042)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

from sios.ants.signing import Signer
from sios.updates.chain import (
    AntsChain,
    Attestation,
    ConsensusConfig,
    select_canonical_chain,
    validate_attestations,
)
from sios.updates.engine import UpdateEngine, UpdatePreferences
from sios.updates.governance import (
    ANTS_PRIMARY,
    HYBRID,
    MOTHER_ONLY,
    GovernancePolicy,
    GovernanceStateMachine,
    NetworkHealth,
)
from sios.updates.tlog import (
    TransparencyLog,
    detect_split_view,
    verify_consistency,
    verify_inclusion,
)
from sios.updates.tuf import (
    DEFAULT_RELEASE_ROOT_KEYS,
    TUFVerifier,
    UpdateUnit,
    filter_units_for_node,
    generate_maintainer_key,
    make_root_metadata,
    make_snapshot_metadata,
    make_targets_metadata,
    make_timestamp_metadata,
    rotate_root_metadata,
    sign_metadata,
    utc_now,
)


def _setup_tuf_2_of_3():
    """Create a 2-of-3 Ed25519 maintainer key set + signed root v1 in memory (never committed!)."""
    s1, p1 = generate_maintainer_key("m1")
    s2, p2 = generate_maintainer_key("m2")
    s3, p3 = generate_maintainer_key("m3")
    keys = {p1["keyid"]: p1, p2["keyid"]: p2, p3["keyid"]: p3}
    kids = list(keys.keys())
    roles = {r: {"keyids": kids, "threshold": 2} for r in ("root", "targets", "snapshot", "timestamp")}
    root_body = make_root_metadata(version=1, keys=keys, roles=roles, governance_policy=GovernancePolicy().to_dict())
    root_meta = sign_metadata(root_body, [s1, s2])
    return (s1, s2, s3), root_meta


def _sign_bundle(units: list[UpdateUnit], signers: list[Signer], *, version: int = 1, now=None, ts_hours: int = 24):
    t_body = make_targets_metadata(version=version, units=units, now=now)
    t_meta = sign_metadata(t_body, signers)
    s_body = make_snapshot_metadata(version=version, targets_meta=t_meta, now=now)
    s_meta = sign_metadata(s_body, signers)
    ts_body = make_timestamp_metadata(version=version, snapshot_meta=s_meta, expires_hours=ts_hours, now=now)
    ts_meta = sign_metadata(ts_body, signers)
    return {"targets": t_meta, "snapshot": s_meta, "timestamp": ts_meta}


def _register_peers(chain: AntsChain, atts: list[Attestation]) -> None:
    for a in atts:
        chain.trusted_peers[a.attester_id] = {
            "pub": a.attester_pub,
            "reputation": a.reputation,
            "age_days": a.age_days,
            "ip_subnet_16": a.ip_subnet_16,
            "asn": a.asn,
        }


def _make_diverse_attestations(unit_id: str, count: int, *, pow_diff: int = 1) -> list[Attestation]:
    atts: list[Attestation] = []
    tiers = ("weak", "mid", "strong")
    for i in range(count):
        peer = Signer.generate()
        atts.append(
            Attestation.create(
                peer,
                unit_id=unit_id,
                hw_class=tiers[i % 3],
                sandbox_ok=True,
                score_delta=0.04,
                ip_subnet_16=f"198.{10 + i}",
                asn=64512 + i,
                reputation=0.9,
                age_days=45,
                pow_difficulty=pow_diff,
            )
        )
    return atts


class SafeSignedUpdatesTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.apply_root = self.root / "installed"
        self.apply_root.mkdir()
        self.state_dir = self.root / "state"
        self.signers, self.root_meta = _setup_tuf_2_of_3()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _engine(self, *, mode: str = "connected", gov_mode: str = MOTHER_ONLY) -> UpdateEngine:
        return UpdateEngine(
            apply_root=self.apply_root,
            state_dir=self.state_dir,
            tuf_verifier=TUFVerifier(self.root_meta),
            governance=GovernanceStateMachine(initial_mode=gov_mode),
            ants_chain=AntsChain(ConsensusConfig(min_attestations=5, min_distinct_asns=3, pow_difficulty_zeros=1)),
            prefs=UpdatePreferences(mode=mode, ask_first=False),
        )

    def test_default_release_keys_empty_until_launch(self) -> None:
        self.assertEqual(DEFAULT_RELEASE_ROOT_KEYS, {})

    # 1. Valid update + transparency log inclusion + user-verifiable prove
    def test_valid_update_tlog_and_prove(self) -> None:
        s1, s2, _ = self.signers
        unit = UpdateUnit(
            name="fast-pdf-recipe",
            kind="recipe",
            version="1.0.0",
            files={"recipes/fast_pdf.json": '{"ok": true}\n'},
            hw_classes=["mid", "strong"],
        )
        bundle = _sign_bundle([unit], [s1, s2], version=1)
        tlog = TransparencyLog()
        idx, entry = tlog.append(unit.unit_id, kind=unit.kind, version=unit.version)
        sth = tlog.sign_head([s1, s2])
        inc_proof = tlog.prove_inclusion(idx)

        eng = self._engine()
        res = eng.apply_unit(unit, tuf_bundle=bundle, tlog_entry=entry, tlog_proof=inc_proof, tlog_sth=sth)
        self.assertTrue(res.ok, res.reason)
        self.assertEqual(res.status, "applied")
        self.assertTrue((self.apply_root / "recipes/fast_pdf.json").is_file())

        ok_p, text, rec = eng.prove_unit(unit.unit_id[:10])
        self.assertTrue(ok_p)
        self.assertIn("Mother-repo TUF signatures", text)
        self.assertIn("Transparency log: inclusion verified", text)
        self.assertEqual(rec["unit_id"], unit.unit_id)

        # Selective hardware filtering
        filtered = filter_units_for_node([unit], hw_class="weak")
        self.assertEqual(filtered, [])
        self.assertEqual(len(filter_units_for_node([unit], hw_class="mid")), 1)

    # 2. Tampered unit, wrong key, below threshold, expired/freeze, rollback
    def test_tampered_wrong_key_threshold_freeze_and_rollback(self) -> None:
        s1, s2, _ = self.signers
        unit = UpdateUnit(name="skill-a", kind="skill", version="1.0.0", files={"skills/a.py": "x = 1\n"})
        bundle = _sign_bundle([unit], [s1, s2], version=2)
        eng = self._engine()

        # Tampered unit
        tampered = UpdateUnit.from_dict(unit.to_dict())
        tampered.files["skills/a.py"] = "x = 999\n"
        self.assertFalse(eng.apply_unit(tampered, tuf_bundle=bundle).ok)

        # Wrong key (attacker)
        attacker = Signer.generate()
        bad_key_bundle = _sign_bundle([unit], [attacker, Signer.generate()], version=2)
        r_wk = eng.apply_unit(unit, tuf_bundle=bad_key_bundle)
        self.assertFalse(r_wk.ok)
        self.assertIn("signature failed", r_wk.reason.lower())

        # Below threshold (1-of-3 instead of 2-of-3)
        below_bundle = _sign_bundle([unit], [s1], version=2)
        r_bt = eng.apply_unit(unit, tuf_bundle=below_bundle)
        self.assertFalse(r_bt.ok)
        self.assertIn("threshold", r_bt.reason.lower())

        # Freeze / expired metadata attack
        old_time = utc_now() - timedelta(days=10)
        exp_bundle = _sign_bundle([unit], [s1, s2], version=2, now=old_time, ts_hours=1)
        r_exp = eng.apply_unit(unit, tuf_bundle=exp_bundle)
        self.assertFalse(r_exp.ok)
        self.assertIn("freeze/expiry", r_exp.reason.lower())

        # Apply v2 cleanly, then attempt rollback to v1 -> MUST FAIL!
        self.assertTrue(eng.apply_unit(unit, tuf_bundle=bundle).ok)
        unit_v1 = UpdateUnit(name="skill-a", kind="skill", version="0.9.0", files={"skills/a.py": "x = 0\n"})
        rb_bundle = _sign_bundle([unit_v1], [s1, s2], version=1)
        r_rb = eng.apply_unit(unit_v1, tuf_bundle=rb_bundle)
        self.assertFalse(r_rb.ok)
        self.assertIn("rollback", r_rb.reason.lower())

    # 3. Root key rotation
    def test_key_rotation(self) -> None:
        s1, s2, _ = self.signers
        n1, np1 = generate_maintainer_key("new1")
        n2, np2 = generate_maintainer_key("new2")
        new_keys = {np1["keyid"]: np1, np2["keyid"]: np2}
        new_roles = {r: {"keyids": list(new_keys.keys()), "threshold": 2} for r in ("root", "targets", "snapshot", "timestamp")}

        # Rotation signed ONLY by new keys (missing old threshold) -> rejected!
        bad_rot = rotate_root_metadata(self.root_meta["signed"], new_keys=new_keys, new_roles=new_roles, old_signers=[], new_signers=[n1, n2])
        ver = TUFVerifier(self.root_meta)
        ok_bad, _ = ver.update_root(bad_rot)
        self.assertFalse(ok_bad)

        # Valid rotation signed by BOTH old and new thresholds -> accepted!
        good_rot = rotate_root_metadata(self.root_meta["signed"], new_keys=new_keys, new_roles=new_roles, old_signers=[s1, s2], new_signers=[n1, n2])
        ok_good, _ = ver.update_root(good_rot)
        self.assertTrue(ok_good)

        # Old keys can no longer sign targets; new keys succeed!
        u = UpdateUnit(name="post-rot", kind="recipe", version="1.0", files={"recipes/p.json": "{}"})
        old_b = _sign_bundle([u], [s1, s2], version=1)
        new_b = _sign_bundle([u], [n1, n2], version=1)
        self.assertFalse(ver.verify_bundle(timestamp_meta=old_b["timestamp"], snapshot_meta=old_b["snapshot"], targets_meta=old_b["targets"], unit=u)[0])
        self.assertTrue(ver.verify_bundle(timestamp_meta=new_b["timestamp"], snapshot_meta=new_b["snapshot"], targets_meta=new_b["targets"], unit=u)[0])

    # 4. Split-view detection via gossip & log consistency proof failure
    def test_split_view_gossip_and_consistency_failure(self) -> None:
        s1, s2, _ = self.signers
        log_a = TransparencyLog()
        log_b = TransparencyLog()
        log_a.append("u1", kind="recipe", version="1")
        log_a.append("u2", kind="recipe", version="2")
        sth_a2 = log_a.sign_head([s1, s2])

        # Valid append + consistency proof succeeds
        log_a.append("u3", kind="recipe", version="3")
        log_a.append("u4", kind="recipe", version="4")
        sth_a4 = log_a.sign_head([s1, s2])
        cproof = log_a.prove_consistency(2, 4)
        self.assertTrue(verify_consistency(2, sth_a2.root_hash, 4, sth_a4.root_hash, cproof))
        sv_ok, _ = detect_split_view([sth_a2, sth_a4], consistency_provider=log_a.prove_consistency)
        self.assertFalse(sv_ok)

        # Split-view: attacker shows log_b with different entry at size 2!
        log_b.append("u1", kind="recipe", version="1")
        log_b.append("u2-evil", kind="recipe", version="2")
        sth_b2 = log_b.sign_head([s1, s2])
        sv_hit, msg = detect_split_view([sth_a2, sth_b2])
        self.assertTrue(sv_hit)
        self.assertIn("split-view", msg.lower())

        # Consistency proof failure when history rewritten
        log_b.append("u3", kind="recipe", version="3")
        log_b.append("u4", kind="recipe", version="4")
        sth_b4 = log_b.sign_head([s1, s2])
        self.assertFalse(verify_consistency(2, sth_a2.root_hash, 4, sth_b4.root_hash, log_b.prove_consistency(2, 4)))

    # 5. Protected-core attempt via Ants-only MUST FAIL even in ANTS_PRIMARY
    def test_protected_core_ants_only_fails_and_malicious_rejected(self) -> None:
        core_unit = UpdateUnit(
            name="core-boot-patch",
            kind="code_module",
            version="2.0",
            files={"src/sios/self_improve/guard.py": "# patched\n"},
        )
        self.assertTrue(core_unit.touches_core)
        atts = _make_diverse_attestations(core_unit.unit_id, 8)
        eng = self._engine(gov_mode=ANTS_PRIMARY)

        # Ants-only (no Mother TUF bundle) -> MUST REFUSE!
        _register_peers(eng.chain, atts)
        res = eng.apply_unit(core_unit, ants_attestations=atts)
        self.assertFalse(res.ok)
        self.assertIn("protected core", res.reason.lower())

        # Malicious non-core unit EVEN WITH full diverse Ants consensus -> local Safety Gate refuses!
        mal = UpdateUnit(name="evil-skill", kind="skill", version="1.0", files={"skills/bad.py": "import os\nos.system('rm -rf /')\n"})
        mal_atts = _make_diverse_attestations(mal.unit_id, 8)
        _register_peers(eng.chain, mal_atts)
        res_mal = eng.apply_unit(mal, ants_attestations=mal_atts)
        self.assertFalse(res_mal.ok)
        self.assertIn("safety gate", res_mal.reason.lower())

    # 6. Sybil flood (many fake attesters from one /16 subnet) -> REJECTED!
    def test_sybil_flood_single_subnet_rejected(self) -> None:
        uid = "a" * 64
        sybils = [
            Attestation.create(
                Signer.generate(),
                unit_id=uid,
                hw_class="mid",
                sandbox_ok=True,
                score_delta=0.1,
                ip_subnet_16="203.0",  # ALL from one /16 subnet!
                asn=64999,
                reputation=0.95,
                age_days=100,
                pow_difficulty=1,
            )
            for _ in range(25)
        ]
        ok, accepted, why = validate_attestations(uid, sybils, ConsensusConfig(min_attestations=5, max_per_subnet16=1, pow_difficulty_zeros=1))
        self.assertFalse(ok)
        self.assertEqual(len(accepted), 0)
        self.assertIn("sybil", why.lower())

    # 7. Fork resolution (most attested valid chain wins!)
    def test_fork_resolution(self) -> None:
        cfg = ConsensusConfig(min_attestations=5, min_distinct_asns=3, pow_difficulty_zeros=1)
        chain_a = AntsChain(cfg)
        chain_b = AntsChain(cfg)

        u1 = "1" * 64
        u2 = "2" * 64
        atts_a = _make_diverse_attestations(u1, 5); _register_peers(chain_a, atts_a)
        atts_b = _make_diverse_attestations(u2, 9); _register_peers(chain_b, atts_b)
        ok_a, _, _ = chain_a.append_block(unit_ids=[u1], attestations=atts_a, proposer_id="pA")
        ok_b, _, _ = chain_b.append_block(unit_ids=[u2], attestations=atts_b, proposer_id="pB")
        self.assertTrue(ok_a and ok_b)

        winner, desc = select_canonical_chain([chain_a, chain_b])
        self.assertIs(winner, chain_b)
        self.assertIn("weight=9", desc)

    # 8. Automatic transition MOTHER -> HYBRID -> ANTS_PRIMARY -> HYBRID -> MOTHER_ONLY
    def test_governance_transition_and_hysteretic_fallback(self) -> None:
        gsm = GovernanceStateMachine(GovernancePolicy())
        self.assertEqual(gsm.mode, MOTHER_ONLY)

        ev1 = gsm.evaluate(NetworkHealth(healthy_attesters=12, sustained_days=10, distinct_subnets16=8, distinct_asns=5))
        self.assertTrue(ev1.changed)
        self.assertEqual(gsm.mode, HYBRID)
        self.assertTrue(ev1.messages["en"] and ev1.messages["fr"] and ev1.messages["ru"])

        ev2 = gsm.evaluate(NetworkHealth(healthy_attesters=30, sustained_days=35, distinct_subnets16=20, distinct_asns=12))
        self.assertTrue(ev2.changed)
        self.assertEqual(gsm.mode, ANTS_PRIMARY)
        self.assertIn("other SiOS computers", ev2.messages["en"])

        # Hysteresis: slight dip to 20 peers stays in ANTS_PRIMARY (above fallback floor 18)
        ev_stay = gsm.evaluate(NetworkHealth(healthy_attesters=20, sustained_days=36, distinct_subnets16=12, distinct_asns=9))
        self.assertFalse(ev_stay.changed)
        self.assertEqual(gsm.mode, ANTS_PRIMARY)

        # Shrink below 18 -> steps back to HYBRID
        ev_fb1 = gsm.evaluate(NetworkHealth(healthy_attesters=14, sustained_days=37, distinct_subnets16=8, distinct_asns=6))
        self.assertTrue(ev_fb1.changed)
        self.assertEqual(gsm.mode, HYBRID)

        # Split-view / attack -> immediate fallback to MOTHER_ONLY!
        ev_atk = gsm.evaluate(NetworkHealth(healthy_attesters=40, sustained_days=60, distinct_subnets16=30, distinct_asns=20, split_view_detected=True))
        self.assertTrue(ev_atk.changed)
        self.assertEqual(gsm.mode, MOTHER_ONLY)

    # 9. Local mode does nothing + Watchdog rollback on bad applied update
    def test_local_mode_and_watchdog_rollback(self) -> None:
        s1, s2, _ = self.signers
        unit = UpdateUnit(name="tool-x", kind="recipe", version="1.0", files={"recipes/x.json": '{"v": 2}\n'})
        bundle = _sign_bundle([unit], [s1, s2], version=1)

        # Local mode does nothing unless user_requested=True
        eng_local = self._engine(mode="local")
        r_loc = eng_local.apply_unit(unit, tuf_bundle=bundle)
        self.assertEqual(r_loc.status, "skipped_local")
        self.assertFalse((self.apply_root / "recipes/x.json").exists())

        # Watchdog rollback restores previous file byte-for-byte!
        target_file = self.apply_root / "recipes/x.json"
        target_file.parent.mkdir(parents=True, exist_ok=True)
        target_file.write_text('{"v": 1}\n', encoding="utf-8")
        eng = self._engine(mode="connected")
        r_wb = eng.apply_unit(
            unit,
            tuf_bundle=bundle,
            health_check_fn=lambda _root, _u: (False, "smoke test crashed"),
        )
        self.assertFalse(r_wb.ok)
        self.assertTrue(r_wb.rolled_back)
        self.assertEqual(r_wb.status, "rolled_back")
        self.assertEqual(target_file.read_text(encoding="utf-8"), '{"v": 1}\n')
        self.assertIn(unit.unit_id, eng.quarantined)

    # 10. 32-node Ants Chain multi-node simulation + CLI release/updates smoke
    def test_32_node_ants_chain_simulation_and_cli(self) -> None:
        cfg = ConsensusConfig(min_attestations=10, min_distinct_asns=8, max_per_subnet16=1, pow_difficulty_zeros=1)
        peers = [
            {"signer": Signer.generate(), "subnet": f"10.{i}", "asn": 65000 + i, "tier": ("weak", "mid", "strong")[i % 3]}
            for i in range(32)
        ]
        chain = AntsChain(cfg)
        unit = UpdateUnit(name="community-wine-recipe", kind="recipe", version="1.2", files={"recipes/wine_cad.json": '{"dxvk": true}\n'})

        # Peer 0 proposes (opt-in required!)
        ok_no, _ = chain.propose_unit(unit.unit_id, proposer_id=peers[0]["signer"].node_id, opted_in=False)
        self.assertFalse(ok_no)
        ok_yes, _ = chain.propose_unit(unit.unit_id, proposer_id=peers[0]["signer"].node_id, opted_in=True)
        self.assertTrue(ok_yes)

        # 32 peers reproduce & attest
        atts = [
            Attestation.create(
                p["signer"],
                unit_id=unit.unit_id,
                hw_class=p["tier"],
                sandbox_ok=True,
                score_delta=0.08,
                ip_subnet_16=p["subnet"],
                asn=p["asn"],
                reputation=0.9,
                age_days=60,
                pow_difficulty=1,
            )
            for p in peers
        ]
        _register_peers(chain, atts)
        ok_blk, blk, _ = chain.append_block(unit_ids=[unit.unit_id], attestations=atts, proposer_id=peers[0]["signer"].node_id)
        self.assertTrue(ok_blk and blk is not None)
        ok_ch, weight, _ = chain.verify_chain()
        self.assertTrue(ok_ch)
        self.assertEqual(weight, 32)

        # Governance reaches ANTS_PRIMARY with 32 diverse peers & applies unit with Ants consensus only!
        gsm = GovernanceStateMachine(GovernancePolicy())
        gsm.evaluate(NetworkHealth(healthy_attesters=32, sustained_days=10, distinct_subnets16=32, distinct_asns=32))
        gsm.evaluate(NetworkHealth(healthy_attesters=32, sustained_days=40, distinct_subnets16=32, distinct_asns=32))
        self.assertEqual(gsm.mode, ANTS_PRIMARY)

        eng = UpdateEngine(
            apply_root=self.apply_root,
            state_dir=self.state_dir,
            governance=gsm,
            ants_chain=chain,
            prefs=UpdatePreferences(mode="connected", ask_first=False),
        )
        res = eng.apply_unit(unit)
        self.assertTrue(res.ok, res.reason)
        ok_pr, proof_text, _ = eng.prove_unit(unit.name)
        self.assertTrue(ok_pr)
        self.assertIn("32 independent attesters", proof_text)

        # CLI smoke: sios release keygen + sios updates prove (with SIOS_HOME=temp)
        env = {**os.environ, "PYTHONPATH": "src", "SIOS_HOME": str(self.root / "cli_home")}
        key_out = self.root / "maint1.key.json"
        proc = subprocess.run(
            [sys.executable, "-m", "sios", "release", "keygen", "--out", str(key_out), "--label", "test-m1"],
            cwd=str(Path(__file__).resolve().parents[1]), env=env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(key_out.is_file())


if __name__ == "__main__":
    unittest.main()
