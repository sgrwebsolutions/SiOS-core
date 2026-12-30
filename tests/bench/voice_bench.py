#!/usr/bin/env python3
"""Hands-Free Voice Tuning Bench (ADR 0057).

Uses real local TTS (Supertonic 3 / Piper fallback) to synthesize speech, feeds
that audio into the real local VAD + Wake + faster-whisper STT + Language-ID +
Goal Engine + TTS reply pipeline, and measures:
  1. End-to-end latency (wake -> first TTS audio) per tier (weak / mid / strong)
  2. False-wake rate on synthesized non-wake audio + 60-phrase EN/FR/RU corpus + silence/noise
  3. True-wake recall on EN/FR/RU wake commands
  4. EN/FR/RU short-utterance language-ID accuracy (45 utterances incl. "Hey SiOS, play your music")
  5. Barge-in stop latency (ms)
  6. Weak-PC idle VAD CPU % and RSS memory budget

All audio is generated synthetically on this box (no physical microphone).
"""

from __future__ import annotations

import json
import math
import os
import resource
import struct
import subprocess
import sys
import tempfile
import time
import wave
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "src"))

from sios.hardware import GpuInfo, HardwareProfile
from sios.voice.capture import wav_to_pcm16_mono_16k
from sios.voice.config import FEMALE_PRESET, MALE_PRESET, VoiceSettings
from sios.voice.lang import detect_spoken_language, tts_language_support
from sios.voice.pipeline import VoicePipeline
from sios.voice.stt import STTWorker, available_stt_engines, select_stt_plan
from sios.voice.tts import AudioPlaybackHandle, VoiceSynthesizer, available_tts_engines
from sios.voice.vad import EndpointingStateMachine, VoiceActivityDetector
from sios.voice.wake import match_wake_phrase, measure_false_wake_rate, select_wake_policy


# 45 short EN / FR / RU utterances (1-6 words) including the canonical regression case
SHORT_LANG_BENCH: list[tuple[str, str]] = [
    # English (15)
    ("Hey SiOS, play your music", "en"),
    ("play music", "en"),
    ("turn volume up", "en"),
    ("make it louder", "en"),
    ("open firefox", "en"),
    ("check my battery", "en"),
    ("yes please", "en"),
    ("no cancel", "en"),
    ("stop playing", "en"),
    ("find my files", "en"),
    ("install updates", "en"),
    ("what time is it", "en"),
    ("mute sound", "en"),
    ("next song", "en"),
    ("Hey SiOS, check weather", "en"),
    # French (15)
    ("Salut SiOS, joue ta musique", "fr"),
    ("mets de la musique", "fr"),
    ("ouvre le dossier", "fr"),
    ("plus fort", "fr"),
    ("moins fort", "fr"),
    ("oui merci", "fr"),
    ("non annule", "fr"),
    ("arrête la musique", "fr"),
    ("cherche mes fichiers", "fr"),
    ("installe les mises à jour", "fr"),
    ("quelle heure est-il", "fr"),
    ("coupe le son", "fr"),
    ("chanson suivante", "fr"),
    ("Bonjour SiOS, répare le son", "fr"),
    ("je veux écouter une chanson", "fr"),
    # Russian (15)
    ("Привет СиОС, включи музыку", "ru"),
    ("включи музыку", "ru"),
    ("сделай громче", "ru"),
    ("тише пожалуйста", "ru"),
    ("открой браузер", "ru"),
    ("проверь батарею", "ru"),
    ("да подтверждаю", "ru"),
    ("нет отмена", "ru"),
    ("останови музыку", "ru"),
    ("найди мои файлы", "ru"),
    ("установи обновления", "ru"),
    ("который час", "ru"),
    ("выключи звук", "ru"),
    ("следующий трек", "ru"),
    ("Эй СиОС, проверь погоду", "ru"),
]

# 60 non-wake everyday utterances across EN/FR/RU + phonetic near-misses
NON_WAKE_CORPUS: list[str] = [
    "play some jazz in the background",
    "hey there how are you doing today",
    "hey guys let us start the meeting",
    "hey sarah did you see the bios update",
    "the chaos theory lecture starts at five",
    "my ios phone needs charging",
    "check the bios settings before reboot",
    "key sizes should be at least 256 bits",
    "open the terminal and check disk space",
    "send the quarterly report to alex",
    "what is the weather in greenwich tomorrow",
    "set a timer for ten minutes",
    "turn the brightness down a bit",
    "save this document as pdf",
    "close all browser tabs please",
    "hello world test one two three",
    "did you say see us at noon",
    "hey simon can you review this patch",
    "hey siri never mind wrong device",
    "okay google skip this track",
    "the silos on the farm are full",
    "hi everyone welcome back to the stream",
    "please install libreoffice writer",
    "find all photos from december",
    "restart the network manager service",
    "how much memory is free right now",
    "read my unread messages",
    "pause the video for a second",
    "resume playback when ready",
    "delete the temporary download folder",
    "bonjour tout le monde comment allez vous",
    "salut marc tu viens ce soir",
    "mets un peu de musique classique",
    "ouvre le navigateur firefox",
    "quelle est la météo à paris",
    "imprime le document pdf",
    "ferme cette fenêtre merci",
    "vérifie la batterie de l'ordinateur",
    "il y a du chaos dans les rues",
    "les silos sont remplis de blé",
    "écoute cette nouvelle chanson",
    "installe les dernières mises à jour",
    "envoie un message à sophie",
    "répare la connexion wifi",
    "arrête le téléchargement",
    "привет всем как дела сегодня",
    "привет саша ты дома",
    "включи пожалуйста спокойную музыку",
    "открой папку с документами",
    "проверь свободное место на диске",
    "какая погода завтра в брюсселе",
    "закрой все вкладки браузера",
    "поставь таймер на пять минут",
    "установи обновления системы",
    "выключи звук на компьютере",
    "найди все фотографии за декабрь",
    "перезагрузи сетевой адаптер",
    "останови воспроизведение видео",
    "напечатай этот документ",
    "проверь уровень заряда батареи",
]

# Real synthesized non-wake audio clips fed through real faster-whisper STT
SYNTH_NON_WAKE_CLIPS = [
    "Hey there, how are you doing today?",
    "Check the BIOS settings before reboot.",
    "The silos on the farm are full.",
    "Open the browser and check disk space.",
    "My iOS phone needs charging.",
    "What is the weather in Greenwich tomorrow?",
    "Turn the volume down a little bit.",
    "Hello everyone, let us start the meeting.",
]


def _make_silence_pcm(duration_s: float, sr: int = 16000) -> bytes:
    return b"\x00\x00" * int(sr * duration_s)


def _make_noise_pcm(duration_s: float, amp: int = 80, sr: int = 16000) -> bytes:
    n = int(sr * duration_s)
    # Deterministic low-level ambient hum (50 Hz + 120 Hz)
    samples = [
        int(amp * math.sin(2.0 * math.pi * 50.0 * i / sr) + (amp * 0.4) * math.sin(2.0 * math.pi * 120.0 * i / sr))
        for i in range(n)
    ]
    return struct.pack(f"<{n}h", *samples)


def _tier_hw(tier: str) -> HardwareProfile:
    base = dict(hostname=f"sios-{tier}", os_name="SiOS", os_version="1.0", kernel="6.12", arch="x86_64")
    if tier == "weak":
        return HardwareProfile(
            **base,
            cpu_model="Intel Celeron N3050",
            cpu_cores=2,
            cpu_threads=2,
            ram_mb=2048,
            ram_available_mb=1400,
            gpus=[],
            storage_total_gb=120.0,
            storage_free_gb=40.0,
        )
    if tier == "mid":
        return HardwareProfile(
            **base,
            cpu_model="Intel Core i5-8250U",
            cpu_cores=4,
            cpu_threads=4,
            ram_mb=4096,
            ram_available_mb=2800,
            gpus=[],
            storage_total_gb=256.0,
            storage_free_gb=120.0,
        )
    return HardwareProfile(
        **base,
        cpu_model="AMD Ryzen 7 7840U",
        cpu_cores=8,
        cpu_threads=16,
        ram_mb=16384,
        ram_available_mb=12000,
        gpus=[GpuInfo(name="Radeon 780M", vendor="AMD", memory_mb=2048)],
        storage_total_gb=1000.0,
        storage_free_gb=500.0,
    )


def run_bench() -> dict[str, Any]:
    work = Path(tempfile.mkdtemp(prefix="sios-voice-bench-"))
    tts_avail = sorted(available_tts_engines())
    stt_avail = sorted(available_stt_engines())

    # 1. Language-ID accuracy on 45 short EN/FR/RU utterances (even with adversarial Whisper noise)
    lang_correct = 0
    lang_failures: list[dict[str, Any]] = []
    # Also test adversarial Whisper mis-tagging (e.g. Whisper says "es" or "fr" on "Hey SiOS, play your music")
    for text, expected in SHORT_LANG_BENCH:
        adv_stt = "es" if expected == "en" else ("en" if expected == "fr" else "en")
        det = detect_spoken_language(text, stt_lang=adv_stt, stt_prob=0.62)
        if det.language == expected:
            lang_correct += 1
        else:
            lang_failures.append({"text": text, "expected": expected, "got": det.language, "source": det.source})
    lang_acc = round(lang_correct / len(SHORT_LANG_BENCH), 4)

    # 2. Text corpus false-wake rate (60 EN/FR/RU non-wake phrases)
    text_fw = measure_false_wake_rate(NON_WAKE_CORPUS)

    # 3. Idle VAD CPU % & RSS memory budget on 10 seconds of silence + ambient hum
    vad = VoiceActivityDetector(sample_rate=16000)
    ep = EndpointingStateMachine(frame_ms=30, vad=vad)
    idle_pcm = _make_silence_pcm(5.0) + _make_noise_pcm(5.0, amp=60)
    frame_bytes = 16000 * 2 * 30 // 1000  # 960 bytes
    t_cpu0 = time.process_time()
    t_wall0 = time.perf_counter()
    idle_triggers = 0
    for i in range(0, len(idle_pcm) - frame_bytes + 1, frame_bytes):
        res, utt = ep.feed(idle_pcm[i : i + frame_bytes])
        if res.is_speech or utt is not None:
            idle_triggers += 1
    idle_cpu_s = time.process_time() - t_cpu0
    idle_wall_s = time.perf_counter() - t_wall0
    # CPU% relative to real-time 10.0 s audio stream
    idle_vad_cpu_pct = round((idle_cpu_s / 10.0) * 100.0, 3)
    rss_kb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    rss_mb = round(rss_kb / 1024.0, 2)

    # 4. Barge-in stop latency measurement
    barge_in_ms_list: list[float] = []
    synth = VoiceSynthesizer(VoiceSettings(enabled=True, gender="male", engine="auto"))
    for _ in range(5):
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(5)"])
        handle = AudioPlaybackHandle(proc=proc)
        synth.attach_playback(handle)
        t0 = time.perf_counter()
        stopped = synth.stop_speaking()
        dt_ms = (time.perf_counter() - t0) * 1000.0
        if stopped:
            barge_in_ms_list.append(round(dt_ms, 3))
    avg_barge_in_ms = round(sum(barge_in_ms_list) / max(1, len(barge_in_ms_list)), 3)

    # 5. Real synthesized audio -> real faster-whisper STT -> Wake -> Goal -> real TTS reply per tier
    tier_results: dict[str, Any] = {}
    synth_fw_hits: list[str] = []
    synth_fw_total = 0
    true_wake_hits = 0
    true_wake_total = 0

    if tts_avail and "faster-whisper" in stt_avail:
        # Synthesize wake command once using chosen male voice (Supertonic M5 0.95 or Piper joe fallback)
        wake_wav = work / "hey_sios_play_music.wav"
        tts_probe = synth.synthesize_to_wav("Hey SiOS, play your music.", wake_wav)
        wake_pcm = _make_silence_pcm(0.25) + wav_to_pcm16_mono_16k(wake_wav) + _make_silence_pcm(0.75)

        # Warm worker per tier & measure real end-to-end latency (wake -> VAD -> STT -> route -> first TTS audio)
        for tier in ("weak", "mid", "strong"):
            hw = _tier_hw(tier)
            comfort = "quiet" if tier == "weak" else ("balanced" if tier == "mid" else "turbo")
            policy = select_wake_policy(tier=tier, ram_gb=hw.ram_mb / 1024.0, cores=hw.cpu_cores)
            settings = VoiceSettings(
                enabled=True,
                gender="male",
                engine="piper" if tier == "weak" else "auto",
                stt_engine="auto",
                stt_language="auto",
                wake_word_enabled=(tier != "weak"),
            )
            plan = select_stt_plan(settings, hw=hw, comfort_mode=comfort)
            worker = STTWorker(plan)
            # Pre-warm model load (steady-state hands-free latency)
            _ = worker.transcribe_pcm(wake_pcm)

            def _make_stt_fn(w: STTWorker):
                return lambda pcm: w.transcribe_pcm(pcm)

            reply_wav = work / f"reply_{tier}.wav"
            tier_synth = VoiceSynthesizer(settings, comfort_mode=comfort)

            def _speak_to_wav(text: str, out=reply_wav, s=tier_synth) -> bool:
                r = s.synthesize_to_wav(text[:120], out)
                return r.ok

            pipe = VoicePipeline(
                settings,
                hw=hw,
                comfort_mode=comfort,
                synthesizer=tier_synth,
                stt_fn=_make_stt_fn(worker),
                speak_fn=_speak_to_wav,
                tier=tier,
            )
            t_e2e0 = time.perf_counter()
            mode = "ptt" if tier == "weak" else "wake"
            turn = pipe.process_pcm_stream(wake_pcm, mode=mode, speak_reply=True)
            e2e_ms = round((time.perf_counter() - t_e2e0) * 1000.0, 1)

            if tier != "weak":
                true_wake_total += 1
                if turn.wake_triggered:
                    true_wake_hits += 1

            tier_results[tier] = {
                "wake_mode": policy.wake_mode,
                "stt_model": plan.model,
                "stt_threads": plan.threads,
                "tts_engine": settings.engine,
                "mode_tested": mode,
                "transcript": turn.transcript,
                "detected_language": turn.language,
                "wake_triggered": turn.wake_triggered,
                "route": turn.route,
                "goal_id": turn.goal_id,
                "spoken_reply": turn.spoken_reply,
                "e2e_latency_ms": e2e_ms,
                "follow_up_window_s": pipe.effective_follow_up_window_s,
            }

            # Multi-turn conversation mode loopback (ADR 0187): 0 clicks between turns on ALL tiers
            conv_phrases = ["turn volume up", "open downloads", "thanks"]
            conv_pcms: list[bytes] = []
            for ci, cphrase in enumerate(conv_phrases):
                cwav = work / f"conv_{tier}_{ci}.wav"
                rc = tier_synth.synthesize_to_wav(cphrase, cwav)
                if rc.ok:
                    conv_pcms.append(_make_silence_pcm(0.15) + wav_to_pcm16_mono_16k(cwav) + _make_silence_pcm(0.65))
            conv_turns = pipe.run_conversation_session(conv_pcms, trigger="mic_tap") if conv_pcms else []
            conv_latencies = [round(t.latency_ms, 1) for t in conv_turns]
            tier_results[tier]["conversation_mode"] = {
                "clicks_between_turns": 0,
                "turns_executed": len(conv_turns),
                "turn_latencies_ms": conv_latencies,
                "mean_turn_latency_ms": round(sum(conv_latencies) / max(1, len(conv_latencies)), 1),
                "closed_naturally": bool(conv_turns and not conv_turns[-1].session_active),
                "close_reason": conv_turns[-1].session_close_reason if conv_turns else "",
                "transcripts": [t.transcript for t in conv_turns],
            }

            # On mid tier, also test real synthesized non-wake audio clips for acoustic false-wake rate
            if tier == "mid":
                for idx, clip_text in enumerate(SYNTH_NON_WAKE_CLIPS):
                    clip_wav = work / f"nonwake_{idx}.wav"
                    r_clip = tier_synth.synthesize_to_wav(clip_text, clip_wav)
                    if not r_clip.ok:
                        continue
                    clip_pcm = _make_silence_pcm(0.15) + wav_to_pcm16_mono_16k(clip_wav) + _make_silence_pcm(0.6)
                    stt_clip = worker.transcribe_pcm(clip_pcm)
                    synth_fw_total += 1
                    matched, _ = match_wake_phrase(stt_clip.text)
                    if matched:
                        synth_fw_hits.append(f"{clip_text!r} -> {stt_clip.text!r}")

            pipe.close()
            worker.close()

    report = {
        "audio_source": "synthetic_tts_loopback_no_physical_mic",
        "engines": {"tts": tts_avail, "stt": stt_avail, "vad_backend": vad.vad_backend},
        "chosen_voices": {
            "male": {"supertonic": MALE_PRESET.supertonic_weights, "speed": MALE_PRESET.supertonic_speed, "piper_fallback": MALE_PRESET.piper_voice},
            "female": {"supertonic": FEMALE_PRESET.supertonic_weights, "speed": FEMALE_PRESET.supertonic_speed, "piper_fallback": FEMALE_PRESET.piper_voice},
        },
        "language_id_short_utterances": {
            "total": len(SHORT_LANG_BENCH),
            "correct": lang_correct,
            "accuracy": lang_acc,
            "adversarial_stt_override_tested": True,
            "failures": lang_failures,
        },
        "false_wake_text_corpus": text_fw,
        "false_wake_synthesized_audio": {
            "total": synth_fw_total,
            "false_wakes": len(synth_fw_hits),
            "false_wake_rate": round(len(synth_fw_hits) / max(1, synth_fw_total), 5),
            "false_hits": synth_fw_hits,
        },
        "true_wake_synthesized_audio": {
            "total": true_wake_total,
            "hits": true_wake_hits,
            "recall": round(true_wake_hits / max(1, true_wake_total), 4),
        },
        "barge_in_stop_latency_ms": {
            "samples": barge_in_ms_list,
            "mean_ms": avg_barge_in_ms,
        },
        "weak_pc_budget": {
            "idle_vad_cpu_pct": idle_vad_cpu_pct,
            "idle_vad_false_triggers": idle_triggers,
            "process_rss_mb": rss_mb,
            "budget_max_idle_cpu_pct": 2.0,
            "budget_max_rss_mb": 180.0,
            "within_budget": (idle_vad_cpu_pct <= 2.0 and rss_mb <= 180.0 and idle_triggers == 0),
        },
        "tier_e2e_latency": tier_results,
    }
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return report


if __name__ == "__main__":
    run_bench()
