"""Resident (prewarmed) local TTS workers for low first-audio latency (ADR 0058).

The legacy path spawned a fresh Python process and reloaded the Supertonic or
Piper model on every utterance. This module keeps one warm worker process per
engine, loaded once, and reuses it.

- Same models, voices, speeds and steps as the legacy path (no voice change).
- In-memory reply cache for short repeated replies (prewarmable).
- Lazy unload after idle (SIOS_TTS_IDLE_UNLOAD_S, default 600 s) and immediate
  unload under memory pressure (MemAvailable below SIOS_TTS_MIN_AVAILABLE_MB,
  default 700 MB) so weak PCs keep headroom.
"""

from __future__ import annotations

import atexit
import json
import os
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

_SUPER_WORKER = r'''
import json, sys, wave, numpy as np
from supertonic import TTS
from supertonic.core import Style
cfg = json.loads(sys.argv[1])
tts = TTS(model_dir=cfg["model_dir"], intra_op_num_threads=cfg["threads"], inter_op_num_threads=1)
styles = {}
def style_for(weights):
    key = json.dumps(weights, sort_keys=True)
    if key not in styles:
        tot = sum(weights.values())
        loaded = [(tts.get_voice_style(k), float(v)) for k, v in weights.items()]
        ttl = sum(s.ttl * w for s, w in loaded) / tot
        dp = sum(s.dp * w for s, w in loaded) / tot
        styles[key] = Style(ttl.astype(np.float32), dp.astype(np.float32))
    return styles[key]
sys.stdout.write(json.dumps({"ready": True}) + "\n"); sys.stdout.flush()
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    req = json.loads(line)
    if req.get("cmd") == "quit":
        break
    try:
        wav, _ = tts.synthesize(req["text"], voice_style=style_for(req["weights"]), lang=req["lang"], total_steps=req["steps"], speed=req["speed"])
        arr = np.asarray(wav).squeeze().astype(np.float32)
        pcm16 = (np.clip(arr, -1.0, 1.0) * 32767.0).astype(np.int16)
        with wave.open(req["out"], "wb") as wf:
            wf.setnchannels(1); wf.setsampwidth(2); wf.setframerate(44100); wf.writeframes(pcm16.tobytes())
        sys.stdout.write(json.dumps({"ok": True}) + "\n")
    except Exception as exc:
        sys.stdout.write(json.dumps({"ok": False, "error": str(exc)}) + "\n")
    sys.stdout.flush()
'''

_PIPER_WORKER = r'''
import json, sys, wave
from piper import PiperVoice, SynthesisConfig
voices = {}
def voice_for(path):
    if path not in voices:
        voices[path] = PiperVoice.load(path)
    return voices[path]
sys.stdout.write(json.dumps({"ready": True}) + "\n"); sys.stdout.flush()
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    req = json.loads(line)
    if req.get("cmd") == "quit":
        break
    try:
        v = voice_for(req["model"])
        with wave.open(req["out"], "wb") as wf:
            v.synthesize_wav(req["text"], wf, syn_config=SynthesisConfig(length_scale=req["length_scale"]))
        sys.stdout.write(json.dumps({"ok": True}) + "\n")
    except Exception as exc:
        sys.stdout.write(json.dumps({"ok": False, "error": str(exc)}) + "\n")
    sys.stdout.flush()
'''


def mem_available_mb() -> float:
    try:
        with open("/proc/meminfo", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) / 1024.0
    except OSError:
        pass
    return 1e9


class _ResidentWorker:
    def __init__(self, key: str, python_bin: str, script: str, init_cfg: dict[str, Any]) -> None:
        self.key = key
        self.python_bin = python_bin
        self.script = script
        self.init_cfg = init_cfg
        self.proc: subprocess.Popen[str] | None = None
        self.last_used = time.monotonic()
        self.lock = threading.Lock()
        self.loads = 0

    def _start(self) -> None:
        env = dict(os.environ)
        env["OMP_NUM_THREADS"] = str(self.init_cfg.get("threads", 4))
        self.proc = subprocess.Popen(
            [self.python_bin, "-c", self.script, json.dumps(self.init_cfg)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            env=env,
        )
        assert self.proc.stdout is not None
        line = self.proc.stdout.readline()
        if not line or not json.loads(line).get("ready"):
            self.stop()
            raise RuntimeError(f"resident TTS worker {self.key} failed to start")
        self.loads += 1

    def request(self, req: dict[str, Any]) -> None:
        with self.lock:
            if self.proc is None or self.proc.poll() is not None:
                self._start()
            assert self.proc is not None and self.proc.stdin is not None and self.proc.stdout is not None
            self.proc.stdin.write(json.dumps(req) + "\n")
            self.proc.stdin.flush()
            line = self.proc.stdout.readline()
            self.last_used = time.monotonic()
            if not line:
                self.stop()
                raise RuntimeError(f"resident TTS worker {self.key} exited")
            resp = json.loads(line)
            if not resp.get("ok"):
                raise RuntimeError(str(resp.get("error", "resident TTS failed")))

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def stop(self) -> None:
        proc = self.proc
        self.proc = None
        if proc is None:
            return
        try:
            if proc.poll() is None and proc.stdin is not None:
                proc.stdin.write(json.dumps({"cmd": "quit"}) + "\n")
                proc.stdin.flush()
                proc.wait(timeout=2)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass


class ResidentTTSPool:
    """Process-wide pool of warm TTS workers with idle/pressure unloading."""

    def __init__(self) -> None:
        self._workers: dict[str, _ResidentWorker] = {}
        self._lock = threading.Lock()
        self._cache: dict[str, bytes] = {}
        self._cache_order: list[str] = []
        self.cache_limit = 48
        atexit.register(self.shutdown)

    def worker(self, key: str, python_bin: str, script: str, init_cfg: dict[str, Any]) -> _ResidentWorker:
        with self._lock:
            w = self._workers.get(key)
            if w is None:
                w = _ResidentWorker(key, python_bin, script, init_cfg)
                self._workers[key] = w
            return w

    def cache_get(self, key: str) -> bytes | None:
        return self._cache.get(key)

    def cache_put(self, key: str, data: bytes) -> None:
        if key in self._cache:
            return
        self._cache[key] = data
        self._cache_order.append(key)
        while len(self._cache_order) > self.cache_limit:
            old = self._cache_order.pop(0)
            self._cache.pop(old, None)

    def unload_idle(self, idle_s: float | None = None) -> list[str]:
        limit = float(os.environ.get("SIOS_TTS_IDLE_UNLOAD_S", "600")) if idle_s is None else idle_s
        now = time.monotonic()
        stopped: list[str] = []
        for key, w in list(self._workers.items()):
            if w.alive() and now - w.last_used >= limit:
                w.stop()
                stopped.append(key)
        return stopped

    def unload_under_pressure(self, min_available_mb: float | None = None) -> list[str]:
        limit = float(os.environ.get("SIOS_TTS_MIN_AVAILABLE_MB", "700")) if min_available_mb is None else min_available_mb
        if mem_available_mb() >= limit:
            return []
        stopped = []
        for key, w in list(self._workers.items()):
            if w.alive():
                w.stop()
                stopped.append(key)
        self._cache.clear()
        self._cache_order.clear()
        return stopped

    def loaded(self) -> list[str]:
        return [k for k, w in self._workers.items() if w.alive()]

    def shutdown(self) -> None:
        for w in list(self._workers.values()):
            w.stop()


POOL = ResidentTTSPool()
# Shared by every VoicePipeline: reply-cache prewarm must not synthesize while
# any pipeline is transcribing (concurrent TTS starves STT and corrupts text).
VOICE_TURN_GATE = threading.RLock()
ACTIVE_VOICE_TURNS = 0
_ACTIVE_LOCK = threading.Lock()


def voice_turn_started() -> None:
    global ACTIVE_VOICE_TURNS
    with _ACTIVE_LOCK:
        ACTIVE_VOICE_TURNS += 1


def voice_turn_finished() -> None:
    global ACTIVE_VOICE_TURNS
    with _ACTIVE_LOCK:
        ACTIVE_VOICE_TURNS = max(0, ACTIVE_VOICE_TURNS - 1)


def voice_turn_active() -> bool:
    return ACTIVE_VOICE_TURNS > 0
_UNLOADER_STARTED = False


def start_unloader(interval_s: float = 30.0) -> None:
    """Background thread: unload idle workers and react to memory pressure."""
    global _UNLOADER_STARTED
    if _UNLOADER_STARTED:
        return
    _UNLOADER_STARTED = True

    def _loop() -> None:
        while True:
            time.sleep(interval_s)
            try:
                POOL.unload_under_pressure()
                POOL.unload_idle()
            except Exception:
                pass

    threading.Thread(target=_loop, name="sios-tts-unloader", daemon=True).start()


def resident_enabled() -> bool:
    return os.environ.get("SIOS_TTS_RESIDENT", "1") != "0"


def super_worker(python_bin: str, model_dir: Path, threads: int) -> _ResidentWorker:
    start_unloader()
    return POOL.worker(
        "supertonic:" + str(model_dir),
        python_bin,
        _SUPER_WORKER,
        {"model_dir": str(model_dir), "threads": int(threads)},
    )


def piper_worker(python_bin: str) -> _ResidentWorker:
    start_unloader()
    return POOL.worker("piper", python_bin, _PIPER_WORKER, {"threads": 2})
