"""Unit tests for Feature 4: Pick Up Where I Left Off (ADR 0049)."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from sios.cli import build_parser
from sios.goals.intents import parse_goal_intent
from sios.helper.detector import HelperOffer
from sios.helper.planner import guess_intent
from sios.resume import (
    BrowserTab,
    DocumentEntry,
    GoalProgressEntry,
    SessionStore,
    TerminalEntry,
    WindowEntry,
    WineSessionEntry,
    collect_chromium_tabs,
    collect_firefox_tabs,
    collect_libreoffice_docs,
    export_encrypted_handoff,
    import_encrypted_handoff,
)


class TestResumeSession(unittest.TestCase):
    def test_01_privacy_filtering_and_pause(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = SessionStore(Path(td))
            snap = store.record_snapshot(
                windows=[
                    WindowEntry(app_id="libreoffice", title="thesis.docx - LibreOffice Writer", x=100, y=50, width=1100, height=700, heavy=True),
                    WindowEntry(app_id="firefox", title="Secret Bank — Private Browsing", x=10, y=10, width=800, height=600),
                    WindowEntry(app_id="keepassxc", title="Vault.kdbx - KeePassXC", x=20, y=20, width=600, height=500),
                ],
                browser_tabs=[
                    BrowserTab(url="https://example.org/cloud-cache-eviction", title="Cache Eviction Rate Calculation", browser="firefox"),
                    BrowserTab(url="https://bank.example/login", title="Incognito — Online Banking", browser="chromium"),
                ],
                documents=[DocumentEntry(path="/home/user/thesis.docx", app="libreoffice", page=14)],
            )
            self.assertIsNotNone(snap)
            assert snap is not None
            self.assertEqual(len(snap.windows), 1)
            self.assertEqual(snap.windows[0].app_id, "libreoffice")
            self.assertEqual(len(snap.browser_tabs), 1)
            self.assertIn("Cache Eviction", snap.browser_tabs[0].title)
            self.assertEqual(snap.topic, "Thesis & Cache Eviction")
            self.assertIn("thesis.docx page 14", snap.summary_prompt)

            # Pause recording -> returns None
            st = store.settings()
            st.paused = True
            store.save_settings(st)
            self.assertIsNone(store.record_snapshot(documents=[DocumentEntry(path="/tmp/a.txt")]))

    def test_02_crash_detection_and_clean_shutdown(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = SessionStore(Path(td))
            store.record_snapshot(documents=[DocumentEntry(path="/home/user/thesis.docx", app="libreoffice", page=14, unsaved_recovery_hint="Lockfile found")])
            # Simulate crash (no mark_clean_shutdown called)
            self.assertTrue(store.detect_unclean_shutdown())
            lat = store.latest()
            assert lat is not None
            self.assertTrue(lat.crash_recovery)
            self.assertIn("unexpected shutdown", lat.summary_prompt.lower())

            # Clean shutdown clears sentinel
            store.mark_clean_shutdown()
            self.assertFalse(store.detect_unclean_shutdown())
            lat2 = store.latest()
            assert lat2 is not None
            self.assertTrue(lat2.clean_shutdown)
            self.assertFalse(lat2.crash_recovery)

    def test_03_firefox_chromium_libreoffice_adapters(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ff = root / "ff"
            ff.mkdir()
            (ff / "sessionstore.json").write_text(json.dumps({
                "windows": [
                    {"isPrivate": False, "tabs": [
                        {"index": 1, "entries": [{"url": "https://example.org/cloud-cache eviction", "title": "Cache Eviction Study"}]},
                        {"index": 1, "isPrivate": True, "entries": [{"url": "https://secret.local", "title": "Private Tab"}]},
                    ]},
                    {"isPrivate": True, "tabs": [{"index": 1, "entries": [{"url": "https://hidden.local", "title": "Hidden"}]}]},
                ]
            }), encoding="utf-8")
            ff_tabs = collect_firefox_tabs(ff)
            self.assertEqual(len(ff_tabs), 1)
            self.assertEqual(ff_tabs[0].url, "https://example.org/cloud-cache eviction")

            cr = root / "cr"
            cr.mkdir()
            (cr / "session_tabs.json").write_text(json.dumps({
                "tabs": [
                    {"url": "https://enim.eu/payslip", "title": "ENIM Guide", "incognito": False},
                    {"url": "https://priv.test", "title": "Secret", "incognito": True},
                ]
            }), encoding="utf-8")
            cr_tabs = collect_chromium_tabs(cr)
            self.assertEqual(len(cr_tabs), 1)

            lo = root / "lo"
            lo.mkdir()
            docs_dir = root / "docs"
            docs_dir.mkdir()
            (docs_dir / ".~lock.thesis.docx#").write_text("lock", encoding="utf-8")
            (lo / "registrymodifications.xcu").write_text(
                f'<oor:items xmlns:oor="http://openoffice.org/2001/registry">'
                f'<item oor:path="/org.openoffice.Office.Histories/Histories/PickList">'
                f'<prop oor:name="URL"><value>file://{docs_dir}/thesis.docx</value></prop>'
                f'<prop oor:name="Page"><value>14</value></prop></item></oor:items>',
                encoding="utf-8",
            )
            lo_docs = collect_libreoffice_docs(lo, watch_dirs=[docs_dir])
            self.assertEqual(len(lo_docs), 1)
            self.assertEqual(lo_docs[0].page, 14)
            self.assertIn("AutoRecovery", lo_docs[0].unsaved_recovery_hint)

    def test_04_time_and_topic_queries_plus_hardware_aware_subset_restore(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = SessionStore(Path(td))
            # 2026-12-22 is a Tuesday (15:00 = Tuesday afternoon)
            s1 = store.record_snapshot(
                timestamp="2026-12-22T15:00:00+00:00",
                documents=[DocumentEntry(path="/home/user/thesis.docx", app="libreoffice", page=14)],
                browser_tabs=[BrowserTab(url="https://example.org/cloud", title="cache eviction thermodynamics")],
                wine_sessions=[WineSessionEntry(prefix="/home/user/.wine", exe="C:\\Games\\rok.exe", title="rok.exe")],
                goals_in_progress=[GoalProgressEntry(goal_id="open_file", prompt="open thesis.docx", status="in_progress")],
                rewind_snapshot_id="snap-20261222-1500",
            )
            assert s1 is not None
            store.record_snapshot(
                timestamp="2026-12-24T09:30:00+00:00",
                terminals=[TerminalEntry(cwd=str(Path(__file__).resolve().parents[1]), shell="bash")],
                windows=[WindowEntry(app_id="vscode", title="pytest — SiOS")],
            )

            tue = store.find_sessions("what was I doing Tuesday afternoon?")
            self.assertEqual(len(tue), 1)
            self.assertEqual(tue[0].session_id, s1.session_id)

            by_topic = store.find_sessions("reopen the stuff from my thesis session")
            self.assertGreaterEqual(len(by_topic), 1)
            self.assertEqual(by_topic[0].session_id, s1.session_id)

            # Weak PC (4 GB RAM): heavy apps (LibreOffice, Wine) held back unless confirm_heavy=True
            rep_weak = store.restore_session(s1, local_ram_gb=4.0, confirm_heavy=False, dry_run=True, rewind_files=True)
            self.assertTrue(rep_weak.ok)
            self.assertGreaterEqual(len(rep_weak.skipped_heavy), 2)
            self.assertIn("snap-20261222-1500", rep_weak.rewind_note)

            # Subset restore (tabs only)
            rep_sub = store.restore_session(s1, subset=["tabs"], dry_run=True)
            self.assertEqual(len(rep_sub.restored_items), 1)
            self.assertTrue(rep_sub.restored_items[0].startswith("tab:"))

    def test_05_encrypted_ants_cross_pc_handoff(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = SessionStore(Path(td))
            s = store.record_snapshot(
                documents=[DocumentEntry(path="/home/user/thesis.docx", app="libreoffice", page=14)],
                browser_tabs=[BrowserTab(url="https://example.org/cloud", title="Cache Eviction")],
            )
            assert s is not None
            key = b"my-paired-sios-devices-key-32b!"
            blob = export_encrypted_handoff(s, key)
            self.assertNotIn("thesis.docx", blob)
            restored = import_encrypted_handoff(blob, key)
            self.assertEqual(restored.session_id, s.session_id)
            self.assertEqual(restored.documents[0].page, 14)
            with self.assertRaises(ValueError):
                import_encrypted_handoff(blob, b"wrong-key")

    def test_06_goals_en_fr_ru_helper_and_cli(self) -> None:
        for text, expected_mode in [
            ("pick up where I left off", "restore"),
            ("what was I doing Tuesday afternoon?", "query"),
            ("reopen the stuff from my thesis session", "restore"),
            ("pause session recording", "pause"),
            ("reprendre là où j'en étais", "restore"),
            ("qu'est-ce que je faisais mardi après-midi", "query"),
            ("продолжить с того места где остановился", "restore"),
            ("что я делал во вторник днём", "query"),
        ]:
            g = parse_goal_intent(text)
            self.assertIsNotNone(g, text)
            self.assertEqual(g.goal_id, "resume_session")
            self.assertEqual(g.params["mode"], expected_mode)

        offer = HelperOffer(offer_id="o2", reason="crash", task_key="resume", target="session", event_kind="crash_recovery", detail="pc crashed lost my tabs")
        guess, _alts = guess_intent(offer)
        self.assertEqual(guess.target, "resume_session")

        with tempfile.TemporaryDirectory() as td:
            store = SessionStore(Path(td))
            store.record_snapshot(documents=[DocumentEntry(path="/tmp/thesis.docx", page=14)])
            p = build_parser()
            buf = io.StringIO()
            ns = p.parse_args(["resume", "list", "--resume-dir", td, "--json"])
            with redirect_stdout(buf):
                rc = ns.func(ns)
            self.assertEqual(rc, 0)
            out = json.loads(buf.getvalue())
            self.assertEqual(len(out["sessions"]), 1)


if __name__ == "__main__":
    unittest.main()
