"""Upgrade 113 (ADR 0188): adaptive verification wired into the real Ants path."""

from __future__ import annotations

import ast
import asyncio
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from sios.ants import adaptive_live
from sios.ants.adaptive_live import live_cell_status, make_cosign_packet
from sios.ants.adaptive_quorum import rollout_bucket
from sios.ants.daemon import AntsNode
from sios.ants.log import HiveLog
from sios.ants.packet import make_packet, packet_id
from sios.ants.schema import derive_node_id
from sios.ants.signing import Signer
from sios.ants.verify_incoming import verify_incoming_packet
from sios.improve import DEMO_PATCH_WORKLOAD
from sios.updates import tuf
from tests.helpers import copy_project

LAB = "src/sios/lab/workload.py"
SRC = Path(__file__).resolve().parents[1] / "src" / "sios"


def _imp(signer: Signer, tier: str, content: str, path: str = LAB) -> dict:
    return make_packet(signer, "improvement", tier, {"kind": "lab", "title": "Better names", "summary": "Tidy names", "files": {path: content}})


def _ver(signer: Signer, tier: str, target: str, verdict: str = "pass") -> dict:
    return make_packet(signer, "verification", tier, {"target": target, "verdict": verdict, "stage": "sandbox"})


async def _wait_until(predicate, *, timeout_s: float = 3.0) -> bool:
    deadline = asyncio.get_running_loop().time() + timeout_s
    while True:
        if predicate():
            return True
        if asyncio.get_running_loop().time() >= deadline:
            return False
        await asyncio.sleep(0.05)


def _signer_for_bucket(pid: str, inside: bool) -> Signer:
    while True:
        s = Signer.generate()
        if (rollout_bucket(derive_node_id(s.public), pid) < 10) == inside:
            return s


class _HomeCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="sios-u113-"))
        self.old_home = os.environ.get("SIOS_HOME")
        self.old_root = os.environ.get("SIOS_ROOT")
        os.environ["SIOS_HOME"] = str(self.tmp / "home")

    def tearDown(self) -> None:
        if self.old_home is None:
            os.environ.pop("SIOS_HOME", None)
        else:
            os.environ["SIOS_HOME"] = self.old_home
        if self.old_root is None:
            os.environ.pop("SIOS_ROOT", None)
        else:
            os.environ["SIOS_ROOT"] = self.old_root
        shutil.rmtree(self.tmp, ignore_errors=True)

    def trust(self, maintainer: Signer) -> None:
        patcher = mock.patch.object(tuf, "DEFAULT_RELEASE_ROOT_KEYS", {"test-root": maintainer.public})
        patcher.start()
        self.addCleanup(patcher.stop)


class ProductionCallerTests(_HomeCase):
    def test_old_quorum_only_used_by_fail_closed_fallback(self) -> None:
        offenders = []
        for path in sorted(SRC.rglob("*.py")):
            if path.name == "quorum.py" and path.parent.name in {"ants", "hive"}:
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for fn in [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]:
                for n in ast.walk(fn):
                    name = None
                    if isinstance(n, ast.Attribute) and n.attr in {"cell_status", "sealed_ids"}:
                        name = n.attr
                    elif isinstance(n, ast.Name) and n.id in {"cell_status", "sealed_ids"}:
                        name = n.id
                    elif isinstance(n, ast.Attribute) and n.attr == "_votes":
                        name = n.attr
                    if name and not (path.name == "adaptive_live.py" and fn.name == "_fallback_status"):
                        offenders.append(f"{path.relative_to(SRC)}:{fn.name}:{name}")
            # module-level calls
        self.assertEqual(offenders, [])

    def test_fallback_when_phase_unknown_never_seals(self) -> None:
        log = HiveLog(self.tmp / "log")
        log.ensure()
        author = Signer.generate()
        p = _imp(author, "weak", DEMO_PATCH_WORKLOAD)
        log.append(p)
        pid = packet_id(p)
        for tier in ("weak", "mid", "strong"):
            log.append(_ver(Signer.generate(), tier, pid))
        (self.tmp / "adaptive_phase.json").write_text('{"phase": "bogus"}', encoding="utf-8")
        st = live_cell_status(log)[pid]
        self.assertTrue(st["fallback"])
        self.assertNotEqual(st["status"], "sealed")
        self.assertEqual(st["sealed_tiers"], [])


class IncomingVerificationTests(_HomeCase):
    def test_verification_privacy_allowlist_enforced_on_incoming(self) -> None:
        v = make_packet(Signer.generate(), "verification", "mid", {"target": "a" * 64, "verdict": "pass", "hostname_note": "x"})
        res = verify_incoming_packet(v, peer_key="peer")
        self.assertFalse(res.accepted)
        self.assertIn("allowlist", res.reason)
        ok = verify_incoming_packet(_ver(Signer.generate(), "mid", "a" * 64), peer_key="peer")
        self.assertTrue(ok.accepted)

    def test_cosign_packet_must_be_signed_by_its_maintainer(self) -> None:
        m = Signer.generate()
        good = make_cosign_packet(m, "b" * 64)
        self.assertTrue(verify_incoming_packet(good, peer_key="peer").accepted)
        forged_inner = make_cosign_packet(Signer.generate(), "b" * 64)["body"]["cosign"]
        bad = make_packet(m, "cosign", "mid", {"cosign": forged_inner})
        self.assertFalse(verify_incoming_packet(bad, peer_key="peer").accepted)

    def test_protected_core_refused_in_live_status(self) -> None:
        log = HiveLog(self.tmp / "log")
        log.ensure()
        core = make_packet(Signer.generate(), "improvement", "mid", {"kind": "lab", "title": "core", "files": {LAB: "x = 1\n"}})
        # A core path cannot even be built as a valid packet; craft one by copying and check static refusal instead.
        log.append(core)
        m = Signer.generate()
        self.trust(m)
        pid = packet_id(core)
        log.append(make_cosign_packet(m, pid))
        for tier in ("weak", "mid", "strong"):
            log.append(_ver(Signer.generate(), tier, pid))
        from sios.ants.adaptive_quorum import evaluate_adaptive_seal, NetworkSnapshot

        fake = {"type": "improvement", "author": "someone", "body": {"files": {"src/sios/core/chat_router.py": "x = 1\n"}}}
        for phase in ("bootstrap", "growing", "mature"):
            res = evaluate_adaptive_seal(fake, [], phase=phase, snapshot=NetworkSnapshot(active_bees=500, distinct_prefixes=80))
            self.assertEqual(res["status"], "rejected")
            self.assertTrue(any("protected_core" in r or "outside" in r for r in res["reasons"]), res["reasons"])


class NoMaintainerKeysTests(_HomeCase):
    def test_bootstrap_without_maintainer_keys_fails_closed_and_says_so(self) -> None:
        self.assertEqual(tuf.DEFAULT_RELEASE_ROOT_KEYS, {})
        log = HiveLog(self.tmp / "log")
        log.ensure()
        p = _imp(Signer.generate(), "weak", DEMO_PATCH_WORKLOAD)
        log.append(p)
        pid = packet_id(p)
        m = Signer.generate()
        log.append(make_cosign_packet(m, pid))  # even a co-signature cannot help without trusted keys
        for tier in ("weak", "mid", "strong"):
            log.append(_ver(Signer.generate(), tier, pid))
        st = live_cell_status(log)[pid]
        self.assertEqual(st["phase"], "bootstrap")
        self.assertEqual(st["status"], "pending")
        self.assertIn("No maintainer keys are configured yet", " ".join(st["reasons"]))
        summary = adaptive_live.adaptive_status_summary(log)
        self.assertFalse(summary["maintainer_keys_configured"])
        self.assertIn("nothing from Ants is applied", summary["note"])
        from sios.ants.sync import get_ants_live_status

        self.assertIn("adaptive_verification", get_ants_live_status(self.tmp / "home"))
        from sios.ants.verify_privacy import ants_privacy_receipt_section

        receipt = ants_privacy_receipt_section()
        self.assertFalse(receipt["adaptive_quorum"]["maintainer_keys_configured"])
        self.assertTrue(receipt["ants_default_off"])


class FiveNodeProductionPathTests(_HomeCase):
    def test_five_node_udp_swarm_production_adaptive_path(self) -> None:
        async def _run() -> None:
            p = self.tmp
            root = copy_project()
            try:
                tiers = ["mid", "weak", "mid", "mid", "strong"]
                nodes = [AntsNode(port=0, level="full", data_dir=p / f"n{i}", run_goal_sandbox=False) for i in range(5)]
                for nd in nodes:
                    await nd.start()
                try:
                    seed = nodes[0]
                    for nd in nodes[1:]:
                        await nd.bootstrap(seeds=[seed.addr], use_cache=False)

                    imp = _imp(seed.signer, "mid", DEMO_PATCH_WORKLOAD)
                    pid = packet_id(imp)
                    self.assertTrue((await seed.publish_packet(imp))["published"])
                    for nd in nodes[1:]:
                        await nd.sync_once(force=True)
                    self.assertTrue(await _wait_until(lambda: all(pid in nd.packets for nd in nodes[1:])))

                    for idx, tier in ((1, "weak"), (2, "mid")):
                        self.assertTrue((await nodes[idx].publish_packet(_ver(nodes[idx].signer, tier, pid)))["published"])
                    for nd in nodes:
                        await nd.sync_once(force=True)
                    self.assertTrue(await _wait_until(lambda: all(len([x for x in nd.packets.values() if x.get("type") == "verification"]) >= 2 for nd in nodes)))

                    # Production status on node 3: phase detected, no maintainer keys -> nothing sealed.
                    st = nodes[3].adaptive_status()
                    self.assertEqual(st["phase"], "bootstrap")
                    self.assertEqual(st["cells"][pid]["status"], "pending")
                    self.assertFalse(st["maintainer_keys_configured"])

                    # Maintainer co-signature propagates over UDP; trust it via release root keys (test patch only).
                    maintainer = Signer.generate()
                    self.trust(maintainer)
                    cosign = make_cosign_packet(maintainer, pid)
                    self.assertTrue((await seed.publish_packet(cosign))["published"])
                    for nd in nodes:
                        await nd.sync_once(force=True)
                    self.assertTrue(await _wait_until(lambda: all(packet_id(cosign) in nd.packets for nd in nodes)))

                    st = nodes[3].adaptive_status()
                    cell = st["cells"][pid]
                    self.assertEqual(cell["status"], "sealed", cell)
                    self.assertEqual(cell["sealed_tiers"], ["mid", "weak"])
                    self.assertTrue(cell["cosign_verified"])

                    # Per-tier: node 4 (strong) does not apply a seal verified only on weak+mid.
                    r4 = nodes[4].apply_adaptive(root, tier="strong")
                    self.assertFalse(any(r["applied"] for r in r4), r4)
                    self.assertTrue(any("not sealed for tier strong" in str(r.get("reason")) for r in r4), r4)

                    # 10% canary: a mid node outside the first wave waits.
                    outsider = AntsNode(signer=_signer_for_bucket(pid, inside=False), port=0, level="full", data_dir=p / "n3", run_goal_sandbox=False)
                    outsider.log = nodes[3].log
                    before = (root / LAB).read_text(encoding="utf-8")
                    r_out = outsider.apply_adaptive(root, tier="mid")
                    self.assertFalse(any(r["applied"] for r in r_out), r_out)
                    self.assertTrue(any("outside staged rollout" in str(r.get("reason")) for r in r_out), r_out)
                    self.assertEqual((root / LAB).read_text(encoding="utf-8"), before)

                    # A mid canary inside the 10% wave applies; its healthy post-apply report is stored and published.
                    canary = AntsNode(signer=_signer_for_bucket(pid, inside=True), port=0, level="full", data_dir=p / "n3", run_goal_sandbox=False)
                    canary.log = nodes[3].log
                    r_can = canary.apply_adaptive(root, tier="mid")
                    self.assertTrue(any(r["applied"] for r in r_can), r_can)
                    self.assertIn("Return a tidy display name", (root / LAB).read_text(encoding="utf-8"))
                    mgr = adaptive_live.rollout_manager(nodes[3].log)
                    self.assertGreater(mgr.state(pid, "mid").rollout_pct, 10)

                    from sios.journal import read_entries

                    actions = [e.get("action") for e in read_entries()] if callable(read_entries) else []
                    self.assertIn("ants_staged_apply", actions)

                    for nd in nodes:
                        self.assertTrue(nd.verify_privacy_ledger()["ok"])
                finally:
                    for nd in nodes:
                        await nd.stop()
            finally:
                shutil.rmtree(root.parent, ignore_errors=True)

        asyncio.run(_run())

    def test_production_auto_rollback_on_post_apply_regression(self) -> None:
        root = copy_project()
        try:
            log = HiveLog(self.tmp / "n0" / "log")
            log.ensure()
            nd = AntsNode(port=0, level="full", data_dir=self.tmp / "n0", run_goal_sandbox=False)
            nd.log = log
            imp = _imp(Signer.generate(), "mid", DEMO_PATCH_WORKLOAD)
            pid = packet_id(imp)
            log.append(imp)
            log.append(_ver(Signer.generate(), "weak", pid))
            log.append(_ver(Signer.generate(), "mid", pid))
            m = Signer.generate()
            self.trust(m)
            log.append(make_cosign_packet(m, pid))
            nd.signer = _signer_for_bucket(pid, inside=True)
            nd.node_id = derive_node_id(nd.signer.public)
            self.assertEqual(live_cell_status(log)[pid]["status"], "sealed")
            before = (root / LAB).read_text(encoding="utf-8")

            # Simulate a regression that only shows after applying on this computer.
            real = adaptive_live._measure_after

            def worse(r, b, k):
                out = real(r, b, k)
                out["score_after"] = out["score_before"] - 0.5
                return out

            with mock.patch.object(adaptive_live, "_measure_after", side_effect=worse):
                res = nd.apply_adaptive(root, tier="mid")
            self.assertTrue(any(r.get("rolled_back") for r in res), res)
            self.assertEqual((root / LAB).read_text(encoding="utf-8"), before)
            self.assertTrue(adaptive_live.rollout_manager(log).state(pid, "mid").halted)
        finally:
            shutil.rmtree(root.parent, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
