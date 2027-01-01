#!/usr/bin/env python3
"""Render the Upgrade 134 spoken bench with local Piper voices (ADR 0206).

Usage (Piper venv): python tests/bench/spoken_u134_render.py BENCH.json AUDIO_DIR MANIFEST.json [PIPER_MODEL_DIR]

Writes 16 kHz mono WAVs under AUDIO_DIR (never committed) and a small manifest with
sha256 hashes, durations and the noise settings. Room noise is stationary pink-ish
noise mixed at the requested SNR over the speech region, seeded per file.
"""
import hashlib
import json
import sys
import wave
from pathlib import Path

import numpy as np

bench = json.loads(Path(sys.argv[1]).read_text())
audio_dir = Path(sys.argv[2])
manifest_path = Path(sys.argv[3])
model_dir = Path(sys.argv[4] if len(sys.argv) > 4 else "/workspace/sios-voice/models/piper")
audio_dir.mkdir(parents=True, exist_ok=True)
SNR_DB = float(bench.get("noise_snr_db", 10))


def read_wav(path: Path):
    with wave.open(str(path), "rb") as w:
        sr, ch, n = w.getframerate(), w.getnchannels(), w.getnframes()
        data = np.frombuffer(w.readframes(n), dtype=np.int16).astype(np.float32) / 32768.0
    if ch > 1:
        data = data.reshape(-1, ch).mean(axis=1)
    return data, sr


def resample_16k(x: np.ndarray, sr: int) -> np.ndarray:
    if sr == 16000:
        return x
    n_out = int(round(len(x) * 16000 / sr))
    t_in = np.arange(len(x)) / sr
    t_out = np.arange(n_out) / 16000
    return np.interp(t_out, t_in, x).astype(np.float32)


def room_noise(n: int, seed: int) -> np.ndarray:
    rng = np.random.default_rng(seed)
    white = rng.standard_normal(n)
    spec = np.fft.rfft(white)
    freqs = np.fft.rfftfreq(n, 1 / 16000)
    shape = 1.0 / np.sqrt(np.maximum(freqs, 20.0))  # pink slope, like fan/room hum
    shape[freqs > 6000] *= 0.3
    pink = np.fft.irfft(spec * shape, n)
    return (pink / (np.std(pink) + 1e-9)).astype(np.float32)


def add_noise(x: np.ndarray, seed: int) -> np.ndarray:
    noise = room_noise(len(x), seed)
    active = np.abs(x) > 0.02 * (np.max(np.abs(x)) + 1e-9)
    p_sig = float(np.mean(x[active] ** 2)) if active.any() else float(np.mean(x ** 2))
    p_noise = float(np.mean(noise ** 2))
    gain = np.sqrt(p_sig / (p_noise * 10 ** (SNR_DB / 10)))
    y = x + gain * noise
    peak = np.max(np.abs(y))
    return y / peak * 0.95 if peak > 0.99 else y


def write_wav(path: Path, x: np.ndarray) -> str:
    pcm = (np.clip(x, -1, 1) * 32767).astype(np.int16)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(pcm.tobytes())
    return hashlib.sha256(path.read_bytes()).hexdigest()


from piper_tts import PiperVoice  # noqa: E402

entries = []
cache = {}
for case in bench["cases"]:
    lang = case.get("lang", "en")
    for vi, voice in enumerate(bench["voices"][lang]):
        if voice not in cache:
            cache[voice] = PiperVoice.load(str(model_dir / f"{voice}.onnx"))
        raw = audio_dir / f"{case['id']}_{voice}_raw.wav"
        with wave.open(str(raw), "wb") as w:
            cache[voice].synthesize_wav(case["prompt"], w)
        x, sr = read_wav(raw)
        raw.unlink()
        x = resample_16k(x, sr)
        pad = np.zeros(int(0.3 * 16000), dtype=np.float32)
        x = np.concatenate([pad, x, pad])
        for cond in bench["conditions"]:
            y = x if cond == "clean" else add_noise(x, seed=int(hashlib.sha256(f"{case['id']}{voice}".encode()).hexdigest()[:8], 16))
            fn = audio_dir / f"{case['id']}_{voice}_{cond}.wav"
            digest = write_wav(fn, y)
            entries.append({"id": case["id"], "lang": lang, "voice": voice, "voice_index": vi, "condition": cond,
                            "file": fn.name, "sha256": digest, "seconds": round(len(y) / 16000, 2)})
    print(case["id"], "rendered", flush=True)

manifest = {"bench": bench["name"], "engine": "piper", "sample_rate": 16000, "noise_snr_db": SNR_DB,
            "voices": bench["voices"], "files": entries}
manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=1) + "\n")
print(len(entries), "files")
