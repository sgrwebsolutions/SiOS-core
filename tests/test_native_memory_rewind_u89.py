"""Tests for Upgrade 89: Native Breath Memory, AI Readiness & Rewind Polish (ADR 0165)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from sios.ui.app import _BreathAppMixin
from sios.ui.approval_dialog import StaticApprovalVerifier
from sios.ui.rewind_view import (
    REWIND_CSS,
    _friendly_scope,
    _friendly_timestamp,
    _sanitize_plain_english,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _has_gtk4() -> bool:
    try:
        import gi

        gi.require_version("Gtk", "4.0")
        from gi.repository import Gtk  # noqa: F401

        return True
    except Exception:
        return False


class TestNativeMemoryAiRewindU89(unittest.TestCase):
    """Verify native Memory, AI readiness, pill routing, and Rewind Anything polish."""

    def test_01_plain_english_helpers_and_theme_parity(self) -> None:
        self.assertEqual(_friendly_scope("whole_system"), "Whole PC")
        self.assertEqual(_friendly_scope("home"), "Personal files")
        self.assertEqual(_friendly_scope("sios_actions"), "SiOS actions")

        sanitized = _sanitize_plain_english("Restored snap_20261228_120000 in whole_system after pre_rewind")
        self.assertNotIn("snap_20261228_120000", sanitized)
        self.assertNotIn("whole_system", sanitized)
        self.assertNotIn("pre_rewind", sanitized)
        self.assertIn("Whole PC", sanitized)
        self.assertIn("Saved before rewind", sanitized)

        ts_out = _friendly_timestamp("2026-12-28T14:30:00+00:00")
        self.assertNotIn("2026-12-28T", ts_out)
        self.assertNotIn("+00:00", ts_out)

        self.assertIn(".sios-rewind-confirm-box", REWIND_CSS)
        for kwargs in (
            {"dark_mode": True, "warm_screen": False, "high_contrast": False},
            {"dark_mode": False, "warm_screen": True, "high_contrast": False},
            {"dark_mode": True, "warm_screen": True, "high_contrast": False},
            {"dark_mode": False, "warm_screen": False, "high_contrast": True},
        ):
            css = _BreathAppMixin._build_theme_css_overlays(**kwargs)
            self.assertIn(".sios-rewind-header", css)
            self.assertIn(".sios-rewind-preview-card", css)
            self.assertIn(".sios-rewind-confirm-box", css)

    def test_02_ai_readiness_helper_returns_plain_english(self) -> None:
        summary = _BreathAppMixin._run_ai_readiness_check()
        self.assertIsInstance(summary, str)
        self.assertTrue(any(tier in summary for tier in ("Light PC", "Everyday PC", "Power PC", "Workstation")))
        self.assertIn("Active:", summary)
        self.assertTrue(
            "already matches this PC well" in summary or "fits this PC" in summary,
            f"Unexpected readiness text: {summary}",
        )

    def test_03_pill_routing_is_native_for_memory_and_models(self) -> None:
        calls: list[tuple[str, str | None]] = []
        web_launched = [False]

        class _StubMixin(_BreathAppMixin):
            def _open_settings_drawer(self, focus_section: str | None = None) -> None:
                calls.append(("settings", focus_section))

            def _ensure_on_demand_web_shell(self):  # type: ignore[override]
                web_launched[0] = True
                return None

        stub = _StubMixin()
        stub._suggested_tab = "memory"
        stub._on_open_suggested_tab()
        stub._suggested_tab = "models"
        stub._on_open_suggested_tab()

        self.assertEqual(calls, [("settings", "memory"), ("settings", "ai")])
        self.assertFalse(web_launched[0], "Open Memory / Open AI Models must never launch web shell")

    def test_04_verify_destructive_native_is_fail_closed(self) -> None:
        mixin = _BreathAppMixin()
        deny_v = StaticApprovalVerifier(approved=False, reason="denied")
        mixin._approval_verifier = deny_v
        self.assertFalse(
            mixin._verify_destructive_native(
                action="memory_clear_all",
                target="local_adaptive_memory",
                summary="Clear all memory",
            )
        )
        self.assertEqual(len(deny_v.calls), 1)

        allow_v = StaticApprovalVerifier(approved=True, reason="approved")
        mixin._approval_verifier = allow_v
        self.assertTrue(
            mixin._verify_destructive_native(
                action="memory_clear_all",
                target="local_adaptive_memory",
                summary="Clear all memory",
            )
        )
        self.assertEqual(len(allow_v.calls), 1)

    @unittest.skipUnless(_has_gtk4(), "GTK4 not available")
    def test_05_live_gtk4_native_memory_forget_and_fail_closed_clear_all(self) -> None:
        probe = r'''
import json, os, sys
import gi
gi.require_version("Gtk", "4.0")
from gi.repository import Gtk, GLib

from sios.memory.adaptive import AdaptiveMemoryStore
from sios.ui.app import launch_breath_ui
from sios.ui.approval_dialog import StaticApprovalVerifier

store = AdaptiveMemoryStore()
i1 = store.upsert_item(kind="preference", key="theme_pref", title="Prefers calm dark theme", content="Uses dark theme in the evening")
i2 = store.upsert_item(kind="fact", key="workspace_proj", title="Working on ProjectAlpha", content="Main local project folder")
raw_ids = [i1.id, i2.id]

result = {"ok": False}

def _walk(w):
    yield w
    c = w.get_first_child() if hasattr(w, "get_first_child") else None
    while c is not None:
        yield from _walk(c)
        c = c.get_next_sibling()

def _texts(w):
    out = []
    for x in _walk(w):
        if hasattr(x, "get_label") and callable(x.get_label) and x.get_label():
            out.append(str(x.get_label()))
        if hasattr(x, "get_text") and callable(x.get_text) and not isinstance(x, Gtk.Entry) and x.get_text():
            out.append(str(x.get_text()))
    return out

def _find_btn(root, label):
    for x in _walk(root):
        if isinstance(x, Gtk.Button) and x.get_label() == label and x.get_visible():
            return x
    return None

orig_run = Gtk.Application.run

def _hook_run(self, *args, **kwargs):
    def _step1():
        wins = self.get_windows()
        if not wins:
            return True
        self._suggested_tab = "memory"
        self._on_open_suggested_tab()

        mem_sec = getattr(self, "_settings_memory_widget", None)
        texts_initial = _texts(mem_sec) if mem_sec is not None else []
        result["has_2_items_summary"] = any("2 saved items" in t for t in texts_initial)
        result["shows_plain_items"] = any("Prefers calm dark theme" in t for t in texts_initial) and any("ProjectAlpha" in t for t in texts_initial)
        result["zero_raw_ids"] = not any(rid in t for rid in raw_ids for t in texts_initial)

        forget_btn = _find_btn(mem_sec, "Forget")
        result["found_forget_btn"] = forget_btn is not None
        if forget_btn is not None:
            forget_btn.emit("clicked")
        result["count_after_forget"] = len(store.list_items(limit=25))

        self._approval_verifier = StaticApprovalVerifier(approved=False, reason="denied in test")
        clear_btn = _find_btn(mem_sec, "Clear all")
        if clear_btn is not None:
            clear_btn.emit("clicked")
        yes_btn = _find_btn(mem_sec, "Yes, forget everything")
        result["found_confirm_yes"] = yes_btn is not None
        if yes_btn is not None:
            yes_btn.emit("clicked")

        def _step2():
            result["count_after_denied_clear"] = len(store.list_items(limit=25))
            self._approval_verifier = StaticApprovalVerifier(approved=True, reason="approved in test")
            cb2 = _find_btn(mem_sec, "Clear all")
            if cb2 is not None:
                cb2.emit("clicked")
            yb2 = _find_btn(mem_sec, "Yes, forget everything")
            if yb2 is not None:
                yb2.emit("clicked")

            def _step3():
                result["count_after_approved_clear"] = len(store.list_items(limit=25))
                ai_sec = getattr(self, "_settings_ai_widget", None)
                rbtn = _find_btn(ai_sec, "Check readiness") if ai_sec is not None else None
                result["found_readiness_btn"] = rbtn is not None
                if rbtn is not None:
                    rbtn.emit("clicked")

                def _step4():
                    ai_texts = _texts(ai_sec) if ai_sec is not None else []
                    result["ai_readiness_shown"] = any("Active:" in t for t in ai_texts)
                    result["ok"] = True
                    self.quit()
                    return False

                GLib.timeout_add(350, _step4)
                return False

            GLib.timeout_add(250, _step3)
            return False

        GLib.timeout_add(250, _step2)
        return False

    GLib.timeout_add(200, _step1)
    return orig_run(self, *args, **kwargs)

Gtk.Application.run = _hook_run
launch_breath_ui(fullscreen=False)
print("PROBE_JSON:" + json.dumps(result))
'''
        with tempfile.TemporaryDirectory(prefix="sios_u89_mem_") as tmp:
            env = dict(os.environ)
            env["SIOS_HOME"] = tmp
            env["SIOS_SKIP_FIRST_BOOT"] = "1"
            env["GDK_BACKEND"] = "x11"
            env["GSK_RENDERER"] = "cairo"
            proc = subprocess.run(
                ["xvfb-run", "-a", "-s", "-screen 0 1280x800x24", sys.executable, "-c", probe],
                cwd=str(REPO_ROOT),
                env=env,
                capture_output=True,
                text=True,
                timeout=45,
            )
            self.assertEqual(proc.returncode, 0, f"stderr: {proc.stderr[-1000:]}\nstdout: {proc.stdout[-1000:]}")
            line = next((l for l in proc.stdout.splitlines() if l.startswith("PROBE_JSON:")), "")
            self.assertTrue(line, f"Missing PROBE_JSON in stdout: {proc.stdout[-1000:]}")
            data = json.loads(line.split("PROBE_JSON:", 1)[1])
            self.assertTrue(data["ok"])
            self.assertTrue(data["has_2_items_summary"])
            self.assertTrue(data["shows_plain_items"])
            self.assertTrue(data["zero_raw_ids"])
            self.assertTrue(data["found_forget_btn"])
            self.assertEqual(data["count_after_forget"], 1)
            self.assertTrue(data["found_confirm_yes"])
            self.assertEqual(data["count_after_denied_clear"], 1, "Denied Clear all must not wipe memory")
            self.assertEqual(data["count_after_approved_clear"], 0, "Approved Clear all must wipe memory")
            self.assertTrue(data["found_readiness_btn"])
            self.assertTrue(data["ai_readiness_shown"])

    @unittest.skipUnless(_has_gtk4(), "GTK4 not available")
    def test_06_live_gtk4_rewind_fail_closed_confirm_and_back_navigation(self) -> None:
        probe = r'''
import json, os
from pathlib import Path
import gi
gi.require_version("Gtk", "4.0")
from gi.repository import Gtk

from sios.rewind.engine import RewindEngine
from sios.rewind.store import RewindStore
from sios.ui.rewind_view import build_rewind_screen

home_dir = Path(os.environ["SIOS_HOME"]) / "user_files"
home_dir.mkdir(parents=True, exist_ok=True)
doc = home_dir / "notes.txt"
doc.write_text("version-1", encoding="utf-8")

eng = RewindEngine(store=RewindStore(Path(os.environ["SIOS_HOME"]) / "rewind_store"), roots={"home": home_dir})
s1 = eng.snapshot(trigger="manual", label="Before editing ProjectAlpha")
doc.write_text("version-2", encoding="utf-8")
eng.snapshot(trigger="manual", label="After editing ProjectAlpha")

back_called = [0]
gate_decision = [False]
gate_calls = []

def _confirm(*, action, target, summary):
    gate_calls.append({"action": action, "target": target, "summary": summary})
    return gate_decision[0]

root, refresh = build_rewind_screen(Gtk, on_back=lambda: back_called.__setitem__(0, back_called[0] + 1), engine=eng, confirm_fn=_confirm)

def _walk(w):
    yield w
    c = w.get_first_child() if hasattr(w, "get_first_child") else None
    while c is not None:
        yield from _walk(c)
        c = c.get_next_sibling()

def _find_btn(label):
    for x in _walk(root):
        if isinstance(x, Gtk.Button) and x.get_label() == label and x.get_visible():
            return x
    return None

def _texts():
    out = []
    for x in _walk(root):
        if hasattr(x, "get_label") and callable(x.get_label) and x.get_label():
            out.append(str(x.get_label()))
        if hasattr(x, "get_text") and callable(x.get_text) and x.get_text():
            out.append(str(x.get_text()))
    return out

content_after_preview = doc.read_text(encoding="utf-8")
all_txt = _texts()
no_raw_snap_id = not any(s1.id in t for t in all_txt)

for x in _walk(root):
    if isinstance(x, Gtk.Switch):
        x.set_active(False)

rw_btn = _find_btn("Rewind to this point")
rw_btn.emit("clicked")
content_before_confirm = doc.read_text(encoding="utf-8")
confirm_btn = _find_btn("Confirm rewind")
assert confirm_btn is not None, "Expected inline Confirm rewind button"

gate_decision[0] = False
confirm_btn.emit("clicked")
content_after_denied = doc.read_text(encoding="utf-8")

gate_decision[0] = True
rw_btn.emit("clicked")
confirm_btn2 = _find_btn("Confirm rewind")
confirm_btn2.emit("clicked")
content_after_approved = doc.read_text(encoding="utf-8")

back_btn = _find_btn("← Back")
back_btn.emit("clicked")

print("PROBE_JSON:" + json.dumps({
    "content_after_preview": content_after_preview,
    "no_raw_snap_id": no_raw_snap_id,
    "content_before_confirm": content_before_confirm,
    "content_after_denied": content_after_denied,
    "content_after_approved": content_after_approved,
    "gate_calls": len(gate_calls),
    "back_called": back_called[0],
}))
'''
        with tempfile.TemporaryDirectory(prefix="sios_u89_rw_") as tmp:
            env = dict(os.environ)
            env["SIOS_HOME"] = tmp
            env["GDK_BACKEND"] = "x11"
            env["GSK_RENDERER"] = "cairo"
            proc = subprocess.run(
                ["xvfb-run", "-a", "-s", "-screen 0 1280x800x24", sys.executable, "-c", probe],
                cwd=str(REPO_ROOT),
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, f"stderr: {proc.stderr[-1000:]}\nstdout: {proc.stdout[-1000:]}")
            line = next((l for l in proc.stdout.splitlines() if l.startswith("PROBE_JSON:")), "")
            self.assertTrue(line, f"Missing PROBE_JSON: {proc.stdout[-1000:]}")
            data = json.loads(line.split("PROBE_JSON:", 1)[1])
            self.assertEqual(data["content_after_preview"], "version-2")
            self.assertTrue(data["no_raw_snap_id"])
            self.assertEqual(data["content_before_confirm"], "version-2")
            self.assertEqual(data["content_after_denied"], "version-2")
            self.assertEqual(data["content_after_approved"], "version-1")
            self.assertEqual(data["gate_calls"], 2)
            self.assertEqual(data["back_called"], 1)


if __name__ == "__main__":
    unittest.main()
