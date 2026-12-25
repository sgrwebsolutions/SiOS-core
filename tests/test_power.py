"""Unit & multi-peer tests for Feature 3: Borrow Power from the Network (ADR 0048)."""

from __future__ import annotations

import base64
import io
import json
import socket
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from sios.brain.manager import suggest_network_brain
from sios.cli import build_parser
from sios.goals.intents import parse_goal_intent
from sios.helper.planner import guess_intent
from sios.helper.detector import HelperOffer
from sios.power import (
    CONSENT_COPY_EN,
    FREE_BASELINE_CREDITS,
    EncryptedPowerChannel,
    FairShareLedger,
    LenderLimits,
    MachineCondition,
    OwnerActivityMonitor,
    PeerEndpoint,
    PowerWorkerServer,
    attest_model_hash,
    borrow_deterministic_job,
    borrow_llm_stream,
    decide_placement,
    load_power_settings,
    read_power_privacy_log,
    save_power_settings,
)


class TestBorrowPower(unittest.TestCase):
    def test_01_opt_in_defaults_and_limits_and_instant_pause(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            st = load_power_settings(base)
            self.assertFalse(st.borrow_enabled)
            self.assertFalse(st.lend_enabled)
            self.assertIn("encrypted", CONSENT_COPY_EN.lower())

            sf = base / "owner_state.json"
            mon = OwnerActivityMonitor(limits=LenderLimits(start_hour=22, end_hour=7, max_temp_c=75), state_file=sf)
            # Night, idle, plugged in -> allowed
            sf.write_text(json.dumps({"owner_busy": False, "plugged_in": True, "cpu_pct": 5.0, "temp_c": 45.0, "hour": 23}), encoding="utf-8")
            ok, reason = mon.can_lend()
            self.assertTrue(ok, reason)
            # Owner touches PC -> instant pause
            sf.write_text(json.dumps({"owner_busy": True, "plugged_in": True, "cpu_pct": 15.0, "temp_c": 48.0, "hour": 23}), encoding="utf-8")
            ok, reason = mon.can_lend()
            self.assertFalse(ok)
            self.assertEqual(reason, "paused_owner_busy")
            # Unplugged -> paused
            sf.write_text(json.dumps({"owner_busy": False, "plugged_in": False, "cpu_pct": 5.0, "temp_c": 45.0, "hour": 23}), encoding="utf-8")
            ok, reason = mon.can_lend()
            self.assertFalse(ok)
            self.assertEqual(reason, "paused_on_battery")
            # Outside night window (14:00) -> paused
            sf.write_text(json.dumps({"owner_busy": False, "plugged_in": True, "cpu_pct": 5.0, "temp_c": 45.0, "hour": 14}), encoding="utf-8")
            ok, reason = mon.can_lend()
            self.assertFalse(ok)
            self.assertEqual(reason, "paused_outside_allowed_hours")
            # Overheating -> paused
            sf.write_text(json.dumps({"owner_busy": False, "plugged_in": True, "cpu_pct": 5.0, "temp_c": 82.0, "hour": 23}), encoding="utf-8")
            ok, reason = mon.can_lend()
            self.assertFalse(ok)
            self.assertIn("paused_temp_limit", reason)

    def test_02_encrypted_transport_and_tamper_rejection(self) -> None:
        s1, s2 = socket.socketpair()
        try:
            import threading
            got = {}
            def _srv():
                ch = EncryptedPowerChannel.handshake_server(s2)
                got["msg"] = ch.recv_msg()
                ch.send_msg({"reply": "secret_ok"})
            t = threading.Thread(target=_srv)
            t.start()
            ch_c = EncryptedPowerChannel.handshake_client(s1)
            ch_c.send_msg({"hello": "confidential_payload"})
            rep = ch_c.recv_msg()
            t.join(timeout=3.0)
            self.assertEqual(got["msg"]["hello"], "confidential_payload")
            self.assertEqual(rep["reply"], "secret_ok")
            self.assertGreater(ch_c.bytes_sent, 0)
        finally:
            s1.close(); s2.close()

        # Plaintext downgrade must be rejected
        s3, s4 = socket.socketpair()
        try:
            s3.sendall(b"HTTP/1.1 GET /plaintext" + b"0" * 32)
            with self.assertRaises(ValueError):
                EncryptedPowerChannel.handshake_server(s4)
        finally:
            s3.close(); s4.close()

    def test_03_fair_share_credits_and_cheater_ban(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            led = FairShareLedger(Path(td))
            self.assertEqual(led.balance, FREE_BASELINE_CREDITS)
            self.assertTrue(led.can_borrow(10.0))
            led.record_borrow("peer-a", "transcode", 5.0)
            self.assertAlmostEqual(led.balance, FREE_BASELINE_CREDITS - 5.0)
            led.record_lend("peer-b", "llm_infer", 12.0)
            self.assertAlmostEqual(led.balance, FREE_BASELINE_CREDITS + 7.0)
            led.penalize_cheater("peer-evil")
            self.assertTrue(led.is_banned("peer-evil"))

    def test_04_scheduler_placement_decisions(self) -> None:
        self.assertEqual(decide_placement("llm_large", local_ram_gb=4.0, has_gpu=False, borrow_enabled=False).where, "local")
        self.assertEqual(decide_placement("llm_large", local_ram_gb=4.0, has_gpu=False, borrow_enabled=True).where, "borrow")
        self.assertEqual(decide_placement("transcode", job_size_mb=80.0, local_ram_gb=16.0, has_gpu=True, on_battery=True, borrow_enabled=True).where, "borrow")
        self.assertEqual(decide_placement("transcode", job_size_mb=80.0, peer_latency_ms=600.0, borrow_enabled=True).where, "local")

    def test_05_redundant_verification_cheater_vanish_and_owner_pause(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            sf_busy = base / "busy.json"
            sf_busy.write_text(json.dumps({"owner_busy": True, "plugged_in": True, "cpu_pct": 10, "temp_c": 45, "hour": 2}), encoding="utf-8")
            sf_idle = base / "idle.json"
            sf_idle.write_text(json.dumps({"owner_busy": False, "plugged_in": True, "cpu_pct": 5, "temp_c": 42, "hour": 2}), encoding="utf-8")

            w_busy = PowerWorkerServer("peer-busy", activity_state_file=sf_busy, base_dir=base)
            w_vanish = PowerWorkerServer("peer-vanish", activity_state_file=sf_idle, vanish_mid_job=True, base_dir=base)
            class _CheatingTestWorker(PowerWorkerServer):
                def _compute_job(self, job_kind, payload):
                    import hashlib
                    fake = b"FORGED_TEST_OUTPUT"
                    return True, {"output_b64": base64.b64encode(fake).decode("ascii"), "output_sha256": hashlib.sha256(fake).hexdigest(), "backend": "bwrap"}, ""
            w_cheat = _CheatingTestWorker("peer-cheat", activity_state_file=sf_idle, base_dir=base)
            w_good1 = PowerWorkerServer("peer-good-1", activity_state_file=sf_idle, base_dir=base)
            w_good2 = PowerWorkerServer("peer-good-2", activity_state_file=sf_idle, base_dir=base)
            workers = [w_busy, w_vanish, w_cheat, w_good1, w_good2]
            for w in workers:
                w.start()
            try:
                led = FairShareLedger(base)
                payload = {"input_b64": base64.b64encode(b"SiOS transcode test payload" * 100).decode("ascii")}
                res = borrow_deterministic_job(
                    [w.endpoint() for w in workers], "transcode", payload,
                    redundant_peers=2, ledger=led, base_dir=base,
                )
                self.assertTrue(res.ok, res.error)
                self.assertIn("peer-busy", res.paused_peers)
                self.assertIn("peer-vanish", res.retried_peers)
                self.assertIn("peer-cheat", res.cheaters_detected)
                self.assertTrue(led.is_banned("peer-cheat"))
                self.assertEqual(sorted(res.verified_by_peers), ["peer-good-1", "peer-good-2"])
                self.assertGreater(len(read_power_privacy_log(base)), 0)
            finally:
                for w in workers:
                    w.stop()

    def test_06_llm_token_streaming_and_local_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            sf_idle = base / "idle.json"
            sf_idle.write_text(json.dumps({"owner_busy": False, "plugged_in": True, "cpu_pct": 5, "temp_c": 42, "hour": 2}), encoding="utf-8")
            h = attest_model_hash("qwen2.5:3b")
            w = PowerWorkerServer("peer-llm", activity_state_file=sf_idle, use_ollama=False, models={"qwen2.5:3b": h}, base_dir=base)
            w.start()
            try:
                streamed: list[str] = []
                r = borrow_llm_stream([w.endpoint()], "Explain SiOS Ants", model="qwen2.5:3b", expected_model_hash=h, on_token=streamed.append, base_dir=base)
                self.assertTrue(r.ok)
                self.assertFalse(r.used_local_fallback)
                self.assertGreater(len(streamed), 2)

                # Wrong model hash or dead peer -> clean local fallback
                dead = PeerEndpoint("peer-dead", "127.0.0.1", 1, models={"qwen2.5:3b": h})
                fb = borrow_llm_stream([dead], "Hello", model="qwen2.5:3b", expected_model_hash=h, local_fallback=lambda p: f"LOCAL:{p}", timeout_s=0.5, base_dir=base)
                self.assertTrue(fb.ok)
                self.assertTrue(fb.used_local_fallback)
                self.assertEqual(fb.text, "LOCAL:Hello")
            finally:
                w.stop()

    def test_07_brain_router_goals_helper_and_cli(self) -> None:
        s = suggest_network_brain("Summarize a 200-page PDF", local_ram_gb=4.0, has_gpu=False)
        self.assertTrue(s["suggest"])
        self.assertIn("smarter brain", s["prompt"].lower())

        for text, expected_mode in [
            ("borrow power", "borrow"),
            ("lend my GPU at night", "lend"),
            ("emprunter de la puissance", "borrow"),
            ("prêter mon GPU la nuit", "lend"),
            ("занять мощность", "borrow"),
            ("одолжить мой GPU ночью", "lend"),
        ]:
            g = parse_goal_intent(text)
            self.assertIsNotNone(g, text)
            self.assertEqual(g.goal_id, "borrow_power")
            self.assertEqual(g.params["mode"], expected_mode)

        offer = HelperOffer(offer_id="o1", reason="slow", task_key="transcode", target="video.mp4", event_kind="slow_job", detail="heavy transcode too slow on weak pc")
        guess, _alts = guess_intent(offer)
        self.assertEqual(guess.target, "borrow_power")

        with tempfile.TemporaryDirectory() as td:
            p = build_parser()
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = p.parse_args(["power", "lend", "on", "--night", "--max-cpu", "35", "--power-dir", td, "--json"]).func(
                    p.parse_args(["power", "lend", "on", "--night", "--max-cpu", "35", "--power-dir", td, "--json"])
                )
            self.assertEqual(rc, 0)
            out = json.loads(buf.getvalue())
            self.assertTrue(out["lend_enabled"])
            self.assertEqual(out["limits"]["max_cpu_pct"], 35)
            self.assertEqual(out["limits"]["start_hour"], 22)


if __name__ == "__main__":
    unittest.main()
