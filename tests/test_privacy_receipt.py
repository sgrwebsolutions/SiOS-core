"""Unit tests for Feature 6: Weekly Privacy Receipt & cross-feature hardening (ADR 0051)."""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from sios.cli import build_parser
from sios.goals.intents import parse_goal_intent
from sios.helper.detector import HelperOffer
from sios.helper.planner import guess_intent
from sios.privacy import (
    ObservedEgress,
    build_weekly_receipt,
    check_egress_allowed,
    cross_check_egress,
    explain_entry,
    export_receipt_html,
    install_weekly_timer,
    load_privacy_policy,
    record_egress,
    save_privacy_policy,
    verify_ledger_chain,
    verify_receipt,
)


class TestWeeklyPrivacyReceipt(unittest.TestCase):
    def test_01_hash_chain_merkle_and_tamper_detection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            record_egress("power", "peer-alpha", 4096, bytes_received=1024, encrypted=True, reason="Borrow transcode", base_dir=base)
            record_egress("updates", "mirror.sios.org", 1280, encrypted=True, reason="TUF timestamp check", base_dir=base)
            rec = build_weekly_receipt(base)
            ok, notes = verify_receipt(rec, base)
            self.assertTrue(ok, notes)
            self.assertEqual(rec["payload"]["total_bytes_sent"], 5376)
            self.assertEqual(rec["payload"]["encrypted_pct"], 100.0)

            # Tamper with ledger byte count -> verify MUST catch it!
            lp = base / "egress_ledger.jsonl"
            lp.write_text(lp.read_text(encoding="utf-8").replace("4096", "4097"), encoding="utf-8")
            ok2, notes2 = verify_receipt(rec, base)
            self.assertFalse(ok2)
            self.assertTrue(any("tamper" in n.lower() for n in notes2), notes2)

    def test_02_observer_catches_rogue_process_and_auto_blocks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            pol = load_privacy_policy(base)
            pol.auto_block_unexplained = True
            save_privacy_policy(pol, base)
            record_egress("power", "127.0.0.1:9001", 5000, process="sios", base_dir=base)
            obs = [
                ObservedEgress(process="sios", destination="127.0.0.1:9001", bytes_sent=5100),
                ObservedEgress(process="rogue_exfil", destination="203.0.113.5:443", bytes_sent=65536),
            ]
            discs = cross_check_egress(obs, base_dir=base)
            self.assertEqual(len(discs), 1)
            self.assertEqual(discs[0].process, "rogue_exfil")
            self.assertTrue(discs[0].auto_blocked)
            self.assertIn("rogue_exfil", load_privacy_policy(base).blocked_apps)

    def test_03_kill_switch_and_source_controls(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            pol = load_privacy_policy(base)
            pol.ants_kill_switch = True
            save_privacy_policy(pol, base)
            ok_p, why_p = check_egress_allowed("power", "peer-1", base_dir=base)
            self.assertFalse(ok_p)
            self.assertIn("kill switch", why_p.lower())
            # Non-Ants updates still allowed unless disabled separately
            ok_u, _ = check_egress_allowed("updates", "mirror.sios.org", base_dir=base)
            self.assertTrue(ok_u)

    def test_04_html_export_explain_and_weekly_timer(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            e = record_egress("apps_share", "ants_network", 2048, encrypted=True, reason="Shared Pomodoro app", base_dir=base)
            rec = build_weekly_receipt(base)
            html_doc = export_receipt_html(rec)
            self.assertIn("SiOS Weekly Privacy Receipt", html_doc)
            self.assertIn("apps_share", html_doc)
            self.assertIn("Local AI chats", html_doc)
            self.assertIn("Pomodoro", explain_entry(e))
            svc, tmr = install_weekly_timer(base / "systemd")
            self.assertTrue(svc.is_file() and tmr.is_file())
            self.assertIn("OnCalendar=Sun", tmr.read_text(encoding="utf-8"))

    def test_05_goals_en_fr_ru_helper_and_cli(self) -> None:
        for text, expected_mode in [
            ("what did my PC share this week?", "receipt"),
            ("verify my privacy receipt", "verify"),
            ("turn on the Ants kill switch", "kill_switch"),
            ("qu'est-ce que mon PC a partagé cette semaine ?", "receipt"),
            ("что мой ПК отправил за неделю?", "receipt"),
        ]:
            g = parse_goal_intent(text)
            self.assertIsNotNone(g, text)
            self.assertEqual(g.goal_id, "privacy_receipt")
            self.assertEqual(g.params["mode"], expected_mode)

        offer = HelperOffer(offer_id="o4", reason="privacy", task_key="privacy", target="net", event_kind="alert", detail="unexplained traffic telemetry")
        guess, _ = guess_intent(offer)
        self.assertEqual(guess.target, "privacy_receipt")

        with tempfile.TemporaryDirectory() as td:
            record_egress("power", "peer-1", 1024, base_dir=Path(td))
            p = build_parser()
            buf = io.StringIO()
            ns = p.parse_args(["privacy", "verify", "--privacy-dir", td, "--json"])
            with redirect_stdout(buf):
                rc = ns.func(ns)
            self.assertEqual(rc, 0)
            self.assertTrue(json.loads(buf.getvalue())["ok"])


if __name__ == "__main__":
    unittest.main()
