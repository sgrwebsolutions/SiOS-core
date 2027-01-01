#!/usr/bin/env python3
"""Transcribe the Upgrade 134 spoken bench with the real local STT SiOS uses (ADR 0206).

Usage: PYTHONPATH=src python3 tests/bench/spoken_u134_asr.py MANIFEST.json AUDIO_DIR OUT.json

Each file is checked against its manifest sha256 first. Output keeps the transcript,
the detected language and its probability, which the routing step then uses.
"""
import hashlib
import json
import sys
import time
from pathlib import Path

from sios.voice.capture import wav_to_pcm16_mono_16k
from sios.voice.stt import STTWorker, select_stt_plan, transcribe_pcm
from sios.voice.config import load_voice_settings

manifest = json.loads(Path(sys.argv[1]).read_text())
audio_dir = Path(sys.argv[2])
out = Path(sys.argv[3])
plan = select_stt_plan(load_voice_settings())
worker = STTWorker(plan) if plan.engine == "faster-whisper" else None
rows = []
for e in manifest["files"]:
    p = audio_dir / e["file"]
    digest = hashlib.sha256(p.read_bytes()).hexdigest()
    if digest != e["sha256"]:
        raise SystemExit(f"hash mismatch for {e['file']}")
    pcm = wav_to_pcm16_mono_16k(p)
    t0 = time.perf_counter()
    r = transcribe_pcm(pcm, worker=worker)
    rows.append(dict(e, transcript=r.text.strip(), stt_ok=r.ok, stt_language=r.language,
                     stt_language_probability=r.language_probability, stt_model=r.model,
                     stt_ms=round((time.perf_counter() - t0) * 1000, 1)))
    print(e["file"], "|", r.language, "|", r.text.strip(), flush=True)
out.write_text(json.dumps({"engine": plan.engine, "model": plan.model, "rows": rows}, ensure_ascii=False, indent=1) + "\n")
