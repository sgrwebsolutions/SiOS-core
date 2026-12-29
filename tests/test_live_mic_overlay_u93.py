"""Upgrade 93 (ADR 0169): Live mic wake listener, streaming partials, hold-to-talk,
floating overlay, and overlay-only speech shortening."""

from __future__ import annotations

import ast
import math
import struct
import sys
import tempfile
import threading
import time
import unittest
import wave
from pathlib import Path
from typing import Any
from unittest import mock

from sios.ui.command_overlay import build_floating_command_overlay, build_labwc_rc_xml
from sios.ui.voice_overlay import (
    HoldToTalkStateMachine,
    StreamingTranscriptWorker,
    VoiceOverlayController,
    WakeOverlayListener,
    short_spoken_summary,
)
from sios.voice.capture import (
    AudioDevice,
    LiveWakeFrameSource,
    build_capture_command,
    detect_capture_backend,
)
from sios.voice.config import VoiceSettings
from sios.voice.stt import PushToTalkRecorder, STTResult


def _make_tone_pcm(duration_s: float = 0.6, freq_hz: float = 440.0, amp: int = 8000, sr: int = 16000) -> bytes:
    n = int(sr * duration_s)
    samples = [int(amp * math.sin(2.0 * math.pi * freq_hz * i / sr)) for i in range(n)]
    return struct.pack(f"<{n}h", *samples)


def _write_wav(path: Path, pcm: bytes, sr: int = 16000) -> None:
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm)


class _FakeWidget:
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.args = args
        self.kwargs = kwargs
        self.classes: set[str] = set()
        self.visible = True
        self.label = kwargs.get("label", "")
        self.text = ""
        self.children: list[Any] = []
        self.controllers: list[Any] = []
        self.signals: dict[str, list[Any]] = {}
        self.decorated = True
        self.resizable = True
        self.presented = 0
        self.child: Any = None

    def add_css_class(self, c: str) -> None:
        self.classes.add(c)

    def remove_css_class(self, c: str) -> None:
        self.classes.discard(c)

    def set_hexpand(self, _v: bool) -> None:
        pass

    def set_vexpand(self, _v: bool) -> None:
        pass

    def set_halign(self, _v: Any) -> None:
        pass

    def set_valign(self, _v: Any) -> None:
        pass

    def set_margin_top(self, _v: int) -> None:
        pass

    def set_size_request(self, _w: int, _h: int) -> None:
        pass

    def set_visible(self, v: bool) -> None:
        self.visible = bool(v)

    def get_visible(self) -> bool:
        return self.visible

    def set_label(self, txt: str) -> None:
        self.label = txt

    def get_text(self) -> str:
        return self.text

    def set_text(self, txt: str) -> None:
        self.text = txt

    def set_placeholder_text(self, _t: str) -> None:
        pass

    def set_tooltip_text(self, _t: str) -> None:
        pass

    def update_property(self, _p: Any, _v: Any) -> None:
        pass

    def set_xalign(self, _v: float) -> None:
        pass

    def set_wrap(self, _v: bool) -> None:
        pass

    def set_selectable(self, _v: bool) -> None:
        pass

    def set_policy(self, _a: Any, _b: Any) -> None:
        pass

    def set_propagate_natural_height(self, _v: bool) -> None:
        pass

    def set_max_content_height(self, _v: int) -> None:
        pass

    def set_child(self, child: Any) -> None:
        self.child = child

    def append(self, child: Any) -> None:
        self.children.append(child)

    def add_controller(self, ctrl: Any) -> None:
        self.controllers.append(ctrl)

    def connect(self, sig: str, cb: Any) -> None:
        self.signals.setdefault(sig, []).append(cb)

    def set_button(self, _b: int) -> None:
        pass

    def set_propagation_phase(self, _p: Any) -> None:
        pass

    def set_decorated(self, d: bool) -> None:
        self.decorated = bool(d)

    def set_resizable(self, r: bool) -> None:
        self.resizable = bool(r)

    def set_default_size(self, _w: int, _h: int) -> None:
        pass

    def set_hide_on_close(self, _v: bool) -> None:
        pass

    def present(self) -> None:
        self.presented += 1


class _FakeGtk:
    class Orientation:
        VERTICAL = 1
        HORIZONTAL = 2

    class Align:
        FILL = 0
        START = 1
        CENTER = 2
        END = 3

    class PolicyType:
        NEVER = 0
        AUTOMATIC = 1

    class AccessibleProperty:
        LABEL = 1

    class PropagationPhase:
        CAPTURE = 1

    class PickFlags:
        DEFAULT = 0

    Window = _FakeWidget
    Box = _FakeWidget
    Label = _FakeWidget
    Button = _FakeWidget
    Entry = _FakeWidget
    ScrolledWindow = _FakeWidget
    GestureClick = _FakeWidget
    EventControllerKey = _FakeWidget


class _FakeLayerShell:
    class Layer:
        OVERLAY = 3

    class Edge:
        TOP = 0
        BOTTOM = 1
        LEFT = 2
        RIGHT = 3

    class KeyboardMode:
        NONE = 0
        EXCLUSIVE = 1

    def __init__(self) -> None:
        self.inited: list[Any] = []
        self.layer: Any = None
        self.namespace: str = ""
        self.anchors: list[tuple[Any, bool]] = []
        self.keyboard_modes: list[Any] = []

    def is_supported(self) -> bool:
        return True

    def init_for_window(self, win: Any) -> None:
        self.inited.append(win)

    def set_layer(self, _win: Any, layer: Any) -> None:
        self.layer = layer

    def set_namespace(self, _win: Any, ns: str) -> None:
        self.namespace = ns

    def set_anchor(self, _win: Any, edge: Any, val: bool) -> None:
        self.anchors.append((edge, val))

    def set_keyboard_mode(self, _win: Any, mode: Any) -> None:
        self.keyboard_modes.append(mode)


class TestLiveMicOverlayU93(unittest.TestCase):
    def test_capture_backend_selection_order_and_graceful_no_mic(self) -> None:
        pw_dev = AudioDevice(id="alsa_input.usb", name="USB Mic", backend="pipewire", is_default=True)
        pa_dev = AudioDevice(id="alsa_input.pci", name="PCI Mic", backend="pulseaudio", is_default=True)
        alsa_dev = AudioDevice(id="plughw:0,0", name="Card 0", backend="alsa", is_default=True)

        # 1. PipeWire pw-record preferred
        cmd = build_capture_command(pw_dev, which_fn=lambda b: f"/usr/bin/{b}" if b == "pw-record" else None)
        self.assertIsNotNone(cmd)
        self.assertEqual(cmd[0], "pw-record")

        # 2. PulseAudio parec preferred when pw-record unavailable
        cmd = build_capture_command(pa_dev, which_fn=lambda b: f"/usr/bin/{b}" if b == "parec" else None)
        self.assertIsNotNone(cmd)
        self.assertEqual(cmd[0], "parec")

        # 3. ALSA arecord fallback
        cmd = build_capture_command(alsa_dev, which_fn=lambda b: f"/usr/bin/{b}" if b == "arecord" else None)
        self.assertIsNotNone(cmd)
        self.assertEqual(cmd[0], "arecord")

        # 4. sounddevice fallback when no CLI tool exists
        fake_sd = mock.MagicMock()
        fake_sd.query_devices.return_value = {"name": "Mock SD Mic"}
        backend, cmd_out, st = detect_capture_backend(
            devices=[],
            which_fn=lambda _b: None,
            sounddevice_mod=fake_sd,
        )
        self.assertEqual(backend, "sounddevice")
        self.assertIsNone(cmd_out)
        self.assertTrue(st.available)

        # 5. Graceful plain-English status when no mic and no tool exist
        backend2, cmd_out2, st2 = detect_capture_backend(
            devices=[],
            which_fn=lambda _b: None,
            sounddevice_mod=False,
        )
        self.assertEqual(backend2, "none")
        self.assertIsNone(cmd_out2)
        self.assertFalse(st2.available)
        self.assertEqual(st2.fallback, "text")
        self.assertIn("No microphone", st2.reason)

    def test_live_wake_subprocess_wav_source_triggers_and_stays_in_memory(self) -> None:
        """u93_live_wake_ok: real subprocess streaming WAV PCM into LiveWakeFrameSource -> WakeOverlayListener."""
        with tempfile.TemporaryDirectory() as td:
            wav_path = Path(td) / "wake_sample.wav"
            # 0.3s silence + 0.5s speech tone + 0.9s silence so VAD endpoints cleanly
            pcm = (b"\x00\x00" * 4800) + _make_tone_pcm(0.5, amp=9000) + (b"\x00\x00" * 14400)
            _write_wav(wav_path, pcm)

            feeder_code = (
                "import sys, wave, time\n"
                f"wf = wave.open({str(wav_path)!r}, 'rb')\n"
                "data = wf.readframes(wf.getnframes())\n"
                "wf.close()\n"
                "for i in range(0, len(data), 960):\n"
                "    sys.stdout.buffer.write(data[i:i+960])\n"
                "    sys.stdout.buffer.flush()\n"
                "    time.sleep(0.005)\n"
            )
            live_src = LiveWakeFrameSource(
                command=[sys.executable, "-c", feeder_code],
                backend_name="wav-subprocess",
            )
            woke_evt = threading.Event()
            woke_commands: list[str] = []

            listener = WakeOverlayListener(
                enabled=False,
                phrase="Hey SiOS",
                live_source=live_src,
                spotter_fn=lambda _utt: "Hey SiOS open notes",
                on_wake=lambda cmd: (woke_commands.append(cmd), woke_evt.set()),
            )
            # Must NOT start while disabled
            self.assertFalse(listener.start())
            self.assertFalse(live_src.running)

            # Enable and start -> captures from subprocess and triggers wake
            listener.set_enabled(True)
            self.assertTrue(listener.start())
            self.assertIn("Wake listening", listener.status_label)
            self.assertTrue(woke_evt.wait(timeout=4.0), "Wake listener did not trigger from live subprocess")
            self.assertEqual(woke_commands, ["open notes"])
            self.assertEqual(listener.privacy_audit.network_bytes_sent, 0)
            self.assertEqual(listener.privacy_audit.audio_files_written, 0)

            # Disable -> stops immediately
            listener.set_enabled(False)
            self.assertFalse(listener.running)
            self.assertFalse(live_src.running)
            self.assertEqual(listener.status_label, "Mic off")

    def test_live_wake_idle_cpu_bounded_with_live_silence_subprocess(self) -> None:
        """Measure process CPU over ~1.5 s of live silence from a subprocess source."""
        silence_feeder = (
            "import sys, time\n"
            "frame = b'\\x00' * 960\n"
            "while True:\n"
            "    try:\n"
            "        sys.stdout.buffer.write(frame)\n"
            "        sys.stdout.buffer.flush()\n"
            "        time.sleep(0.03)\n"
            "    except BrokenPipeError:\n"
            "        break\n"
        )
        live_src = LiveWakeFrameSource(
            command=[sys.executable, "-c", silence_feeder],
            backend_name="silence-subprocess",
        )
        listener = WakeOverlayListener(
            enabled=True,
            phrase="Hey SiOS",
            live_source=live_src,
            spotter_fn=lambda _utt: "Hey SiOS",
        )
        t_wall_0 = time.monotonic()
        t_cpu_0 = time.process_time()
        self.assertTrue(listener.start())
        time.sleep(1.5)
        listener.stop()
        wall_s = max(0.001, time.monotonic() - t_wall_0)
        cpu_s = max(0.0, time.process_time() - t_cpu_0)
        cpu_pct = (cpu_s / wall_s) * 100.0

        self.assertGreater(listener.frames_processed, 20)
        self.assertEqual(listener.spotter_calls, 0)
        self.assertLess(cpu_pct, 15.0, f"Idle wake CPU too high: {cpu_pct:.2f}%")

    def test_wake_stops_on_screen_lock_and_suspend_and_resumes_only_if_enabled(self) -> None:
        silence_feeder = (
            "import sys, time\n"
            "frame = b'\\x00' * 960\n"
            "while True:\n"
            "    try:\n"
            "        sys.stdout.buffer.write(frame)\n"
            "        sys.stdout.buffer.flush()\n"
            "        time.sleep(0.03)\n"
            "    except BrokenPipeError:\n"
            "        break\n"
        )
        live_src = LiveWakeFrameSource(command=[sys.executable, "-c", silence_feeder], backend_name="mock-pipe")
        ctrl = VoiceOverlayController(
            VoiceSettings(enabled=True, wake_word_enabled=False),
            live_wake_source=live_src,
        )
        ctrl.set_wake_enabled(True)
        self.assertTrue(ctrl.wake_listener.running)

        # Screen lock stops capture immediately
        ctrl.on_screen_lock(True)
        self.assertFalse(ctrl.wake_listener.running)
        self.assertFalse(live_src.running)
        self.assertIn("paused", ctrl.wake_listener.status_label.lower())

        # Unlock resumes capture because wake is still enabled
        ctrl.on_screen_lock(False)
        self.assertTrue(ctrl.wake_listener.running)

        # Suspend stops capture immediately
        ctrl.on_system_suspend(True)
        self.assertFalse(ctrl.wake_listener.running)

        # If user turns wake off while suspended, resume must NOT restart capture
        ctrl.set_wake_enabled(False)
        ctrl.on_system_suspend(False)
        self.assertFalse(ctrl.wake_listener.running)
        ctrl.close()

    def test_streaming_partial_transcript_worker_nonblocking_and_bounded(self) -> None:
        buf = bytearray()
        partials: list[str] = []
        done_evt = threading.Event()

        def _snap(max_bytes: int) -> bytes:
            return bytes(buf[-max_bytes:]) if len(buf) > max_bytes else bytes(buf)

        def _stt(pcm: bytes) -> STTResult:
            n = len(pcm)
            if n < 10000:
                txt = "open"
            elif n < 20000:
                txt = "open project"
            else:
                txt = "open project alpha"
            return STTResult(ok=True, engine="faster-whisper", model="small", text=txt, language="en", latency_s=0.005)

        def _on_partial(text: str) -> None:
            partials.append(text)
            if text == "open project alpha":
                done_evt.set()

        worker = StreamingTranscriptWorker(
            snapshot_pcm_fn=_snap,
            stt_fn=_stt,
            on_partial=_on_partial,
            interval_s=0.03,
            min_new_bytes=4000,
            max_window_bytes=32000,
            max_partials=10,
        )
        worker.start()
        buf.extend(b"\x01\x00" * 3000)  # 6000 bytes -> "open"
        time.sleep(0.08)
        buf.extend(b"\x01\x00" * 4000)  # 14000 bytes -> "open project"
        time.sleep(0.08)
        buf.extend(b"\x01\x00" * 5000)  # 24000 bytes -> "open project alpha"
        self.assertTrue(done_evt.wait(timeout=2.0), f"Partials seen: {partials}")
        worker.stop()
        self.assertFalse(worker.running)
        self.assertEqual(partials, ["open", "open project", "open project alpha"])

        # PushToTalkRecorder.snapshot_pcm thread-safe slice
        rec = PushToTalkRecorder()
        rec._buf.extend(b"\x01\x02" * 5000)
        self.assertEqual(len(rec.snapshot_pcm(max_bytes=1024)), 1024)
        self.assertEqual(len(rec.snapshot_pcm()), 10000)

    def test_hold_to_talk_state_machine_and_toggle_fallback(self) -> None:
        htt = HoldToTalkStateMachine(hold_threshold_s=0.25)

        # Real hold-to-talk: press -> repeat ignored -> hold 0.4s -> release sends
        self.assertEqual(htt.on_press(now=10.0), "start")
        self.assertEqual(htt.on_press(now=10.05), "ignore_repeat")
        self.assertTrue(htt.active)
        self.assertEqual(htt.on_release(now=10.40), "stop_send")
        self.assertFalse(htt.active)

        # Quick tap (< 0.25s) -> toggle fallback stays recording until second tap
        self.assertEqual(htt.on_press(now=20.0), "start")
        self.assertEqual(htt.on_release(now=20.08), "continue_toggle")
        self.assertTrue(htt.active)
        self.assertEqual(htt.on_press(now=21.0), "stop_toggle")
        self.assertFalse(htt.active)

        # External hotkey without key-release -> toggle fallback
        self.assertEqual(htt.on_toggle_only(), "start")
        self.assertTrue(htt.active)
        self.assertEqual(htt.on_toggle_only(), "stop_toggle")
        self.assertFalse(htt.active)

        # Cancel aborts cleanly
        self.assertEqual(htt.on_press(now=30.0), "start")
        self.assertEqual(htt.on_cancel(), "cancel")
        self.assertFalse(htt.active)

    def test_floating_overlay_layer_shell_and_fallback_and_labwc_rc(self) -> None:
        xml = build_labwc_rc_xml()
        self.assertIn('title="Ask SiOS"', xml)
        self.assertIn("<windowRules>", xml)
        self.assertIn('serverDecoration="no"', xml)
        self.assertIn('name="ToggleAlwaysOnTop"', xml)

        # With Gtk4LayerShell available
        ls = _FakeLayerShell()
        fov = build_floating_command_overlay(
            _FakeGtk,
            app=object(),
            orb_widget=_FakeWidget(),
            on_submit=lambda _t: None,
            on_mic=lambda: None,
            on_close=lambda: None,
            on_confirm=lambda _ok: None,
            on_undo=lambda: None,
            layer_shell=ls,
        )
        self.assertEqual(fov.backend, "gtk4-layer-shell")
        self.assertEqual(ls.layer, _FakeLayerShell.Layer.OVERLAY)
        self.assertEqual(ls.namespace, "sios-ask-overlay")
        fov.show()
        self.assertTrue(fov.is_visible())
        self.assertEqual(ls.keyboard_modes[-1], _FakeLayerShell.KeyboardMode.EXCLUSIVE)
        fov.hide()
        self.assertFalse(fov.is_visible())
        self.assertEqual(ls.keyboard_modes[-1], _FakeLayerShell.KeyboardMode.NONE)

        # Without Gtk4LayerShell -> undecorated compact floating window
        with mock.patch("sios.ui.command_overlay.detect_layer_shell", return_value=None):
            fov2 = build_floating_command_overlay(
                _FakeGtk,
                app=object(),
                orb_widget=_FakeWidget(),
                on_submit=lambda _t: None,
                on_mic=lambda: None,
                on_close=lambda: None,
                on_confirm=lambda _ok: None,
                on_undo=lambda: None,
                layer_shell=None,
            )
        self.assertEqual(fov2.backend, "floating-window")
        self.assertFalse(fov2.window.decorated)
        self.assertFalse(fov2.window.resizable)

    def test_speech_shortening_applies_only_to_overlay_not_normal_breath(self) -> None:
        from sios.ui.app import _BreathAppMixin

        spoken_texts: list[str] = []
        done_evt = threading.Event()

        class _FakeSynth:
            def speak(self, txt: str, blocking: bool = True) -> bool:
                spoken_texts.append(txt)
                done_evt.set()
                return True

        class _FakeGLib:
            @staticmethod
            def idle_add(fn: Any, *args: Any) -> int:
                fn(*args)
                return 0

        dummy = _BreathAppMixin()
        dummy._GLib = _FakeGLib
        dummy._active_synth = _FakeSynth()
        dummy._voice_visual_state = "idle"
        dummy._set_voice_visual_state = lambda _s: None  # type: ignore[method-assign]

        long_reply = "First sentence with full helpful explanation. " + ("More helpful details for normal Breath speech. " * 10)

        # 1. Normal Breath reply (concise=False): NOT shortened!
        done_evt.clear()
        dummy._speak_reply_async(long_reply, concise=False)
        self.assertTrue(done_evt.wait(timeout=2.0))
        self.assertEqual(spoken_texts[-1], long_reply)

        # 2. Overlay reply (concise=True): shortened via short_spoken_summary()!
        done_evt.clear()
        dummy._speak_reply_async(long_reply, concise=True)
        self.assertTrue(done_evt.wait(timeout=2.0))
        self.assertEqual(spoken_texts[-1], short_spoken_summary(long_reply))
        self.assertLess(len(spoken_texts[-1]), len(long_reply))

    def test_python310_ast_and_invariants_on_u93_files(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        files = [
            repo_root / "src/sios/voice/capture.py",
            repo_root / "src/sios/voice/stt.py",
            repo_root / "src/sios/ui/voice_overlay.py",
            repo_root / "src/sios/ui/command_overlay.py",
        ]
        for fp in files:
            src = fp.read_text(encoding="utf-8")
            tree = ast.parse(src, filename=str(fp), feature_version=(3, 10))
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    span = (node.end_lineno or node.lineno) - node.lineno + 1
                    self.assertLessEqual(span, 250, f"{fp.name}:{node.name} is {span} lines (>250)")
            self.assertNotIn("shell=True", src)


if __name__ == "__main__":
    unittest.main()
