"""Unit tests for Feature 5: Weeks Offline, Then Catch Up (ADR 0050)."""

from __future__ import annotations

import hashlib
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sios.cli import build_parser
from sios.goals.intents import parse_goal_intent
from sios.helper.detector import HelperOffer
from sios.helper.planner import guess_intent
from sios.offline import (
    CatchupUpdateItem,
    LanCachePeerServer,
    OfflineGoalQueue,
    ResumableTransferServer,
    apply_chunked_delta,
    classify_connection,
    compute_chunked_delta,
    load_offline_settings,
    prepare_offline_plan,
    resumable_download,
    run_catchup,
    save_offline_settings,
    verify_catchup_tuf,
)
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


class TestOfflineCatchup(unittest.TestCase):
    def test_01_readiness_plan_and_queue(self) -> None:
        plan = prepare_offline_plan(42, topics=["cloud", "systems"], include_maps=True)
        self.assertEqual(plan.days_offline, 42)
        self.assertTrue(plan.needs_confirmation)
        self.assertGreater(plan.total_estimated_mb, 200.0)

        with tempfile.TemporaryDirectory() as td:
            q = OfflineGoalQueue(Path(td))
            t1 = q.enqueue("sync thesis backup", priority="optional")
            t2 = q.enqueue("install security patch", priority="security")
            t3 = q.enqueue("download ENIM guide", priority="user_goal")
            pend = q.pending()
            self.assertEqual([t.task_id for t in pend], [t2.task_id, t3.task_id, t1.task_id])

    def test_02_chunked_delta_savings_and_resumable_download(self) -> None:
        old = (b"SiOS immutable system block 0123456789ABCDEF" * 4000)  # ~176 KB
        new = old[:80000] + (b"PATCHED_SECURITY_FIX_2026" * 80) + old[82000:]
        delta = compute_chunked_delta(old, new, chunk_size=4096)
        self.assertLess(len(delta), len(new) // 10)  # >90% delta savings!
        rebuilt = apply_chunked_delta(old, delta)
        self.assertEqual(rebuilt, new)

        with tempfile.TemporaryDirectory() as td:
            srv = ResumableTransferServer({"upd-1": delta})
            host, port = srv.start()
            try:
                dest = Path(td) / "upd-1.delta"
                # Interrupt mid-transfer, then resume from exact byte offset
                cut = max(1, len(delta) // 2)
                r1 = resumable_download(host, port, "upd-1", dest, max_kbps=256.0, interrupt_after_bytes=cut)
                self.assertFalse(r1.ok)
                self.assertEqual(r1.error, "interrupted")
                self.assertEqual(r1.bytes_downloaded, cut)
                r2 = resumable_download(host, port, "upd-1", dest, max_kbps=256.0)
                self.assertTrue(r2.ok, r2.error)
                self.assertEqual(r2.resumed_from_byte, cut)
                self.assertEqual(dest.read_bytes(), delta)
            finally:
                srv.stop()

    def test_03_ship_lan_cache_and_metered_budget_catchup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            st = load_offline_settings(base)
            st.weekly_budget_mb = 0.05  # tiny 50 KB satellite budget
            st.metered = True
            save_offline_settings(st, base)

            q = OfflineGoalQueue(base)
            q.enqueue("fetch port weather", priority="user_goal", estimated_mb=0.01)

            lan_data = b"CACHED_ON_SHIP_LAN_PEER" * 4000
            lan_sha = hashlib.sha256(lan_data).hexdigest()
            sat_data = b"SMALL_SECURITY_DELTA" * 400
            sat_sha = hashlib.sha256(sat_data).hexdigest()
            big_data = b"HUGE_OPTIONAL_UPDATE" * 8000
            big_sha = hashlib.sha256(big_data).hexdigest()

            lan_srv = LanCachePeerServer("ship-peer-bridge", base / "lan_cache")
            lan_srv.put("pkg-lan", lan_data)
            lan_srv.start()
            mir = ResumableTransferServer({"sec-1": sat_data, "opt-big": big_data})
            mh, mp = mir.start()
            try:
                updates = [
                    CatchupUpdateItem("sec-1", "Security patch", "security", full_bytes=200000, delta_bytes=len(sat_data), expected_sha256=sat_sha),
                    CatchupUpdateItem("pkg-lan", "Codec pack", "delta", full_bytes=len(lan_data), delta_bytes=len(lan_data), expected_sha256=lan_sha),
                    CatchupUpdateItem("opt-big", "Huge optional", "optional", full_bytes=len(big_data), delta_bytes=len(big_data), expected_sha256=big_sha),
                ]
                conn = classify_connection(online=True, metered=True, bandwidth_kbps=256.0)
                rep = run_catchup(conn, updates=updates, lan_peers=[lan_srv.peer()], mirror_host=mh, mirror_port=mp, base_dir=base)
                self.assertTrue(rep.ok)
                self.assertEqual(rep.updates_applied, 2)  # sec-1 + pkg-lan
                self.assertEqual(rep.lan_hits, 1)
                self.assertEqual(rep.queued_tasks_done, 1)
                self.assertEqual(rep.deferred_for_budget, 1)  # opt-big deferred
                self.assertIn("ship LAN", rep.summary)
            finally:
                lan_srv.stop(); mir.stop()

    def test_04_tuf_six_weeks_offline_recovery_and_freeze_rejection(self) -> None:
        s_root, pub_root = generate_maintainer_key("root")
        s_meta, pub_meta = generate_maintainer_key("meta")
        keys = {pub_root["keyid"]: pub_root, pub_meta["keyid"]: pub_meta}
        roles = {
            "root": {"keyids": [pub_root["keyid"]], "threshold": 1},
            "targets": {"keyids": [pub_meta["keyid"]], "threshold": 1},
            "snapshot": {"keyids": [pub_meta["keyid"]], "threshold": 1},
            "timestamp": {"keyids": [pub_meta["keyid"]], "threshold": 1},
        }
        day0 = datetime(2026, 11, 1, 12, 0, 0, tzinfo=timezone.utc)
        day42 = day0 + timedelta(days=42)  # 6 weeks at sea!

        root_meta = sign_metadata(make_root_metadata(version=1, keys=keys, roles=roles, expires_days=365, now=day0), [s_root])
        u1 = UpdateUnit(name="sec-patch", kind="recipe", version="1.0", files={"a.txt": "v1"})
        t1 = sign_metadata(make_targets_metadata(version=1, units=[u1], expires_days=30, now=day0), [s_meta])
        sn1 = sign_metadata(make_snapshot_metadata(version=1, targets_meta=t1, expires_days=7, now=day0), [s_meta])
        ts1 = sign_metadata(make_timestamp_metadata(version=1, snapshot_meta=sn1, expires_hours=24, now=day0), [s_meta])

        ver = TUFVerifier(root_meta)
        ok0, _info0, msg0 = ver.verify_bundle(timestamp_meta=ts1, snapshot_meta=sn1, targets_meta=t1, unit=u1, now=day0)
        self.assertTrue(ok0, msg0)

        # 1. Freeze attack at Day 42 (replaying expired ts1 or stale ts2) MUST be rejected!
        ok_freeze, msg_freeze, _ = verify_catchup_tuf(
            ver, cached_timestamp_meta=ts1, fresh_timestamp_meta=ts1,
            fresh_snapshot_meta=sn1, fresh_targets_meta=t1, unit=u1, now=day42,
        )
        self.assertFalse(ok_freeze, msg_freeze)

        # 2. Fresh signed v2 metadata at Day 42 recovers gracefully from 41-day-expired local cache!
        u2 = UpdateUnit(name="sec-patch", kind="recipe", version="2.0", files={"a.txt": "v2"})
        t2 = sign_metadata(make_targets_metadata(version=2, units=[u2], expires_days=30, now=day42), [s_meta])
        sn2 = sign_metadata(make_snapshot_metadata(version=2, targets_meta=t2, expires_days=7, now=day42), [s_meta])
        ts2 = sign_metadata(make_timestamp_metadata(version=2, snapshot_meta=sn2, expires_hours=24, now=day42), [s_meta])
        ok_rec, msg_rec, targets = verify_catchup_tuf(
            ver, cached_timestamp_meta=ts1, fresh_timestamp_meta=ts2,
            fresh_snapshot_meta=sn2, fresh_targets_meta=t2, unit=u2, now=day42,
        )
        self.assertTrue(ok_rec, msg_rec)
        self.assertIn("41.0 days offline", msg_rec)
        self.assertIn(u2.unit_id, targets)

    def test_05_goals_en_fr_ru_helper_and_cli(self) -> None:
        for text, expected_mode in [
            ("I'm going to sea for 6 weeks", "prepare"),
            ("prepare for offline", "prepare"),
            ("I have 2 GB this week", "budget"),
            ("catch up updates", "catchup"),
            ("je pars en mer pour 6 semaines", "prepare"),
            ("ухожу в рейс на 6 недель", "prepare"),
        ]:
            g = parse_goal_intent(text)
            self.assertIsNotNone(g, text)
            self.assertEqual(g.goal_id, "offline_catchup")
            self.assertEqual(g.params["mode"], expected_mode)

        offer = HelperOffer(offer_id="o3", reason="offline", task_key="offline", target="net", event_kind="no_internet", detail="no internet on ship vsat metered")
        guess, _ = guess_intent(offer)
        self.assertEqual(guess.target, "offline_catchup")

        with tempfile.TemporaryDirectory() as td:
            p = build_parser()
            buf = io.StringIO()
            ns = p.parse_args(["offline", "budget", "--mb", "2048", "--max-kbps", "256", "--metered", "--offline-dir", td, "--json"])
            with redirect_stdout(buf):
                rc = ns.func(ns)
            self.assertEqual(rc, 0)
            out = json.loads(buf.getvalue())
            self.assertEqual(out["weekly_budget_mb"], 2048.0)
            self.assertEqual(out["max_bandwidth_kbps"], 256.0)


if __name__ == "__main__":
    unittest.main()
