"""Responsiveness metrics for the scoreboard: time to first token, tokens per
second, and a user-lag probe (latency of a tiny interactive task while the AI
and background work run)."""

from __future__ import annotations

import json
import os
import statistics
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[3]


def probe_once(work: int = 20000) -> float:
    import hashlib

    t0 = time.perf_counter()
    h = b"x"
    for _ in range(work):
        h = hashlib.sha256(h).digest()
    return (time.perf_counter() - t0) * 1000.0


def llm_timing(model: str, prompt: str = "In about 60 words, explain what an operating system does.",
               base: str = "http://127.0.0.1:11434", num_predict: int = 60) -> dict[str, Any]:
    body = {"model": model, "messages": [{"role": "user", "content": prompt}], "stream": True,
            "keep_alive": "10m", "options": {"num_predict": num_predict, "temperature": 0.1}}
    req = urllib.request.Request(base + "/api/chat", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    start = time.perf_counter()
    first = None
    final: dict[str, Any] = {}
    with urllib.request.urlopen(req, timeout=600) as resp:
        for line in resp:
            if not line.strip():
                continue
            chunk = json.loads(line)
            if first is None and (chunk.get("message") or {}).get("content"):
                first = time.perf_counter() - start
            if chunk.get("done"):
                final = chunk
    total = time.perf_counter() - start
    ev = final.get("eval_count") or 0
    evd = (final.get("eval_duration") or 1) / 1e9
    return {"time_to_first_token_s": round(first if first is not None else total, 3),
            "tokens_per_second": round(ev / evd, 2) if ev else 0.0, "tokens": ev, "total_s": round(total, 3)}


def run_smoothness(model: str | None = None, user: str = "active") -> dict[str, Any]:
    """Stress comparison with and without the scheduler (scripts/comfort_stress.py)."""
    from sios.llm import ollama_models

    installed = ollama_models() or []
    model = model or ("qwen2.5:3b" if "qwen2.5:3b" in installed else (installed[0] if installed else None))
    script = ROOT / "scripts" / "comfort_stress.py"
    out: dict[str, Any] = {"model": model, "user": user, "runs": {}}
    idle = [probe_once() for _ in range(10)]
    out["user_lag_idle_ms"] = round(statistics.median(idle), 2)
    if not model or not script.exists():
        out["note"] = "No local model available; only the idle probe was measured."
        return out
    for mode in ("off", "on"):
        proc = subprocess.run(
            [sys.executable, str(script), "--scheduler", mode, "--user", user, "--model", model,
             "--seconds", "15", "--predict", "60"],
            capture_output=True, text=True, timeout=1200, check=False, env={**os.environ},
        )
        try:
            out["runs"][mode] = json.loads(proc.stdout)
        except ValueError:
            out["runs"][mode] = {"error": (proc.stderr or proc.stdout)[-300:]}
    return out


def format_smoothness(report: dict[str, Any]) -> str:
    lines = [f"Smoothness (model {report.get('model')}, user {report.get('user')}):",
             f"  idle user-lag probe: {report.get('user_lag_idle_ms')} ms"]
    for mode, run in (report.get("runs") or {}).items():
        if "error" in run:
            lines.append(f"  scheduler {mode}: error {run['error']}")
            continue
        chat = run.get("chat") or {}
        lag = run.get("user_lag_during_stress") or {}
        lines.append(
            f"  scheduler {mode:<3}: first token {chat.get('ttft_s')}s, {chat.get('tokens_per_s')} tok/s, "
            f"user lag median {lag.get('median_ms')} ms / p95 {lag.get('p95_ms')} ms, background {run.get('background')}"
        )
    if report.get("note"):
        lines.append("  " + report["note"])
    return "\n".join(lines)
