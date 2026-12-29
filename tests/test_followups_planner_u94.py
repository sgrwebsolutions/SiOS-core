"""Unit tests for Upgrade 94 (ADR 0170):

1. Screen lock pauses the wake listener (logind Lock/Unlock, LockedHint, PrepareForSleep,
   labwc/swaylock path, and fail-safe on unknown lock state) using a fake D-Bus.
2. Conversational follow-ups & bounded local-only short-term dialogue state
   (repeat, undo/never mind, same-for-target, plan extension, pronouns + fail-closed
   native approval, what-did-you-just-do, ambiguous clarification, secret path exclusion,
   clear on request & mode reset, wired into text chat, overlay, and voice).
3. Free-form local-AI planning with strict schema validation, 8-step cap, non-mutating
   preview + single confirmation, invalid plan rejection -> plain-English fallback,
   using a stub LLM (never calling real Ollama in unit tests).
"""

from __future__ import annotations

import ast
import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

from sios.core.assistant_context import AssistantContext
from sios.core.chat_router import route_chat_message
from sios.core.dialogue_state import (
    MAX_DIALOGUE_TURNS,
    clear_dialogue_state,
    load_dialogue_turns,
    record_dialogue_turn,
)
from sios.core.local_planner import (
    CHAIN_ACTION_SCHEMAS,
    format_planner_fallback_reply,
    propose_local_ai_plan,
    validate_proposed_chain,
)
from sios.core.task_chain import KNOWN_CHAIN_ACTIONS, MAX_CHAIN_STEPS
from sios.ui.lock_watcher import ScreenLockWakeGuard
from sios.ui.native_chat import handle_native_chat
from sios.ui.voice_overlay import VoiceOverlayController, WakeOverlayListener
from sios.voice.pipeline import STTResult, VoiceSettings

REPO_ROOT = Path(__file__).resolve().parents[1]


class _FakeVariant:
    def __init__(self, value: Any) -> None:
        self._value = value

    def unpack(self) -> Any:
        return self._value


class _FakeDBus:
    """Minimal fake Gio.DBusConnection for deterministic lock/unlock/sleep tests."""

    def __init__(
        self,
        *,
        session_path: str | None = "/org/freedesktop/login1/session/_31",
        initial_locked_hint: bool | None = False,
        fail_session_lookup: bool = False,
        fail_locked_hint: bool = False,
    ) -> None:
        self.session_path = session_path
        self.initial_locked_hint = initial_locked_hint
        self.fail_session_lookup = fail_session_lookup
        self.fail_locked_hint = fail_locked_hint
        self.subs: list[tuple[int, str, str, str, Any]] = []
        self._next_id = 1
        self.unsubscribed: list[int] = []

    def signal_subscribe(
        self, sender: str, iface: str, member: str, obj_path: str, _arg0: Any, _flags: Any, cb: Any
    ) -> int:
        sid = self._next_id
        self._next_id += 1
        self.subs.append((sid, iface, member, obj_path, cb))
        return sid

    def signal_unsubscribe(self, sub_id: int) -> None:
        self.unsubscribed.append(sub_id)
        self.subs = [s for s in self.subs if s[0] != sub_id]

    def call_sync(
        self, _bus_name: str, obj_path: str, iface: str, method: str, params: Any, *_rest: Any
    ) -> Any:
        if iface == "org.freedesktop.login1.Manager" and method in ("GetSessionByPID", "GetSession"):
            if self.fail_session_lookup or not self.session_path:
                raise RuntimeError("session lookup failed")
            return _FakeVariant((self.session_path,))
        if iface == "org.freedesktop.DBus.Properties" and method == "Get":
            if self.fail_locked_hint or self.initial_locked_hint is None:
                raise RuntimeError("LockedHint unreadable")
            return _FakeVariant((_FakeVariant(self.initial_locked_hint),))
        raise RuntimeError(f"unexpected call {iface}.{method} on {obj_path}")

    def emit(self, iface: str, member: str, obj_path: str, params: Any = None) -> None:
        for _sid, s_iface, s_member, s_path, cb in list(self.subs):
            if s_iface == iface and s_member == member and s_path == obj_path:
                cb(self, 'org.freedesktop.login1', obj_path, iface, member, params)


class _StubLocalBackend:
    name = "ollama"
    model = "qwen2.5:1.5b"
    is_local = True

    def __init__(self, payload: Any, *, delay_s: float = 0.0) -> None:
        self._payload = payload
        self._delay_s = delay_s
        self.calls: list[list[dict[str, str]]] = []

    def complete(self, messages: list[dict[str, str]], _tools: list[Any]) -> Any:
        self.calls.append(messages)
        if self._delay_s > 0:
            time.sleep(self._delay_s)
        text = self._payload if isinstance(self._payload, str) else json.dumps(self._payload)
        return type('Resp', (), {'text': text})()


class TestScreenLockWakeGuardU94(unittest.TestCase):
    def _make_listener(self, *, enabled: bool = True) -> WakeOverlayListener:
        return WakeOverlayListener(
            enabled=enabled,
            phrase="Hey SiOS",
            frame_source_fn=lambda: None,
            frame_sleep_s=0.02,
        )

    def test_logind_lock_unlock_and_wake_disabled_during_lock(self) -> None:
        wl = self._make_listener(enabled=True)
        bus = _FakeDBus(initial_locked_hint=False)
        guard = ScreenLockWakeGuard(wl, swaylock_check_fn=lambda: False)
        try:
            self.assertTrue(guard.attach(bus))
            self.assertTrue(guard.can_listen)
            self.assertTrue(wl.start())
            self.assertTrue(wl.running)

            # Lock signal pauses listener immediately.
            bus.emit("org.freedesktop.login1.Session", "Lock", bus.session_path)
            self.assertFalse(guard.can_listen)
            self.assertFalse(wl.running)
            self.assertTrue(wl.paused_for_power)

            # Unlock resumes when wake word is still enabled.
            bus.emit("org.freedesktop.login1.Session", "Unlock", bus.session_path)
            self.assertTrue(guard.can_listen)
            self.assertTrue(wl.running)

            # Lock again, disable wake word while locked, then unlock -> MUST NOT resume.
            bus.emit("org.freedesktop.login1.Session", "Lock", bus.session_path)
            self.assertFalse(wl.running)
            wl.set_enabled(False)
            bus.emit("org.freedesktop.login1.Session", "Unlock", bus.session_path)
            self.assertFalse(wl.running)
            self.assertFalse(wl.enabled)
        finally:
            guard.detach()
            wl.stop()

    def test_locked_hint_properties_changed_and_initial_locked(self) -> None:
        wl = self._make_listener(enabled=True)
        bus = _FakeDBus(initial_locked_hint=True)
        guard = ScreenLockWakeGuard(wl, swaylock_check_fn=lambda: False)
        try:
            self.assertTrue(guard.attach(bus))
            self.assertFalse(guard.can_listen)
            self.assertFalse(wl.start())
            self.assertFalse(wl.running)

            # PropertiesChanged LockedHint=False resumes listener.
            bus.emit(
                "org.freedesktop.DBus.Properties",
                "PropertiesChanged",
                bus.session_path,
                _FakeVariant(("org.freedesktop.login1.Session", {"LockedHint": _FakeVariant(False)}, [])),
            )
            self.assertTrue(guard.can_listen)
            self.assertTrue(wl.running)

            # PropertiesChanged LockedHint=True pauses again.
            bus.emit(
                "org.freedesktop.DBus.Properties",
                "PropertiesChanged",
                bus.session_path,
                _FakeVariant(("org.freedesktop.login1.Session", {"LockedHint": _FakeVariant(True)}, [])),
            )
            self.assertFalse(wl.running)
        finally:
            guard.detach()
            wl.stop()

    def test_swaylock_and_suspend_interaction(self) -> None:
        wl = self._make_listener(enabled=True)
        bus = _FakeDBus(initial_locked_hint=False)
        swaylock_state = {"running": False}
        guard = ScreenLockWakeGuard(wl, swaylock_check_fn=lambda: swaylock_state["running"])
        try:
            self.assertTrue(guard.attach(bus))
            self.assertTrue(wl.start())

            # swaylock appears -> pauses.
            swaylock_state["running"] = True
            self.assertTrue(guard.poll_swaylock())
            self.assertFalse(wl.running)
            self.assertIn("swaylock", wl.status_label)

            # PrepareForSleep(True) then (False) while swaylock still active -> stays paused.
            bus.emit("org.freedesktop.login1.Manager", "PrepareForSleep", "/org/freedesktop/login1", _FakeVariant((True,)))
            bus.emit("org.freedesktop.login1.Manager", "PrepareForSleep", "/org/freedesktop/login1", _FakeVariant((False,)))
            self.assertFalse(wl.running)

            # swaylock exits -> resumes.
            swaylock_state["running"] = False
            self.assertFalse(guard.poll_swaylock())
            self.assertTrue(wl.running)
        finally:
            guard.detach()
            wl.stop()

    def test_fails_safe_when_lock_state_unknown(self) -> None:
        # 1. No bus at all -> fail safe.
        wl1 = self._make_listener(enabled=True)
        g1 = ScreenLockWakeGuard(wl1, swaylock_check_fn=lambda: False)
        self.assertFalse(g1.attach(None))
        self.assertEqual(g1.lock_state, "unknown")
        self.assertFalse(g1.can_listen)
        self.assertFalse(wl1.start())
        self.assertFalse(wl1.running)

        # 2. Session lookup fails -> fail safe.
        wl2 = self._make_listener(enabled=True)
        g2 = ScreenLockWakeGuard(wl2, swaylock_check_fn=lambda: False)
        self.assertFalse(g2.attach(_FakeDBus(fail_session_lookup=True)))
        self.assertFalse(wl2.start())

        # 3. LockedHint unreadable -> fail safe.
        wl3 = self._make_listener(enabled=True)
        g3 = ScreenLockWakeGuard(wl3, swaylock_check_fn=lambda: False)
        self.assertFalse(g3.attach(_FakeDBus(fail_locked_hint=True)))
        self.assertFalse(wl3.start())

        # 4. Bus disconnects mid-session -> pauses immediately.
        wl4 = self._make_listener(enabled=True)
        g4 = ScreenLockWakeGuard(wl4, swaylock_check_fn=lambda: False)
        try:
            self.assertTrue(g4.attach(_FakeDBus(initial_locked_hint=False)))
            self.assertTrue(wl4.start())
            g4.on_bus_closed()
            self.assertEqual(g4.lock_state, "unknown")
            self.assertFalse(wl4.running)
        finally:
            g4.detach()
            wl4.stop()


class TestConversationalFollowupsU94(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sios-u94-test-")
        root = Path(self._tmp.name)
        self.home = root / "home"
        self.base = root / "sios_home"
        self.base.mkdir(parents=True, exist_ok=True)
        for d in ("Documents", "Downloads", "Desktop", "Pictures"):
            (self.home / d).mkdir(parents=True, exist_ok=True)
        (self.home / "Downloads" / "notes.pdf").write_text("pdf", encoding="utf-8")
        (self.home / "Documents" / "report.txt").write_text("hello", encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_repeat_same_for_and_what_did_you_just_do(self) -> None:
        r1 = route_chat_message("find duplicates in Documents", base_dir=self.base, home_dir=self.home)
        self.assertTrue(r1.handled)

        # 'do that again'
        r2 = route_chat_message("do that again", base_dir=self.base, home_dir=self.home)
        self.assertTrue(r2.handled)

        # 'same for Downloads'
        r3 = route_chat_message("same for Downloads", base_dir=self.base, home_dir=self.home)
        self.assertTrue(r3.handled)
        self.assertIn("Downloads", str(r3.data.get("rewritten_to") or ""))

        # 'what did you just do?'
        r4 = route_chat_message("what did you just do?", base_dir=self.base, home_dir=self.home)
        self.assertTrue(r4.handled)
        self.assertEqual(r4.intent, "dialogue_summary")
        self.assertIn("Downloads", r4.reply)

    def test_extend_pending_plan_and_confirm_once(self) -> None:
        r1 = route_chat_message(
            "make a folder ProjectAlpha in Documents and move my PDFs from Downloads there",
            base_dir=self.base,
            home_dir=self.home,
        )
        self.assertEqual(r1.intent, "task_chain_plan")
        self.assertEqual(len(r1.data["plan"]["steps"]), 2)
        self.assertFalse((self.home / "Documents" / "ProjectAlpha").exists())

        # Extend pending plan with 'and also remind me at 6'
        r2 = route_chat_message("and also remind me at 6pm", base_dir=self.base, home_dir=self.home)
        self.assertEqual(r2.intent, "dialogue_plan_extended")
        self.assertEqual(len(r2.data["plan"]["steps"]), 3)
        self.assertEqual(r2.data["plan"]["steps"][2]["action"], "chain_reminder")
        # Still non-mutating before confirmation!
        self.assertFalse((self.home / "Documents" / "ProjectAlpha").exists())

        # Single confirmation runs all 3 steps.
        r3 = route_chat_message("yes", base_dir=self.base, home_dir=self.home)
        self.assertTrue(r3.handled)
        self.assertTrue((self.home / "Documents" / "ProjectAlpha").is_dir())
        self.assertTrue((self.home / "Documents" / "ProjectAlpha" / "notes.pdf").is_file())

        # 'undo that' proposes undo keeping approval (non-mutating until yes).
        r4 = route_chat_message("undo that", base_dir=self.base, home_dir=self.home)
        self.assertTrue(r4.handled)
        self.assertFalse(r4.data.get("mutated", False))
        self.assertTrue(r4.data.get("proposed", False) or "undo" in r4.reply.lower())
        self.assertTrue((self.home / "Documents" / "ProjectAlpha" / "notes.pdf").is_file())

    def test_pronouns_ambiguous_clarification_and_fail_closed_delete(self) -> None:
        f1 = self.home / "Documents" / "alpha.txt"
        f2 = self.home / "Documents" / "beta.txt"
        f1.write_text("a", encoding="utf-8")
        f2.write_text("b", encoding="utf-8")

        # Record a turn with 2 files -> singular 'open it' must clarify, not guess.
        record_dialogue_turn(
            self.base,
            user_text="list files",
            reply="Found alpha.txt and beta.txt",
            intent="files_list",
            data={"files": [str(f1), str(f2)]},
        )
        r_amb = route_chat_message("open it", base_dir=self.base, home_dir=self.home)
        self.assertEqual(r_amb.intent, "dialogue_clarify")
        self.assertIn("alpha.txt", r_amb.reply)
        self.assertIn("beta.txt", r_amb.reply)

        # Plural 'delete them' -> Turn 1 preview (non-mutating), Turn 2 fail-closed native approval.
        r_del = route_chat_message("delete them", base_dir=self.base, home_dir=self.home)
        self.assertEqual(r_del.intent, "dialogue_pronoun_plan")
        self.assertEqual(len(r_del.data["plan"]["steps"]), 2)
        self.assertTrue(f1.exists() and f2.exists())

        # Confirm with native approval denied -> files MUST NOT be deleted (fail-closed).
        r_exec = route_chat_message(
            "yes",
            base_dir=self.base,
            home_dir=self.home,
            confirm_fn=lambda _prompt: False,
        )
        self.assertTrue(r_exec.handled)
        self.assertTrue(f1.exists() and f2.exists())

    def test_secret_paths_excluded_and_cleared_on_request_and_mode_reset(self) -> None:
        # Secret paths must never be stored in dialogue_state.
        record_dialogue_turn(
            self.base,
            user_text="check documents",
            reply="Checked",
            intent="files_list",
            data={"files": [str(self.home / ".ssh" / "id_rsa"), str(self.home / "Documents" / "report.txt")]},
        )
        turns = load_dialogue_turns(self.base)
        self.assertEqual(len(turns), 1)
        self.assertFalse(any(".ssh" in f for f in turns[0].files))
        self.assertTrue(any("report.txt" in f for f in turns[0].files))

        # Secret target in 'same for ~/.ssh' is blocked.
        r_sec = route_chat_message("same for ~/.ssh", base_dir=self.base, home_dir=self.home)
        self.assertEqual(r_sec.intent, "dialogue_blocked_secret")

        # Bounded to MAX_DIALOGUE_TURNS.
        for i in range(MAX_DIALOGUE_TURNS + 5):
            record_dialogue_turn(
                self.base,
                user_text=f"turn {i}",
                reply=f"ok {i}",
                intent="check",
            )
        self.assertEqual(len(load_dialogue_turns(self.base)), MAX_DIALOGUE_TURNS)

        # Cleared on explicit request.
        r_clr = route_chat_message("clear conversation", base_dir=self.base, home_dir=self.home)
        self.assertEqual(r_clr.intent, "dialogue_clear")
        self.assertEqual(load_dialogue_turns(self.base), [])

        # Cleared on mode reset via handle_native_chat.
        record_dialogue_turn(self.base, user_text="check disk space", reply="ok", intent="disk")
        self.assertEqual(len(load_dialogue_turns(self.base)), 1)
        handle_native_chat("switch to manual mode", base_dir=self.base)
        self.assertEqual(load_dialogue_turns(self.base), [])

    def test_wired_into_voice_overlay_controller(self) -> None:
        ctrl = VoiceOverlayController(
            VoiceSettings(enabled=True),
            stt_fn=lambda _pcm: STTResult(ok=True, text="what did you just do?"),
            route_fn=lambda text, ctx: handle_native_chat(
                text, base_dir=self.base, home_dir=self.home, input_style="voice", context=ctx
            ),
            speak_fn=lambda _txt: True,
        )
        handle_native_chat("check disk space", base_dir=self.base, home_dir=self.home, input_style="voice")
        out = ctrl.submit_transcript("what did you just do?", context=AssistantContext(mode="talk"))
        self.assertTrue(out['ok'])
        self.assertEqual(out["routed"]["intent"], "dialogue_summary")
        self.assertIn("check disk space", out["reply"].lower())


class TestLocalAIPlannerU94(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sios-u94-plan-")
        root = Path(self._tmp.name)
        self.home = root / "home"
        self.base = root / "sios_home"
        self.base.mkdir(parents=True, exist_ok=True)
        for d in ("Documents", "Downloads", "Desktop", "Pictures"):
            (self.home / d).mkdir(parents=True, exist_ok=True)
        (self.home / "Downloads" / "alpha.pdf").write_text("pdf", encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_schemas_cover_all_known_chain_actions(self) -> None:
        self.assertEqual(set(CHAIN_ACTION_SCHEMAS.keys()), set(KNOWN_CHAIN_ACTIONS))

    def test_valid_freeform_plan_preview_then_confirm_once(self) -> None:
        stub = _StubLocalBackend(
            {
                "steps": [
                    {"action": "chain_create_folder", "args": {"folder_name": "ProjectAlpha", "parent": "Documents"}},
                    {"action": "chain_move_files", "args": {"what": "pdfs", "src": "Downloads", "dst": "ProjectAlpha"}},
                    {"action": "chain_reminder", "args": {"text": "remind me at 6pm to review ProjectAlpha"}},
                ]
            }
        )
        res = route_chat_message(
            "Prepare a fresh ProjectAlpha workspace and nudge me at 6pm",
            base_dir=self.base,
            home_dir=self.home,
            enable_ai_planner=True,
            ai_backend_factory=lambda: stub,
        )
        self.assertTrue(res.handled)
        self.assertEqual(res.intent, "local_ai_plan")
        self.assertFalse(res.data["mutated"])
        self.assertEqual(len(res.data["plan"]["steps"]), 3)
        self.assertFalse((self.home / "Documents" / "ProjectAlpha").exists())

        # Confirm once -> executes all 3 steps.
        res2 = route_chat_message("yes", base_dir=self.base, home_dir=self.home)
        self.assertTrue(res2.handled)
        self.assertTrue((self.home / "Documents" / "ProjectAlpha").is_dir())
        self.assertTrue((self.home / "Documents" / "ProjectAlpha" / "alpha.pdf").is_file())

    def test_caps_at_8_steps(self) -> None:
        ten_steps = [
            {"action": "chain_create_folder", "args": {"folder_name": f"Folder{i}", "parent": "Documents"}}
            for i in range(10)
        ]
        plan, reason = validate_proposed_chain({"steps": ten_steps}, raw_request="make 10", home_dir=self.home)
        self.assertIsNotNone(plan)
        self.assertEqual(reason, "ok")
        assert plan is not None
        self.assertEqual(len(plan.steps), MAX_CHAIN_STEPS)
        self.assertTrue(plan.truncated)

    def test_rejects_invalid_and_unsafe_plans_with_plain_english_fallback(self) -> None:
        bad_payloads = [
            {"steps": [{"action": "shell_exec", "args": {"cmd": "rm -rf /"}}]},
            {"steps": [{"action": "chain_create_folder", "args": {"wrong_key": "x"}}]},
            {"steps": [{"action": "chain_delete_target", "args": {"target": "~/.ssh/id_rsa"}}]},
            {"steps": [{"action": "chain_delete_target", "args": {"target": "/etc/passwd"}}]},
            {"steps": [{"action": "chain_router_step", "args": {"clause": "sudo apt remove everything"}}]},
            {"steps": []},
            "not valid json at all",
        ]
        for payload in bad_payloads:
            stub = _StubLocalBackend(payload)
            res = route_chat_message(
                "do something completely freeform and unusual please",
                base_dir=self.base,
                home_dir=self.home,
                enable_ai_planner=True,
                ai_backend_factory=lambda s=stub: s,
            )
            self.assertTrue(res.handled)
            self.assertEqual(res.intent, "local_ai_plan_fallback")
            self.assertIn("here's what i can do", res.reply.lower())
            self.assertFalse(res.data.get("mutated", False))

        # Timeout also falls back cleanly.
        slow = _StubLocalBackend({'steps': []}, delay_s=0.5)
        out = propose_local_ai_plan(
            "slow request",
            base_dir=self.base,
            home_dir=self.home,
            ai_backend_factory=lambda: slow,
            timeout_s=0.05,
        )
        self.assertFalse(out.valid)
        self.assertEqual(out.rejection_reason, "timeout")
        self.assertEqual(out.fallback_reply, format_planner_fallback_reply())

    def test_dev_bench_file_integrity(self) -> None:
        bench_path = REPO_ROOT / "tests" / "bench" / "dev_followups.json"
        data = json.loads(bench_path.read_text(encoding='utf-8'))
        cases = data["cases"]
        self.assertGreaterEqual(len(cases), 40)
        langs = {c["lang"] for c in cases}
        self.assertEqual(langs, {"en", "fr", "ru"})

    def test_u94_code_hygiene_ast_and_cli_import_time(self) -> None:
        targets = [
            REPO_ROOT / "src" / "sios" / "ui" / "lock_watcher.py",
            REPO_ROOT / "src" / "sios" / "core" / "dialogue_state.py",
            REPO_ROOT / "src" / "sios" / "core" / "local_planner.py",
        ]
        for path in targets:
            src = path.read_text(encoding='utf-8')
            tree = ast.parse(src, feature_version=(3, 10))
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    span = (node.end_lineno or node.lineno) - node.lineno + 1
                    self.assertLessEqual(span, 250, f'{path.name}:{node.name} is {span} lines')
        t0 = time.perf_counter()
        proc = subprocess.run(
            [sys.executable, "-c", "import sios.cli"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        dt_ms = (time.perf_counter() - t0) * 1000.0
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertLess(dt_ms, 500.0)  # subprocess startup + import


if __name__ == "__main__":
    unittest.main()
