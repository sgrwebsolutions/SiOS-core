"""Subtle instant acknowledgement earcon (ADR 0058).

A soft two-note "breath" chime under 150 ms, generated in memory (no files in
the repo, no network). Played at end of speech once the goal is accepted so the
user hears that SiOS understood before the spoken reply is synthesized.
"""

from __future__ import annotations

import io
import math
import struct
import wave

EARCON_DURATION_MS = 140
_SR = 24000


def earcon_pcm(duration_ms: int = EARCON_DURATION_MS, sample_rate: int = _SR) -> bytes:
    n = int(sample_rate * min(duration_ms, 149) / 1000)
    out = []
    for i in range(n):
        t = i / sample_rate
        # Two soft partials (E5 -> B5), gentle breath-like attack and exponential decay.
        attack = min(1.0, t / 0.018)
        decay = math.exp(-t * 22.0)
        tone = 0.62 * math.sin(2 * math.pi * 659.25 * t) + 0.38 * math.sin(2 * math.pi * 987.77 * t)
        air = 0.04 * math.sin(2 * math.pi * 1975.5 * t) * math.exp(-t * 40.0)
        out.append(int(5200 * attack * decay * (tone + air)))
    return struct.pack(f"<{n}h", *out)


def earcon_wav_bytes() -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(_SR)
        wf.writeframes(earcon_pcm())
    return buf.getvalue()
