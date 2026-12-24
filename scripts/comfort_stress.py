#!/usr/bin/env python3
"""Before/after stress comparison for no-lag mode.

Scenario: the user is typing (chat + a small interactive task) while SiOS
runs heavy background work (self-improvement style CPU jobs) and answers a
chat request with the real local model.

  --scheduler off : background jobs run at full speed on every core, the
                    model uses its default threads (how it was before).
  --scheduler on  : no-lag mode: background jobs wait/pause while the user
                    is active and run niced/limited; the model gets the
                    comfort budget's threads.

The "user lag" probe is a tiny interactive task: it wakes every 20 ms and
records how late it woke up (scheduling latency). Output is JSON.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

HOG = "import hashlib\nx=b'a'\nwhile True:\n    x=hashlib.sha256(x).digest()\n"


WORK = 20000  # ~a few ms of Python work: a tiny interactive task


class Probe(threading.Thread):
    """Latency and jitter of a small interactive task (fixed amount of work)."""

    def __init__(self, interval: float = 0.05) -> None:
        super().__init__(daemon=True)
        self.interval = interval
        self.lateness: list[float] = []
        self.stop_flag = threading.Event()

    def run(self) -> None:
        while not self.stop_flag.is_set():
            t0 = time.perf_counter()
            h = b"x"
            for _ in range(WORK):
                h = hashlib.sha256(h).digest()
            self.lateness.append((time.perf_counter() - t0) * 1000.0)
            time.sleep(self.interval)


def pct(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    return s[min(len(s) - 1, int(len(s) * p))]


def chat(model: str, prompt: str, options: dict, base: str) -> dict:
    body = {"model": model, "messages": [{"role": "user", "content": prompt}], "stream": True,
            "keep_alive": "10m", "options": options}
    req = urllib.request.Request(base + "/api/chat", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    start = time.perf_counter()
    first = None
    final = {}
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
    return {"ttft_s": first if first is not None else total, "total_s": total,
            "tokens": ev, "tokens_per_s": ev / evd if ev else 0.0,
            "prompt_tokens": final.get("prompt_eval_count")}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--scheduler", choices=["on", "off"], required=True)
    ap.add_argument("--model", default="qwen2.5:3b")
    ap.add_argument("--hogs", type=int, default=os.cpu_count() or 4)
    ap.add_argument("--seconds", type=float, default=25.0)
    ap.add_argument("--base", default="http://127.0.0.1:11434")
    ap.add_argument("--prompt", default="In about 80 words, explain what an operating system does.")
    ap.add_argument("--no-chat", action="store_true")
    ap.add_argument("--user", choices=["active", "idle"], default="active",
                    help="active: user typing; idle: nobody at the keyboard for 10 minutes")
    ap.add_argument("--predict", type=int, default=120)
    args = ap.parse_args()

    on = args.scheduler == "on"
    home = tempfile.mkdtemp(prefix="sios-stress-")
    os.environ["SIOS_HOME"] = home
    os.environ.pop("SIOS_LLM", None)
    fake = Path(home) / "fake.json"
    # The user is typing: last input 2 seconds ago.
    active = args.user == "active"
    fake.write_text(json.dumps({"cores": os.cpu_count(), "mem_total_mb": 16000, "mem_available_mb": 12000,
                                "idle_seconds": 2 if active else 600, "user_active": active}))
    os.environ["SIOS_COMFORT_FAKE"] = str(fake)
    os.environ["SIOS_COMFORT"] = "balanced" if on else "off"

    from sios.comfort import enforce
    from sios.comfort.budget import compute
    from sios.comfort.sensors import sample

    # Warm the model so load time does not distort the comparison.
    if not args.no_chat:
        chat(args.model, "hi", {"num_predict": 1}, args.base)

    budget = compute(sample(), "balanced")
    result: dict = {"user": args.user, "scheduler": args.scheduler, "model": args.model, "hogs": args.hogs,
                    "budget": {k: budget.to_dict()[k] for k in ("ai_cores", "reserved_cores", "background_allowed", "reasons")},
                    "enforcement": enforce.method() if on else "off"}

    probe = Probe()
    probe.start()
    time.sleep(2)
    baseline = list(probe.lateness)
    probe.lateness.clear()

    hogs = []
    bg_started = time.perf_counter()
    bg_state = "running"
    if on:
        ok, why = __import__("sios.comfort.jobs", fromlist=["x"]).comfortable_for_background()
        if not ok:
            bg_state = f"deferred ({why})"
    if bg_state == "running":
        for _ in range(args.hogs):
            argv = [sys.executable, "-c", HOG]
            if on:
                argv = enforce.wrap_background(argv, budget)
            p = subprocess.Popen(argv, start_new_session=True)
            if on:
                enforce.place_background(p.pid, budget)
            hogs.append(p)

    options: dict = {"num_predict": args.predict, "temperature": 0.1}
    if on:
        options["num_thread"] = budget.ai_cores
    result["model_threads"] = options.get("num_thread", "default")

    chat_result: dict = {}
    chat_probe: list[float] = []
    if not args.no_chat:
        time.sleep(1)
        probe.lateness.clear()
        chat_result = chat(args.model, args.prompt, options, args.base)
        chat_probe = list(probe.lateness)
    elapsed = time.perf_counter() - bg_started
    if elapsed < args.seconds:
        time.sleep(args.seconds - elapsed)
    time.sleep(3)
    loaded = list(probe.lateness)
    probe.stop_flag.set()

    # Background progress: how much CPU time the background jobs got.
    bg_cpu = 0.0
    for p in hogs:
        try:
            fields = Path(f"/proc/{p.pid}/stat").read_text().split()
            bg_cpu += (int(fields[13]) + int(fields[14])) / os.sysconf("SC_CLK_TCK")
        except OSError:
            pass
        try:
            os.killpg(p.pid, 9)
        except OSError:
            pass

    def stats(v: list[float]) -> dict:
        return {"median_ms": round(statistics.median(v), 2) if v else 0, "mean_ms": round(statistics.mean(v), 2) if v else 0, "p95_ms": round(pct(v, 0.95), 2),
                "p99_ms": round(pct(v, 0.99), 2), "max_ms": round(max(v), 2) if v else 0, "samples": len(v)}

    result.update({
        "background": bg_state,
        "background_cpu_seconds": round(bg_cpu, 1),
        "user_lag_idle_baseline": stats(baseline),
        "user_lag_during_stress": stats(loaded),
        "user_lag_during_chat": stats(chat_probe),
        "chat": {k: (round(v, 3) if isinstance(v, float) else v) for k, v in chat_result.items()},
    })
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
