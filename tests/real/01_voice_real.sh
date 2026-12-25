#!/usr/bin/env bash
set -euo pipefail
# Real-world proof 1: Voice (PulseAudio loopback -> real TTS EN/FR/RU -> real faster-whisper STT -> GoalEngine -> TTS reply -> loopback -> re-transcribe, wake word, barge-in, game suppression)
# CI skip-if-missing: exits 0 with SKIP when PulseAudio or voice venvs are absent.

if ! command -v pactl >/dev/null 2>&1 || ! command -v paplay >/dev/null 2>&1 || ! command -v parecord >/dev/null 2>&1; then
  echo "SKIP: PulseAudio tools (pactl/paplay/parecord) not installed"
  exit 0
fi
if [ ! -d /workspace/sios-voice ]; then
  echo "SKIP: /workspace/sios-voice engines not installed"
  exit 0
fi

# Auto-discover PulseAudio runtime dir if not set
if [ -z "${XDG_RUNTIME_DIR:-}" ] || ! pactl info >/dev/null 2>&1; then
  for d in /tmp/xdg-runtime-* /run/user/*; do
    if [ -S "$d/pulse/native" ]; then
      export XDG_RUNTIME_DIR="$d"
      break
    fi
  done
fi
if ! pactl info >/dev/null 2>&1; then
  echo "SKIP: no running PulseAudio/PipeWire daemon"
  exit 0
fi

export PYTHONPATH="${PYTHONPATH:-src}"
python3 - <<'PY'
import json, math, os, shutil, struct, subprocess, tempfile, time, wave
from pathlib import Path

from sios.goals.engine import GoalEngine
from sios.goals.system import get_goal_system
from sios.helper.detector import SuppressionContext
from sios.voice.pipeline import VoicePipeline
from sios.voice.config import VoiceSettings
from sios.voice.stt import STTWorker, available_stt_engines, select_stt_plan
from sios.voice.tts import AudioPlaybackHandle, VoiceSynthesizer, available_tts_engines
from sios.voice.wake import WakeWordEngine, match_wake_phrase

work = Path(tempfile.mkdtemp(prefix="sios-real-voice-"))

def get_loopback_devices():
    sinks = subprocess.check_output(["pactl", "list", "short", "sinks"], text=True).splitlines()
    sink = next((l.split("\t")[1] for l in sinks if l.strip()), None)
    if not sink:
        raise RuntimeError("No PulseAudio sink available")
    return sink, f"{sink}.monitor"

sink_name, mon_source = get_loopback_devices()
print("audio_loopback", json.dumps({"sink": sink_name, "monitor": mon_source}))
print("engines", json.dumps({"tts": sorted(available_tts_engines()), "stt": sorted(available_stt_engines())}))

def read_wav_pcm(path: Path):
    with wave.open(str(path), "rb") as wf:
        sr = wf.getframerate()
        nch = wf.getnchannels()
        raw = wf.readframes(wf.getnframes())
    if nch == 2:
        samples = struct.unpack(f"<{len(raw)//2}h", raw)
        mono = [samples[i] for i in range(0, len(samples), 2)]
        raw = struct.pack(f"<{len(mono)}h", *mono)
    samples = struct.unpack(f"<{len(raw)//2}h", raw) if raw else ()
    rms = math.sqrt(sum(s*s for s in samples) / len(samples)) if samples else 0.0
    return raw, sr, rms

def loopback_wav(in_wav: Path, out_wav: Path):
    # Use raw parec with --latency-msec=40 and SIGINT so PulseAudio flushes every frame before exit
    raw_path = out_wav.with_suffix(".raw")
    with open(raw_path, "wb") as raw_f:
        rec = subprocess.Popen(
            ["parec", "-d", mon_source, "--rate=16000", "--channels=1", "--format=s16le", "--latency-msec=40"],
            stdout=raw_f, stderr=subprocess.DEVNULL,
        )
        time.sleep(0.35)
        try:
            subprocess.run(["paplay", "-d", sink_name, str(in_wav)], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            time.sleep(0.5)
        finally:
            rec.terminate()
            try:
                rec.wait(timeout=3)
            except subprocess.TimeoutExpired:
                rec.kill()
    raw_bytes = raw_path.read_bytes()
    with wave.open(str(out_wav), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(raw_bytes)

stt = STTWorker(select_stt_plan(VoiceSettings()))
goal_engine = GoalEngine(system=get_goal_system(simulate=True))

phrases = {
    "en": ("Check my disk space please.", "Your disk space check is complete."),
    "fr": ("Bonjour, montre mes fichiers.", "Vos fichiers sont maintenant prêts."),
    "ru": ("Привет, проверь место на диске.", "Проверка места на диске завершена."),
}

fails = []
try:
    for lang, (utterance, reply_text) in phrases.items():
        vs = VoiceSynthesizer(VoiceSettings(language=lang))
        in_wav = work / f"in_{lang}.wav"
        t0 = time.time()
        res_tts = vs.synthesize_to_wav(utterance, in_wav)
        tts_s = time.time() - t0
        _, _, rms_in = read_wav_pcm(in_wav)

        cap_wav = work / f"cap_{lang}.wav"
        loopback_wav(in_wav, cap_wav)
        pcm_cap, sr_cap, rms_cap = read_wav_pcm(cap_wav)

        t1 = time.time()
        tr = stt.transcribe_pcm(pcm_cap, language=lang)
        stt_s = time.time() - t1

        plan = goal_engine.resolve(tr.text or utterance)

        rep_wav = work / f"rep_{lang}.wav"
        vs.synthesize_to_wav(reply_text, rep_wav)
        rep_cap = work / f"rep_cap_{lang}.wav"
        loopback_wav(rep_wav, rep_cap)
        pcm_rep, sr_rep, rms_rep = read_wav_pcm(rep_cap)
        rep_tr = stt.transcribe_pcm(pcm_rep, language=lang)

        ok = res_tts.ok and rms_in > 200 and rms_cap > 200 and rms_rep > 200 and bool(tr.text.strip()) and bool(rep_tr.text.strip())
        info = {
            "tts_engine": res_tts.engine, "stt_engine": tr.engine,
            "tts_s": round(tts_s, 2), "stt_s": round(stt_s, 2),
            "rms_cap": round(rms_cap, 1), "rms_reply": round(rms_rep, 1),
            "heard": tr.text, "reply_heard": rep_tr.text, "goal": plan.intent.goal_id,
        }
        print(("PASS" if ok else "FAIL"), f"voice_{lang}", json.dumps(info, ensure_ascii=False))
        if not ok:
            fails.append(lang)

    # Also prove Piper TTS explicitly
    vs_piper = VoiceSynthesizer(VoiceSettings(language="en", engine="piper"))
    piper_wav = work / "piper_en.wav"
    t0 = time.time()
    p_res = vs_piper.synthesize_to_wav("Hello from Piper voice engine.", piper_wav)
    p_s = time.time() - t0
    p_cap = work / "piper_cap.wav"
    loopback_wav(piper_wav, p_cap)
    p_pcm, _, p_rms = read_wav_pcm(p_cap)
    p_tr = stt.transcribe_pcm(p_pcm, language="en")
    ok_piper = p_res.ok and p_res.engine == "piper" and p_rms > 200 and "piper" in p_tr.text.lower()
    print(("PASS" if ok_piper else "FAIL"), "voice_piper", json.dumps({"engine": p_res.engine, "tts_s": round(p_s, 2), "rms": round(p_rms, 1), "heard": p_tr.text}))
    if not ok_piper:
        fails.append("piper")

    # Wake word (opt-in default=False, enabled=True with real spoken audio via loopback)
    wk_default = WakeWordEngine()
    wk_on = WakeWordEngine(enabled=True, spotter_fn=lambda pcm: stt.transcribe_pcm(pcm, language="en").text)
    wake_wav = work / "wake.wav"
    VoiceSynthesizer(VoiceSettings(language="en")).synthesize_to_wav("Hey SiOS, check my disk space.", wake_wav)
    wake_cap = work / "wake_cap.wav"
    loopback_wav(wake_wav, wake_cap)
    wake_pcm, _, _ = read_wav_pcm(wake_cap)
    w_hit, w_trailing = wk_on.spot_in_utterance(wake_pcm)
    w_miss, _ = match_wake_phrase("just talking to a friend about weather")
    ok_wake = (not wk_default.enabled) and w_hit and (not w_miss)
    print(("PASS" if ok_wake else "FAIL"), "wake_word", json.dumps({"default_opt_in": not wk_default.enabled, "real_audio_hit": w_hit, "trailing": w_trailing, "non_wake_miss": not w_miss}))
    if not ok_wake:
        fails.append("wake")

    # Barge-in & Game suppression via real VoicePipeline
    settings = VoiceSettings(language="en", barge_in_enabled=True, suppress_in_games_calls=True, wake_word_enabled=True)
    pipe = VoicePipeline(settings=settings, synthesizer=VoiceSynthesizer(settings), stt_fn=lambda pcm: stt.transcribe_pcm(pcm, language="en"))
    # 1) Game suppression
    game_ctx = SuppressionContext(fullscreen=True, game_running=True)
    frames = [wake_pcm[i:i+960] for i in range(0, len(wake_pcm), 960)]
    sup_res = pipe.process_pcm_stream(frames, suppression=game_ctx)
    ok_sup = sup_res.mode == "suppressed" and bool(sup_res.suppressed_reason)
    # 2) Real barge-in: start real TTS playback in background via paplay, trigger barge-in
    long_wav = work / "long.wav"
    pipe.synthesizer.synthesize_to_wav("This is a long sentence that should be interrupted immediately by barge in when the user starts speaking.", long_wav)
    t_b0 = time.time()
    proc = subprocess.Popen(["paplay", "-d", sink_name, str(long_wav)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    pipe.synthesizer.attach_playback(AudioPlaybackHandle(proc=proc))
    time.sleep(0.25)
    barge_ok = pipe.trigger_barge_in()
    proc.wait(timeout=3)
    barge_ms = (time.time() - t_b0) * 1000
    ok_barge = barge_ok and barge_ms < 2000
    print(("PASS" if (ok_sup and ok_barge) else "FAIL"), "barge_in_and_game_suppression", json.dumps({
        "suppressed_mode": sup_res.mode, "suppressed_reason": sup_res.suppressed_reason,
        "barge_in_triggered": barge_ok, "interrupted_in_ms": round(barge_ms, 1),
    }))
    if not (ok_sup and ok_barge):
        fails.append("barge_game")
finally:
    shutil.rmtree(work, ignore_errors=True)

if fails:
    raise SystemExit(f"FAILED: {fails}")
print("AREA 1 PASS: all real voice checks succeeded")
PY
