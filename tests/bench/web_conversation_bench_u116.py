"""Frozen unseen bench for web-shell continuous conversation (Upgrade 116, ADR 0190).

Frozen before implementation/tuning. Do not edit cases after the freeze hash is recorded.
Drives the web conversation session with synthetic 16 kHz PCM (no real mic on this box)
and a scripted transcriber, and checks call-style behaviour.

Usage: python3 tests/bench/web_conversation_bench_u116.py
"""

from __future__ import annotations

import hashlib
import json
import math
import struct
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

FRAME = 960


def tone(ms: int, freq: float = 330.0, amp: int = 9000) -> bytes:
    n = int(16000 * ms / 1000)
    return b"".join(struct.pack("<h", int(amp * math.sin(2 * math.pi * freq * i / 16000))) for i in range(n))


def silence(ms: int) -> bytes:
    return b"\x00" * (int(16000 * ms / 1000) * 2)


def utterance() -> bytes:
    return silence(150) + tone(700) + silence(900)


# Frozen case list: (name, description)
CASES = [
    ("multi_turn_one_start", "one start, three spoken turns, each reaches the chat pipeline exactly once"),
    ("bye_ends", "saying bye closes the session with reason user_end"),
    ("silence_timeout_ends", "45 s of silence closes the session"),
    ("tap_ends", "a second tap closes the session with reason user_tap"),
    ("barge_in", "user speech while the reply plays interrupts playback"),
    ("duplicate_chunks_ignored", "re-sent audio chunk sequence numbers are not processed twice"),
    ("no_double_action", "each utterance produces exactly one chat call"),
    ("fallback_when_disabled", "hold-to-talk-only setting reports push-to-talk fallback"),
]


def main() -> int:
    from tests.helpers import isolate_home

    isolate_home()
    from sios.voice.config import load_voice_settings, save_voice_settings

    cfg = load_voice_settings()
    cfg.mic_consent_asked = True
    cfg.mic_consent_granted = True
    save_voice_settings(cfg)

    from sios.ui import web_conversation as wc

    results: dict[str, dict] = {}

    def run_case(name: str, fn) -> None:
        try:
            ok, detail = fn()
        except Exception as exc:  # bench must report, not crash
            ok, detail = False, f"error: {type(exc).__name__}: {exc}"
        results[name] = {"ok": bool(ok), "detail": detail}

    def new_session(words, **kw):
        calls: list[str] = []
        it = iter(words)

        def transcribe(_pcm):
            from sios.voice.stt import STTResult

            return STTResult(ok=True, engine="mock", model="tiny", text=next(it, ""), language="en", latency_s=0.0)

        def chat(text, lang):
            calls.append(text)
            return {"ok": True, "reply": f"Reply to {text}", "action": "reply"}

        clock = kw.pop("clock", None) or time.monotonic
        sess = wc.WebConversationSession(transcribe=transcribe, chat=chat, clock=clock, **kw)
        return sess, calls

    def feed(sess, pcm, seq_start=0):
        seq = seq_start
        for off in range(0, len(pcm), FRAME * 4):
            sess.push_audio(pcm[off:off + FRAME * 4], seq)
            seq += 1
        sess.drain()
        return seq

    def multi_turn():
        sess, calls = new_session(["open downloads", "turn volume up", "what time is it"])
        sess.start()
        seq = 0
        for _ in range(3):
            seq = feed(sess, utterance(), seq)
        ok = calls == ["open downloads", "turn volume up", "what time is it"] and sess.active
        sess.stop("user_tap")
        return ok, {"calls": calls}

    def bye_ends():
        sess, calls = new_session(["open downloads", "bye"])
        sess.start()
        seq = feed(sess, utterance(), 0)
        feed(sess, utterance(), seq)
        return (not sess.active) and sess.close_reason == "user_end" and calls == ["open downloads"], {"reason": sess.close_reason, "calls": calls}

    def silence_ends():
        now = [1000.0]
        sess, calls = new_session([], clock=lambda: now[0])
        sess.start()
        seq = 0
        for _ in range(50):
            now[0] += 1.0
            seq = feed(sess, silence(1000), seq)
            if not sess.active:
                break
        return (not sess.active) and sess.close_reason == "silence_timeout" and 44 <= now[0] - 1000.0 <= 50, {"reason": sess.close_reason, "elapsed": now[0] - 1000.0}

    def tap_ends():
        sess, calls = new_session([])
        sess.start()
        sess.stop("user_tap")
        return (not sess.active) and sess.close_reason == "user_tap", {"reason": sess.close_reason}

    def barge_in():
        sess, calls = new_session(["stop talking"])
        sess.start()
        sess.set_playback(True)
        t0 = time.perf_counter()
        feed(sess, tone(600, 420.0, 12000), 0)
        lat = (time.perf_counter() - t0) * 1000.0
        evs = sess.events_since(0)["events"]
        interrupted = any(e.get("type") == "interrupt" for e in evs)
        sess.stop("user_tap")
        return interrupted, {"events": [e.get("type") for e in evs], "processing_ms": round(lat, 2)}

    def duplicates():
        sess, calls = new_session(["open downloads", "open downloads"])
        sess.start()
        pcm = utterance()
        chunks = [pcm[o:o + FRAME * 4] for o in range(0, len(pcm), FRAME * 4)]
        for i, c in enumerate(chunks):
            sess.push_audio(c, i)
            sess.push_audio(c, i)
        sess.drain()
        ok = calls == ["open downloads"]
        sess.stop("user_tap")
        return ok, {"calls": calls}

    def no_double():
        sess, calls = new_session(["make a note"])
        sess.start()
        feed(sess, utterance(), 0)
        ok = len(calls) == 1
        sess.stop("user_tap")
        return ok, {"calls": calls}

    def fallback_disabled():
        c = load_voice_settings()
        c.hold_to_talk_only = True
        save_voice_settings(c)
        try:
            res = wc.start_session()
        finally:
            c.hold_to_talk_only = False
            save_voice_settings(c)
        return res.get("mode") == "push_to_talk" and bool(res.get("message")), res

    for name, fn in [
        ("multi_turn_one_start", multi_turn),
        ("bye_ends", bye_ends),
        ("silence_timeout_ends", silence_ends),
        ("tap_ends", tap_ends),
        ("barge_in", barge_in),
        ("duplicate_chunks_ignored", duplicates),
        ("no_double_action", no_double),
        ("fallback_when_disabled", fallback_disabled),
    ]:
        run_case(name, fn)
    passed = sum(1 for r in results.values() if r["ok"])
    print(json.dumps({"passed": passed, "total": len(results), "results": results}, indent=2, default=str))
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
