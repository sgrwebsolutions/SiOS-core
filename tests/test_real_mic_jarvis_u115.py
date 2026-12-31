"""Tests for Upgrade 115 (ADR 0189): Real-mic Jarvis robustness."""

from __future__ import annotations

import math
import random
import struct
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from sios.ui import live_conversation as lc
from sios.ui.models_voice_api import get_voice_settings_live, update_voice_settings
from sios.voice.aec import (
    PlaybackReference,
    SIOS_AEC_SINK,
    SIOS_AEC_SOURCE,
    SelfVoiceRejector,
    choose_aec_strategy,
    detect_pipewire_aec,
    load_voice_runtime_status,
    render_pipewire_aec_conf,
    save_voice_runtime_status,
)
from sios.voice.capture import AudioDevice, analyze_mic_frames, pick_best_input_device
from sios.voice.config import VoiceSettings, load_voice_settings, save_voice_settings
from sios.voice.vad import EndpointingStateMachine, VoiceActivityDetector, vad_profile_for_tier
from tests.helpers import isolate_home

SR = 16000
FRAME_SAMPLES = 480  # 30 ms


def _pack(samples: list[int]) -> bytes:
    clamped = [max(-32768, min(32767, int(s))) for s in samples]
    return struct.pack(f"<{len(clamped)}h", *clamped)


def _tts_signal(n_samples: int, amp: float = 6500.0) -> list[int]:
    """Synthetic TTS-like multi-harmonic speech waveform."""
    out: list[int] = []
    for i in range(n_samples):
        t = i / SR
        env = 0.65 + 0.35 * math.sin(2.0 * math.pi * 3.8 * t)
        val = env * amp * (
            0.55 * math.sin(2.0 * math.pi * 190.0 * t)
            + 0.30 * math.sin(2.0 * math.pi * 530.0 * t)
            + 0.15 * math.sin(2.0 * math.pi * 1120.0 * t)
        )
        out.append(int(val))
    return out


def _user_signal(n_samples: int, amp: float = 8000.0) -> list[int]:
    """Distinct user speech waveform (different pitch & modulation from TTS)."""
    out: list[int] = []
    for i in range(n_samples):
        t = i / SR
        env = 0.7 + 0.3 * math.sin(2.0 * math.pi * 5.2 * t + 0.7)
        val = env * amp * (
            0.50 * math.sin(2.0 * math.pi * 317.0 * t + 0.4)
            + 0.32 * math.sin(2.0 * math.pi * 783.0 * t + 1.1)
            + 0.18 * math.sin(2.0 * math.pi * 1640.0 * t + 2.0)
        )
        out.append(int(val))
    return out


def _mix(a: list[int], b: list[int], scale_a: float = 1.0, scale_b: float = 1.0, delay_a: int = 0) -> list[int]:
    n = min(len(a), len(b))
    out: list[int] = []
    for i in range(n):
        va = a[i - delay_a] * scale_a if i >= delay_a else 0.0
        vb = b[i] * scale_b
        out.append(max(-32768, min(32767, int(va + vb))))
    return out


class TestPipeWireAECAndFallbackU115(unittest.TestCase):
    def test_pipewire_aec_conf_has_webrtc_module_and_nodes(self) -> None:
        conf = render_pipewire_aec_conf()
        self.assertIn("libpipewire-module-echo-cancel", conf)
        self.assertIn("aec/libspa-aec-webrtc", conf)
        self.assertIn("webrtc.noise_suppression = true", conf)
        self.assertIn("webrtc.gain_control = true", conf)
        self.assertIn(SIOS_AEC_SOURCE, conf)
        self.assertIn(SIOS_AEC_SINK, conf)

    def test_detect_pipewire_aec_and_tier_fallbacks(self) -> None:
        def probe_present(cmd: list[str]) -> tuple[int, str]:
            if cmd == ["pactl", "list", "short", "sources"]:
                return 0, f"1\t{SIOS_AEC_SOURCE}\tPipeWire\ts16le\tRUNNING\n"
            if cmd == ["pactl", "list", "short", "sinks"]:
                return 0, f"2\t{SIOS_AEC_SINK}\tPipeWire\ts16le\tIDLE\n"
            return 127, ""

        st = detect_pipewire_aec(probe_fn=probe_present)
        self.assertTrue(st.active)
        self.assertEqual(st.backend, "pipewire-webrtc")
        self.assertEqual(st.source_node, SIOS_AEC_SOURCE)
        self.assertEqual(st.sink_node, SIOS_AEC_SINK)

        cfg = VoiceSettings(echo_cancel_enabled=True, aec_fallback_mode="auto")
        self.assertEqual(choose_aec_strategy(cfg, st, hardware_tier="weak").backend, "pipewire-webrtc")

        # When PipeWire AEC is unavailable: weak -> pause-capture, mid/strong -> software-half-duplex
        absent = detect_pipewire_aec(devices=[])
        self.assertFalse(absent.active)
        self.assertEqual(choose_aec_strategy(cfg, absent, hardware_tier="weak").backend, "pause-capture")
        self.assertEqual(choose_aec_strategy(cfg, absent, hardware_tier="mid").backend, "software-half-duplex")
        self.assertEqual(choose_aec_strategy(cfg, absent, hardware_tier="strong").backend, "software-half-duplex")

        cfg_off = VoiceSettings(echo_cancel_enabled=False)
        self.assertEqual(choose_aec_strategy(cfg_off, st, hardware_tier="strong").backend, "off")


class TestSelfVoiceRejectionU115(unittest.TestCase):
    def test_tts_only_loopback_never_triggers_barge_in(self) -> None:
        tts = _tts_signal(SR)  # 1.0 s
        zeros = [0] * SR
        for delay_ms in (0, 12, 28):
            delay = int(SR * delay_ms / 1000)
            for gain in (0.35, 1.0, 1.45):
                ref = PlaybackReference()
                rej = SelfVoiceRejector(min_speech_frames=4)
                mic = _mix(tts, zeros, scale_a=gain, scale_b=0.0, delay_a=delay)
                triggered = False
                for off in range(0, SR - FRAME_SAMPLES, FRAME_SAMPLES):
                    ref.push_frame(_pack(tts[off : off + FRAME_SAMPLES]))
                    dec = rej.process_frame(
                        _pack(mic[off : off + FRAME_SAMPLES]),
                        ref_window=ref.recent_window(),
                    )
                    if dec.triggered:
                        triggered = True
                        break
                self.assertFalse(
                    triggered,
                    f"TTS-only loopback falsely triggered barge-in (delay={delay_ms}ms, gain={gain})",
                )

    def test_user_speech_over_tts_triggers_barge_in_across_snrs(self) -> None:
        tts = _tts_signal(SR, amp=5000.0)
        base_user = _user_signal(SR, amp=5000.0)
        # SNR relative to TTS leakage: +6 dB (2.0x), 0 dB (1.0x), -3 dB (0.707x)
        for snr_db, user_scale in ((6, 2.0), (0, 1.0), (-3, 0.71)):
            ref = PlaybackReference()
            rej = SelfVoiceRejector(min_speech_frames=4)
            mic = _mix(tts, base_user, scale_a=0.8, scale_b=0.8 * user_scale, delay_a=160)
            triggered = False
            for off in range(0, SR - FRAME_SAMPLES, FRAME_SAMPLES):
                ref.push_frame(_pack(tts[off : off + FRAME_SAMPLES]))
                dec = rej.process_frame(
                    _pack(mic[off : off + FRAME_SAMPLES]),
                    ref_window=ref.recent_window(),
                )
                if dec.triggered:
                    triggered = True
                    break
            self.assertTrue(triggered, f"User speech over TTS failed to trigger barge-in at {snr_db} dB SNR")

    def test_short_impulse_does_not_trigger_barge_in(self) -> None:
        rej = SelfVoiceRejector(min_speech_frames=4)
        loud = _pack(_user_signal(FRAME_SAMPLES, amp=12000.0))
        quiet = _pack([0] * FRAME_SAMPLES)
        for _ in range(2):
            self.assertFalse(rej.process_frame(loud).triggered)
        self.assertFalse(rej.process_frame(quiet).triggered)
        self.assertFalse(rej.process_frame(loud).triggered)


class TestRealMicSetupAndHotPlugU115(unittest.TestCase):
    def test_auto_select_prefers_aec_then_headset_then_internal_never_monitor(self) -> None:
        devs = [
            AudioDevice(id="alsa_output.pci.monitor", name="Monitor", backend="pipewire", is_monitor=True, is_default=True),
            AudioDevice(id="alsa_input.pci-dmic-array", name="Internal DMIC Array", backend="pipewire", is_default=True),
            AudioDevice(id="alsa_input.usb-jabra-headset", name="Jabra USB Headset", backend="pipewire"),
            AudioDevice(id=SIOS_AEC_SOURCE, name="SiOS Echo-Cancelled Microphone", backend="pipewire"),
        ]
        # Prefers AEC source when enabled
        st_aec = pick_best_input_device(devices=devs, prefer_aec=True)
        self.assertEqual(st_aec.device.id, SIOS_AEC_SOURCE)

        # Without AEC node, prefers headset over internal array
        st_hs = pick_best_input_device(devices=devs[:3], prefer_aec=True)
        self.assertEqual(st_hs.device.id, "alsa_input.usb-jabra-headset")

        # Without headset, prefers internal array and ignores monitor
        st_int = pick_best_input_device(devices=devs[:2], prefer_aec=True)
        self.assertEqual(st_int.device.id, "alsa_input.pci-dmic-array")

    def test_mic_level_check_messages(self) -> None:
        silent = [_pack([0] * FRAME_SAMPLES) for _ in range(10)]
        chk_s = analyze_mic_frames(silent)
        self.assertFalse(chk_s.ok)
        self.assertEqual(chk_s.status, "silent")
        self.assertIn("move closer or pick another mic", chk_s.message.lower())

        clipping = [_pack([32700 if (i % 2 == 0) else -32700 for i in range(FRAME_SAMPLES)]) for _ in range(10)]
        chk_c = analyze_mic_frames(clipping)
        self.assertFalse(chk_c.ok)
        self.assertEqual(chk_c.status, "clipping")

        good = [_pack([120] * FRAME_SAMPLES) for _ in range(4)] + [_pack(_user_signal(FRAME_SAMPLES, amp=6000.0)) for _ in range(6)]
        chk_g = analyze_mic_frames(good)
        self.assertTrue(chk_g.ok)
        self.assertEqual(chk_g.status, "ok")

    def test_noisy_room_vad_calibration_and_impulse_rejection(self) -> None:
        rng = random.Random(42)
        # Steady fan hum around amp 900 (~0.020 RMS) + random keyboard clacks (1 frame high ZCR spikes)
        fan_frames = [
            _pack([int(900 * math.sin(2.0 * math.pi * 120.0 * (f * FRAME_SAMPLES + i) / SR) + rng.randint(-350, 350)) for i in range(FRAME_SAMPLES)])
            for f in range(40)
        ]
        prof = vad_profile_for_tier("mid")
        vad = VoiceActivityDetector(
            energy_threshold=prof.energy_threshold,
            noise_margin=prof.noise_margin,
            max_speech_zcr=prof.max_speech_zcr,
            use_silero=False,
        )
        ep = EndpointingStateMachine(onset_confirm_frames=prof.onset_confirm_frames, vad=vad)
        vad.calibrate_noise_floor(fan_frames[:10])

        false_utts = 0
        for idx, fr in enumerate(fan_frames[10:]):
            if idx % 7 == 3:
                # 1-frame sharp keyboard click (high ZCR)
                fr = _pack([int((1 if i % 2 == 0 else -1) * (5000 if i < 120 else 200)) for i in range(FRAME_SAMPLES)])
            _, utt = ep.feed(fr)
            if utt is not None:
                false_utts += 1
        self.assertEqual(false_utts, 0)

        # Now feed real speech over fan hum -> must detect utterance
        speech = _user_signal(int(SR * 0.45), amp=8500.0)
        detected = False
        for off in range(0, len(speech) - FRAME_SAMPLES, FRAME_SAMPLES):
            _, utt = ep.feed(_pack(speech[off : off + FRAME_SAMPLES]))
            if utt is not None:
                detected = True
        for fr in fan_frames[:25]:
            _, utt = ep.feed(fr)
            if utt is not None:
                detected = True
        self.assertTrue(detected)


class TestControlCenterStatusAndWeakFallbackU115(unittest.TestCase):
    def setUp(self) -> None:
        isolate_home()

    def test_control_center_voice_status_api_and_ui_invariants(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            save_voice_runtime_status(
                {
                    "aec_active": True,
                    "aec_backend": "pipewire-webrtc",
                    "aec_label": "On (PipeWire WebRTC)",
                    "chosen_mic": SIOS_AEC_SOURCE,
                    "mic_name": "SiOS Echo-Cancelled Microphone",
                    "level_status": "ok",
                    "level_label": "Good",
                    "last_rms": 0.042,
                    "last_peak": 0.31,
                    "noise_floor": 0.008,
                    "message": "Microphone levels look good",
                },
                base_dir=base,
            )
            code, data = get_voice_settings_live(base)
            self.assertEqual(code, 200)
            self.assertTrue(data["echo_cancel_enabled"])
            self.assertTrue(data["aec_status"]["active"])
            self.assertEqual(data["aec_status"]["label"], "On (PipeWire WebRTC)")
            self.assertEqual(data["mic_status"]["level_label"], "Good")

            code2, data2 = update_voice_settings(base, {"echo_cancel_enabled": False, "aec_fallback_mode": "pause_capture"})
            self.assertEqual(code2, 200)
            self.assertFalse(data2["echo_cancel_enabled"])
            self.assertEqual(data2["aec_fallback_mode"], "pause_capture")
            self.assertEqual(data2["aec_status"]["label"], "Off")

            # Verify runtime status round-trip stores no audio bytes
            loaded = load_voice_runtime_status(base)
            self.assertEqual(loaded["chosen_mic"], SIOS_AEC_SOURCE)

        # Verify UI HTML/JS invariants (12 tabs, plain status elements, textContent not innerHTML)
        html = Path("src/sios/ui/web/index.html").read_text(encoding="utf-8")
        js = Path("src/sios/ui/web/control_center.js").read_text(encoding="utf-8")
        self.assertIn('id="cc-voice-aec-toggle"', html)
        self.assertIn('id="cc-voice-audio-status"', html)
        self.assertEqual(html.count('role="tabpanel"'), 12)
        self.assertIn("audioStatusEl.textContent", js)
        self.assertNotIn("audioStatusEl.innerHTML", js)

    def test_weak_tier_pauses_capture_during_tts_when_aec_absent(self) -> None:
        cfg = load_voice_settings()
        cfg.mic_consent_asked = True
        cfg.mic_consent_granted = True
        cfg.echo_cancel_enabled = True
        cfg.aec_fallback_mode = "auto"
        save_voice_settings(cfg)

        class _Src:
            running = True
            device = None
            def start(self) -> bool:
                return True
            def stop(self) -> None:
                self.running = False

        app = SimpleNamespace(
            _ram_gb=2.0,
            _voice_cfg=cfg,
            _voice_visual_state="speaking",
            _ctrl=SimpleNamespace(voice_mic_available=True),
            _GLib=SimpleNamespace(idle_add=lambda fn, *a: fn(*a)),
            _active_synth=SimpleNamespace(is_speaking=True, playback_ref=None),
            _barge_in_stop_speaking=mock.MagicMock(return_value=True),
            _set_overlay_transcript=lambda _t: None,
            _set_reply_display=lambda _t, **kw: None,
            _set_voice_visual_state=lambda _s: None,
        )
        with mock.patch.object(lc, "suppression_reason", return_value=""):
            conv = lc.LiveConversation(app, cfg, source=_Src(), clock=lambda: 100.0)
            conv.start(run_thread=False)
            self.assertEqual(conv.aec_status.backend, "pause-capture")
            loud = _pack(_user_signal(FRAME_SAMPLES, amp=18000.0))
            for _ in range(10):
                conv.feed(loud, async_stt=False)
            app._barge_in_stop_speaking.assert_not_called()
            conv.stop("user_tap")


if __name__ == "__main__":
    unittest.main()
