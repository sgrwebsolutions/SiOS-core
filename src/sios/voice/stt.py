"""Offline local Speech-to-Text: hardware-fit selection, EN/FR/RU auto-detect, in-memory PCM.

Engines supported:
- faster-whisper (primary): tiny / base / small multilingual (or *.en when locked to English),
  CPU int8 or CUDA float16 when GPU VRAM allows, respecting comfort budget threads.
- whisper.cpp (whisper-cli / whisper-cpp binary): fallback when installed without faster-whisper.
- Vosk: ultra-light fallback for < 2 GB RAM machines.

Privacy invariant:
- transcribe_pcm() streams raw PCM directly over stdin to the local worker process
  with zero audio files written to disk and zero network calls.
"""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable

from sios.brain.fit import hardware_class_and_bucket
from sios.hardware import HardwareProfile
from sios.voice.capture import DEFAULT_SAMPLE_RATE, build_capture_command, pick_best_input_device, wav_to_pcm16_mono_16k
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
    language_probability: float = 0.0
    device: str = "cpu"
    in_memory: bool = True
    avg_logprob: float = 0.0
    compression_ratio: float = 0.0
    no_speech_prob: float = 0.0
    hallucination_rejected: bool = False
    rejection_reason: str = ""
    retry_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class WakeSpotResult:
    ok: bool
    matched: bool
    likely_wake: bool
    text: str
    trailing_text: str
    language: str
    language_probability: float
    wake_end_s: float
    avg_logprob: float = 0.0
    compression_ratio: float = 0.0
    no_speech_prob: float = 0.0
    latency_s: float = 0.0
    hallucination_rejected: bool = False
    rejection_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


_SUPPORTED_LANGS_DEFAULT: tuple[str, ...] = ("en", "fr", "ru")
_QUALITY_TOKEN_RE = re.compile(r"[a-zA-Z0-9àâçéèêëîïôûùüÿœæа-яА-ЯёЁ]+")

_REPEAT_PROMPTS: dict[str, str] = {
    "en": "Sorry, say that again?",
    "fr": "Désolé, peux-tu répéter ?",
    "ru": "Извини, повтори, пожалуйста?",
}


def repeat_prompt_for_language(language: str | None) -> str:
    """Short localized prompt when STT is empty or rejected by hallucination guards."""
    code = (language or "en").strip().lower()[:2]
    return _REPEAT_PROMPTS.get(code, _REPEAT_PROMPTS["en"])


def detect_repetition_loop(text: str) -> bool:
    """Detect Whisper hallucination repetition loops (repeated words or n-grams)."""
    tokens = [t.lower() for t in _QUALITY_TOKEN_RE.findall(text or "")]
    n = len(tokens)
    if n < 3:
        return False
    # 1. Three or more identical consecutive words ("merci merci merci")
    run = 1
    for i in range(1, n):
        if tokens[i] == tokens[i - 1]:
            run += 1
            if run >= 3:
                return True
        else:
            run = 1
    # 2. Single word dominates a multi-word utterance (>60% of >=6 tokens)
    if n >= 6:
        counts: dict[str, int] = {}
        for tok in tokens:
            counts[tok] = counts.get(tok, 0) + 1
        if max(counts.values()) / n > 0.60:
            return True
    # 3. Repeated 2/3/4-gram loops
    for k in (2, 3, 4):
        if n < k * 2:
            continue
        ng_counts: dict[tuple[str, ...], int] = {}
        for i in range(n - k + 1):
            ng = tuple(tokens[i : i + k])
            ng_counts[ng] = ng_counts.get(ng, 0) + 1
            if ng_counts[ng] >= 3:
                return True
        # Two back-to-back copies of a >=3-word phrase (e.g. "salut sios joue salut sios joue")
        if k >= 3:
            for i in range(n - 2 * k + 1):
                if tokens[i : i + k] == tokens[i + k : i + 2 * k]:
                    return True
    return False


def check_stt_quality(
    text: str,
    *,
    avg_logprob: float = 0.0,
    compression_ratio: float = 1.0,
    no_speech_prob: float = 0.0,
) -> tuple[bool, str]:
    """Return (ok, rejection_reason) applying Whisper hallucination & empty-text guards."""
    cleaned = (text or "").strip()
    if not cleaned or not _QUALITY_TOKEN_RE.search(cleaned):
        return False, "empty"
    if compression_ratio > 2.2:
        return False, "compression_ratio"
    if no_speech_prob > 0.75 or (no_speech_prob > 0.60 and avg_logprob < -0.90):
        return False, "no_speech"
    if avg_logprob < -1.25:
        return False, "low_logprob"
    if detect_repetition_loop(cleaned):
        return False, "repetition_loop"
    return True, ""


def _pcm_rms(pcm_bytes: bytes) -> float:
    """Compute normalized RMS amplitude (0.0..1.0) of 16-bit signed PCM strictly in RAM."""
    if not pcm_bytes or len(pcm_bytes) < 2:
        return 0.0
    import array

    samples = array.array("h")
    samples.frombytes(pcm_bytes[: len(pcm_bytes) - (len(pcm_bytes) % 2)])
    if not samples:
        return 0.0
    step = max(1, len(samples) // 4000)
    acc = 0.0
    cnt = 0
    for i in range(0, len(samples), step):
        v = samples[i] / 32768.0
        acc += v * v
        cnt += 1
    return (acc / cnt) ** 0.5 if cnt else 0.0


@dataclass(frozen=True)
class STTPlan:
    engine: str  # "faster-whisper" | "whisper-cpp" | "vosk" | "off"
    model: str  # "tiny" | "base" | "small" | "tiny.en" | "base.en" | vosk model id
    device: str  # "cpu" | "cuda"
    compute_type: str  # "int8" | "float16"
    threads: int
    hardware_class: str  # "weak" | "mid" | "strong"
    hardware_bucket: str
    language: str | None  # None -> auto-detect EN/FR/RU
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def stt_models_dir() -> Path:
    """Return local on-demand STT model directory (never inside the git repo)."""
    env_dir = os.environ.get("SIOS_MODELS_DIR")
    if env_dir:
        return Path(env_dir).expanduser() / "stt"
    for cand in (
        Path("/opt/sios/models/stt"),
        Path.home() / ".sios" / "models" / "stt",
        Path("/workspace/sios-models/stt"),
    ):
        if cand.is_dir():
            return cand
    return Path.home() / ".sios" / "models" / "stt"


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


def find_whisper_cpp_bin() -> str | None:
    for cand in ("whisper-cli", "whisper-cpp", "whisper"):
        p = shutil.which(cand)
        if p:
            return p
    return None


def available_stt_engines() -> set[str]:
    found: set[str] = set()
    if find_asr_python() is not None:
        found.add("faster-whisper")
    if find_whisper_cpp_bin() is not None:
        found.add("whisper-cpp")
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
    """Select (engine, model_size) respecting settings, RAM, and comfort budget.

    Kept backward-compatible with Stage 5 callers; for full multilingual + GPU +
    HardwareProfile fit selection, use select_stt_plan().
    """
    norm = settings.normalized()
    if not norm.enabled or norm.stt_engine == "off":
        return ("off", "")

    avail = available if available is not None else available_stt_engines()
    model_size = "tiny.en" if (ram_gb < 6.0 or comfort_mode == "quiet") else "base.en"

    if norm.stt_engine == "faster-whisper":
        return ("faster-whisper", model_size) if "faster-whisper" in avail else ("off", "")
    if norm.stt_engine == "whisper-cpp":
        return ("whisper-cpp", "tiny" if ram_gb < 6.0 else "base") if "whisper-cpp" in avail else ("off", "")
    if norm.stt_engine == "vosk":
        return ("vosk", "vosk-model-small-en-us-0.15") if "vosk" in avail else ("off", "")

    # Auto: ultra-weak (< 2 GB) prefers Vosk when available, otherwise faster-whisper tiny.en/base.en
    if ram_gb < 2.0 and "vosk" in avail:
        return ("vosk", "vosk-model-small-en-us-0.15")
    if "faster-whisper" in avail:
        return ("faster-whisper", model_size)
    if "whisper-cpp" in avail:
        return ("whisper-cpp", "tiny" if ram_gb < 6.0 else "base")
    if "vosk" in avail:
        return ("vosk", "vosk-model-small-en-us-0.15")
    return ("off", "")


def _models_in(root: Path) -> set[str]:
    """Return faster-whisper model names whose model.bin exists under root."""
    found: set[str] = set()
    if not root.is_dir():
        return found
    for entry in root.iterdir():
        name = entry.name
        model = ""
        if name.startswith("models--Systran--faster-whisper-"):
            model = name.split("models--Systran--faster-whisper-", 1)[1]
        elif name.startswith("faster-whisper-"):
            model = name.split("faster-whisper-", 1)[1]
        if model and any(entry.glob("snapshots/*/model.bin")) or (model and (entry / "model.bin").is_file()):
            found.add(model)
    return found


def _cached_faster_whisper_models() -> set[str]:
    """Return faster-whisper model names already present in local caches (no network needed)."""
    found: set[str] = set()
    roots = [
        Path.home() / ".cache" / "huggingface" / "hub",
        stt_models_dir(),
    ]
    try:
        from sios.voice.stt_addon import stt_addon_model_root

        addon_root = stt_addon_model_root()
        if addon_root is not None:
            roots.append(addon_root)
    except Exception:
        pass
    for root in roots:
        if not root.is_dir():
            continue
        for entry in root.iterdir():
            name = entry.name
            if name.startswith("models--Systran--faster-whisper-"):
                found.add(name.split("models--Systran--faster-whisper-", 1)[1])
            elif name.startswith("faster-whisper-"):
                found.add(name.split("faster-whisper-", 1)[1])
    return found


def select_stt_plan(
    settings: VoiceSettings,
    *,
    hw: HardwareProfile | None = None,
    ram_gb: float | None = None,
    comfort_mode: str = "balanced",
    available: set[str] | None = None,
    prefer_cached: bool = True,
) -> STTPlan:
    """Hardware-fit STT plan using SiOS brain/fit logic, GPU awareness, and comfort budget."""
    norm = settings.normalized()
    if hw is not None:
        hw_class, hw_bucket = hardware_class_and_bucket(hw)
        total_ram = hw.ram_mb / 1024.0
        cpu_cores = max(1, hw.cpu_cores)
        vram_gb = max(((g.memory_mb or 0) / 1024.0 for g in hw.gpus), default=0.0)
        has_nvidia = any(
            "nvidia" in (g.vendor or "").lower() or "nvidia" in (g.name or "").lower()
            for g in hw.gpus
        )
    else:
        total_ram = float(ram_gb if ram_gb is not None else 8.0)
        cpu_cores = os.cpu_count() or 4
        vram_gb = 0.0
        has_nvidia = False
        hw_class = "strong" if total_ram >= 16.0 else ("mid" if total_ram >= 8.0 else "weak")
        hw_bucket = f"cpu_ram_{int(round(total_ram))}gb"

    threads = comfort_threads(comfort_mode, cpu_cores=cpu_cores)
    lang_param: str | None = None if norm.stt_language == "auto" else norm.stt_language

    if not norm.enabled or norm.stt_engine == "off":
        return STTPlan(
            engine="off",
            model="",
            device="cpu",
            compute_type="int8",
            threads=threads,
            hardware_class=hw_class,
            hardware_bucket=hw_bucket,
            language=lang_param,
            reason="Voice or STT disabled in settings",
        )

    avail = available if available is not None else available_stt_engines()
    use_gpu = has_nvidia and vram_gb >= 2.0 and comfort_mode != "quiet"
    device = "cuda" if use_gpu else "cpu"
    compute_type = "float16" if use_gpu else "int8"

    # Choose engine
    engine = "off"
    if norm.stt_engine != "auto":
        engine = norm.stt_engine if norm.stt_engine in avail else "off"
    else:
        if total_ram < 2.0 and "vosk" in avail:
            engine = "vosk"
        elif "faster-whisper" in avail:
            engine = "faster-whisper"
        elif "whisper-cpp" in avail:
            engine = "whisper-cpp"
        elif "vosk" in avail:
            engine = "vosk"

    if engine == "off":
        return STTPlan(
            engine="off",
            model="",
            device="cpu",
            compute_type="int8",
            threads=threads,
            hardware_class=hw_class,
            hardware_bucket=hw_bucket,
            language=lang_param,
            reason="No local STT runtime available",
        )

    if engine == "vosk":
        vosk_model = (
            "vosk-model-small-ru-0.22"
            if lang_param == "ru"
            else ("vosk-model-small-fr-0.22" if lang_param == "fr" else "vosk-model-small-en-us-0.15")
        )
        return STTPlan(
            engine="vosk",
            model=vosk_model,
            device="cpu",
            compute_type="int8",
            threads=threads,
            hardware_class=hw_class,
            hardware_bucket=hw_bucket,
            language=lang_param,
            reason=f"Ultra-light Vosk selected for {total_ram:.1f} GB RAM ({hw_class})",
        )

    # Multilingual model tiering (tiny / base / small) for EN/FR/RU auto-detect
    if total_ram < 4.0 or comfort_mode == "quiet":
        model = "tiny"
    elif hw_class == "strong" or (hw_class == "mid" and (comfort_mode == "turbo" or use_gpu)):
        model = "small"
    elif hw_class == "mid":
        model = "base"
    else:
        model = "tiny"

    # If prefer_cached and the chosen model isn't cached locally while a compatible multilingual one is,
    # prefer the cached one so offline runs never stall waiting on a download.
    if prefer_cached and engine == "faster-whisper":
        cached = _cached_faster_whisper_models()
        if cached and model not in cached:
            for fallback in ("small", "base", "tiny") if total_ram >= 6.0 else ("tiny", "base", "small"):
                if fallback in cached:
                    model = fallback
                    break

    return STTPlan(
        engine=engine,
        model=model,
        device=device,
        compute_type=compute_type,
        threads=threads,
        hardware_class=hw_class,
        hardware_bucket=hw_bucket,
        language=lang_param,
        reason=f"{engine} {model} on {device}/{compute_type} ({threads} threads, {hw_class}, {comfort_mode})",
    )


_INITIAL_PROMPT_BY_LANG: dict[str, str] = {
    "en": "Hey SiOS",
    "fr": "Salut SiOS",
    "ru": "Привет СиОС",
}


def initial_prompt_for_language(language: str | None) -> str | None:
    """Return a single-language wake prompt so Whisper never code-switches across EN/FR/RU."""
    if not language:
        return None
    return _INITIAL_PROMPT_BY_LANG.get(language.strip().lower()[:2])


def _infer_language_fallback(text: str, detected: str) -> str:
    if detected in ("en", "fr", "ru"):
        return detected
    if re.search(r"[а-яА-ЯёЁ]", text):
        return "ru"
    if re.search(r"\b(je|joue|musique|chanson|ouvre|imprime|bonjour|salut|oui|non)\b", text, re.I):
        return "fr"
    return "en"


_WORKER_SCRIPT = r"""
import base64, json, os, sys
import numpy as np
from faster_whisper import WhisperModel

init_cfg = json.loads(sys.argv[1])
model_kwargs = {
    "device": init_cfg["device"],
    "compute_type": init_cfg["compute_type"],
    "cpu_threads": init_cfg["threads"],
}
if init_cfg.get("download_root"):
    os.makedirs(init_cfg["download_root"], exist_ok=True)
    model_kwargs["download_root"] = init_cfg["download_root"]
if init_cfg.get("local_files_only"):
    model_kwargs["local_files_only"] = True

try:
    model = WhisperModel(init_cfg["model"], **model_kwargs)
except Exception:
    model_kwargs.pop("download_root", None)
    model = WhisperModel(init_cfg["model"], **model_kwargs)

sys.stdout.write(json.dumps({"ready": True}) + "\n")
sys.stdout.flush()


def _detect_lang_voted(mdl, audio_arr, supported, preferred=""):
    if audio_arr.size == 0:
        return (preferred if preferred in supported else supported[0]), 0.0
    dl, dp, all_probs = mdl.detect_language(audio_arr)
    dp_f = float(dp or 0.0)
    if dl in supported and dp_f >= 0.85:
        return dl, dp_f
    windows = [(audio_arr, 1.0, dl, dp_f, all_probs)]
    n = int(audio_arr.size)
    if n > int(1.25 * 16000):
        start = min(int(n * 0.35), 16000)
        if n - start >= int(0.50 * 16000):
            t_dl, t_dp, t_probs = mdl.detect_language(audio_arr[start:])
            windows.append((audio_arr[start:], 1.25, t_dl, float(t_dp or 0.0), t_probs))
    if n > int(2.8 * 16000):
        m_start = int(n * 0.20)
        m_end = int(n * 0.80)
        if m_end - m_start >= int(0.60 * 16000):
            m_dl, m_dp, m_probs = mdl.detect_language(audio_arr[m_start:m_end])
            windows.append((audio_arr[m_start:m_end], 1.0, m_dl, float(m_dp or 0.0), m_probs))
    scores = {l: 0.0 for l in supported}
    wsum = 0.0
    for _win, w, w_dl, w_dp, w_probs in windows:
        pmap = {l: float(p) for l, p in (w_probs or [])}
        if w_dl in supported and w_dl not in pmap:
            pmap[w_dl] = w_dp
        for l in supported:
            scores[l] += w * pmap.get(l, 0.0)
        wsum += w
    if wsum <= 0.0:
        return (preferred if preferred in supported else supported[0]), 0.0
    avg = {l: scores[l] / wsum for l in supported}
    if preferred in avg:
        avg_tie = dict(avg)
        avg_tie[preferred] = avg_tie[preferred] + 0.03
        best_l = max(supported, key=lambda l: avg_tie[l])
    else:
        best_l = max(supported, key=lambda l: avg[l])
    return best_l, avg[best_l]


def _prep_audio(audio, sr=16000):
    if audio.size < 400:
        return audio
    x = audio - float(np.mean(audio))
    n = int(x.size)
    spec = np.fft.rfft(x)
    freqs = np.fft.rfftfreq(n, 1.0 / sr)
    hp = np.clip((freqs - 50.0) / 70.0, 0.0, 1.0)
    x_hp = np.fft.irfft(spec * hp, n).astype(np.float32)
    frame = 800
    n_frames = n // frame
    if n_frames >= 4:
        frames = x_hp[: n_frames * frame].reshape(n_frames, frame)
        rms_f = np.sqrt(np.mean(frames * frames, axis=1) + 1e-12)
        noise_est = float(np.percentile(rms_f, 15))
        sig_est = float(np.percentile(rms_f, 85))
        snr_est = sig_est / (noise_est + 1e-9)
        if snr_est < 10.0 and noise_est > 0.006:
            win_len = 512
            hop = 160
            win = np.hanning(win_len).astype(np.float32)
            pad_len = ((n - win_len) // hop + 2) * hop + win_len - n
            xp = np.pad(x_hp, (0, max(0, pad_len)))
            num_f = (xp.size - win_len) // hop + 1
            idx = np.arange(win_len)[None, :] + np.arange(num_f)[:, None] * hop
            segs = xp[idx] * win[None, :]
            S = np.fft.rfft(segs, axis=1)
            power = np.abs(S) ** 2
            noise_p = np.percentile(power, 15, axis=0, keepdims=True)
            gain = np.maximum(0.25, 1.0 - 0.80 * (noise_p / (power + 1e-10)))
            segs_clean = np.fft.irfft(S * gain, n=win_len, axis=1).astype(np.float32) * win[None, :]
            out = np.zeros(xp.size, dtype=np.float32)
            wsum = np.zeros(xp.size, dtype=np.float32)
            w2 = win * win
            for i in range(num_f):
                st = i * hop
                out[st:st + win_len] += segs_clean[i]
                wsum[st:st + win_len] += w2
            x_hp = (out[:n] / np.maximum(wsum[:n], 1e-6)).astype(np.float32)
    peak = float(np.max(np.abs(x_hp))) if x_hp.size else 0.0
    if 0.01 < peak < 0.65:
        x_hp = x_hp * min(0.85 / peak, 3.0)
    return x_hp


def _seg_metrics(segs_list):
    if not segs_list:
        return 0.0, 0.0, 0.0
    avg_lp = min(float(getattr(s, "avg_logprob", 0.0) or 0.0) for s in segs_list)
    max_cr = max(float(getattr(s, "compression_ratio", 0.0) or 0.0) for s in segs_list)
    mean_nsp = sum(float(getattr(s, "no_speech_prob", 0.0) or 0.0) for s in segs_list) / len(segs_list)
    return round(avg_lp, 4), round(max_cr, 4), round(mean_nsp, 4)


for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    req = json.loads(line)
    cmd = req.get("cmd", "transcribe")
    if cmd == "quit":
        break
    pcm = base64.b64decode(req["pcm_b64"])
    audio = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
    supported = tuple(req.get("configured_languages") or ("en", "fr", "ru"))
    preferred = str(req.get("preferred_language") or "")
    rms = float(np.sqrt(np.mean(audio * audio))) if audio.size > 0 else 0.0

    if cmd == "detect_language":
        lid_model = model
        if init_cfg.get("lid_model"):
            if "lid" not in globals():
                try:
                    globals()["lid"] = WhisperModel(
                        init_cfg["lid_model"],
                        device="cpu",
                        compute_type="int8",
                        cpu_threads=init_cfg["threads"],
                        download_root=init_cfg.get("lid_root") or None,
                        local_files_only=True,
                    )
                except Exception:
                    globals()["lid"] = model
            lid_model = globals()["lid"]
        lang_d, prob_d = _detect_lang_voted(lid_model, audio, supported, preferred)
        sys.stdout.write(json.dumps({"ok": True, "language": lang_d, "language_probability": round(float(prob_d), 4)}) + "\n")
        sys.stdout.flush()
        continue

    if cmd == "spot_wake":
        max_wake_s = float(req.get("max_wake_s", 1.8) or 1.8)
        max_samples = int(max(0.6, max_wake_s) * 16000)
        win = audio[:max_samples] if audio.size > max_samples else audio
        # Pad with 0.3s trailing silence so words at the window edge are never hard-clipped
        win_padded = np.concatenate([win, np.zeros(int(0.30 * 16000), dtype=np.float32)]) if win.size > 0 else win
        lang = req.get("language") or None
        lid_prob = None
        if lang is None and audio.size > 0:
            try:
                lang, lid_prob = _detect_lang_voted(model, audio, supported, preferred)
            except Exception:
                pass
        hw_map = req.get("hotwords_by_lang") or {}
        eff_hw = (hw_map.get(lang) if (lang and isinstance(hw_map, dict)) else None) or req.get("hotwords") or None
        segs_iter, info = model.transcribe(
            win_padded,
            language=lang,
            beam_size=int(req.get("beam_size", 2)),
            temperature=0.0,
            vad_filter=False,
            condition_on_previous_text=False,
            repetition_penalty=1.1,
            no_repeat_ngram_size=3,
            compression_ratio_threshold=2.2,
            log_prob_threshold=None,
            no_speech_threshold=float(req.get("no_speech_threshold", 0.75)),
            hotwords=eff_hw,
            word_timestamps=True,
            max_new_tokens=int(req.get("max_new_tokens", 24)),
        )
        segs_list = list(segs_iter)
        text = " ".join(s.text.strip() for s in segs_list).strip()
        avg_lp, max_cr, mean_nsp = _seg_metrics(segs_list)
        words_out = []
        for s in segs_list:
            for w in (getattr(s, "words", None) or []):
                words_out.append({
                    "word": str(getattr(w, "word", "")).strip(),
                    "start": round(float(getattr(w, "start", 0.0) or 0.0), 3),
                    "end": round(float(getattr(w, "end", 0.0) or 0.0), 3),
                    "prob": round(float(getattr(w, "probability", 0.0) or 0.0), 3),
                })
        det_lang = getattr(info, "language", "") or (lang or "en")
        det_prob = lid_prob if lid_prob is not None else float(getattr(info, "language_probability", 0.0) or 0.0)
        sys.stdout.write(json.dumps({
            "ok": True,
            "text": text,
            "language": det_lang,
            "language_probability": round(float(det_prob), 4),
            "words": words_out,
            "avg_logprob": avg_lp,
            "compression_ratio": max_cr,
            "no_speech_prob": mean_nsp,
            "rms": round(rms, 5),
        }) + "\n")
        sys.stdout.flush()
        continue

    if audio.size > 0 and rms > 0.003 and bool(req.get("denoise", False)):
        audio = _prep_audio(audio)
    lang = req.get("language") or None
    lid_prob = None
    if lang is None and audio.size > 0:
        try:
            lang, lid_prob = _detect_lang_voted(model, audio, supported, preferred)
        except Exception:
            pass
    hw_map = req.get("hotwords_by_lang") or {}
    eff_hw = (hw_map.get(lang) if (lang and isinstance(hw_map, dict)) else None) or req.get("hotwords") or None
    short_clip = audio.size <= int(20.0 * 16000)
    segs_iter, info = model.transcribe(
        audio,
        language=lang,
        beam_size=int(req.get("beam_size", 3)),
        temperature=0.0,
        vad_filter=bool(req.get("vad_filter", False)),
        without_timestamps=bool(req.get("without_timestamps", short_clip)),
        condition_on_previous_text=False,
        repetition_penalty=1.1,
        no_repeat_ngram_size=3,
        compression_ratio_threshold=2.2,
        log_prob_threshold=None,
        no_speech_threshold=float(req.get("no_speech_threshold", 0.75)),
        initial_prompt=req.get("initial_prompt") or None,
        hotwords=eff_hw,
    )
    segs_list = list(segs_iter)
    text = " ".join(s.text.strip() for s in segs_list).strip()
    avg_lp, max_cr, mean_nsp = _seg_metrics(segs_list)
    candidates = []
    if text:
        candidates.append({
            "text": text,
            "avg_logprob": avg_lp,
            "compression_ratio": max_cr,
            "no_speech_prob": mean_nsp,
        })
    if not text and audio.size > 0 and rms > 0.005 and not bool(req.get("vad_filter", False)):
        # Non-silent audio decoded to nothing: retry once with VAD trimming (deterministic).
        segs2_iter, info2 = model.transcribe(
            audio,
            language=lang,
            beam_size=int(req.get("beam_size", 3)),
            temperature=0.0,
            vad_filter=True,
            without_timestamps=False,
            condition_on_previous_text=False,
            no_speech_threshold=float(req.get("no_speech_threshold", 0.75)),
            initial_prompt=None,
            hotwords=eff_hw,
        )
        segs2_list = list(segs2_iter)
        text2 = " ".join(s.text.strip() for s in segs2_list).strip()
        if text2:
            segs_list, text, info = segs2_list, text2, info2
            avg_lp, max_cr, mean_nsp = _seg_metrics(segs_list)
            candidates.append({
                "text": text,
                "avg_logprob": avg_lp,
                "compression_ratio": max_cr,
                "no_speech_prob": mean_nsp,
            })
    elif bool(req.get("collect_candidates", True)) and audio.size > 0 and rms > 0.005 and (
        avg_lp < -0.72 or len(text.split()) <= 1
    ):
        # Low-confidence or single-word decode: gather a second hypothesis without hotwords for rescoring.
        segs_alt_iter, _ = model.transcribe(
            audio,
            language=lang,
            beam_size=max(4, int(req.get("beam_size", 3))),
            temperature=0.0,
            vad_filter=False,
            without_timestamps=False,
            condition_on_previous_text=False,
            repetition_penalty=1.1,
            no_repeat_ngram_size=3,
            compression_ratio_threshold=2.2,
            log_prob_threshold=None,
            no_speech_threshold=min(0.85, float(req.get("no_speech_threshold", 0.75)) + 0.05),
            initial_prompt=None,
            hotwords=None if eff_hw else eff_hw,
        )
        segs_alt = list(segs_alt_iter)
        text_alt = " ".join(s.text.strip() for s in segs_alt).strip()
        if text_alt and text_alt != text:
            lp_a, cr_a, nsp_a = _seg_metrics(segs_alt)
            candidates.append({
                "text": text_alt,
                "avg_logprob": lp_a,
                "compression_ratio": cr_a,
                "no_speech_prob": nsp_a,
            })
    det_lang = getattr(info, "language", "") or (lang or "en")
    det_prob = lid_prob if lid_prob is not None else float(getattr(info, "language_probability", 0.0) or 0.0)
    sys.stdout.write(json.dumps({
        "ok": True,
        "text": text,
        "language": det_lang,
        "language_probability": round(float(det_prob), 4),
        "avg_logprob": avg_lp,
        "compression_ratio": max_cr,
        "no_speech_prob": mean_nsp,
        "rms": round(rms, 5),
        "candidates": candidates,
    }) + "\n")
    sys.stdout.flush()
"""


class STTWorker:
    """Warm persistent local faster-whisper worker reading raw PCM over stdin (zero disk files)."""

    def __init__(self, plan: STTPlan, *, local_files_only: bool = False) -> None:
        self.plan = plan
        self.local_files_only = local_files_only
        self._proc: subprocess.Popen[str] | None = None
        self._lock = threading.Lock()

    def _ensure_started(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            return
        py_bin = find_asr_python()
        if not py_bin:
            raise RuntimeError("faster-whisper Python runtime not found")
        hf_cache = _models_in(Path.home() / ".cache" / "huggingface" / "hub")
        local_cache = _models_in(stt_models_dir())
        addon_root: Path | None = None
        if self.plan.model == "small" and self.plan.model not in hf_cache and self.plan.model not in local_cache:
            try:
                from sios.voice.stt_addon import stt_addon_model_root

                addon_root = stt_addon_model_root()
            except Exception:
                addon_root = None
        # Models downloaded into the SiOS model dir or stt-small add-on are not in the HF cache.
        use_hf_cache = self.plan.model in hf_cache
        in_local = (not use_hf_cache) and (self.plan.model in local_cache or addon_root is not None)
        eff_download_root = "" if use_hf_cache else str(addon_root or stt_models_dir())
        eff_compute = self.plan.compute_type
        eff_threads = self.plan.threads
        if self.plan.device == "cpu" and eff_compute == "int8":
            if self.plan.hardware_class == "strong" and self.plan.model == "small":
                eff_compute = "float32"
            else:
                eff_threads = max(1, min(2, eff_threads))
        init_payload = json.dumps(
            {
                "model": self.plan.model,
                "device": self.plan.device,
                "compute_type": eff_compute,
                "threads": eff_threads,
                "download_root": eff_download_root,
                "local_files_only": self.local_files_only or use_hf_cache or in_local,
                "lid_model": "tiny" if (self.plan.model != "tiny" and "tiny" in (hf_cache | local_cache)) else "",
                "lid_root": "" if "tiny" in hf_cache else str(stt_models_dir()),
            }
        )
        env = dict(os.environ)
        env["OMP_NUM_THREADS"] = str(eff_threads)
        env["OPENBLAS_NUM_THREADS"] = str(eff_threads)
        env["MKL_NUM_THREADS"] = str(eff_threads)
        env["CT2_NUM_THREADS"] = str(eff_threads)
        if use_hf_cache or self.local_files_only:
            env["HF_HUB_OFFLINE"] = "1"
        self._proc = subprocess.Popen(
            [py_bin, "-c", _WORKER_SCRIPT, init_payload],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        assert self._proc.stdout is not None
        ready_line = self._proc.stdout.readline()
        if not ready_line:
            err = self._proc.stderr.read() if self._proc.stderr else ""
            self.close()
            raise RuntimeError(f"STT worker failed to start: {err.strip()}")

    def _transcribe_once(
        self,
        pcm_bytes: bytes,
        *,
        language: str | None,
        beam_size: int,
        vad_filter: bool,
        initial_prompt: str | None,
        hotwords: str | None,
        hotwords_by_lang: dict[str, str] | None,
        configured_languages: tuple[str, ...],
        preferred_language: str,
        no_speech_threshold: float = 0.75,
        denoise: bool = False,
        collect_candidates: bool = True,
    ) -> dict[str, Any]:
        req: dict[str, Any] = {
            "cmd": "transcribe",
            "denoise": denoise,
            "collect_candidates": collect_candidates,
            "pcm_b64": base64.b64encode(pcm_bytes).decode("ascii"),
            "language": language,
            "beam_size": beam_size,
            "vad_filter": vad_filter,
            "initial_prompt": initial_prompt,
            "hotwords": hotwords,
            "hotwords_by_lang": hotwords_by_lang or {},
            "no_speech_threshold": no_speech_threshold,
            "configured_languages": list(configured_languages),
            "preferred_language": preferred_language,
        }
        return self._request(req)

    def transcribe_pcm(
        self,
        pcm_bytes: bytes,
        *,
        language: str | None = None,
        hotwords: str | None = None,
        initial_prompt: str | None = None,
        use_wake_hotwords: bool = True,
        allow_retry: bool = True,
        configured_languages: tuple[str, ...] = _SUPPORTED_LANGS_DEFAULT,
        preferred_language: str = "",
        wake_phrase: str = "hey sios",
    ) -> STTResult:
        t0 = time.perf_counter()
        if not pcm_bytes:
            return STTResult(
                ok=False,
                engine=self.plan.engine,
                model=self.plan.model,
                text="",
                language=language or "en",
                latency_s=0.0,
                message="Empty audio buffer",
                device=self.plan.device,
                in_memory=True,
            )
        from sios.voice.asr_enhance import rescore_stt_hypotheses
        from sios.voice.wake import wake_hotwords_for_phrase

        eff_lang = language if language is not None else self.plan.language
        eff_hotwords = hotwords
        hw_by_lang: dict[str, str] = {}
        if eff_hotwords is None and use_wake_hotwords:
            hw_langs = (eff_lang,) if eff_lang else configured_languages
            hw_by_lang = {lg: wake_hotwords_for_phrase(wake_phrase, languages=(lg,)) for lg in hw_langs}
            if eff_lang:
                eff_hotwords = hw_by_lang.get(eff_lang)

        with self._lock:
            try:
                data = self._transcribe_once(
                    pcm_bytes,
                    language=eff_lang,
                    beam_size=3,
                    vad_filter=False,
                    initial_prompt=initial_prompt,
                    hotwords=eff_hotwords,
                    hotwords_by_lang=hw_by_lang,
                    configured_languages=configured_languages,
                    preferred_language=preferred_language,
                    no_speech_threshold=0.75,
                )
                raw_cands = data.get("candidates")
                det_lang = _infer_language_fallback(str(data.get("text", "")).strip(), str(data.get("language", "")))
                if isinstance(raw_cands, list) and len(raw_cands) > 1:
                    best_c = rescore_stt_hypotheses(raw_cands, language=det_lang)
                    text = str(best_c.get("text", "")).strip()
                    avg_lp = float(best_c.get("avg_logprob", 0.0) or 0.0)
                    max_cr = float(best_c.get("compression_ratio", 0.0) or 0.0)
                    mean_nsp = float(best_c.get("no_speech_prob", 0.0) or 0.0)
                else:
                    text = str(data.get("text", "")).strip()
                    avg_lp = float(data.get("avg_logprob", 0.0) or 0.0)
                    max_cr = float(data.get("compression_ratio", 0.0) or 0.0)
                    mean_nsp = float(data.get("no_speech_prob", 0.0) or 0.0)
                rms = float(data.get("rms", 0.0) or 0.0)
                det_lang = _infer_language_fallback(text, det_lang)
                det_prob = float(data.get("language_probability", 0.0) or 0.0)
                q_ok, q_reason = check_stt_quality(
                    text,
                    avg_logprob=avg_lp,
                    compression_ratio=max_cr,
                    no_speech_prob=mean_nsp,
                )
                retries = 0
                # At most ONE targeted retry when hallucination-guarded or empty on energetic speech
                if not q_ok and allow_retry and rms > 0.005:
                    retries = 1
                    retry_lang = eff_lang or (det_lang if det_prob >= 0.4 else None)
                    data2 = self._transcribe_once(
                        pcm_bytes,
                        language=retry_lang,
                        beam_size=5,
                        vad_filter=False,
                        initial_prompt=None,
                        hotwords=eff_hotwords if q_reason == "empty" else None,
                        hotwords_by_lang=hw_by_lang if q_reason == "empty" else None,
                        configured_languages=configured_languages,
                        preferred_language=preferred_language,
                        no_speech_threshold=0.85,
                    )
                    text2 = str(data2.get("text", "")).strip()
                    lp2 = float(data2.get("avg_logprob", 0.0) or 0.0)
                    cr2 = float(data2.get("compression_ratio", 0.0) or 0.0)
                    nsp2 = float(data2.get("no_speech_prob", 0.0) or 0.0)
                    q2_ok, q2_reason = check_stt_quality(
                        text2,
                        avg_logprob=lp2,
                        compression_ratio=cr2,
                        no_speech_prob=nsp2,
                    )
                    if q2_ok:
                        text, avg_lp, max_cr, mean_nsp = text2, lp2, cr2, nsp2
                        det_lang = _infer_language_fallback(text, str(data2.get("language", det_lang)))
                        det_prob = float(data2.get("language_probability", det_prob) or det_prob)
                        q_ok, q_reason = True, ""
                    else:
                        q_reason = q2_reason or q_reason

                if not q_ok:
                    return STTResult(
                        ok=False,
                        engine=self.plan.engine,
                        model=self.plan.model,
                        text="",
                        language=det_lang,
                        language_probability=det_prob,
                        latency_s=round(time.perf_counter() - t0, 3),
                        message=f"Rejected by STT quality guard: {q_reason}",
                        device=self.plan.device,
                        in_memory=True,
                        avg_logprob=avg_lp,
                        compression_ratio=max_cr,
                        no_speech_prob=mean_nsp,
                        hallucination_rejected=True,
                        rejection_reason=q_reason,
                        retry_count=retries,
                    )

                return STTResult(
                    ok=True,
                    engine=self.plan.engine,
                    model=self.plan.model,
                    text=text,
                    language=det_lang,
                    language_probability=det_prob,
                    latency_s=round(time.perf_counter() - t0, 3),
                    message="Transcribed offline in memory with faster-whisper",
                    device=self.plan.device,
                    in_memory=True,
                    avg_logprob=avg_lp,
                    compression_ratio=max_cr,
                    no_speech_prob=mean_nsp,
                    hallucination_rejected=False,
                    rejection_reason="",
                    retry_count=retries,
                )
            except Exception as exc:
                self.close()
                return STTResult(
                    ok=False,
                    engine=self.plan.engine,
                    model=self.plan.model,
                    text="",
                    language=language or "en",
                    latency_s=round(time.perf_counter() - t0, 3),
                    message=str(exc),
                    device=self.plan.device,
                    in_memory=True,
                )

    def spot_wake_pcm(
        self,
        pcm_bytes: bytes,
        *,
        wake_phrase: str = "hey sios",
        languages: tuple[str, ...] = _SUPPORTED_LANGS_DEFAULT,
        preferred_language: str = "",
        max_wake_s: float = 1.8,
        language: str | None = None,
    ) -> WakeSpotResult:
        """Dedicated wake-window check with scoped hotwords & word timestamps."""
        t0 = time.perf_counter()
        if not pcm_bytes:
            return WakeSpotResult(
                ok=False,
                matched=False,
                likely_wake=False,
                text="",
                trailing_text="",
                language=language or "en",
                language_probability=0.0,
                wake_end_s=0.0,
                latency_s=0.0,
            )
        from sios.voice.wake import (
            estimate_wake_end_s,
            has_partial_wake_signal,
            match_wake_phrase,
            wake_hotwords_for_phrase,
        )

        eff_lang = language if language is not None else self.plan.language
        hw_langs = (eff_lang,) if eff_lang else languages
        hw_by_lang = {lg: wake_hotwords_for_phrase(wake_phrase, languages=(lg,)) for lg in hw_langs}
        hw = hw_by_lang.get(eff_lang) if eff_lang else None
        with self._lock:
            try:
                data = self._request(
                    {
                        "cmd": "spot_wake",
                        "pcm_b64": base64.b64encode(pcm_bytes).decode("ascii"),
                        "language": eff_lang,
                        "hotwords": hw,
                        "hotwords_by_lang": hw_by_lang,
                        "max_wake_s": max_wake_s,
                        "beam_size": 2,
                        "max_new_tokens": 24,
                        "configured_languages": list(languages),
                        "preferred_language": preferred_language,
                    }
                )
            except Exception:
                self.close()
                return WakeSpotResult(
                    ok=False,
                    matched=False,
                    likely_wake=False,
                    text="",
                    trailing_text="",
                    language=eff_lang or "en",
                    language_probability=0.0,
                    wake_end_s=0.0,
                    latency_s=round(time.perf_counter() - t0, 3),
                )

        text = str(data.get("text", "")).strip()
        avg_lp = float(data.get("avg_logprob", 0.0) or 0.0)
        max_cr = float(data.get("compression_ratio", 0.0) or 0.0)
        mean_nsp = float(data.get("no_speech_prob", 0.0) or 0.0)
        rms = float(data.get("rms", 0.0) or 0.0)
        det_lang = _infer_language_fallback(text, str(data.get("language", "")))
        det_prob = float(data.get("language_probability", 0.0) or 0.0)
        words = list(data.get("words") or [])
        q_ok, q_reason = check_stt_quality(
            text,
            avg_logprob=avg_lp,
            compression_ratio=max_cr,
            no_speech_prob=mean_nsp,
        )
        matched, trailing = (False, "")
        wake_end_s = 0.0
        if q_ok:
            matched, trailing = match_wake_phrase(text, custom_phrase=wake_phrase)
            if matched:
                wake_end_s = estimate_wake_end_s(words, custom_phrase=wake_phrase)
        likely = matched or (q_ok and has_partial_wake_signal(text, custom_phrase=wake_phrase)) or (not q_ok and rms > 0.015 and q_reason == "empty")
        return WakeSpotResult(
            ok=q_ok,
            matched=matched,
            likely_wake=likely,
            text=text if q_ok else "",
            trailing_text=trailing if q_ok else "",
            language=det_lang,
            language_probability=det_prob,
            wake_end_s=wake_end_s,
            avg_logprob=avg_lp,
            compression_ratio=max_cr,
            no_speech_prob=mean_nsp,
            latency_s=round(time.perf_counter() - t0, 3),
            hallucination_rejected=not q_ok,
            rejection_reason=q_reason,
        )

    def transcribe_command_pcm(
        self,
        pcm_bytes: bytes,
        *,
        language: str,
        wake_end_s: float = 0.0,
        wake_phrase: str = "hey sios",
        fallback_text: str = "",
        configured_languages: tuple[str, ...] = _SUPPORTED_LANGS_DEFAULT,
    ) -> STTResult:
        """Decode the command portion after the wake phrase with locked language and no wake hotwords."""
        from sios.voice.wake import match_wake_phrase

        t0 = time.perf_counter()
        total_s = len(pcm_bytes) / 32000.0
        # Slice after wake_end_s (with a small 80ms pre-pad so the first command consonant is kept)
        if wake_end_s > 0.25 and (total_s - wake_end_s) >= 0.30:
            start_s = max(0.0, wake_end_s - 0.08)
            start_byte = int(start_s * 16000) * 2
            cmd_pcm = pcm_bytes[start_byte:]
            if _pcm_rms(cmd_pcm) > 0.005:
                # Re-verify language on the pure post-wake command slice when not user-locked
                cmd_lang = language
                if not self.plan.language and len(cmd_pcm) >= int(0.55 * 32000):
                    d_lang, d_prob = self.detect_language_pcm(
                        cmd_pcm,
                        configured_languages=configured_languages,
                        preferred_language=language,
                    )
                    if d_lang in configured_languages and d_prob >= 0.65:
                        cmd_lang = d_lang
                res = self.transcribe_pcm(
                    cmd_pcm,
                    language=cmd_lang,
                    hotwords=None,
                    initial_prompt=None,
                    use_wake_hotwords=False,
                    allow_retry=True,
                    configured_languages=configured_languages,
                    preferred_language=cmd_lang,
                )
                if res.ok and res.text:
                    # Strip any leaked wake prefix from the 80ms pre-pad
                    m_dup, tr_dup = match_wake_phrase(res.text, custom_phrase=wake_phrase)
                    if m_dup and tr_dup:
                        res.text = tr_dup
                    res.latency_s = round(time.perf_counter() - t0, 3)
                    return res

        # If the whole clip was short and wake spotter already captured clean trailing text
        fb_clean = (fallback_text or "").strip()
        if fb_clean and total_s <= 2.2:
            fb_ok, _ = check_stt_quality(fb_clean)
            if fb_ok:
                return STTResult(
                    ok=True,
                    engine=self.plan.engine,
                    model=self.plan.model,
                    text=fb_clean,
                    language=language,
                    latency_s=round(time.perf_counter() - t0, 3),
                    message="Command taken from wake window",
                    device=self.plan.device,
                    in_memory=True,
                )

        # Fallback: one locked-language decode of the full utterance, then strip wake phrase
        full_res = self.transcribe_pcm(
            pcm_bytes,
            language=language,
            hotwords=None,
            initial_prompt=None,
            use_wake_hotwords=False,
            allow_retry=False,
            configured_languages=configured_languages,
            preferred_language=language,
        )
        if full_res.ok and full_res.text:
            m_full, tr_full = match_wake_phrase(full_res.text, custom_phrase=wake_phrase)
            if m_full:
                full_res.text = tr_full
        full_res.latency_s = round(time.perf_counter() - t0, 3)
        return full_res

    def _request(self, req: dict[str, Any]) -> dict[str, Any]:
        self._ensure_started()
        assert self._proc is not None and self._proc.stdin is not None and self._proc.stdout is not None
        self._proc.stdin.write(json.dumps(req) + "\n")
        self._proc.stdin.flush()
        line = self._proc.stdout.readline()
        if not line:
            self.close()
            raise RuntimeError("STT worker exited")
        return json.loads(line)

    def detect_language_pcm(
        self,
        pcm_bytes: bytes,
        *,
        configured_languages: tuple[str, ...] = _SUPPORTED_LANGS_DEFAULT,
        preferred_language: str = "",
    ) -> tuple[str, float]:
        """Cheap voted language ID (tiny model when cached) inside the warm worker."""
        with self._lock:
            try:
                data = self._request(
                    {
                        "cmd": "detect_language",
                        "pcm_b64": base64.b64encode(pcm_bytes).decode("ascii"),
                        "configured_languages": list(configured_languages),
                        "preferred_language": preferred_language,
                    }
                )
                return str(data.get("language", "")), float(data.get("language_probability", 0.0))
            except Exception:
                return "", 0.0

    def transcribe_low_latency(
        self,
        pcm_bytes: bytes,
        *,
        configured_languages: tuple[str, ...] = _SUPPORTED_LANGS_DEFAULT,
        preferred_language: str = "",
    ) -> STTResult:
        """Language-conditioned decode (ADR 0058): voted LID, then deterministic decode."""
        if self.plan.language or self.plan.model in ("tiny", "") or not pcm_bytes:
            return self.transcribe_pcm(
                pcm_bytes,
                configured_languages=configured_languages,
                preferred_language=preferred_language,
            )
        lang, prob = self.detect_language_pcm(
            pcm_bytes,
            configured_languages=configured_languages,
            preferred_language=preferred_language,
        )
        # tiny LID can still misclassify short FR clips as EN (~0.55-0.85),
        # so only trust tiny when highly confident; otherwise let primary model LID vote.
        if lang in configured_languages and prob >= 0.90:
            res = self.transcribe_pcm(
                pcm_bytes,
                language=lang,
                configured_languages=configured_languages,
                preferred_language=preferred_language,
            )
            if res.ok and res.text:
                return res
        return self.transcribe_pcm(
            pcm_bytes,
            configured_languages=configured_languages,
            preferred_language=preferred_language,
        )

    def close(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is not None:
            if proc.poll() is None:
                try:
                    if proc.stdin:
                        proc.stdin.write(json.dumps({"cmd": "quit"}) + "\n")
                        proc.stdin.flush()
                    proc.wait(timeout=2.0)
                except Exception:
                    try:
                        proc.kill()
                        proc.wait(timeout=1.0)
                    except Exception:
                        pass
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        pass


def transcribe_pcm(
    pcm_bytes: bytes,
    *,
    sample_rate: int = DEFAULT_SAMPLE_RATE,
    settings: VoiceSettings | None = None,
    hw: HardwareProfile | None = None,
    ram_gb: float = 8.0,
    comfort_mode: str = "balanced",
    model_override: str | None = None,
    worker: STTWorker | None = None,
) -> STTResult:
    """Transcribe raw 16 kHz mono S16_LE PCM bytes strictly in memory (zero disk files)."""
    cfg = (settings or load_voice_settings()).normalized()
    plan = select_stt_plan(cfg, hw=hw, ram_gb=ram_gb, comfort_mode=comfort_mode)
    if model_override:
        plan = STTPlan(
            engine=plan.engine,
            model=model_override,
            device=plan.device,
            compute_type=plan.compute_type,
            threads=plan.threads,
            hardware_class=plan.hardware_class,
            hardware_bucket=plan.hardware_bucket,
            language=plan.language,
            reason=f"override:{model_override}",
        )
    if plan.engine == "off":
        return STTResult(
            ok=False,
            engine="off",
            model="",
            text="",
            language=cfg.stt_language if cfg.stt_language != "auto" else "en",
            latency_s=0.0,
            message="No offline STT engine available or STT is disabled.",
            in_memory=True,
        )

    if plan.engine == "faster-whisper":
        if worker is not None:
            return worker.transcribe_pcm(pcm_bytes, language=plan.language)
        w = STTWorker(plan)
        try:
            return w.transcribe_pcm(pcm_bytes, language=plan.language)
        finally:
            w.close()

    return STTResult(
        ok=False,
        engine=plan.engine,
        model=plan.model,
        text="",
        language=plan.language or "en",
        latency_s=0.0,
        message=f"{plan.engine} runtime not configured on this host.",
        in_memory=True,
    )


def transcribe_wav(
    wav_path: Path | str,
    *,
    settings: VoiceSettings | None = None,
    hw: HardwareProfile | None = None,
    ram_gb: float = 8.0,
    comfort_mode: str = "balanced",
    model_override: str | None = None,
    worker: STTWorker | None = None,
) -> STTResult:
    """Transcribe a WAV file offline by loading PCM into memory (EN/FR/RU auto-detect)."""
    path = Path(wav_path)
    if not path.is_file():
        return STTResult(
            ok=False,
            engine="off",
            model="",
            text="",
            language="en",
            latency_s=0.0,
            message=f"Audio file not found: {path}",
        )
    pcm = wav_to_pcm16_mono_16k(path)
    return transcribe_pcm(
        pcm,
        sample_rate=DEFAULT_SAMPLE_RATE,
        settings=settings,
        hw=hw,
        ram_gb=ram_gb,
        comfort_mode=comfort_mode,
        model_override=model_override,
        worker=worker,
    )


class PushToTalkRecorder:
    """In-memory push-to-talk audio recorder using PipeWire / PulseAudio / ALSA.

    Privacy default: captures raw PCM strictly in RAM (zero temp audio files).
    Only writes a WAV file if store_audio_opt_in=True.
    """

    def __init__(
        self,
        sample_rate: int = DEFAULT_SAMPLE_RATE,
        *,
        preferred_mic: str = "",
        store_audio_opt_in: bool = False,
    ) -> None:
        self.sample_rate = sample_rate
        self.preferred_mic = preferred_mic
        self.store_audio_opt_in = bool(store_audio_opt_in)
        self._proc: subprocess.Popen[bytes] | None = None
        self._lock = threading.Lock()
        self._buf = bytearray()
        self._reader_thread: threading.Thread | None = None
        self._wav_path: Path | None = None

    @property
    def recording(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def start(self) -> bool:
        """Start capturing raw PCM into RAM. Returns False if no mic or capture tool exists."""
        if self.recording:
            return True
        st = pick_best_input_device(self.preferred_mic)
        if not st.available or st.device is None:
            return False
        cmd = build_capture_command(st.device, sample_rate=self.sample_rate)
        if not cmd:
            return False
        self._buf = bytearray()
        try:
            self._proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        except Exception:
            self._proc = None
            return False

        def _drain() -> None:
            proc = self._proc
            if proc is None or proc.stdout is None:
                return
            while True:
                chunk = proc.stdout.read(960)
                if not chunk:
                    break
                with self._lock:
                    self._buf.extend(chunk)

        self._reader_thread = threading.Thread(target=_drain, daemon=True, name="sios-ptt-read")
        self._reader_thread.start()
        return True

    def stop_pcm(self) -> bytes:
        """Stop capture and return raw 16 kHz mono S16_LE PCM bytes from RAM."""
        proc = self._proc
        self._proc = None
        if proc is not None and proc.poll() is None:
            try:
                proc.send_signal(signal.SIGINT)
                proc.wait(timeout=2.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        if self._reader_thread is not None:
            self._reader_thread.join(timeout=1.0)
            self._reader_thread = None
        with self._lock:
            pcm = bytes(self._buf)
            self._buf.clear()
        return pcm

    def snapshot_pcm(self, max_bytes: int | None = None) -> bytes:
        """Thread-safely copy current in-memory PCM bytes for streaming partial transcripts."""
        with self._lock:
            if not self._buf:
                return b""
            if max_bytes is not None and max_bytes > 0 and len(self._buf) > max_bytes:
                return bytes(self._buf[-max_bytes:])
            return bytes(self._buf)

    def stop(self) -> Path | None:
        """Backward-compatible stop(); only writes WAV if store_audio_opt_in=True."""
        pcm = self.stop_pcm()
        if not pcm or not self.store_audio_opt_in:
            return None
        from sios.voice.capture import pcm16_to_wav_bytes

        out = Path(tempfile.gettempdir()) / f"sios-ptt-{os.getpid()}-{int(time.time()*1000)}.wav"
        out.write_bytes(pcm16_to_wav_bytes(pcm, sample_rate=self.sample_rate))
        self._wav_path = out
        return out


class WakeWordHook:
    """Backward-compatible optional wake-word hook (disabled by default)."""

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
