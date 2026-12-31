"""Offline TTS synthesis: Supertonic 3 primary + Piper clean-licensed fallback."""

from __future__ import annotations

import json
import re
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import wave
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Sequence

from sios.paths import sios_home
from sios.voice.config import PIPER_CLEAN_VOICES, VoicePreset, VoiceSettings, load_voice_settings


@dataclass
class TTSResult:
    ok: bool
    engine: str
    voice_label: str
    output_path: str
    latency_s: float
    audio_duration_s: float
    sample_rate: int
    message: str = ""

    @property
    def rtf(self) -> float:
        if self.audio_duration_s <= 0:
            return 0.0
        return round(self.latency_s / self.audio_duration_s, 3)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["rtf"] = self.rtf
        return d


def _weighted_average_nested(items: Sequence[tuple[Any, float]]) -> Any:
    """Recursively compute weighted average of nested lists/numbers or numpy arrays."""
    total_w = sum(w for _, w in items)
    if total_w <= 0:
        raise ValueError("Total blend weight must be positive")
    first = items[0][0]
    # Fast path for numpy arrays if available
    if hasattr(first, "dtype") and hasattr(first, "shape"):
        acc = first * (items[0][1] / total_w)
        for val, w in items[1:]:
            acc = acc + val * (w / total_w)
        return acc.astype(first.dtype)
    if isinstance(first, (list, tuple)):
        return [
            _weighted_average_nested([(val[i], w) for val, w in items])
            for i in range(len(first))
        ]
    return sum(float(val) * w for val, w in items) / total_w


def blend_style_vectors(
    styles_and_weights: Sequence[tuple[dict[str, Any], float]],
) -> dict[str, Any]:
    """Blend Supertonic style vectors (ttl, dp) using exact weighted averaging.

    Example: 2x F3 + 1x F5 -> weights [(F3, 2.0), (F5, 1.0)] produces (2*F3 + 1*F5) / 3.
    Works with either plain nested Python lists or numpy arrays so it can be unit-tested
    without heavy runtime dependencies.
    """
    if not styles_and_weights:
        raise ValueError("At least one style vector is required")
    for _, w in styles_and_weights:
        if w < 0:
            raise ValueError("Style weights must be non-negative")
    total_w = sum(w for _, w in styles_and_weights)
    if total_w <= 0:
        raise ValueError("Total style weight must be positive")

    ttl = _weighted_average_nested([(s["ttl"], w) for s, w in styles_and_weights])
    dp = _weighted_average_nested([(s["dp"], w) for s, w in styles_and_weights])
    return {"ttl": ttl, "dp": dp}


def comfort_threads(comfort_mode: str = "balanced", cpu_cores: int | None = None) -> int:
    cores = cpu_cores or os.cpu_count() or 2
    mode = (comfort_mode or "balanced").lower()
    if mode == "quiet":
        return max(1, min(2, cores))
    if mode == "turbo":
        return max(1, min(8, cores))
    return max(1, min(4, cores))


def find_supertonic_model_dir() -> Path | None:
    candidates = [
        os.environ.get("SIOS_SUPERTONIC_DIR"),
        str(sios_home() / "voice" / "supertonic"),
        "/opt/sios/voice/supertonic",
        "/usr/share/sios/voice/supertonic",
        "/workspace/sios-voice/models/supertonic",
    ]
    for raw in candidates:
        if not raw:
            continue
        p = Path(raw)
        if (p / "onnx" / "vocoder.onnx").is_file() and (p / "voice_styles" / "M5.json").is_file():
            return p
    return None


def find_piper_model_path(voice_name: str) -> Path | None:
    if voice_name not in PIPER_CLEAN_VOICES:
        raise ValueError(
            f"Refusing Piper voice {voice_name!r}: not in clean-licensed allowlist {sorted(PIPER_CLEAN_VOICES)}"
        )
    candidates = [
        os.environ.get("SIOS_PIPER_DIR"),
        str(sios_home() / "voice" / "piper"),
        "/opt/sios/voice/piper",
        "/usr/share/sios/voice/piper",
        "/workspace/sios-voice/models/piper",
    ]
    fname = f"{voice_name}.onnx"
    for raw in candidates:
        if not raw:
            continue
        p = Path(raw) / fname
        if p.is_file() and Path(str(p) + ".json").is_file():
            return p
    return None


def find_supertonic_python() -> str | None:
    env_py = os.environ.get("SIOS_SUPERTONIC_PYTHON")
    if env_py and Path(env_py).is_file():
        return env_py
    for cand in (
        "/opt/sios/venvs/supertonic/bin/python",
        "/workspace/sios-voice/supertonic-venv/bin/python",
    ):
        if Path(cand).is_file():
            return cand
    try:
        import importlib.util
        if importlib.util.find_spec("supertonic") is not None:
            return sys.executable
    except Exception:
        pass
    return None


def find_piper_python() -> str | None:
    env_py = os.environ.get("SIOS_PIPER_PYTHON")
    if env_py and Path(env_py).is_file():
        return env_py
    for cand in (
        "/opt/sios/venvs/piper/bin/python",
        "/workspace/sios-voice/venv/bin/python",
    ):
        if Path(cand).is_file():
            return cand
    try:
        import importlib.util
        if importlib.util.find_spec("piper") is not None:
            return sys.executable
    except Exception:
        pass
    return None


def available_tts_engines() -> set[str]:
    found: set[str] = set()
    if find_supertonic_model_dir() is not None and find_supertonic_python() is not None:
        found.add("supertonic")
    if (find_piper_model_path("en_US-joe-medium") is not None or find_piper_model_path("en_US-kristin-medium") is not None) and (
        find_piper_python() is not None or shutil.which("piper") is not None
    ):
        found.add("piper")
    return found


def select_tts_engine(
    settings: VoiceSettings,
    *,
    ram_gb: float = 8.0,
    comfort_mode: str = "balanced",
    available: set[str] | None = None,
) -> str:
    """Choose the best offline TTS engine respecting user settings, RAM, and comfort budget.

    Returns "supertonic", "piper", or "off".
    """
    norm = settings.normalized()
    if not norm.enabled or norm.engine == "off":
        return "off"

    avail = available if available is not None else available_tts_engines()

    if norm.engine == "supertonic":
        if "supertonic" in avail:
            return "supertonic"
        return "piper" if "piper" in avail else "off"

    if norm.engine == "piper":
        return "piper" if "piper" in avail else "off"

    # Auto mode:
    # - Weak / low-RAM PCs (< 4 GB) or quiet mode on modest RAM (< 6 GB) -> prefer Piper (no lag / no OOM)
    # - Otherwise prefer Supertonic 3 when installed, falling back seamlessly to Piper
    low_ram = ram_gb < 4.0 or (comfort_mode == "quiet" and ram_gb < 6.0)
    if low_ram:
        if "piper" in avail:
            return "piper"
        return "supertonic" if "supertonic" in avail else "off"

    if "supertonic" in avail:
        return "supertonic"
    if "piper" in avail:
        return "piper"
    return "off"


def _wav_duration(path: Path) -> tuple[float, int]:
    with wave.open(str(path), "rb") as wf:
        frames = wf.getnframes()
        rate = wf.getframerate()
        return (round(frames / float(rate), 3) if rate else 0.0), rate


def _synthesize_supertonic(
    text: str,
    output_path: Path,
    preset: VoicePreset,
    speed: float,
    threads: int,
    model_dir: Path,
    python_bin: str,
) -> TTSResult:
    """Run Supertonic 3 synthesis with exact style blending (e.g. M5 or 2xF3 + 1xF5)."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    t0 = time.perf_counter()

    from sios.voice import resident_tts

    if resident_tts.resident_enabled() and python_bin != sys.executable:
        try:
            worker = resident_tts.super_worker(python_bin, model_dir, threads)
            worker.request(
                {
                    "text": text,
                    "weights": dict(preset.supertonic_weights),
                    "lang": preset.language,
                    "steps": preset.supertonic_steps,
                    "speed": speed,
                    "out": str(output_path),
                }
            )
            dt = round(time.perf_counter() - t0, 3)
            dur, sr = _wav_duration(output_path)
            return TTSResult(
                ok=True,
                engine="supertonic",
                voice_label=preset.label,
                output_path=str(output_path),
                latency_s=dt,
                audio_duration_s=dur,
                sample_rate=sr,
                message="Synthesized with resident Supertonic worker",
            )
        except Exception:
            pass  # fall back to the legacy one-shot subprocess path

    if python_bin == sys.executable:
        import numpy as np
        from supertonic import TTS
        from supertonic.core import Style

        tts = TTS(
            model_dir=str(model_dir),
            intra_op_num_threads=threads,
            inter_op_num_threads=1,
        )
        pairs = []
        for style_name, weight in preset.supertonic_weights.items():
            s = tts.get_voice_style(style_name)
            pairs.append(({"ttl": s.ttl, "dp": s.dp}, float(weight)))
        blended = blend_style_vectors(pairs)
        style_obj = Style(
            np.asarray(blended["ttl"], dtype=np.float32),
            np.asarray(blended["dp"], dtype=np.float32),
        )
        wav, _ = tts.synthesize(
            text,
            voice_style=style_obj,
            lang=preset.language,
            total_steps=preset.supertonic_steps,
            speed=speed,
        )
        arr = np.asarray(wav).squeeze().astype(np.float32)
        pcm = np.clip(arr, -1.0, 1.0)
        pcm16 = (pcm * 32767.0).astype(np.int16)
        with wave.open(str(output_path), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(44100)
            wf.writeframes(pcm16.tobytes())
    else:
        worker = '''
import json, sys, wave, numpy as np
from supertonic import TTS
from supertonic.core import Style
cfg = json.loads(sys.argv[1])
tts = TTS(model_dir=cfg['model_dir'], intra_op_num_threads=cfg['threads'], inter_op_num_threads=1)
weights = cfg['weights']
tot = sum(weights.values())
styles = [(tts.get_voice_style(k), float(v)) for k, v in weights.items()]
ttl = sum(s.ttl * w for s, w in styles) / tot
dp = sum(s.dp * w for s, w in styles) / tot
st = Style(ttl.astype(np.float32), dp.astype(np.float32))
wav, _ = tts.synthesize(cfg['text'], voice_style=st, lang=cfg['lang'], total_steps=cfg['steps'], speed=cfg['speed'])
arr = np.asarray(wav).squeeze().astype(np.float32)
pcm16 = (np.clip(arr, -1.0, 1.0) * 32767.0).astype(np.int16)
with wave.open(cfg['out'], 'wb') as wf:
    wf.setnchannels(1); wf.setsampwidth(2); wf.setframerate(44100); wf.writeframes(pcm16.tobytes())
'''
        payload = json.dumps(
            {
                "model_dir": str(model_dir),
                "threads": threads,
                "weights": preset.supertonic_weights,
                "text": text,
                "lang": preset.language,
                "steps": preset.supertonic_steps,
                "speed": speed,
                "out": str(output_path),
            }
        )
        env = dict(os.environ)
        env["OMP_NUM_THREADS"] = str(threads)
        proc = subprocess.run(
            [python_bin, "-c", worker, payload],
            capture_output=True,
            text=True,
            timeout=120,
            env=env,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"Supertonic synthesis failed: {(proc.stderr or proc.stdout).strip()}")

    dt = round(time.perf_counter() - t0, 3)
    dur, sr = _wav_duration(output_path)
    return TTSResult(
        ok=True,
        engine="supertonic",
        voice_label=f"Supertonic 3 ({preset.label})",
        output_path=str(output_path),
        latency_s=dt,
        audio_duration_s=dur,
        sample_rate=sr,
        message="Synthesized with Supertonic 3",
    )


def _synthesize_piper(
    text: str,
    output_path: Path,
    preset: VoicePreset,
    length_scale: float,
    model_path: Path,
    python_bin: str | None,
) -> TTSResult:
    """Run Piper clean-licensed fallback voice synthesis."""
    if preset.piper_voice not in PIPER_CLEAN_VOICES:
        raise ValueError(f"Disallowed Piper voice: {preset.piper_voice}")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    t0 = time.perf_counter()

    from sios.voice import resident_tts

    if resident_tts.resident_enabled() and python_bin:
        try:
            resident_tts.piper_worker(python_bin).request(
                {
                    "model": str(model_path),
                    "length_scale": length_scale,
                    "text": text,
                    "out": str(output_path),
                }
            )
            dt = round(time.perf_counter() - t0, 3)
            dur, sr = _wav_duration(output_path)
            return TTSResult(
                ok=True,
                engine="piper",
                voice_label=f"Piper ({preset.piper_voice})",
                output_path=str(output_path),
                latency_s=dt,
                audio_duration_s=dur,
                sample_rate=sr,
                message="Synthesized with resident Piper worker",
            )
        except Exception:
            pass  # fall back to the legacy one-shot subprocess path

    if python_bin:
        worker = '''
import json, sys, wave
from piper import PiperVoice, SynthesisConfig
cfg = json.loads(sys.argv[1])
voice = PiperVoice.load(cfg['model'])
sc = SynthesisConfig(length_scale=cfg['length_scale'])
with wave.open(cfg['out'], 'wb') as wf:
    voice.synthesize_wav(cfg['text'], wf, syn_config=sc)
'''
        payload = json.dumps(
            {
                "model": str(model_path),
                "length_scale": length_scale,
                "text": text,
                "out": str(output_path),
            }
        )
        proc = subprocess.run(
            [python_bin, "-c", worker, payload],
            capture_output=True,
            text=True,
            timeout=60,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"Piper synthesis failed: {(proc.stderr or proc.stdout).strip()}")
    else:
        piper_bin = shutil.which("piper")
        if not piper_bin:
            raise RuntimeError("Neither piper Python package nor piper binary found")
        proc = subprocess.run(
            [piper_bin, "--model", str(model_path), "--length_scale", str(length_scale), "--output_file", str(output_path)],
            input=text,
            capture_output=True,
            text=True,
            timeout=60,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"Piper CLI failed: {(proc.stderr or proc.stdout).strip()}")

    dt = round(time.perf_counter() - t0, 3)
    dur, sr = _wav_duration(output_path)
    return TTSResult(
        ok=True,
        engine="piper",
        voice_label=f"Piper ({preset.piper_voice})",
        output_path=str(output_path),
        latency_s=dt,
        audio_duration_s=dur,
        sample_rate=sr,
        message="Synthesized with Piper fallback",
    )



_CLAUSE_RE = re.compile(r"^(.{6,}?[,;:.!?])\s+(\S.*)$", re.S)


def split_first_clause(text: str, *, min_total_chars: int = 40) -> tuple[str, str] | None:
    """Split a reply into (first clause, rest) for streamed TTS (ADR 0058).

    Supertonic synthesis time grows with text length, so speaking the first
    clause first lowers time-to-first-audio for longer replies. Short replies
    (< min_total_chars) are synthesized whole: a one-word chunk costs almost the
    same as the full short sentence. Same voice, speed and steps are used for
    both parts, so voice quality is unchanged apart from a clause boundary.
    """
    text = (text or "").strip()
    if len(text) < min_total_chars:
        return None
    words = text.split()
    m = _CLAUSE_RE.match(text)
    if m and len(m.group(1)) >= 8 and len(m.group(2)) >= 8 and len(m.group(1).split()) <= 4:
        return m.group(1).strip(), m.group(2).strip()
    # First clause is long (or absent): speak the first few words so the first
    # chunk stays short. Supertonic time grows with chunk length.
    if len(words) >= 7:
        return " ".join(words[:3]), " ".join(words[3:])
    return None


def concat_wavs(first: Path, second: Path, out: Path, gap_ms: int = 60) -> None:
    with wave.open(str(first), "rb") as a:
        params = a.getparams()
        fa = a.readframes(a.getnframes())
    with wave.open(str(second), "rb") as b:
        fb = b.readframes(b.getnframes())
        sr_b = b.getframerate()
    gap = b"\x00\x00" * int(params.framerate * gap_ms / 1000) if sr_b == params.framerate else b""
    with wave.open(str(out), "wb") as w:
        w.setparams(params)
        w.writeframes(fa + gap + fb)


class AudioPlaybackHandle:
    """Controllable TTS playback handle supporting immediate barge-in interruption."""

    def __init__(
        self,
        proc: subprocess.Popen[bytes] | None = None,
        on_stop: Callable[[], None] | None = None,
        playback_ref: Any = None,
    ) -> None:
        self._proc = proc
        self._on_stop = on_stop
        self.playback_ref = playback_ref
        self._stopped = False
        self._lock = threading.Lock()

    @property
    def is_playing(self) -> bool:
        with self._lock:
            if self._stopped:
                return False
            if self._proc is None:
                return False
            return self._proc.poll() is None

    def stop(self) -> bool:
        """Immediately interrupt playback (barge-in). Returns True if active playback was stopped."""
        with self._lock:
            was_playing = (not self._stopped) and (self._proc is not None and self._proc.poll() is None)
            self._stopped = True
            proc = self._proc
            self._proc = None
            ref = self.playback_ref
            self.playback_ref = None
        if ref is not None:
            try:
                ref.clear()
            except Exception:
                pass
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=0.5)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=0.5)
                except Exception:
                    pass
        if self._on_stop is not None:
            try:
                self._on_stop()
            except Exception:
                pass
        return was_playing

    def wait(self, timeout: float | None = None) -> int | None:
        proc = self._proc
        if proc is None:
            return 0
        try:
            return proc.wait(timeout=timeout)
        except Exception:
            return None


def play_wav_handle(
    path: Path,
    *,
    blocking: bool = False,
    target_sink: str = "",
    capture_ref: bool = True,
) -> AudioPlaybackHandle | None:
    """Play a WAV file via PipeWire/PulseAudio/ALSA and return a barge-in handle with TTS reference."""
    cmds: list[list[str]] = []
    if target_sink:
        cmds.append(["pw-play", "--target", target_sink, str(path)])
        cmds.append(["paplay", f"--device={target_sink}", str(path)])
    cmds.extend([
        ["pw-play", str(path)],
        ["paplay", str(path)],
        ["aplay", "-q", str(path)],
    ])
    for cmd in cmds:
        if shutil.which(cmd[0]):
            try:
                ref = None
                if capture_ref:
                    try:
                        from sios.voice.aec import PlaybackReference

                        ref = PlaybackReference()
                        if not ref.load_wav(path):
                            ref = None
                    except Exception:
                        ref = None
                proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                handle = AudioPlaybackHandle(proc, playback_ref=ref)
                if blocking:
                    handle.wait(timeout=60)
                return handle
            except Exception:
                continue
    return None


def play_wav(path: Path, *, blocking: bool = False) -> bool:
    """Play a WAV file via PipeWire/PulseAudio/ALSA if an audio device exists."""
    return play_wav_handle(path, blocking=blocking) is not None


def preset_label(settings: VoiceSettings) -> str:
    return settings.preset().label


class VoiceSynthesizer:
    """High-level SiOS TTS facade with comfort-budget, fallback selection, and barge-in."""

    def __init__(
        self,
        settings: VoiceSettings | None = None,
        *,
        ram_gb: float | None = None,
        comfort_mode: str = "balanced",
    ) -> None:
        self.settings = (settings or load_voice_settings()).normalized()
        if ram_gb is None:
            try:
                from sios.hardware import detect_hardware
                ram_gb = detect_hardware().ram_mb / 1024.0
            except Exception:
                ram_gb = 8.0
        self.ram_gb = ram_gb
        self.comfort_mode = comfort_mode
        self._playback_lock = threading.Lock()
        self._active_handle: AudioPlaybackHandle | None = None
        self._speak_gen: int = 0
        self._speaking_inflight: bool = False
        self._barge_in_count: int = 0
        self._aec_sink_checked: bool = False
        self._aec_sink_name: str = ""

    @property
    def is_speaking(self) -> bool:
        with self._playback_lock:
            return self._speaking_inflight or (self._active_handle is not None and self._active_handle.is_playing)

    @property
    def playback_ref(self) -> Any:
        with self._playback_lock:
            h = self._active_handle
            return getattr(h, "playback_ref", None) if h is not None and h.is_playing else None

    def _preferred_aec_sink(self) -> str:
        if not getattr(self.settings, "echo_cancel_enabled", True):
            return ""
        if not self._aec_sink_checked:
            self._aec_sink_checked = True
            try:
                from sios.voice.aec import detect_pipewire_aec
                st = detect_pipewire_aec()
                self._aec_sink_name = st.sink_node if st.active else ""
            except Exception:
                self._aec_sink_name = ""
        return self._aec_sink_name

    @property
    def barge_in_count(self) -> int:
        return self._barge_in_count

    def attach_playback(self, handle: AudioPlaybackHandle) -> None:
        """Attach an external/mock playback handle (used by live playback & tests)."""
        with self._playback_lock:
            if self._active_handle is not None and self._active_handle.is_playing:
                self._active_handle.stop()
            self._active_handle = handle

    def stop_speaking(self) -> bool:
        """Interrupt active or in-flight TTS playback immediately (barge-in)."""
        with self._playback_lock:
            self._speak_gen += 1
            was_inflight = self._speaking_inflight
            self._speaking_inflight = False
            handle = self._active_handle
            self._active_handle = None
        stopped_handle = bool(handle is not None and handle.stop())
        if stopped_handle or was_inflight:
            self._barge_in_count += 1
            return True
        return False

    def chosen_engine(self) -> str:
        return select_tts_engine(
            self.settings,
            ram_gb=self.ram_gb,
            comfort_mode=self.comfort_mode,
        )

    def synthesize_to_wav(self, text: str, output_path: Path | str) -> TTSResult:
        out = Path(output_path)
        from sios.voice import resident_tts

        cache_key = ""
        if resident_tts.resident_enabled() and len(text) <= 160:
            cache_key = "|".join(
                [
                    self.chosen_engine(),
                    self.settings.gender,
                    str(self.settings.effective_supertonic_speed()),
                    str(self.settings.effective_piper_length_scale()),
                    text,
                ]
            )
            cached = resident_tts.POOL.cache_get(cache_key)
            if cached is not None:
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_bytes(cached)
                dur, sr = _wav_duration(out)
                return TTSResult(
                    ok=True,
                    engine=self.chosen_engine(),
                    voice_label=preset_label(self.settings),
                    output_path=str(out),
                    latency_s=0.0,
                    audio_duration_s=dur,
                    sample_rate=sr,
                    message="Served from in-memory reply cache",
                )
        res = self._synthesize_uncached(text, out)
        if cache_key and res.ok and out.is_file():
            resident_tts.POOL.cache_put(cache_key, out.read_bytes())
        return res

    def _synthesize_uncached(self, text: str, output_path: Path | str) -> TTSResult:
        out = Path(output_path)
        engine = self.chosen_engine()
        preset = self.settings.preset()
        if engine == "off":
            return TTSResult(
                ok=False,
                engine="off",
                voice_label=preset.label,
                output_path=str(out),
                latency_s=0.0,
                audio_duration_s=0.0,
                sample_rate=0,
                message="Voice output is disabled or no TTS engine is installed.",
            )

        threads = comfort_threads(self.comfort_mode)
        if engine == "supertonic":
            model_dir = find_supertonic_model_dir()
            py_bin = find_supertonic_python()
            if model_dir and py_bin:
                try:
                    return _synthesize_supertonic(
                        text=text,
                        output_path=out,
                        preset=preset,
                        speed=self.settings.effective_supertonic_speed(),
                        threads=threads,
                        model_dir=model_dir,
                        python_bin=py_bin,
                    )
                except Exception as exc:
                    piper_model = find_piper_model_path(preset.piper_voice)
                    if piper_model:
                        res = _synthesize_piper(
                            text=text,
                            output_path=out,
                            preset=preset,
                            length_scale=self.settings.effective_piper_length_scale(),
                            model_path=piper_model,
                            python_bin=find_piper_python(),
                        )
                        res.message = f"Supertonic failed ({exc}); used Piper fallback"
                        return res
                    raise

        piper_model = find_piper_model_path(preset.piper_voice)
        if not piper_model:
            return TTSResult(
                ok=False,
                engine="off",
                voice_label=preset.label,
                output_path=str(out),
                latency_s=0.0,
                audio_duration_s=0.0,
                sample_rate=0,
                message=f"Piper voice model {preset.piper_voice} not found.",
            )
        return _synthesize_piper(
            text=text,
            output_path=out,
            preset=preset,
            length_scale=self.settings.effective_piper_length_scale(),
            model_path=piper_model,
            python_bin=find_piper_python(),
        )

    def _wait_playback_gate(self) -> None:
        """Hold playback until a preceding earcon finishes (set by the pipeline)."""
        gate = getattr(self, "playback_gate", None)
        if gate is not None:
            self.playback_gate = None
            try:
                gate.wait(timeout=1.0)
            except Exception:
                pass

    def speak(self, text: str, *, blocking: bool = False) -> TTSResult:
        """Speak text. Long replies are streamed: the first clause is synthesized
        and played first, and the remainder is synthesized while it plays (ADR 0058).
        Returns when the first chunk is ready (latency_s = first-chunk time)."""
        self.stop_speaking()
        with self._playback_lock:
            self._speak_gen += 1
            gen = self._speak_gen
            self._speaking_inflight = True
        try:
            from sios.accessibility.settings import caption_for_reply

            caption = caption_for_reply(text)
            if caption is not None:
                cap_root = Path(os.environ.get("SIOS_HOME") or (Path.home() / ".sios"))
                cap_root.mkdir(parents=True, exist_ok=True)
                cap_path = cap_root / "captions.txt"
                cap_path.write_text(caption + "\n", encoding="utf-8")
                os.chmod(cap_path, 0o600)
        except Exception:
            pass
        parts = split_first_clause(text) if os.environ.get("SIOS_TTS_STREAM", "1") != "0" else None
        if parts is None:
            tmp = Path(tempfile.gettempdir()) / f"sios-tts-{os.getpid()}.wav"
            try:
                res = self.synthesize_to_wav(text, tmp)
                with self._playback_lock:
                    if self._speak_gen != gen:
                        return TTSResult(
                            ok=False,
                            engine=res.engine,
                            voice_label=res.voice_label,
                            output_path=str(tmp),
                            latency_s=res.latency_s,
                            audio_duration_s=0.0,
                            sample_rate=0,
                            message="Interrupted by barge-in",
                        )
                if res.ok:
                    self._wait_playback_gate()
                    with self._playback_lock:
                        if self._speak_gen != gen:
                            return res
                    handle = play_wav_handle(tmp, blocking=False, target_sink=self._preferred_aec_sink())
                    if handle is not None:
                        self.attach_playback(handle)
                        if blocking:
                            handle.wait(timeout=60)
                return res
            finally:
                with self._playback_lock:
                    if self._speak_gen == gen:
                        self._speaking_inflight = False
        first, rest = parts
        pid = os.getpid()
        p1 = Path(tempfile.gettempdir()) / f"sios-tts-{pid}-a.wav"
        res = self.synthesize_to_wav(first, p1)
        if not res.ok:
            with self._playback_lock:
                if self._speak_gen == gen:
                    self._speaking_inflight = False
            return res
        self._wait_playback_gate()
        with self._playback_lock:
            if self._speak_gen != gen:
                return res
        handle = play_wav_handle(p1, blocking=False, target_sink=self._preferred_aec_sink())
        if handle is not None:
            self.attach_playback(handle)
        p2 = Path(tempfile.gettempdir()) / f"sios-tts-{pid}-b.wav"

        def _continue() -> None:
            try:
                res2 = self.synthesize_to_wav(rest, p2)
                if not res2.ok:
                    return
                if handle is not None:
                    handle.wait(timeout=30)
                    with self._playback_lock:
                        if self._speak_gen != gen or handle._stopped:
                            return
                    h2 = play_wav_handle(p2, blocking=False, target_sink=self._preferred_aec_sink())
                    if h2 is not None:
                        self.attach_playback(h2)
                        if blocking:
                            h2.wait(timeout=60)
                full = Path(tempfile.gettempdir()) / f"sios-tts-{pid}.wav"
                try:
                    concat_wavs(p1, p2, full)
                except Exception:
                    pass
            finally:
                with self._playback_lock:
                    if self._speak_gen == gen:
                        self._speaking_inflight = False

        if blocking:
            _continue()
        else:
            threading.Thread(target=_continue, name="sios-tts-continue", daemon=True).start()
        res.message = "Streamed first clause; remainder follows"
        return res
