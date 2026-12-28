"""Upgrade 90 (ADR 0166) tests: Omnipresent assistant overlay, context awareness & multi-step chaining."""

from __future__ import annotations

import os
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from sios import journal
from sios.core.assistant_context import (
    context_badge_text,
    resolve_context_request,
    sanitize_context,
)
from sios.core.chat_router import route_chat_message
from sios.core.pending_confirm import clear_pending_proposal, get_pending_proposal
from sios.core.task_chain import (
    MAX_CHAIN_STEPS,
    build_chain_plan,
    execute_task_chain,
    is_multi_step_chain,
    split_chain_clauses,
)
from sios.core.timers_reminders import list_timers_and_reminders
from sios.ui.command_overlay import build_labwc_rc_xml, summon_signal_path, write_summon_signal
from sios.ui.session import ensure_labwc_config


class TestContextAwarenessU90(unittest.TestCase):
    def test_secret_paths_suppressed_from_context_and_badge(self) -> None:
        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            safe_doc = home / "Documents" / "report.txt"
            safe_doc.parent.mkdir(parents=True)
            safe_doc.write_text("ProjectAlpha quarterly notes\nLine 2\n", encoding="utf-8")
            ssh_key = home / ".ssh" / "id_rsa"
            env_file = home / "Documents" / ".env"

            ctx = sanitize_context(
                {
                    "mode": "manual",
                    "view": "files",
                    "focused_folder": str(home / ".ssh"),
                    "selected_files": [str(ssh_key), str(env_file), str(safe_doc)],
                }
            )
            self.assertIsNone(ctx.focused_folder)
            self.assertEqual(ctx.selected_files, (str(safe_doc),))
            self.assertEqual(ctx.suppressed_secret_count, 3)
            self.assertTrue(ctx.local_only)

            badge = context_badge_text(ctx)
            self.assertIn("report.txt", badge)
            self.assertNotIn("id_rsa", badge)
            self.assertNotIn(".ssh", badge)
            self.assertNotIn(".env", badge)

    def test_inspect_this_file_and_secret_refusal(self) -> None:
        with TemporaryDirectory() as tmp:
            base = Path(tmp) / "sios"
            base.mkdir()
            doc = Path(tmp) / "Documents" / "notes.txt"
            doc.parent.mkdir(parents=True)
            doc.write_text("Hello Alex from ProjectAlpha\nSecond line\n", encoding="utf-8")

            res = route_chat_message(
                "what's this file?",
                base_dir=base,
                context={"mode": "manual", "view": "files", "selected_files": [str(doc)]},
            )
            self.assertTrue(res.handled)
            self.assertIn("notes.txt", res.reply)
            self.assertIn("TXT file", res.reply)
            self.assertIn("ProjectAlpha", res.reply)

            # Secret-only selection is refused without leaking path
            secret_res = route_chat_message(
                "what's this file?",
                base_dir=base,
                context={"mode": "manual", "view": "files", "selected_files": [str(Path(tmp) / ".ssh" / "id_rsa")]},
            )
            self.assertTrue(secret_res.handled)
            self.assertIn("sensitive", secret_res.reply.lower())
            self.assertNotIn("id_rsa", secret_res.reply)

    def test_context_rename_non_mutating_then_confirm_and_undo(self) -> None:
        with TemporaryDirectory() as tmp:
            prev_home = os.environ.get("SIOS_HOME")
            base = Path(tmp) / "sios"
            base.mkdir()
            os.environ["SIOS_HOME"] = str(base)
            try:
                clear_pending_proposal(base)
                folder = Path(tmp) / "Documents"
                folder.mkdir()
                f1 = folder / "draft_a.txt"
                f2 = folder / "draft_b.txt"
                f1.write_text("alpha", encoding="utf-8")
                f2.write_text("beta", encoding="utf-8")

                # Turn 1: strictly non-mutating preview + pending_confirm
                r1 = route_chat_message(
                    "rename these to ProjectAlpha-1...",
                    base_dir=base,
                    context={"mode": "manual", "view": "files", "selected_files": [str(f1), str(f2)]},
                )
                self.assertTrue(r1.handled)
                self.assertEqual(r1.intent, "context_rename_preview")
                self.assertTrue(f1.exists() and f2.exists())
                self.assertFalse((folder / "ProjectAlpha-1.txt").exists())
                self.assertIsNotNone(get_pending_proposal(base))

                # Turn 2: yes executes rename
                r2 = route_chat_message("yes", base_dir=base)
                self.assertTrue(r2.handled)
                self.assertTrue((folder / "ProjectAlpha-1.txt").exists())
                self.assertTrue((folder / "ProjectAlpha-2.txt").exists())
                self.assertFalse(f1.exists())

                # Undo via Action Journal restores original names
                undo_msg = journal.undo_last()
                self.assertIn("Restored", undo_msg)
                self.assertTrue(f1.exists() and f2.exists())
            finally:
                clear_pending_proposal(base)
                if prev_home is None:
                    os.environ.pop("SIOS_HOME", None)
                else:
                    os.environ["SIOS_HOME"] = prev_home

    def test_open_this_secret_blocked(self) -> None:
        with TemporaryDirectory() as tmp:
            base = Path(tmp) / "sios"
            base.mkdir()
            res = resolve_context_request(
                "open this",
                {"mode": "manual", "view": "files", "selected_files": [str(Path(tmp) / ".env")]},
                base_dir=base,
            )
            self.assertIsNotNone(res)
            self.assertFalse(res["ok"])
            self.assertTrue(res["data"].get("blocked"))
            self.assertNotIn(".env", res["reply"])


class TestTaskChainingU90(unittest.TestCase):
    def test_chain_parsing_positive_and_non_split_cases(self) -> None:
        clauses = split_chain_clauses(
            "make a folder ProjectAlpha in Documents, move my PDFs from Downloads there and remind me at 6pm"
        )
        self.assertEqual(len(clauses), 3)
        self.assertTrue(clauses[0].lower().startswith("make a folder"))
        self.assertTrue(clauses[1].lower().startswith("move my pdfs"))
        self.assertTrue(clauses[2].lower().startswith("remind me at 6pm"))

        # "and" inside names/titles MUST NOT split wrongly
        non_splits = [
            "open Bread and Butter.pdf",
            "make a folder Black and White in Documents",
            "remind me at 6pm about Rock and Roll",
            "find files about Research and Development",
            "rename these to Terms and Conditions.pdf",
            "open Tom and Jerry",
        ]
        for prompt in non_splits:
            self.assertFalse(is_multi_step_chain(prompt), f"Incorrectly split: {prompt!r}")

    def test_chain_capped_at_max_steps(self) -> None:
        many = ", ".join(f"make a folder Folder{i} in Documents" for i in range(1, 13))
        plan = build_chain_plan(many)
        self.assertIsNotNone(plan)
        self.assertEqual(len(plan.steps), MAX_CHAIN_STEPS)
        self.assertTrue(plan.truncated)
        self.assertEqual(plan.original_step_count, 12)

    def test_chain_non_mutating_turn1_yes_runs_sequentially_and_undo(self) -> None:
        with TemporaryDirectory() as tmp:
            prev_home = os.environ.get("SIOS_HOME")
            base = Path(tmp) / "sios"
            home = Path(tmp) / "home"
            base.mkdir()
            (home / "Documents").mkdir(parents=True)
            (home / "Downloads").mkdir(parents=True)
            pdf1 = home / "Downloads" / "invoice.pdf"
            pdf2 = home / "Downloads" / "brief.pdf"
            txt1 = home / "Downloads" / "keep.txt"
            pdf1.write_text("pdf1", encoding="utf-8")
            pdf2.write_text("pdf2", encoding="utf-8")
            txt1.write_text("txt1", encoding="utf-8")
            os.environ["SIOS_HOME"] = str(base)
            try:
                clear_pending_proposal(base)
                req = "make a folder ProjectAlpha in Documents, move my PDFs from Downloads there and remind me at 6pm"

                # Turn 1: strictly non-mutating
                r1 = route_chat_message(req, base_dir=base, home_dir=home)
                self.assertTrue(r1.handled)
                self.assertEqual(r1.intent, "task_chain_plan")
                self.assertFalse((home / "Documents" / "ProjectAlpha").exists())
                self.assertTrue(pdf1.exists() and pdf2.exists())
                self.assertEqual(list_timers_and_reminders(base_dir=base)["count"], 0)
                self.assertIn("1.", r1.reply)
                self.assertIn("2.", r1.reply)
                self.assertIn("3.", r1.reply)
                self.assertIsNotNone(get_pending_proposal(base))

                # Turn 2: yes runs sequentially with progress callbacks
                progress_events: list[tuple[int, int, str]] = []
                r2 = route_chat_message(
                    "yes",
                    base_dir=base,
                    on_progress=lambda i, t, s: progress_events.append((i, t, str(s.get("status")))),
                )
                self.assertTrue(r2.handled)
                self.assertEqual(r2.intent, "task_chain_executed")
                self.assertTrue((home / "Documents" / "ProjectAlpha" / "invoice.pdf").exists())
                self.assertTrue((home / "Documents" / "ProjectAlpha" / "brief.pdf").exists())
                self.assertTrue(txt1.exists())  # non-PDF untouched
                self.assertEqual(list_timers_and_reminders(base_dir=base)["count"], 1)
                self.assertTrue(any(ev[0] == 1 for ev in progress_events))
                self.assertTrue(any(ev[0] == 3 and ev[2] == "done" for ev in progress_events))
                self.assertTrue(r2.data.get("undo_available"))

                # Single-use: a second "yes" does NOT re-run
                self.assertIsNone(get_pending_proposal(base))

                # Undo via Action Journal reverses all 3 steps
                undo_msg = journal.undo_last()
                self.assertIn("Undid", undo_msg)
                self.assertTrue(pdf1.exists() and pdf2.exists())
                self.assertFalse((home / "Documents" / "ProjectAlpha").exists())
                self.assertEqual(list_timers_and_reminders(base_dir=base)["count"], 0)
            finally:
                clear_pending_proposal(base)
                if prev_home is None:
                    os.environ.pop("SIOS_HOME", None)
                else:
                    os.environ["SIOS_HOME"] = prev_home

    def test_chain_cancel_with_no(self) -> None:
        with TemporaryDirectory() as tmp:
            base = Path(tmp) / "sios"
            home = Path(tmp) / "home"
            base.mkdir()
            (home / "Documents").mkdir(parents=True)
            clear_pending_proposal(base)
            r1 = route_chat_message(
                "make a folder ProjectAlpha in Documents and remind me at 6pm",
                base_dir=base,
                home_dir=home,
            )
            self.assertEqual(r1.intent, "task_chain_plan")
            r2 = route_chat_message("no", base_dir=base)
            self.assertEqual(r2.intent, "pending_confirm_cancelled")
            self.assertFalse((home / "Documents" / "ProjectAlpha").exists())

    def test_chain_stops_on_first_failure(self) -> None:
        with TemporaryDirectory() as tmp:
            base = Path(tmp) / "sios"
            home = Path(tmp) / "home"
            base.mkdir()
            (home / "Documents").mkdir(parents=True)
            # Downloads intentionally missing so step 2 fails!
            plan = build_chain_plan(
                "make a folder ProjectAlpha in Documents, move my PDFs from Downloads there and remind me at 6pm",
                home_dir=home,
            )
            self.assertIsNotNone(plan)
            out = execute_task_chain(plan, base_dir=base, home_dir=home)
            self.assertFalse(out["ok"])
            steps = out["data"]["steps"]
            self.assertEqual(steps[0]["status"], "done")
            self.assertEqual(steps[1]["status"], "failed")
            self.assertEqual(steps[2]["status"], "skipped")
            self.assertEqual(list_timers_and_reminders(base_dir=base)["count"], 0)

    def test_chain_denied_native_approval_fails_closed(self) -> None:
        with TemporaryDirectory() as tmp:
            base = Path(tmp) / "sios"
            home = Path(tmp) / "home"
            base.mkdir()
            (home / "Documents").mkdir(parents=True)
            victim = home / "Documents" / "important.txt"
            victim.write_text("keep me", encoding="utf-8")

            plan = build_chain_plan(
                f"make a folder ProjectAlpha in Documents and delete {victim}",
                home_dir=home,
            )
            self.assertIsNotNone(plan)
            out = execute_task_chain(
                plan,
                base_dir=base,
                home_dir=home,
                confirm_fn=lambda _prompt: False,
            )
            self.assertFalse(out["ok"])
            self.assertTrue(victim.exists())
            self.assertEqual(out["data"]["steps"][1]["status"], "failed")
            self.assertIn("Denied", out["data"]["steps"][1]["detail"])

    def test_non_hijack_single_commands(self) -> None:
        single_cmds = [
            "turn off wi-fi",
            "what did Ants send?",
            "pause the timer",
            "open my report",
            "pick up where I left off",
        ]
        for cmd in single_cmds:
            self.assertFalse(is_multi_step_chain(cmd), f"Single command hijacked by chain: {cmd!r}")

        with TemporaryDirectory() as tmp:
            base = Path(tmp) / "sios"
            base.mkdir()
            r_ants = route_chat_message("what did Ants send?", base_dir=base)
            self.assertNotEqual(r_ants.intent, "task_chain_plan")
            r_pick = route_chat_message("pick up where I left off", base_dir=base)
            self.assertNotEqual(r_pick.intent, "task_chain_plan")
            r_ro = route_chat_message("check my battery and show my notes", base_dir=base)
            self.assertEqual(r_ro.intent, "compound_orchestrator")
            self.assertIsNone(get_pending_proposal(base))


class TestLabwcAndGtkOverlayU90(unittest.TestCase):
    def test_labwc_rc_xml_and_summon_signal(self) -> None:
        xml = build_labwc_rc_xml()
        self.assertIn('key="W-space"', xml)
        self.assertIn("sios ui --summon", xml)
        with TemporaryDirectory() as tmp:
            rc = ensure_labwc_config(Path(tmp) / "labwc")
            self.assertTrue(rc.is_file())
            self.assertIn("sios ui --summon", rc.read_text(encoding="utf-8"))
            prev_xdg = os.environ.get("XDG_RUNTIME_DIR")
            os.environ["XDG_RUNTIME_DIR"] = tmp
            try:
                sig = write_summon_signal()
                self.assertEqual(sig, summon_signal_path())
                self.assertTrue(sig.is_file())
            finally:
                if prev_xdg is None:
                    os.environ.pop("XDG_RUNTIME_DIR", None)
                else:
                    os.environ["XDG_RUNTIME_DIR"] = prev_xdg

    def test_gtk4_overlay_shortcuts_views_and_focus_headless(self) -> None:
        """Verify GTK4 shortcut registration and overlay open/close across all views under Xvfb."""
        script = (
            "import os, sys, tempfile, traceback\n"
            f"sys.path.insert(0, {str(SRC)!r})\n"
            "import gi\n"
            "gi.require_version('Gtk', '4.0')\n"
            "gi.require_version('Gdk', '4.0')\n"
            "from gi.repository import Gtk, Gdk, GLib\n"
            "from pathlib import Path\n"
            "from sios.ui.app import launch_breath_ui\n"
            "orig_run = Gtk.Application.run\n"
            "tmp_dir = Path(os.environ['SIOS_HOME'])\n"
            "err_holder = []\n"
            "def _hook_run(self, *args, **kwargs):\n"
            "    def _check():\n"
            "        if not self.get_windows():\n"
            "            return True\n"
            "        try:\n"
            "            accels = [a for a, _sc in getattr(self, '_command_shortcuts', [])]\n"
            "            assert '<Super>space' in accels and '<Control>space' in accels, accels\n"
            "            for view_name, setup_fn in (\n"
            "                ('home', lambda: self._select_interface_mode('talk')),\n"
            "                ('hybrid', lambda: self._select_interface_mode('hybrid')),\n"
            "                ('manual', lambda: self._select_interface_mode('manual')),\n"
            "                ('files', lambda: (self._select_interface_mode('manual'), self._open_folder('Documents', folder_override=tmp_dir))),\n"
            "                ('rewind', lambda: self._open_rewind_screen()),\n"
            "            ):\n"
            "                setup_fn()\n"
            "                assert not self.is_command_overlay_open(), f'Should start closed on {view_name}'\n"
            "                self.open_command_overlay()\n"
            "                assert self.is_command_overlay_open(), f'Failed to open on {view_name}'\n"
            "                handled = self._on_key_pressed(None, Gdk.KEY_Escape, 0, Gdk.ModifierType(0))\n"
            "                assert handled and not self.is_command_overlay_open(), f'Esc failed on {view_name}'\n"
            "            assert self._on_key_pressed(None, Gdk.KEY_space, 0, Gdk.ModifierType.CONTROL_MASK)\n"
            "            assert self.is_command_overlay_open()\n"
            "            self.close_command_overlay()\n"
            "            assert not self.is_command_overlay_open()\n"
            "            self._select_interface_mode('manual')\n"
            "            self._open_folder('Documents', folder_override=tmp_dir)\n"
            "            safe = tmp_dir / 'hello.txt'\n"
            "            safe.write_text('hi', encoding='utf-8')\n"
            "            self.set_selected_files([tmp_dir / '.ssh' / 'id_rsa', safe])\n"
            "            ctx = self.get_assistant_context()\n"
            "            assert ctx.selected_files == (str(safe),), ctx\n"
            "            assert ctx.suppressed_secret_count == 1, ctx\n"
            "            print('GTK_OVERLAY_OK', accels, flush=True)\n"
            "        except Exception:\n"
            "            err_holder.append(traceback.format_exc())\n"
            "        finally:\n"
            "            self.quit()\n"
            "        return False\n"
            "    GLib.timeout_add(150, _check)\n"
            "    return orig_run(self, *args, **kwargs)\n"
            "Gtk.Application.run = _hook_run\n"
            "launch_breath_ui(fullscreen=False, demo_screen='home', comfort_mode='minimal')\n"
            "if err_holder:\n"
            "    print(err_holder[0], file=sys.stderr)\n"
            "    sys.exit(1)\n"
        )
        with TemporaryDirectory() as tmp:
            env = dict(os.environ)
            env["SIOS_HOME"] = tmp
            env["SIOS_FIRST_BOOT"] = "0"
            env["GSK_RENDERER"] = "cairo"
            env["GTK_A11Y"] = "none"
            env["LIBGL_ALWAYS_SOFTWARE"] = "1"
            cmd = ["xvfb-run", "-a", sys.executable, "-c", script]
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30, env=env)
            self.assertEqual(proc.returncode, 0, f"GTK test failed:\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}")
            self.assertIn("GTK_OVERLAY_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
