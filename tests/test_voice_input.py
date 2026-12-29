"""Comprehensive tests for real local voice input (ADR 0030).

Covers:
- PipeWire/PulseAudio/ALSA device discovery, monitor filtering, auto-pick, hot-plug, no-mic text fallback
- Adaptive VAD & endpointing with pre-roll and silence timeout
- Real synthesized EN/FR/RU audio fixtures -> offline faster-whisper in-memory STT -> wake word -> Goal Engine -> voice reply
- Hardware-fit STT plan selection (weak/mid/strong/GPU + comfort modes)
- Barge-in interrupting live TTS playback subprocess
- Risky-action voice confirmation gate in EN/FR/RU (yes/no/ambiguous fail-closed)
- Suppression during games, fullscreen, and active calls
- Strict privacy invariants (zero persisted audio files, zero network egress)
- UIController visible listening indicator and CLI voice subcommands
"""

from __future__ import annotations

import json
import math
import os
import socket
import struct
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from sios.hardware import GpuInfo, HardwareProfile
from sios.helper.detector import SuppressionContext
from sios.ui.state import UIController
from sios.voice.capture import (
    AudioDevice,
    HotPlugMonitor,
    list_input_devices,
    pick_best_input_device,
    wav_to_pcm16_mono_16k,
)
from sios.voice.config import VoiceSettings, load_voice_settings, save_voice_settings
from sios.voice.confirm import VoiceConfirmationGate, parse_voice_confirmation
from sios.voice.pipeline import VoicePipeline
from sios.voice.stt import STTResult, STTWorker, find_asr_python, select_stt_plan
from sios.voice.tts import AudioPlaybackHandle
from sios.voice.vad import EndpointingStateMachine, VoiceActivityDetector
from sios.voice.wake import ListeningState, VoicePrivacyAudit, WakeWordEngine, match_wake_phrase


def _make_pcm_utterance(tone_s: float = 0.45, silence_s: float = 0.85, amp: int = 14000, freq: float = 440.0, rate: int = 16000) -> bytes:
    lead = [0] * int(0.15 * rate)
    tone = [int(amp * math.sin(2.0 * math.pi * freq * i / rate)) for i in range(int(tone_s * rate))]
    trail = [0] * int(silence_s * rate)
    samples = lead + tone + trail
    return struct.pack(f"<{len(samples)}h", *samples)


def _hw(ram_gb: float, cores: int = 4, vram_gb: float = 0.0, gpu_vendor: str = "nvidia") -> HardwareProfile:
    gpus = [GpuInfo(name="Test GPU", vendor=gpu_vendor, memory_mb=int(vram_gb * 1024))] if vram_gb > 0 else []
    return HardwareProfile(
        hostname="testbox",
        os_name="Debian",
        os_version="13",
        kernel="6.12",
        arch="x86_64",
        cpu_model="Test CPU",
        cpu_cores=cores,
        cpu_threads=cores * 2,
        ram_mb=int(ram_gb * 1024),
        ram_available_mb=int(ram_gb * 800),
        gpus=gpus,
        storage_total_gb=256.0,
        storage_free_gb=120.0,
    )


def _find_piper_python() -> str | None:
    for cand in ("/workspace/sios-voice/venv/bin/python", "/workspace/sios-voice/supertonic-venv/bin/python"):
        if Path(cand).is_file():
            p = subprocess.run([cand, "-c", "import piper"], capture_output=True, check=False)
            if p.returncode == 0:
                return cand
    return None


class TestVoiceCaptureAndHotPlug(unittest.TestCase):
    def test_pipewire_device_discovery_filters_monitors(self) -> None:
        def fake_probe(cmd: list[str]) -> tuple[int, str]:
            if cmd == ["pactl", "info"]:
                return 0, "Server Name: PulseAudio (on PipeWire 1.2.0)\nDefault Source: alsa_input.usb-mic\n"
            if cmd == ["pactl", "list", "short", "sources"]:
                return 0, (
                    "1\talsa_output.pci.monitor\tPipeWire\ts16le\tIDLE\n"
                    "2\talsa_input.pci-internal\tPipeWire\ts16le\tIDLE\n"
                    "3\talsa_input.usb-mic\tPipeWire\ts16le\tRUNNING\n"
                )
            return 127, ""

        devs = list_input_devices(probe_fn=fake_probe)
        self.assertEqual(len(devs), 3)
        self.assertEqual(devs[0].backend, "pipewire")
        self.assertTrue(devs[0].is_monitor)
        st = pick_best_input_device(devices=devs)
        self.assertTrue(st.available)
        self.assertIsNotNone(st.device)
        assert st.device is not None
        self.assertEqual(st.device.id, "alsa_input.usb-mic")
        self.assertEqual(st.fallback, "none")

    def test_alsa_fallback_discovery(self) -> None:
        def fake_probe(cmd: list[str]) -> tuple[int, str]:
            if cmd[0] == "pactl":
                return 127, ""
            if cmd == ["arecord", "-l"]:
                return 0, "card 1: Mic [USB Condenser Mic], device 0: USB Audio [USB Audio]\n"
            return 127, ""

        devs = list_input_devices(probe_fn=fake_probe)
        self.assertEqual(len(devs), 1)
        self.assertEqual(devs[0].backend, "alsa")
        self.assertEqual(devs[0].id, "plughw:1,0")

    def test_no_mic_graceful_text_fallback(self) -> None:
        # Only a monitor loopback exists -> no real mic -> graceful text fallback
        monitor_only = [AudioDevice(id="out.monitor", name="Monitor", backend="pipewire", is_monitor=True)]
        st = pick_best_input_device(devices=monitor_only)
        self.assertFalse(st.available)
        self.assertEqual(st.fallback, "text")
        self.assertIsNone(st.device)

        pipe = VoicePipeline(VoiceSettings(enabled=True), list_devices_fn=lambda: [])
        self.assertFalse(pipe.mic_status().available)
        self.assertEqual(pipe.state, ListeningState.NO_MIC_FALLBACK)
        turn = pipe.handle_text_fallback("play this song")
        self.assertTrue(turn.ok)
        self.assertEqual(turn.mode, "text_fallback")
        self.assertEqual(turn.goal_id, "play_music")
        pipe.close()

    def test_hotplug_monitor_detects_plug_and_unplug(self) -> None:
        state = {"devs": []}
        events: list[str | None] = []
        mon = HotPlugMonitor(list_devices_fn=lambda: list(state["devs"]))
        mon.on_change(lambda st: events.append(st.device.id if st.device else None))

        self.assertFalse(mon.poll_once().available)
        # Plug USB headset
        state["devs"] = [AudioDevice(id="usb-headset", name="USB Headset", backend="pipewire", is_default=True)]
        st2 = mon.poll_once()
        self.assertTrue(st2.available)
        self.assertEqual(events, ["usb-headset"])
        # Unplug USB headset -> back to text fallback
        state["devs"] = []
        st3 = mon.poll_once()
        self.assertFalse(st3.available)
        self.assertEqual(events, ["usb-headset", None])


class TestHardwareFitSTTPlan(unittest.TestCase):
    def test_stt_plan_adapts_to_hardware_and_comfort(self) -> None:
        avail = {"faster-whisper", "vosk"}
        s = VoiceSettings(enabled=True, stt_language="auto")

        # Ultra-weak < 2 GB -> Vosk
        p_ultra = select_stt_plan(s, hw=_hw(1.5, cores=2), comfort_mode="balanced", available=avail, prefer_cached=False)
        self.assertEqual(p_ultra.engine, "vosk")

        # Weak 4 GB -> faster-whisper tiny on CPU int8
        p_weak = select_stt_plan(s, hw=_hw(4.0, cores=2), comfort_mode="balanced", available=avail, prefer_cached=False)
        self.assertEqual((p_weak.engine, p_weak.model, p_weak.device), ("faster-whisper", "tiny", "cpu"))
        self.assertIsNone(p_weak.language)  # auto-detect EN/FR/RU

        # Mid 8 GB -> base on balanced, tiny on quiet
        p_mid = select_stt_plan(s, hw=_hw(8.0, cores=4), comfort_mode="balanced", available=avail, prefer_cached=False)
        self.assertEqual((p_mid.engine, p_mid.model, p_mid.threads), ("faster-whisper", "base", 4))
        p_quiet = select_stt_plan(s, hw=_hw(8.0, cores=8), comfort_mode="quiet", available=avail, prefer_cached=False)
        self.assertEqual((p_quiet.model, p_quiet.threads), ("tiny", 2))

        # Strong 16 GB with NVIDIA 8 GB GPU -> small on cuda/float16
        p_gpu = select_stt_plan(s, hw=_hw(16.0, cores=8, vram_gb=8.0), comfort_mode="balanced", available=avail, prefer_cached=False)
        self.assertEqual((p_gpu.engine, p_gpu.model, p_gpu.device, p_gpu.compute_type), ("faster-whisper", "small", "cuda", "float16"))


class TestVADBargeInSuppressionConfirmPrivacy(unittest.TestCase):
    def test_vad_and_endpointing_emits_utterance(self) -> None:
        pcm = _make_pcm_utterance(tone_s=0.45, silence_s=0.85)
        ep = EndpointingStateMachine(frame_ms=30, pre_roll_ms=150, min_speech_ms=150, silence_timeout_ms=600)
        frame_bytes = 960
        emitted: list[bytes] = []
        for i in range(0, len(pcm), frame_bytes):
            chunk = pcm[i : i + frame_bytes]
            if len(chunk) < frame_bytes:
                chunk = chunk + b"\x00" * (frame_bytes - len(chunk))
            _, utt = ep.feed(chunk)
            if utt is not None:
                emitted.append(utt)
        self.assertEqual(len(emitted), 1)
        self.assertGreater(len(emitted[0]), 6000)

    def test_barge_in_interrupts_active_tts_playback(self) -> None:
        pcm = _make_pcm_utterance(tone_s=0.45, silence_s=0.85, amp=20000)
        cfg = VoiceSettings(enabled=True, barge_in_enabled=True)
        pipe = VoicePipeline(
            cfg,
            stt_fn=lambda _b: STTResult(True, "mock", "small", "play this song", "en", 0.01),
            speak_fn=lambda _s: True,
        )
        proc = subprocess.Popen(["sleep", "10"])
        pipe.synthesizer.attach_playback(AudioPlaybackHandle(proc))
        self.assertTrue(pipe.synthesizer.is_speaking)

        res = pipe.process_pcm_stream(pcm, mode="ptt")
        self.assertTrue(res.barge_in_triggered)
        self.assertFalse(pipe.synthesizer.is_speaking)
        self.assertEqual(pipe.synthesizer.barge_in_count, 1)
        self.assertEqual(res.goal_id, "play_music")
        pipe.close()

    def test_suppression_during_games_calls_and_fullscreen(self) -> None:
        pcm = _make_pcm_utterance()
        pipe = VoicePipeline(
            VoiceSettings(enabled=True, wake_word_enabled=True, suppress_in_games_calls=True),
            stt_fn=lambda _b: STTResult(True, "mock", "small", "Hey SiOS, play this song", "en", 0.01),
            speak_fn=lambda _s: True,
        )
        for ctx, expected in (
            (SuppressionContext(game_running=True), "game_running"),
            (SuppressionContext(call_active=True), "call_active"),
            (SuppressionContext(fullscreen=True), "fullscreen"),
        ):
            r = pipe.process_pcm_stream(pcm, mode="wake", suppression=ctx)
            self.assertFalse(r.ok)
            self.assertEqual(r.mode, "suppressed")
            self.assertIn(expected, r.suppressed_reason)
            self.assertEqual(pipe.state, ListeningState.SUPPRESSED)
        pipe.close()

    def test_voice_confirmations_en_fr_ru_and_fail_closed(self) -> None:
        for yes_phrase in ("yes", "go ahead", "oui vas-y", "d'accord", "да, давай", "подтверждаю"):
            self.assertTrue(parse_voice_confirmation(yes_phrase), msg=yes_phrase)
        for no_phrase in ("no", "cancel", "non annule", "нет, отмена", "yes actually no"):
            self.assertFalse(parse_voice_confirmation(no_phrase), msg=no_phrase)
        for ambig in ("", "maybe later", "what time is it"):
            self.assertIsNone(parse_voice_confirmation(ambig), msg=ambig)

        spoken: list[str] = []
        gate_ambig = VoiceConfirmationGate(speak_fn=spoken.append, listen_fn=lambda: "hmm maybe")
        out = gate_ambig.ask("delete old logs", lang="en")
        self.assertFalse(out.confirmed)
        self.assertEqual(len(spoken), 1)

        gate_fr = VoiceConfirmationGate(speak_fn=spoken.append, listen_fn=lambda: "oui, confirme " + spoken[-1].rsplit(" ", 1)[-1].rstrip("."))
        out_fr = gate_fr.ask("supprimer les logs", lang="fr")
        self.assertTrue(out_fr.confirmed)

    def test_wake_word_default_off_and_privacy_invariants(self) -> None:
        cfg = VoiceSettings()
        self.assertFalse(cfg.wake_word_enabled)
        self.assertFalse(cfg.store_audio_opt_in)

        audit = VoicePrivacyAudit(store_audio_opt_in=False)
        audit.record_pcm_processed(9600, stage="capture")
        ok, _msg = audit.verify_clean()
        self.assertTrue(ok)
        self.assertEqual(audit.network_bytes_sent, 0)
        self.assertEqual(audit.audio_files_written, 0)
        with self.assertRaises(PermissionError):
            audit.record_file_written("/tmp/should-never-write.wav")

        # Wake engine ignores everything while disabled
        eng = WakeWordEngine(enabled=False)
        matched, _ = eng.feed_transcript("Hey SiOS, play this song")
        self.assertFalse(matched)
        eng.set_enabled(True)
        matched2, trailing = eng.feed_transcript("Salut SiOS, joue de la musique")
        self.assertTrue(matched2)
        self.assertIn("musique", trailing)

    def test_ui_controller_listening_indicator(self) -> None:
        ctrl = UIController()
        ctrl.set_voice_indicator(
            ListeningState.WAKE_ARMED.value,
            ListeningState.WAKE_ARMED.indicator_label,
            mic_available=True,
            wake_enabled=True,
        )
        self.assertEqual(ctrl.voice_listening_state, "wake_armed")
        self.assertIn("Hey SiOS", ctrl.voice_indicator_text)
        self.assertTrue(ctrl.voice_wake_enabled)


    def test_cli_voice_status_devices_privacy_and_set(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, SIOS_HOME=tmp, PYTHONPATH="src")
            for args in (
                ["status", "--json"],
                ["devices", "--json"],
                ["privacy", "--json"],
                ["set", "--wake-on", "--stt-language", "auto", "--json"],
                ["set", "--wake-off", "--json"],
            ):
                p = subprocess.run(
                    ["python3", "-m", "sios", "voice", *args],
                    cwd=str(Path(__file__).resolve().parents[1]),
                    env=env,
                    capture_output=True,
                    text=True,
                    check=True,
                )
                data = json.loads(p.stdout)
                self.assertIsInstance(data, dict)
                if args[0] == "privacy":
                    self.assertTrue(data["verified_clean"])
                    self.assertEqual(data["network_bytes_sent"], 0)
                    self.assertEqual(data["audio_files_written"], 0)


class TestRealSynthesizedAudioENFRRUEndToEnd(unittest.TestCase):
    """Real end-to-end proof: synthesized EN/FR/RU audio -> offline faster-whisper STT -> wake -> Goal Engine -> voice reply."""

    def test_real_en_fr_ru_audio_through_wake_stt_goal_and_privacy(self) -> None:
        asr_py = find_asr_python()
        piper_py = _find_piper_python()
        models_root = Path("/workspace/sios-voice/models/piper")
        if not asr_py or not piper_py or not models_root.is_dir():
            self.skipTest("Offline faster-whisper or Piper voice fixtures not present on this host")

        cases = [
            ("en", models_root / "en_US-joe-medium.onnx", "Hey SiOS, play this song."),
            ("fr", models_root / "fr_FR-siwis-medium.onnx", "Salut SiOS, joue de la musique."),
            ("ru", models_root / "ru_RU-dmitri-medium.onnx", "Привет СиОС, включи музыку."),
        ]
        for _l, mpath, _t in cases:
            if not mpath.is_file():
                self.skipTest(f"Missing Piper voice model {mpath}")

        cfg = VoiceSettings(enabled=True, wake_word_enabled=True, stt_language="auto", store_audio_opt_in=False)
        plan = select_stt_plan(cfg, ram_gb=16.0, comfort_mode="balanced")
        worker = STTWorker(plan, local_files_only=True)
        worker._ensure_started()
        spoken_replies: list[str] = []

        # Track /tmp wav files before & after to prove zero audio files are persisted by the voice pipeline
        tmp_dir = Path(tempfile.gettempdir())
        before_sios_wavs = set(tmp_dir.glob("sios-ptt-*.wav"))

        try:
            fixture_cache = Path("/workspace/sios-voice/fixtures")
            with tempfile.TemporaryDirectory() as synth_dir:
                # Use deterministic Piper-synthesized EN/FR/RU fixtures (input fixtures only)
                pcm_fixtures: list[tuple[str, bytes]] = []
                synth_code = (
                    "import sys, wave\n"
                    "from piper import PiperVoice\n"
                    "v = PiperVoice.load(sys.argv[1])\n"
                    "with wave.open(sys.argv[2], 'wb') as wf:\n"
                    "    v.synthesize_wav(sys.argv[3], wf)\n"
                )
                for expected_lang, model_path, sentence in cases:
                    cached_wav = fixture_cache / f"fixture_{expected_lang}.wav"
                    if cached_wav.is_file():
                        wav_path = cached_wav
                    else:
                        wav_path = Path(synth_dir) / f"fixture_{expected_lang}.wav"
                        subprocess.run([piper_py, "-c", synth_code, str(model_path), str(wav_path), sentence], check=True)
                    pcm = wav_to_pcm16_mono_16k(wav_path)
                    # Pad with 0.85s trailing silence so VAD endpointing closes the utterance naturally
                    pcm_padded = b"\x00" * (16000 // 10 * 2) + pcm + b"\x00" * (int(0.85 * 16000) * 2)
                    pcm_fixtures.append((expected_lang, pcm_padded))

            # Now run every fixture through VoicePipeline with socket.create_connection blocked (proving 0 network!)
            pipe = VoicePipeline(
                cfg,
                stt_fn=lambda b: worker.transcribe_pcm(b),
                agent_fn=lambda text: f"chat:{text}",
                speak_fn=lambda text: (spoken_replies.append(text) or True),
            )
            try:
                with mock.patch.object(socket, "create_connection", side_effect=AssertionError("Network forbidden in offline voice!")):
                    for expected_lang, pcm_data in pcm_fixtures:
                        res = pipe.process_pcm_stream(pcm_data, mode="wake", speak_reply=True)
                        self.assertTrue(res.ok, msg=f"{expected_lang} failed: {res.to_dict()}")
                        self.assertTrue(res.wake_triggered, msg=f"{expected_lang} wake not triggered: {res.transcript}")
                        self.assertEqual(res.language, expected_lang, msg=f"Expected {expected_lang}, got {res.language} ({res.transcript})")
                        self.assertEqual(res.route, "goal", msg=f"{expected_lang} routed to {res.route}: {res.transcript!r}")
                        self.assertEqual(res.goal_id, "play_music")
                        self.assertTrue(res.spoken_reply)
                        self.assertTrue(res.privacy["verified_clean"])
                        self.assertEqual(res.privacy["network_bytes_sent"], 0)
                        self.assertEqual(res.privacy["audio_files_written"], 0)
            finally:
                pipe.close()

            after_sios_wavs = set(tmp_dir.glob("sios-ptt-*.wav"))
            self.assertEqual(before_sios_wavs, after_sios_wavs, "Voice pipeline must not persist PTT WAV files!")
            self.assertEqual(len(spoken_replies), 3)
        finally:
            worker.close()


if __name__ == "__main__":
    unittest.main()
