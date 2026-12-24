"""Offline push-to-talk STT: faster-whisper (tiny.en / base.en) with Vosk fallback."""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable

from sios.voice.config import VoiceSettings, load_voice_settings
from sios.voice.tts import comfort_threads


@dataclass
class STTResult:
    ok: bool
    engine: str
    model: str
    text: str
    language: str
    latency_s: float
    message: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def find_asr_python() -> str | None:
    env_py = os.environ.get("SIOS_ASR_PYTHON")
    if env_py and Path(env_py).is_file():
        return env_py
    for cand in (
        "/opt/sios/venvs/asr/bin/python",
        "/workspace/sios-voice/asr-venv/bin/python",
    ):
        if Path(cand).is_file():
            return cand
    try:
        import importlib.util
        if importlib.util.find_spec("faster_whisper") is not None:
            return sys.executable
    except Exception:
        pass
    return None


def available_stt_engines() -> set[str]:
    found: set[str] = set()
    if find_asr_python() is not None:
        found.add("faster-whisper")
    try:
        import importlib.util
        if importlib.util.find_spec("vosk") is not None:
            found.add("vosk")
    except Exception:
        pass
    return found


def select_stt_engine(
    settings: VoiceSettings,
    *,
    ram_gb: float = 8.0,
    comfort_mode: str = "balanced",
    available: set[str] | None = None,
) -> tuple[str, str]:
    """Select (engine, model_size) respecting settings, RAM, and comfort budget."""
    norm = settings.normalized()
    if not norm.enabled or norm.stt_engine == "off":
        return ("off", "")

    avail = available if available is not None else available_stt_engines()
    model_size = "tiny.en" if (ram_gb < 6.0 or comfort_mode == "quiet") else "base.en"

    if norm.stt_engine == "faster-whisper":
        return ("faster-whisper", model_size) if "faster-whisper" in avail else ("off", "")
    if norm.stt_engine == "vosk":
        return ("vosk", "vosk-model-small-en-us-0.15") if "vosk" in avail else ("off", "")

    # Auto: ultra-weak (< 2 GB) prefers Vosk when available, otherwise faster-whisper tiny.en/base.en
    if ram_gb < 2.0 and "vosk" in avail:
        return ("vosk", "vosk-model-small-en-us-0.15")
    if "faster-whisper" in avail:
        return ("faster-whisper", model_size)
    if "vosk" in avail:
        return ("vosk", "vosk-model-small-en-us-0.15")
    return ("off", "")


def transcribe_wav(
    wav_path: Path | str,
    *,
    settings: VoiceSettings | None = None,
    ram_gb: float = 8.0,
    comfort_mode: str = "balanced",
    model_override: str | None = None,
) -> STTResult:
    """Transcribe a WAV file offline using faster-whisper (int8 CPU)."""
    cfg = (settings or load_voice_settings()).normalized()
    engine, model_name = select_stt_engine(cfg, ram_gb=ram_gb, comfort_mode=comfort_mode)
    if model_override:
        model_name = model_override
    if engine == "off":
        return STTResult(
            ok=False,
            engine="off",
            model="",
            text="",
            language=cfg.language,
            latency_s=0.0,
            message="No offline STT engine available or STT is disabled.",
        )

    path = Path(wav_path)
    if not path.is_file():
        return STTResult(
            ok=False,
            engine=engine,
            model=model_name,
            text="",
            language=cfg.language,
            latency_s=0.0,
            message=f"Audio file not found: {path}",
        )

    threads = comfort_threads(comfort_mode)
    t0 = time.perf_counter()

    if engine == "faster-whisper":
        py_bin = find_asr_python()
        if not py_bin:
            return STTResult(
                ok=False, engine="off", model="", text="", language=cfg.language,
                latency_s=0.0, message="faster-whisper Python not found"
            )
        worker = '''
import json, sys
from faster_whisper import WhisperModel
cfg = json.loads(sys.argv[1])
m = WhisperModel(cfg['model'], device='cpu', compute_type='int8', cpu_threads=cfg['threads'])
segs, _ = m.transcribe(cfg['wav'], language=cfg['lang'], beam_size=3, vad_filter=False)
print(json.dumps({'text': ' '.join(s.text.strip() for s in segs).strip()}))
'''
        payload = json.dumps(
            {
                "model": model_name,
                "threads": threads,
                "wav": str(path),
                "lang": cfg.language,
            }
        )
        proc = subprocess.run([py_bin, "-c", worker, payload], capture_output=True, text=True, timeout=120)
        dt = round(time.perf_counter() - t0, 3)
        if proc.returncode != 0:
            return STTResult(
                ok=False,
                engine=engine,
                model=model_name,
                text="",
                language=cfg.language,
                latency_s=dt,
                message=(proc.stderr or proc.stdout).strip(),
            )
        last_line = [ln for ln in proc.stdout.splitlines() if ln.strip()][-1]
        text = json.loads(last_line).get("text", "")
        return STTResult(
            ok=True,
            engine=engine,
            model=model_name,
            text=text,
            language=cfg.language,
            latency_s=dt,
            message="Transcribed offline with faster-whisper",
        )

    return STTResult(
        ok=False,
        engine=engine,
        model=model_name,
        text="",
        language=cfg.language,
        latency_s=round(time.perf_counter() - t0, 3),
        message="Vosk runtime not configured on this host.",
    )


class PushToTalkRecorder:
    """Simple push-to-talk audio recorder using PipeWire / PulseAudio / ALSA."""

    def __init__(self, sample_rate: int = 16000) -> None:
        self.sample_rate = sample_rate
        self._proc: subprocess.Popen[bytes] | None = None
        self._wav_path: Path | None = None

    @property
    def recording(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def start(self) -> Path | None:
        if self.recording:
            return self._wav_path
        out = Path(tempfile.gettempdir()) / f"sios-ptt-{os.getpid()}-{int(time.time()*1000)}.wav"
        cmds = [
            ["pw-record", "--rate", str(self.sample_rate), "--channels", "1", str(out)],
            ["parecord", "--rate", str(self.sample_rate), "--channels=1", "--file-format=wav", str(out)],
            ["arecord", "-q", "-f", "S16_LE", "-r", str(self.sample_rate), "-c", "1", "-t", "wav", str(out)],
        ]
        for cmd in cmds:
            if shutil.which(cmd[0]):
                try:
                    self._proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    self._wav_path = out
                    return out
                except Exception:
                    continue
        return None

    def stop(self) -> Path | None:
        proc = self._proc
        path = self._wav_path
        self._proc = None
        self._wav_path = None
        if proc is not None and proc.poll() is None:
            proc.send_signal(signal.SIGINT)
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
        if path and path.is_file() and path.stat().st_size > 44:
            return path
        return None


class WakeWordHook:
    """Optional wake-word hook (disabled by default per Stage 5 spec)."""

    def __init__(self, enabled: bool = False, phrase: str = "hey sios") -> None:
        self.enabled = bool(enabled)
        self.phrase = phrase.strip().lower()
        self._callbacks: list[Callable[[], None]] = []

    def on_wake(self, cb: Callable[[], None]) -> None:
        self._callbacks.append(cb)

    def feed_transcript(self, text: str) -> bool:
        if not self.enabled:
            return False
        if self.phrase and self.phrase in (text or "").lower():
            for cb in self._callbacks:
                cb()
            return True
        return False
