"""Tests for Upgrade 91 (ADR 0167): responsive Manual bar, Files multi-select, and bounded local-AI split fallback."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from sios.core.assistant_context import AssistantContext, resolve_context_request
from sios.core.chat_router import route_chat_message
from sios.core.task_chain import (
    KNOWN_CHAIN_ACTIONS,
    build_chain_plan,
    split_chain_clauses,
)
from sios.ui.app import compute_manual_bar_layout


class _StubLocalLLM:
    def __init__(self, payload: str, *, name: str = "ollama", delay_s: float = 0.0) -> None:
        self.name = name
        self.is_local = name == "ollama"
        self._payload = payload
        self._delay_s = delay_s
        self.calls = 0

    def complete(self, messages: list[dict[str, str]], tools: list[dict]) -> SimpleNamespace:
        self.calls += 1
        if self._delay_s > 0:
            time.sleep(self._delay_s)
        return SimpleNamespace(text=self._payload, backend=self.name)


class TestManualBarResponsiveU91(unittest.TestCase):
    def test_compute_manual_bar_layout_tiers(self) -> None:
        for width, expected_tier, expect_more in (
            (1280, "full", False),
            (1024, "compact", True),
            (800, "narrow", True),
        ):
            with self.subTest(width=width):
                spec = compute_manual_bar_layout(width)
                self.assertEqual(spec["tier"], expected_tier)
                self.assertIs(spec["show_more"], expect_more)
                self.assertEqual(set(spec["always_visible"]), {"ask_orb", "mode_switcher", "back_to_chat"})
                combined = set(spec["inline_items"]) | set(spec["overflow_items"])
                self.assertTrue(
                    {"files", "apps", "windows", "terminal", "search", "quick", "alerts", "settings"}.issubset(combined)
                )
                self.assertFalse(set(spec["inline_items"]) & set(spec["overflow_items"]))

    def test_gtk_manual_bar_fits_three_widths_and_themes(self) -> None:
        script = (
            "import os, sys, traceback\n"
            "import gi\n"
            "gi.require_version('Gtk', '4.0')\n"
            "from gi.repository import Gtk, GLib\n"
            "from sios.ui.app import launch_breath_ui\n"
            "orig_run = Gtk.Application.run\n"
            "err = []\n"
            "def _hook_run(self, *args, **kwargs):\n"
            "    def _check():\n"
            "        if not self.get_windows():\n"
            "            return True\n"
            "        try:\n"
            "            self._select_interface_mode('manual')\n"
            "            themes = [\n"
            "                {'dark_mode': False, 'warm_screen': False, 'high_contrast': False},\n"
            "                {'dark_mode': True, 'warm_screen': False, 'high_contrast': False},\n"
            "                {'dark_mode': False, 'warm_screen': True, 'high_contrast': False},\n"
            "                {'dark_mode': False, 'warm_screen': False, 'high_contrast': True},\n"
            "            ]\n"
            "            for theme in themes:\n"
            "                css = self._build_theme_css_overlays(**theme)\n"
            "                assert isinstance(css, str)\n"
            "                for width, height, expected_tier in ((1280, 800, 'full'), (1024, 768, 'compact'), (800, 600, 'narrow')):\n"
            "                    self.win.set_default_size(width, height)\n"
            "                    spec = self.apply_manual_bar_layout(width)\n"
            "                    assert spec['tier'] == expected_tier, spec\n"
            "                    assert self._manual_ask_btn.get_visible()\n"
            "                    assert self._manual_mode_pill.get_visible()\n"
            "                    assert self._manual_mini_btn.get_visible()\n"
            "                    assert self._manual_more_btn.get_visible() == (expected_tier != 'full')\n"
            "                    min_w, _nat_w, _, _ = self._manual_top_box.measure(Gtk.Orientation.HORIZONTAL, -1)\n"
            "                    assert min_w <= width, f'min_w={min_w} > {width} under {theme}'\n"
            "            print('MANUAL_BAR_U91_OK', flush=True)\n"
            "        except Exception:\n"
            "            err.append(traceback.format_exc())\n"
            "        finally:\n"
            "            self.quit()\n"
            "        return False\n"
            "    GLib.timeout_add(150, _check)\n"
            "    return orig_run(self, *args, **kwargs)\n"
            "Gtk.Application.run = _hook_run\n"
            "launch_breath_ui(fullscreen=False, demo_screen='home', comfort_mode='minimal')\n"
            "if err:\n"
            "    print(err[0], file=sys.stderr)\n"
            "    sys.exit(1)\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ)
            env["SIOS_HOME"] = tmp
            env["SIOS_FIRST_BOOT"] = "0"
            env["GSK_RENDERER"] = "cairo"
            env["GTK_A11Y"] = "none"
            env["LIBGL_ALWAYS_SOFTWARE"] = "1"
            proc = subprocess.run(
                ["xvfb-run", "-a", sys.executable, "-c", script],
                capture_output=True,
                text=True,
                timeout=30,
                env=env,
            )
            self.assertEqual(proc.returncode, 0, f"STDOUT:{proc.stdout}\nSTDERR:{proc.stderr}")
            self.assertIn("MANUAL_BAR_U91_OK", proc.stdout)


class TestFilesMultiSelectU91(unittest.TestCase):
    def test_files_multiselect_ctrl_shift_select_mode_and_secret_exclusion(self) -> None:
        script = (
            "import os, sys, traceback\n"
            "from pathlib import Path\n"
            "import gi\n"
            "gi.require_version('Gtk', '4.0')\n"
            "from gi.repository import Gtk, GLib\n"
            "from sios.ui.app import launch_breath_ui\n"
            "tmp_path = Path(os.environ['SIOS_HOME'])\n"
            "folder = tmp_path / 'Documents'\n"
            "folder.mkdir(parents=True, exist_ok=True)\n"
            "f1, f2, f3 = folder / 'alpha.txt', folder / 'beta.txt', folder / 'gamma.txt'\n"
            "secret_env, secret_key = folder / '.env', folder / 'id_rsa'\n"
            "for p in (f1, f2, f3, secret_env, secret_key):\n"
            "    p.write_text('sample content', encoding='utf-8')\n"
            "orig_run = Gtk.Application.run\n"
            "err = []\n"
            "def _hook_run(self, *args, **kwargs):\n"
            "    def _check():\n"
            "        if not self.get_windows():\n"
            "            return True\n"
            "        try:\n"
            "            opened = []\n"
            "            self._open_file_in_manual = lambda p: opened.append(p)\n"
            "            self._select_interface_mode('manual')\n"
            "            self._open_folder('Documents', folder_override=folder)\n"
            "            assert [p.name for p in self._current_folder_items] == ['alpha.txt', 'beta.txt', 'gamma.txt']\n"
            "            self.set_selected_files([f1, secret_env, secret_key])\n"
            "            assert [p.name for p in self._selected_files] == ['alpha.txt']\n"
            "            assert self._files_selection_bar.get_visible()\n"
            "            assert self._files_selection_lbl.get_label() == '1 selected'\n"
            "            self.clear_selected_files()\n"
            "            assert self._selected_files == []\n"
            "            assert not self._files_selection_bar.get_visible()\n"
            "            assert self.handle_file_tile_click(0, f1, ctrl=True) == 'toggle_select'\n"
            "            assert self.handle_file_tile_click(2, f3, ctrl=True) == 'toggle_select'\n"
            "            assert [p.name for p in self._selected_files] == ['alpha.txt', 'gamma.txt']\n"
            "            assert self._files_selection_lbl.get_label() == '2 selected'\n"
            "            assert opened == []\n"
            "            self.clear_selected_files()\n"
            "            assert self.handle_file_tile_click(0, f1, ctrl=True) == 'toggle_select'\n"
            "            assert self.handle_file_tile_click(2, f3, shift=True) == 'range_select'\n"
            "            assert [p.name for p in self._selected_files] == ['alpha.txt', 'beta.txt', 'gamma.txt']\n"
            "            self.clear_selected_files()\n"
            "            assert self.toggle_file_select_mode(True) is True\n"
            "            assert self._files_selection_bar.get_visible()\n"
            "            assert all(chk.get_visible() for _, _, chk in self._file_tile_widgets)\n"
            "            assert self.handle_file_tile_click(1, f2, n_press=1) == 'toggle_select'\n"
            "            assert [p.name for p in self._selected_files] == ['beta.txt']\n"
            "            assert opened == []\n"
            "            assert self.handle_file_tile_click(1, f2, n_press=2) == 'open'\n"
            "            assert opened == [f2]\n"
            "            snap = self.get_assistant_context()\n"
            "            assert snap.selected_files == (str(f2),)\n"
            "            print('FILES_MULTISELECT_U91_OK', flush=True)\n"
            "        except Exception:\n"
            "            err.append(traceback.format_exc())\n"
            "        finally:\n"
            "            self.quit()\n"
            "        return False\n"
            "    GLib.timeout_add(150, _check)\n"
            "    return orig_run(self, *args, **kwargs)\n"
            "Gtk.Application.run = _hook_run\n"
            "launch_breath_ui(fullscreen=False, demo_screen='home', comfort_mode='minimal')\n"
            "if err:\n"
            "    print(err[0], file=sys.stderr)\n"
            "    sys.exit(1)\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ)
            env["SIOS_HOME"] = tmp
            env["SIOS_FIRST_BOOT"] = "0"
            env["GSK_RENDERER"] = "cairo"
            env["GTK_A11Y"] = "none"
            env["LIBGL_ALWAYS_SOFTWARE"] = "1"
            proc = subprocess.run(
                ["xvfb-run", "-a", sys.executable, "-c", script],
                capture_output=True,
                text=True,
                timeout=30,
                env=env,
            )
            self.assertEqual(proc.returncode, 0, f"STDOUT:{proc.stdout}\nSTDERR:{proc.stderr}")
            self.assertIn("FILES_MULTISELECT_U91_OK", proc.stdout)

    def test_overlay_context_inspect_rename_and_move_multiselect(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            base = tmp_path / "base"
            base.mkdir()
            home = tmp_path / "home"
            docs = home / "Documents"
            docs.mkdir(parents=True)
            f1 = docs / "note1.txt"
            f2 = docs / "note2.txt"
            secret = home / ".ssh" / "id_rsa"
            secret.parent.mkdir(parents=True)
            f1.write_text("hello one", encoding="utf-8")
            f2.write_text("hello two", encoding="utf-8")
            secret.write_text("PRIVATE", encoding="utf-8")

            ctx = AssistantContext(
                mode="manual",
                view="files",
                focused_folder=str(docs),
                selected_files=(str(f1), str(f2), str(secret)),
            )

            inspect_res = route_chat_message("what are these?", base_dir=base, home_dir=home, context=ctx)
            self.assertTrue(inspect_res.handled)
            self.assertEqual(inspect_res.intent, "context_inspect")
            self.assertIn("note1.txt", inspect_res.reply)
            self.assertIn("note2.txt", inspect_res.reply)
            self.assertNotIn("id_rsa", inspect_res.reply)

            mv_preview = route_chat_message("move these to ProjectAlpha", base_dir=base, home_dir=home, context=ctx)
            self.assertEqual(mv_preview.intent, "context_move_preview")
            self.assertFalse(mv_preview.data["mutated"])
            self.assertTrue(f1.exists() and f2.exists())

            mv_exec = route_chat_message("yes", base_dir=base, home_dir=home)
            self.assertEqual(mv_exec.intent, "context_move_executed")
            self.assertTrue(mv_exec.data["mutated"])
            dest_dir = docs / "ProjectAlpha"
            self.assertTrue((dest_dir / "note1.txt").is_file())
            self.assertTrue((dest_dir / "note2.txt").is_file())
            self.assertFalse(f1.exists() or f2.exists())
            self.assertTrue(secret.exists())

            moved_ctx = AssistantContext(
                mode="manual",
                view="files",
                focused_folder=str(dest_dir),
                selected_files=(str(dest_dir / "note1.txt"), str(dest_dir / "note2.txt")),
            )
            ren_preview = resolve_context_request(
                "rename these to report",
                moved_ctx,
                base_dir=base,
                home_dir=home,
            )
            self.assertIsNotNone(ren_preview)
            assert ren_preview is not None
            self.assertEqual(ren_preview["intent"], "context_rename_preview")
            ren_exec = route_chat_message("yes", base_dir=base, home_dir=home)
            self.assertEqual(ren_exec.intent, "context_rename_executed")
            self.assertTrue((dest_dir / "report-1.txt").is_file())
            self.assertTrue((dest_dir / "report-2.txt").is_file())


class TestLocalAISplitFallbackU91(unittest.TestCase):
    def test_deterministic_splitter_stays_default_without_calling_ai(self) -> None:
        stub = _StubLocalLLM(json.dumps({"steps": [{"action": "chain_create_folder", "clause": "make a folder X"}]}))
        clauses = split_chain_clauses(
            "make a folder ProjectAlpha in Documents and remind me at 6pm",
            ai_backend_factory=lambda: stub,
        )
        self.assertEqual(len(clauses), 2)
        self.assertEqual(stub.calls, 0)

        single = split_chain_clauses("open Downloads", ai_backend_factory=lambda: stub)
        self.assertEqual(single, ["open Downloads"])
        self.assertEqual(stub.calls, 0)

    def test_local_ai_fallback_accepts_validated_known_actions(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            payload = json.dumps(
                {
                    "steps": [
                        {"action": "chain_create_folder", "clause": "make a folder ProjectAlpha in Documents"},
                        {"action": "chain_reminder", "clause": "remind me at 6pm to review docs"},
                    ]
                }
            )
            stub = _StubLocalLLM(payload, name="ollama")
            unsure_text = (
                "I would like a fresh space for ProjectAlpha inside Documents "
                "and after that please ping me around six"
            )
            plan = build_chain_plan(
                unsure_text,
                home_dir=Path(td),
                ai_backend_factory=lambda: stub,
            )
            self.assertEqual(stub.calls, 1)
            self.assertIsNotNone(plan)
            assert plan is not None
            self.assertEqual(len(plan.steps), 2)
            self.assertTrue(all(s.action in KNOWN_CHAIN_ACTIONS for s in plan.steps))

    def test_local_ai_fallback_rejects_invalid_output_and_non_local_backends(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            unsure_text = "Could you tidy up my workspace for ProjectAlpha and afterwards handle the next thing please"

            bad_action_stub = _StubLocalLLM(
                json.dumps(
                    {
                        "steps": [
                            {"action": "run_arbitrary_shell", "clause": "make a folder ProjectAlpha"},
                            {"action": "chain_reminder", "clause": "remind me at 6pm"},
                        ]
                    }
                ),
                name="ollama",
            )
            self.assertEqual(
                split_chain_clauses(unsure_text, home_dir=tmp_path, ai_backend_factory=lambda: bad_action_stub),
                [unsure_text],
            )
            self.assertEqual(bad_action_stub.calls, 1)

            malformed_stub = _StubLocalLLM("not valid json at all", name="ollama")
            self.assertEqual(
                split_chain_clauses(unsure_text, home_dir=tmp_path, ai_backend_factory=lambda: malformed_stub),
                [unsure_text],
            )

            gibberish_stub = _StubLocalLLM(json.dumps(["frobnicate the flux", "blargle the widget"]), name="ollama")
            self.assertEqual(
                split_chain_clauses(unsure_text, home_dir=tmp_path, ai_backend_factory=lambda: gibberish_stub),
                [unsure_text],
            )

            remote_stub = _StubLocalLLM(
                json.dumps(["make a folder ProjectAlpha", "remind me at 6pm"]),
                name="openai",
            )
            self.assertEqual(
                split_chain_clauses(unsure_text, home_dir=tmp_path, ai_backend_factory=lambda: remote_stub),
                [unsure_text],
            )
            self.assertEqual(remote_stub.calls, 0)

    def test_local_ai_fallback_respects_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            unsure_text = "Please get ProjectAlpha ready for me in Documents and then set a reminder later tonight"
            slow_stub = _StubLocalLLM(
                json.dumps(["make a folder ProjectAlpha", "remind me at 8pm"]),
                name="ollama",
                delay_s=0.6,
            )
            t0 = time.monotonic()
            res = split_chain_clauses(
                unsure_text,
                home_dir=Path(td),
                ai_backend_factory=lambda: slow_stub,
                ai_timeout_s=0.1,
            )
            elapsed = time.monotonic() - t0
            self.assertEqual(res, [unsure_text])
            self.assertLess(elapsed, 0.5)


if __name__ == "__main__":
    unittest.main()
