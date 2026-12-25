#!/usr/bin/env python3
"""Voice latency profile (ADR 0058): end-of-speech -> first TTS audio, per tier and stage.

Uses synthesized speech (Supertonic) fed through the real VAD endpointer, real
faster-whisper STT, the real Goal Engine and real TTS. No physical microphone.

Modes:
  before  legacy path: 660 ms hangover, small auto-LID STT, one-shot TTS subprocess
  after   ADR 0058 path: adaptive 450 ms hangover, speculative STT during hangover,
          tiny-LID + language-conditioned small decode, resident TTS workers

Real-time model: injected audio is processed faster than real time, so the
endpoint hangover is added as wall-clock wait. Speculative STT starts 90 ms
after speech ends and overlaps the remaining hangover.
"""
from __future__ import annotations

import json
import os
import statistics
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "src"))

MODE = sys.argv[1] if len(sys.argv) > 1 else "after"
if MODE == "before":
    os.environ["SIOS_TTS_RESIDENT"] = "0"
else:
    os.environ["SIOS_TTS_RESIDENT"] = "1"

from sios.goals.engine import GoalEngine  # noqa: E402
from sios.goals.system import get_goal_system  # noqa: E402
from sios.hardware import GpuInfo, HardwareProfile  # noqa: E402
from sios.voice.capture import wav_to_pcm16_mono_16k  # noqa: E402
from sios.voice.config import VoiceSettings  # noqa: E402
import threading
from sios.voice.stt import STTWorker, select_stt_plan  # noqa: E402
from sios.voice.pipeline import latency_stt_plan  # noqa: E402
from sios.voice import resident_tts  # noqa: E402
from sios.voice.tts import VoiceSynthesizer, split_first_clause  # noqa: E402
from sios.voice.earcon import earcon_wav_bytes  # noqa: E402
from sios.voice.vad import EndpointingStateMachine, VoiceActivityDetector  # noqa: E402
from sios.voice.wake import match_wake_phrase  # noqa: E402
import math
import struct
import wave


def earcon_bytes() -> bytes:
    """Short 120 ms two-tone acknowledgement earcon, precomputed (instant)."""
    sr = 16000
    out = []
    for freq, n in ((660.0, int(sr * 0.06)), (880.0, int(sr * 0.06))):
        for i in range(n):
            env = min(1.0, i / 80.0, (n - i) / 80.0)
            out.append(int(6000 * env * math.sin(2 * math.pi * freq * i / sr)))
    return struct.pack(f"<{len(out)}h", *out)


EARCON = earcon_bytes()

FRAME = 960  # 30 ms


def tier_hw(tier: str) -> HardwareProfile:
    base = dict(hostname="b", os_name="SiOS", os_version="1", kernel="6", arch="x86_64")
    if tier == "weak":
        return HardwareProfile(**base, cpu_model="c", cpu_cores=2, cpu_threads=2, ram_mb=2048, ram_available_mb=1400)
    if tier == "mid":
        return HardwareProfile(**base, cpu_model="i", cpu_cores=4, cpu_threads=4, ram_mb=4096, ram_available_mb=2800)
    return HardwareProfile(**base, cpu_model="r", cpu_cores=8, cpu_threads=16, ram_mb=16384, ram_available_mb=12000,
                           gpus=[GpuInfo(name="Radeon 780M", vendor="AMD", memory_mb=2048)])


def endpoint(pcm: bytes, hangover_ms: int) -> tuple[bytes, float]:
    ep = EndpointingStateMachine(frame_ms=30, silence_timeout_ms=hangover_ms, adaptive=False)
    t0 = time.perf_counter()
    utt = None
    for i in range(0, len(pcm) - FRAME + 1, FRAME):
        _r, u = ep.feed(pcm[i:i + FRAME])
        if u is not None:
            utt = u
            break
    if utt is None:
        utt = ep.flush() or pcm
    return utt, (time.perf_counter() - t0) * 1000.0


def main() -> None:
    work = Path(tempfile.mkdtemp(prefix="sios-lat-"))
    gen = VoiceSynthesizer(VoiceSettings(enabled=True, gender="male", engine="auto"))
    clips = {}
    for lang, phrase in (("en", "Hey SiOS, play your music."), ("fr", "Salut SiOS, joue ta musique."), ("ru", "Привет СиОС, включи музыку.")):
        p = work / f"{lang}.wav"
        gen.synthesize_to_wav(phrase, p)
        clips[lang] = b"\x00\x00" * 4000 + wav_to_pcm16_mono_16k(p) + b"\x00\x00" * 12000

    out = {"mode": MODE, "tiers": {}}
    for tier in ("weak", "mid", "strong"):
        hw = tier_hw(tier)
        comfort = "quiet" if tier == "weak" else ("balanced" if tier == "mid" else "turbo")
        settings = VoiceSettings(enabled=True, gender="male", engine="piper" if tier == "weak" else "auto",
                                 stt_language="auto", wake_word_enabled=(tier != "weak"))
        plan = select_stt_plan(settings, hw=hw, comfort_mode=comfort)
        if MODE == "before":
            from dataclasses import replace
            plan = replace(plan, model="small")  # ADR 0057 baseline used cached small on every tier
        if MODE != "before":
            plan = latency_stt_plan(plan)
        worker = STTWorker(plan)
        worker.transcribe_pcm(clips["en"])  # prewarm
        synth = VoiceSynthesizer(settings, comfort_mode=comfort, ram_gb=hw.ram_mb / 1024.0)
        synth.synthesize_to_wav("Warm up.", work / "warm.wav")  # prewarm resident worker (after) / no-op cost (before)
        ge = GoalEngine(system=get_goal_system(simulate=True))
        hangover = 660 if MODE == "before" else 450
        runs = []
        for rep in range(3):
            for lang in ("en", "fr", "ru"):
                utt, ep_cpu = endpoint(clips[lang], hangover)
                if MODE == "before":
                    t0 = time.perf_counter()
                    stt = worker.transcribe_pcm(utt)
                    stt_ms = (time.perf_counter() - t0) * 1000.0
                    stt_exposed = stt_ms
                    hidden = 0.0
                else:
                    # Real overlap: speculative STT starts 90 ms after speech ends,
                    # while the endpointer is still waiting out the hangover.
                    box = {}
                    t_speech_end = time.perf_counter()
                    time.sleep(0.09)
                    th = threading.Thread(target=lambda: box.__setitem__("r", worker.transcribe_low_latency(utt)))
                    th.start()
                    remaining = hangover / 1000.0 - 0.09
                    time.sleep(max(0.0, remaining))
                    t_endpoint = time.perf_counter()
                    th.join()
                    t_stt_done = time.perf_counter()
                    stt = box["r"]
                    stt_ms = (t_stt_done - t_speech_end) * 1000.0 - 90.0
                    stt_exposed = max(0.0, (t_stt_done - t_endpoint) * 1000.0)
                    hidden = max(0.0, stt_ms - stt_exposed)
                matched, trailing = match_wake_phrase(stt.text)
                cmd = trailing if matched and trailing else stt.text
                t0 = time.perf_counter()
                plan_g = ge.resolve(cmd)
                ex = ge.execute(plan_g)
                goal_ms = (time.perf_counter() - t0) * 1000.0
                reply = ex.ready_title or "Done."
                resident_tts.POOL._cache.clear()
                resident_tts.POOL._cache_order.clear()
                t0 = time.perf_counter()
                tr = synth.synthesize_to_wav(reply[:120], work / f"reply_{tier}.wav")
                tts_ms = (time.perf_counter() - t0) * 1000.0
                t0 = time.perf_counter()
                synth.synthesize_to_wav(reply[:120], work / f"reply_{tier}_cached.wav")
                tts_cached_ms = (time.perf_counter() - t0) * 1000.0
                earcon_ms = 0.0
                if MODE != "before":
                    t0 = time.perf_counter()
                    with wave.open(str(work / "earcon.wav"), "wb") as wf:
                        wf.setnchannels(1)
                        wf.setsampwidth(2)
                        wf.setframerate(16000)
                        wf.writeframes(earcon_wav_bytes())
                    earcon_ms = (time.perf_counter() - t0) * 1000.0
                # Long novel reply: full synthesis vs streamed first few words.
                long_reply = "The update is ready to install. Please save your work before restarting."
                resident_tts.POOL._cache.clear()
                resident_tts.POOL._cache_order.clear()
                t0 = time.perf_counter()
                synth.synthesize_to_wav(long_reply, work / f"long_{tier}.wav")
                long_full_ms = (time.perf_counter() - t0) * 1000.0
                parts = split_first_clause(long_reply)
                resident_tts.POOL._cache.clear()
                resident_tts.POOL._cache_order.clear()
                t0 = time.perf_counter()
                synth.synthesize_to_wav(parts[0] if parts else long_reply, work / f"long_first_{tier}.wav")
                long_first_ms = (time.perf_counter() - t0) * 1000.0
                total = hangover + stt_exposed + goal_ms + tts_ms
                runs.append({
                    "lang": lang, "transcript": stt.text, "goal": plan_g.intent.goal_id if plan_g.intent else None,
                    "reply": reply, "endpoint_wait_ms": hangover, "endpoint_cpu_ms": round(ep_cpu, 2),
                    "stt_ms": round(stt_ms, 1), "stt_hidden_by_hangover_ms": round(hidden, 1),
                    "stt_exposed_ms": round(stt_exposed, 1),
                    "goal_ms": round(goal_ms, 1), "tts_first_chunk_ms": round(tts_ms, 1),
                    "tts_cached_ms": round(tts_cached_ms, 2),
                    "tts_engine": tr.engine, "end_of_speech_to_first_audio_ms": round(total, 1),
                    "end_of_speech_to_first_audio_cached_reply_ms": round(total - tts_ms + tts_cached_ms, 1),
                    "earcon_ms": round(earcon_ms, 2),
                    "long_novel_tts_full_ms": round(long_full_ms, 1),
                    "long_novel_tts_streamed_first_ms": round(long_first_ms, 1),
                    "long_novel_first_chunk_text": parts[0] if parts else long_reply,
                    "end_of_speech_to_first_audio_long_novel_ms": round(total - tts_ms + long_full_ms, 1),
                    "end_of_speech_to_first_audio_long_novel_streamed_ms": round(total - tts_ms + long_first_ms, 1),
                    "end_of_speech_to_first_audio_with_earcon_ms": round(hangover + stt_exposed + goal_ms + (earcon_ms if MODE != "before" else tts_ms), 1),
                })
        med = lambda k: round(statistics.median([r[k] for r in runs]), 1)  # noqa: E731
        out["tiers"][tier] = {
            "stt_model": plan.model, "stt_threads": plan.threads,
            "median": {k: med(k) for k in ("endpoint_wait_ms", "stt_ms", "stt_hidden_by_hangover_ms", "goal_ms", "tts_first_chunk_ms", "tts_cached_ms", "end_of_speech_to_first_audio_ms", "end_of_speech_to_first_audio_cached_reply_ms", "end_of_speech_to_first_audio_with_earcon_ms", "long_novel_tts_full_ms", "long_novel_tts_streamed_first_ms", "end_of_speech_to_first_audio_long_novel_ms", "end_of_speech_to_first_audio_long_novel_streamed_ms")},
            "median_en": round(statistics.median([r["end_of_speech_to_first_audio_ms"] for r in runs if r["lang"] == "en"]), 1),
            "runs": runs,
        }
        worker.close()
    print(json.dumps(out, indent=1, ensure_ascii=False))


if __name__ == "__main__":
    main()
