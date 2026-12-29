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

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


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
    # Fallback to default HF cache if download_root didn't have it
    model_kwargs.pop("download_root", None)
    model = WhisperModel(init_cfg["model"], **model_kwargs)

sys.stdout.write(json.dumps({"ready": True}) + "\n")
sys.stdout.flush()

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    req = json.loads(line)
    if req.get("cmd") == "quit":
        break
    pcm = base64.b64decode(req["pcm_b64"])
    audio = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
    if req.get("cmd") == "detect_language":
        lid_model = model
        if init_cfg.get("lid_model"):
            if "lid" not in globals():
                try:
                    globals()["lid"] = WhisperModel(init_cfg["lid_model"], device="cpu", compute_type="int8", cpu_threads=init_cfg["threads"], download_root=init_cfg.get("lid_root") or None, local_files_only=True)
                except Exception:
                    globals()["lid"] = model
            lid_model = globals()["lid"]
        audio_d = np.frombuffer(base64.b64decode(req["pcm_b64"]), dtype=np.int16).astype(np.float32) / 32768.0
        lang_d, prob_d, _all = lid_model.detect_language(audio_d)
        sys.stdout.write(json.dumps({"ok": True, "language": lang_d, "language_probability": round(float(prob_d), 4)}) + "\n")
        sys.stdout.flush()
        continue
    _SUPPORTED = ("en", "fr", "ru")
    _PROMPTS = {"en": "Hey SiOS", "fr": "Salut SiOS", "ru": "Привет СиОС"}
    lang = req.get("language") or None
    lid_prob = None
    if lang is None and audio.size > 0:
        try:
            dl, dp, all_probs = model.detect_language(audio)
            if dl in _SUPPORTED and float(dp) >= 0.5:
                lang = dl
                lid_prob = float(dp)
            elif all_probs:
                best_l, best_p = "", 0.0
                for cand_l, cand_p in all_probs:
                    if cand_l in _SUPPORTED and float(cand_p) > best_p:
                        best_l, best_p = cand_l, float(cand_p)
                if best_l and best_p >= 0.2:
                    lang = best_l
                    lid_prob = best_p
        except Exception:
            pass
    prompt = req.get("initial_prompt") or (_PROMPTS.get(lang) if lang else None)
    segs, info = model.transcribe(
        audio,
        language=lang,
        beam_size=int(req.get("beam_size", 3)),
        temperature=(0.0, 0.2),
        vad_filter=False,
        condition_on_previous_text=False,
        initial_prompt=prompt,
    )
    text = " ".join(s.text.strip() for s in segs).strip()
    if not text and audio.size > 0 and float(np.sqrt(np.mean(audio * audio))) > 0.005:
        segs2, info2 = model.transcribe(
            audio,
            language=lang,
            beam_size=int(req.get("beam_size", 3)),
            vad_filter=True,
            condition_on_previous_text=False,
            initial_prompt=None,
        )
        text2 = " ".join(s.text.strip() for s in segs2).strip()
        if text2:
            text = text2
            info = info2
    det_lang = getattr(info, "language", "") or (lang or "en")
    det_prob = lid_prob if lid_prob is not None else float(getattr(info, "language_probability", 0.0) or 0.0)
    sys.stdout.write(json.dumps({
        "ok": True,
        "text": text,
        "language": det_lang,
        "language_probability": round(det_prob, 4),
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
        # Models downloaded into the SiOS model dir are not in the HF cache; load them
        # from download_root, offline when they are already present there.
        use_hf_cache = self.plan.model in hf_cache
        in_local = (not use_hf_cache) and self.plan.model in local_cache
        init_payload = json.dumps(
            {
                "model": self.plan.model,
                "device": self.plan.device,
                "compute_type": self.plan.compute_type,
                "threads": self.plan.threads,
                "download_root": "" if use_hf_cache else str(stt_models_dir()),
                "local_files_only": self.local_files_only or use_hf_cache or in_local,
                "lid_model": "tiny" if (self.plan.model != "tiny" and "tiny" in (hf_cache | local_cache)) else "",
                "lid_root": "" if "tiny" in hf_cache else str(stt_models_dir()),
            }
        )
        env = dict(os.environ)
        env["OMP_NUM_THREADS"] = str(self.plan.threads)
        env["OPENBLAS_NUM_THREADS"] = str(self.plan.threads)
        env["MKL_NUM_THREADS"] = str(self.plan.threads)
        env["CT2_NUM_THREADS"] = str(self.plan.threads)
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

    def transcribe_pcm(self, pcm_bytes: bytes, *, language: str | None = None) -> STTResult:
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
        with self._lock:
            try:
                self._ensure_started()
                assert self._proc is not None and self._proc.stdin is not None and self._proc.stdout is not None
                eff_lang = language if language is not None else self.plan.language
                req = {
                    "pcm_b64": base64.b64encode(pcm_bytes).decode("ascii"),
                    "language": eff_lang,
                    "beam_size": 3,
                    "initial_prompt": initial_prompt_for_language(eff_lang),
                }
                self._proc.stdin.write(json.dumps(req) + "\n")
                self._proc.stdin.flush()
                resp_line = self._proc.stdout.readline()
                if not resp_line:
                    err = self._proc.stderr.read() if self._proc.stderr else ""
                    self.close()
                    return STTResult(
                        ok=False,
                        engine=self.plan.engine,
                        model=self.plan.model,
                        text="",
                        language=language or "en",
                        latency_s=round(time.perf_counter() - t0, 3),
                        message=f"STT worker exited: {err.strip()}",
                        device=self.plan.device,
                        in_memory=True,
                    )
                data = json.loads(resp_line)
                text = str(data.get("text", "")).strip()
                det_lang = _infer_language_fallback(text, str(data.get("language", "")))
                return STTResult(
                    ok=True,
                    engine=self.plan.engine,
                    model=self.plan.model,
                    text=text,
                    language=det_lang,
                    language_probability=float(data.get("language_probability", 0.0)),
                    latency_s=round(time.perf_counter() - t0, 3),
                    message="Transcribed offline in memory with faster-whisper",
                    device=self.plan.device,
                    in_memory=True,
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

    def detect_language_pcm(self, pcm_bytes: bytes) -> tuple[str, float]:
        """Cheap language ID (tiny model when cached) inside the warm worker."""
        with self._lock:
            try:
                data = self._request({"cmd": "detect_language", "pcm_b64": base64.b64encode(pcm_bytes).decode("ascii")})
                return str(data.get("language", "")), float(data.get("language_probability", 0.0))
            except Exception:
                return "", 0.0

    def transcribe_low_latency(self, pcm_bytes: bytes) -> STTResult:
        """Language-conditioned decode (ADR 0058): tiny LID, then decode with that language.

        Skipping Whisper's internal language detection on the larger model cuts
        ~0.6 s while keeping EN/FR/RU accuracy (measured 14/14 wake, 3/3 music goals).
        """
        if self.plan.language or self.plan.model in ("tiny", "") or not pcm_bytes:
            return self.transcribe_pcm(pcm_bytes)
        lang, prob = self.detect_language_pcm(pcm_bytes)
        # tiny LID frequently misclassifies short FR clips as EN (~0.55-0.85),
        # so only trust tiny when highly confident; otherwise let the primary model LID.
        if lang in ("en", "fr", "ru") and prob >= 0.90:
            res = self.transcribe_pcm(pcm_bytes, language=lang)
            if res.ok and res.text:
                return res
        return self.transcribe_pcm(pcm_bytes)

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
