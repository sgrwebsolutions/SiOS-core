"""Upgrade 59 (ADR 0135): 5-Journey Non-Technical Friend E2E Suite,
40+ Everyday NLU Accuracy Suite, Unified Undo-Anything & Weak-PC Speed Budgets.

Uses only generic placeholders (Alex, ProjectAlpha) and runs 100% offline in
isolated temporary HOME/SIOS_HOME directories with no display required.
"""

from __future__ import annotations

import os
import statistics
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from urllib.parse import quote

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from sios.core.chat_router import route_chat_message
from sios.core.file_recovery import (
    apply_undo_anything,
    list_file_snapshots,
    restore_deleted_file,
    snapshot_user_file,
)
from sios.core.human_orchestrator import match_clause, run_orchestrated_request
from sios.core.nlu_intent import classify_semantic_intent
from sios.core.rewind_hub import VALID_REWIND_SOURCES, list_rewind_timeline
from sios.core.trust_center import apply_lockdown, build_trust_proof, preview_lockdown
from sios.security.guard import check_user_file_access, is_secret_path


class TestFriendFiveJourneysE2E(unittest.TestCase):
    """Simulates 5 real non-technical friend journeys in an isolated HOME."""

    def test_journey_1_deleted_and_overwritten_essay_recovery_plus_secret_block(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sios-u59-j1-") as td:
            home = Path(td) / "home"
            base = Path(td) / "sios_home"
            docs = home / "Documents"
            docs.mkdir(parents=True)

            # Create essay for Alex / ProjectAlpha
            essay = docs / "history_essay.txt"
            original_text = "Alex's final history essay for ProjectAlpha — version 1.\n"
            essay.write_text(original_text, encoding="utf-8")

            # Part A: Snapshot before overwrite, then mess up the file
            snap = snapshot_user_file(essay, reason="pre_overwrite", home_dir=home, base_dir=base)
            self.assertTrue(snap["ok"], snap)
            snap_dir = base / "file_snapshots"
            self.assertEqual(snap_dir.stat().st_mode & 0o777, 0o700)
            self.assertEqual((snap_dir / "index.json").stat().st_mode & 0o777, 0o600)

            essay.write_text("ACCIDENTALLY OVERWRITTEN GARBAGE\n", encoding="utf-8")

            # Ask in plain English to put the old version back
            orch_ow = run_orchestrated_request(
                "I messed up my history essay, put the old version back",
                sios_home=base,
                home_dir=home,
            )
            self.assertTrue(orch_ow["ok"])
            self.assertEqual(orch_ow["steps"][0]["capability"], "file_recovery")
            ow_data = orch_ow["steps"][0]["data"]
            self.assertTrue(ow_data.get("requires_confirm"))
            ow_tok = str(ow_data.get("confirm_token") or "")
            self.assertTrue(ow_tok.startswith("frec-"))

            # Confirm restore — must bring back original AND save a safety snapshot (non-clobbering!)
            res_ow = restore_deleted_file(ow_tok, home_dir=home, base_dir=base)
            self.assertTrue(res_ow["ok"], res_ow)
            self.assertEqual(essay.read_text(encoding="utf-8"), original_text)
            self.assertTrue(res_ow.get("safety_snapshot_id"), "Must save pre-restore safety snapshot")

            # Replay token must fail
            replay = restore_deleted_file(ow_tok, home_dir=home, base_dir=base)
            self.assertFalse(replay["ok"])

            # Part B: Move essay to XDG Trash, then recover in plain English
            trash_files = home / ".local" / "share" / "Trash" / "files"
            trash_info = home / ".local" / "share" / "Trash" / "info"
            trash_files.mkdir(parents=True)
            trash_info.mkdir(parents=True)
            trashed = trash_files / "history_essay.txt"
            essay.rename(trashed)
            (trash_info / "history_essay.txt.trashinfo").write_text(
                f"[Trash Info]\nPath={quote(str(essay))}\nDeletionDate=2026-12-28T01:00:00\n",
                encoding="utf-8",
            )
            self.assertFalse(essay.exists())

            orch_del = run_orchestrated_request(
                "I deleted my essay by accident, get it back",
                sios_home=base,
                home_dir=home,
            )
            self.assertTrue(orch_del["ok"])
            self.assertEqual(orch_del["steps"][0]["capability"], "file_recovery")
            del_data = orch_del["steps"][0]["data"]
            self.assertTrue(del_data.get("requires_confirm"))
            del_tok = str(del_data.get("confirm_token") or "")
            self.assertTrue(del_tok.startswith("frec-"))

            res_del = restore_deleted_file(del_tok, home_dir=home, base_dir=base)
            self.assertTrue(res_del["ok"], res_del)
            self.assertEqual(Path(res_del["restored_path"]).read_text(encoding="utf-8"), original_text)

            # Part C: Verify ~/Documents/passwords.txt stays hard-blocked everywhere
            pw = docs / "passwords.txt"
            pw.write_text("do-not-read-me", encoding="utf-8")
            blocked, _ = is_secret_path(pw)
            self.assertTrue(blocked)
            allowed, req_conf, _ = check_user_file_access(pw, home_dir=home)
            self.assertFalse(allowed)
            self.assertFalse(req_conf)
            snap_pw = snapshot_user_file(pw, home_dir=home, base_dir=base)
            self.assertFalse(snap_pw["ok"])
            self.assertEqual(snap_pw["error"], "secret_path_blocked")

    def test_journey_2_slow_laptop_diagnosis_plain_english(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sios-u59-j2-") as td:
            home = Path(td) / "home"
            base = Path(td) / "sios_home"
            home.mkdir(parents=True)
            res = run_orchestrated_request(
                "why is my laptop so slow lately",
                sios_home=base,
                home_dir=home,
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["steps"][0]["capability"], "live_explainer")
            reply = str(res["combined_reply"])
            self.assertTrue(len(reply) > 15)
            for scary in ("Traceback", "KeyError", "AttributeError", "NoneType", "Exception"):
                self.assertNotIn(scary, reply)

            routed = route_chat_message("why is my laptop so slow lately", base_dir=base)
            self.assertTrue(routed.handled)
            self.assertNotIn("Traceback", routed.reply)

    def test_journey_3_one_ask_app_and_game_launch_plan(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sios-u59-j3-") as td:
            home = Path(td) / "home"
            base = Path(td) / "sios_home"
            home.mkdir(parents=True)
            for ask in ("I want to run VLC", "I want to play a Windows game"):
                res = run_orchestrated_request(ask, sios_home=base, home_dir=home)
                self.assertTrue(res["ok"], f"Failed for {ask!r}")
                self.assertFalse(res["mutated"], f"Must stay preview-first for {ask!r}")
                self.assertEqual(res["steps"][0]["capability"], "app_concierge")
                reply = str(res["combined_reply"]).lower()
                self.assertNotIn("traceback", reply)
                self.assertNotIn("too weak", reply)
                self.assertNotIn("buy a new", reply)
                self.assertNotIn("sudo ", reply)

    def test_journey_4_offline_privacy_proof_lockdown_and_undo(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sios-u59-j4-") as td:
            home = Path(td) / "home"
            base = Path(td) / "sios_home"
            home.mkdir(parents=True)

            # 1. Ask in plain English to check privacy
            priv = run_orchestrated_request(
                "check if anything is spying on me",
                sios_home=base,
                home_dir=home,
            )
            self.assertTrue(priv["ok"])
            self.assertEqual(priv["steps"][0]["capability"], "privacy_receipt")

            # 2. Preview + confirm Offline Lockdown
            prev = preview_lockdown(enable=True, sios_home=base)
            self.assertTrue(prev["ok"])
            tok = str(prev.get("confirm_token") or "")
            self.assertTrue(tok)
            applied = apply_lockdown(True, tok, sios_home=base)
            self.assertTrue(applied["ok"], applied)
            self.assertTrue(applied.get("lockdown_active"))

            # 3. Verify cryptographic trust proof digest
            proof = build_trust_proof(sios_home=base)
            self.assertTrue(proof["ok"])
            digest = str(proof.get("proof_sha256") or "")
            self.assertTrue(len(digest) >= 16, f"Expected proof digest in {list(proof.keys())}")

            # 4. Undo lockdown cleanly via unified "undo what I just did"
            undo_orch = run_orchestrated_request(
                "undo what I just did",
                sios_home=base,
                home_dir=home,
            )
            self.assertTrue(undo_orch["ok"])
            self.assertEqual(undo_orch["steps"][0]["capability"], "rewind_timeline")
            u_data = undo_orch["steps"][0]["data"]
            self.assertTrue(u_data.get("requires_confirm"))
            u_tok = str(u_data.get("confirm_token") or "")
            self.assertTrue(u_tok.startswith("frec-"))

            undone = apply_undo_anything(u_tok, home_dir=home, base_dir=base)
            self.assertTrue(undone["ok"], undone)

            # Confirm lockdown is now off
            proof_after = build_trust_proof(sios_home=base)
            self.assertTrue(proof_after["ok"])
            self.assertFalse(bool(proof_after.get("lockdown_active")))

    def test_journey_5_install_and_uninstall_linux_app_cleanly(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sios-u59-j5-") as td:
            home = Path(td) / "home"
            prefix = Path(td) / "prefix"
            home.mkdir(parents=True)
            env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": str(home),
                "SIOS_HOME": str(home / ".sios"),
            }
            install_sh = REPO_ROOT / "scripts" / "install_linux_app.sh"
            uninstall_sh = REPO_ROOT / "scripts" / "uninstall_linux_app.sh"

            r_inst = subprocess.run(
                ["bash", str(install_sh), "--prefix", str(prefix)],
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(r_inst.returncode, 0, r_inst.stderr)

            launcher = prefix / "bin" / "sios-app"
            desktop = prefix / "share" / "applications" / "sios.desktop"
            self.assertTrue(launcher.is_file())
            self.assertTrue(os.access(launcher, os.X_OK))
            self.assertTrue(desktop.is_file())
            desktop_txt = desktop.read_text(encoding="utf-8")
            self.assertIn("[Desktop Entry]", desktop_txt)
            self.assertIn(str(launcher), desktop_txt)

            # Verify launcher executes cleanly (--help exits 0 without starting server)
            r_help = subprocess.run(
                [str(launcher), "--help"],
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(r_help.returncode, 0, r_help.stderr)

            # Clean uninstall with zero leftover files
            r_uninst = subprocess.run(
                ["bash", str(uninstall_sh), "--prefix", str(prefix)],
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(r_uninst.returncode, 0, r_uninst.stderr)
            self.assertFalse(launcher.exists())
            self.assertFalse(desktop.exists())


class TestBroadOfflineNLU40PlusAndRewindSnapshots(unittest.TestCase):
    """43 realistic casual everyday sentences (including typos & slang) + >=95% accuracy."""

    def test_43_everyday_sentences_nlu_accuracy_ge_95_percent(self) -> None:
        cases = [
            # Performance / slowness
            ("why is my laptop so slow lately", {"live_explainer"}),
            ("my laptop is crawling today", {"live_explainer"}),
            ("my laptp is runing slw", {"live_explainer"}),
            ("computer keeps freezing and stuttering", {"live_explainer"}),
            # Deleted / overwritten / moved file recovery
            ("I deleted my essay by accident, get it back", {"file_recovery"}),
            ("accidntally delted my esay", {"file_recovery"}),
            ("accidentally trashed budget.xlsx", {"file_recovery"}),
            ("where did my presentation go", {"file_recovery"}),
            ("I messed up my report, put the old version back", {"file_recovery"}),
            ("bring back yesterday's version of notes.txt", {"file_recovery"}),
            ("oops I erased my vacation photos, restore them", {"file_recovery"}),
            ("undo deleting homework.docx please", {"file_recovery"}),
            # General OS undo
            ("undo what I just did", {"rewind_timeline", "file_recovery"}),
            ("revert my last change", {"rewind_timeline"}),
            ("put everything back how it was", {"rewind_timeline"}),
            ("what did I change recently", {"rewind_timeline"}),
            # Network / checkup
            ("wifi keeps dropping", {"os_checkup"}),
            ("wifi is broken and no internet", {"os_checkup"}),
            ("check if my computer is healthy", {"os_checkup"}),
            # Power / battery / fan
            ("my battery drains super fast and the fan is loud", {"power_startup"}),
            ("battry drainig super fst", {"power_startup"}),
            ("laptop is getting too hot and noisy", {"power_startup"}),
            # Storage
            ("my hard drive is almost full", {"storage_cleanup"}),
            ("hard drve almst full", {"storage_cleanup"}),
            ("free up some disk space please", {"storage_cleanup"}),
            # Comfort / accessibility / voice
            ("make my screen easier to read", {"voice_comfort"}),
            ("the font is too small and gives me eye strain", {"voice_comfort"}),
            ("read my morning daily brief aloud", {"voice_comfort"}),
            # Privacy & trust lockdown
            ("check if anything is spying on me", {"privacy_receipt"}),
            ("prove nothing left my pc and no trackers", {"privacy_receipt"}),
            ("go offline and lock down the network", {"trust_center"}),
            ("turn on offline lockdown", {"trust_center"}),
            # Apps & games
            ("open VLC for me", {"app_concierge"}),
            ("I want to play a Windows game", {"app_concierge"}),
            ("can I run Blender on this laptop?", {"app_concierge"}),
            # Backup
            ("save a copy of my setup", {"personal_backup"}),
            ("back up my files right now", {"personal_backup"}),
            # Self-repair
            ("something broke, fix it", {"self_repair"}),
            ("something is broken, repair my laptop", {"self_repair"}),
            # Desktop mode
            ("switch to normal desktop mode", {"smart_home_hub"}),
            # Focus, duplicates, devices
            ("help me focus and block distractions", {"focus_start"}),
            ("find duplicate files taking up space", {"duplicate_scan"}),
            ("check my connected usb drive and bluetooth headphones", {"device_helper"}),
        ]
        self.assertGreaterEqual(len(cases), 40)

        hits = 0
        misses: list[tuple[str, str | None, set[str]]] = []
        with tempfile.TemporaryDirectory(prefix="sios-u59-nlu-") as td:
            base = Path(td)
            for sentence, expected in cases:
                got = match_clause(sentence)
                if got in expected:
                    hits += 1
                else:
                    misses.append((sentence, got, expected))
                routed = route_chat_message(sentence, base_dir=base)
                self.assertTrue(routed.handled, f"route_chat_message did not handle: {sentence!r}")

        accuracy = hits / len(cases)
        self.assertGreaterEqual(
            accuracy,
            0.95,
            f"NLU accuracy {hits}/{len(cases)} ({accuracy:.1%}) below 95%. Misses: {misses}",
        )

    def test_file_snapshots_registered_in_rewind_hub(self) -> None:
        self.assertIn("file_snapshots", VALID_REWIND_SOURCES)
        with tempfile.TemporaryDirectory(prefix="sios-u59-rw-") as td:
            home = Path(td) / "home"
            base = Path(td) / "sios_home"
            docs = home / "Documents"
            docs.mkdir(parents=True)
            f = docs / "notes.txt"
            f.write_text("v1 notes", encoding="utf-8")
            snap = snapshot_user_file(f, reason="pre_rename", moved_to=docs / "notes_v2.txt", home_dir=home, base_dir=base)
            self.assertTrue(snap["ok"])
            listed = list_file_snapshots(base_dir=base)
            self.assertEqual(listed["count"], 1)
            tl = list_rewind_timeline(base_dir=base, limit=10)
            sources = [e["source"] for e in tl["entries"]]
            self.assertIn("file_snapshots", sources)


class TestWeakPCPerformanceBudgets(unittest.TestCase):
    """Regression guard for weak-PC responsiveness budgets (with CI-safe headroom)."""

    def test_weak_pc_hot_path_budgets(self) -> None:
        # 1. import sios.cli median (target <= 45 ms; CI-safe ceiling 120 ms)
        cli_times: list[float] = []
        env = {"PYTHONPATH": str(SRC_DIR), "PATH": os.environ.get("PATH", "/usr/bin:/bin")}
        for _ in range(5):
            t0 = time.perf_counter()
            subprocess.run([sys.executable, "-c", "import sios.cli"], check=True, env=env)
            cli_times.append((time.perf_counter() - t0) * 1000.0)
        cli_med = statistics.median(cli_times)
        self.assertLessEqual(cli_med, 120.0, f"import sios.cli median {cli_med:.1f} ms exceeded CI ceiling")

        # 2. nlu_intent single classification median (target <= 5 ms; CI-safe ceiling 15 ms)
        samples = (
            "why is my laptop so slow lately",
            "accidntally delted my esay",
            "wifi keeps dropping",
            "make my screen easier to read",
            "undo what I just did",
        )
        nlu_times: list[float] = []
        for _ in range(20):
            for s in samples:
                t0 = time.perf_counter()
                classify_semantic_intent(s)
                nlu_times.append((time.perf_counter() - t0) * 1000.0)
        nlu_med = statistics.median(nlu_times)
        self.assertLessEqual(nlu_med, 15.0, f"nlu_intent median {nlu_med:.3f} ms exceeded CI ceiling")