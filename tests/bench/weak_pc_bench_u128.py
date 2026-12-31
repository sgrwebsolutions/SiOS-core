#!/usr/bin/env python3
"""Upgrade 128 weak-PC responsiveness bench (ADR 0200), frozen before product changes.

Host mode measures, on this machine, with a private SIOS_HOME:
  - cold `import sios.cli`
  - first chat reply with the mock LLM (cold subprocess and warm in-process)
  - first chat reply with the smallest installed local Ollama model (if any)
  - voice turn latency from tests/bench/voice_latency_bench.py (weak tier)
  - Control Center open in headless Chrome (page load -> drawer visible)
  - cost of background services: sios-nearby service (receiving off), the
    Windows add-on fetch guard helper, file indexer, Wine base pre-warm
  - a fixed CPU calibration loop, used to express guest/host TCG ratios

Guest mode (--guest) runs inside an installed SiOS and measures the live
desktop: boot to glass bar ready, idle RSS/PSS of SiOS processes, used RAM,
idle CPU over 60 s, wakeups/s, background services, chat and Control Center.

Usage:
  python3 tests/bench/weak_pc_bench_u128.py --out result.json [--skip-voice] [--skip-model]
  python3 tests/bench/weak_pc_bench_u128.py --guest --out result.json
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parent if Path("/opt/sios/src").is_dir() and Path(__file__).resolve().parent == Path("/tmp") else Path(__file__).resolve().parents[2]
CLK = os.sysconf("SC_CLK_TCK")


def _read(path: str) -> str:
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def proc_ticks(pid: int) -> int:
    parts = _read(f"/proc/{pid}/stat").rsplit(")", 1)
    if len(parts) != 2:
        return 0
    f = parts[1].split()
    return int(f[11]) + int(f[12])


def proc_mem_kb(pid: int) -> tuple[int, int]:
    rss = pss = 0
    for line in _read(f"/proc/{pid}/status").splitlines():
        if line.startswith("VmRSS:"):
            rss = int(line.split()[1])
    for line in _read(f"/proc/{pid}/smaps_rollup").splitlines():
        if line.startswith("Pss:"):
            pss = int(line.split()[1])
    return rss, pss


def proc_ctxt(pid: int) -> int:
    total = 0
    for line in _read(f"/proc/{pid}/status").splitlines():
        if line.startswith(("voluntary_ctxt_switches", "nonvoluntary_ctxt_switches")):
            total += int(line.split()[1])
    return total


def system_ctxt() -> int:
    for line in _read("/proc/stat").splitlines():
        if line.startswith("ctxt "):
            return int(line.split()[1])
    return 0


def cpu_totals() -> tuple[int, int]:
    for line in _read("/proc/stat").splitlines():
        if line.startswith("cpu "):
            v = [int(x) for x in line.split()[1:]]
            idle = v[3] + (v[4] if len(v) > 4 else 0)
            return sum(v), idle
    return 0, 0


def mem_used_mib() -> dict[str, float]:
    info: dict[str, int] = {}
    for line in _read("/proc/meminfo").splitlines():
        k, _, rest = line.partition(":")
        info[k] = int(rest.split()[0])
    total = info.get("MemTotal", 0)
    avail = info.get("MemAvailable", 0)
    return {
        "mem_total_mib": round(total / 1024, 1),
        "used_mib": round((total - avail) / 1024, 1),
        "swap_used_mib": round((info.get("SwapTotal", 0) - info.get("SwapFree", 0)) / 1024, 1),
    }


def cmdline(pid: int) -> str:
    return _read(f"/proc/{pid}/cmdline").replace("\0", " ").strip()


def all_pids() -> list[int]:
    return [int(p) for p in os.listdir("/proc") if p.isdigit()]


SIOS_MARKERS = (
    "sios", "labwc", "ollama", "pipewire", "wireplumber", "python3 -m sios",
)


def sios_processes() -> list[dict[str, Any]]:
    out = []
    me = os.getpid()
    for pid in all_pids():
        if pid == me:
            continue
        cmd = cmdline(pid)
        if not cmd:
            continue
        low = cmd.lower()
        if "weak_pc_bench_u128" in low:
            continue
        if any(m in low for m in SIOS_MARKERS):
            rss, pss = proc_mem_kb(pid)
            out.append({"pid": pid, "cmd": cmd[:120], "rss_mib": round(rss / 1024, 2), "pss_mib": round(pss / 1024, 2)})
    return sorted(out, key=lambda d: -d["pss_mib"])


def calibration_loop(n: int = 3_000_000) -> float:
    best = 1e9
    for _ in range(3):
        t0 = time.perf_counter()
        x = 0
        for i in range(n):
            x += i * i
        best = min(best, time.perf_counter() - t0)
    return round(best * 1000, 1)


def measure_import() -> float:
    vals = []
    for _ in range(5):
        t0 = time.perf_counter()
        subprocess.run([sys.executable, "-c", "import sios.cli"], check=False, env=dict(os.environ),
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        vals.append((time.perf_counter() - t0) * 1000)
    return round(statistics.median(vals), 2)


CHAT_CODE = (
    "import time, sys\n"
    "from pathlib import Path\n"
    "t0 = time.perf_counter()\n"
    "from sios.core.chat_router import route_chat_message\n"
    "t1 = time.perf_counter()\n"
    "r = route_chat_message('what is my disk space', base_dir=Path(sys.argv[1]))\n"
    "t2 = time.perf_counter()\n"
    "r2 = route_chat_message('what time is it', base_dir=Path(sys.argv[1]))\n"
    "t3 = time.perf_counter()\n"
    "txt = getattr(r, 'reply', None) or getattr(r, 'text', None) or str(r)\n"
    "print('CHAT %.1f %.1f %.1f %s' % ((t1-t0)*1000, (t2-t1)*1000, (t3-t2)*1000, str(txt)[:60].replace(chr(10), ' ')))\n"
)


def measure_chat(home: Path, extra_env: dict[str, str] | None = None, timeout: float = 600) -> dict[str, Any]:
    env = dict(os.environ)
    env.update({"SIOS_HOME": str(home), "SIOS_COMFORT": "off"})
    if extra_env:
        env.update(extra_env)
    cold = []
    warm = []
    imp = []
    reply = ""
    for _ in range(3):
        p = subprocess.run([sys.executable, "-c", CHAT_CODE, str(home)], env=env, capture_output=True,
                           text=True, timeout=timeout)
        line = next((ln for ln in p.stdout.splitlines() if ln.startswith("CHAT ")), "")
        if not line:
            return {"error": (p.stderr or p.stdout)[-300:]}
        parts = line.split(" ", 4)
        imp.append(float(parts[1]))
        cold.append(float(parts[2]))
        warm.append(float(parts[3]))
        reply = parts[4] if len(parts) > 4 else ""
    return {
        "router_import_ms": round(statistics.median(imp), 1),
        "first_reply_ms": round(statistics.median(cold), 1),
        "warm_reply_ms": round(statistics.median(warm), 1),
        "reply": reply,
    }


def ollama_models() -> list[str]:
    try:
        import urllib.request

        with urllib.request.urlopen("http://127.0.0.1:11434/api/tags", timeout=3) as r:
            data = json.loads(r.read().decode("utf-8"))
        return [str(m.get("name")) for m in data.get("models", [])]
    except Exception:
        return []


AGENT_CODE = (
    "import time, sys\n"
    "t0 = time.perf_counter()\n"
    "from sios.agent import build_agent\n"
    "a = build_agent(mock=(sys.argv[1] == 'mock'))\n"
    "t1 = time.perf_counter()\n"
    "r = a.handle('tell me a short joke about computers')\n"
    "t2 = time.perf_counter()\n"
    "r2 = a.handle('why is the sky blue')\n"
    "t3 = time.perf_counter()\n"
    "print('AGENT %.1f %.1f %.1f %s %s' % ((t1-t0)*1000, (t2-t1)*1000, (t3-t2)*1000, type(a.backend).__name__, str(getattr(r, 'reply', r))[:70].replace(chr(10), ' ')))\n"
)


def measure_agent(home: Path, kind: str, extra_env: dict[str, str] | None = None, reps: int = 2) -> dict[str, Any]:
    env = dict(os.environ)
    env.update({"SIOS_HOME": str(home), "SIOS_COMFORT": "off"})
    if extra_env:
        env.update(extra_env)
    build, first, second, desc = [], [], [], ""
    for _ in range(reps):
        p = subprocess.run([sys.executable, "-c", AGENT_CODE, kind], env=env, capture_output=True,
                           text=True, timeout=1200)
        line = next((ln for ln in p.stdout.splitlines() if ln.startswith("AGENT ")), "")
        if not line:
            return {"error": (p.stderr or p.stdout)[-300:]}
        parts = line.split(" ", 5)
        build.append(float(parts[1]))
        first.append(float(parts[2]))
        second.append(float(parts[3]))
        desc = " ".join(parts[4:])
    return {
        "agent_build_ms": round(statistics.median(build), 1),
        "first_reply_ms": round(statistics.median(first), 1),
        "second_reply_ms": round(statistics.median(second), 1),
        "backend_and_reply": desc,
    }


def measure_local_model(home: Path) -> dict[str, Any]:
    started = None
    models = ollama_models()
    if not models and shutil.which("ollama"):
        started = subprocess.Popen(["ollama", "serve"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(40):
            time.sleep(0.5)
            models = ollama_models()
            if models:
                break
    try:
        if not models:
            return {"available": False, "reason": "no installed Ollama model"}
        small = sorted(models, key=lambda m: ("0.5b" not in m, "1.5b" not in m, m))[0]
        res = measure_agent(home, "model", {"SIOS_LLM": "ollama", "SIOS_LLM_MODEL": small})
        res["available"] = True
        res["model"] = small
        res["installed_models"] = models
        return res
    finally:
        if started is not None:
            started.terminate()


def sample_process(proc: subprocess.Popen[Any], seconds: float) -> dict[str, Any]:
    pid = proc.pid
    t0 = time.monotonic()
    c0 = proc_ticks(pid)
    x0 = proc_ctxt(pid)
    time.sleep(seconds)
    dt = time.monotonic() - t0
    c1 = proc_ticks(pid)
    x1 = proc_ctxt(pid)
    rss, pss = proc_mem_kb(pid)
    return {
        "rss_mib": round(rss / 1024, 2),
        "pss_mib": round(pss / 1024, 2),
        "cpu_pct_one_core": round((c1 - c0) / CLK / dt * 100, 3),
        "wakeups_per_s": round((x1 - x0) / dt, 2),
        "sample_s": round(dt, 1),
    }


def measure_nearby(home: Path, seconds: float) -> dict[str, Any]:
    env = dict(os.environ, SIOS_HOME=str(home / "nearby_state"), HOME=str(home))
    t0 = time.perf_counter()
    proc = subprocess.Popen([sys.executable, "-m", "sios.core.nearby_service", "--host", "127.0.0.1",
                             "--link-port", "0", "--inbox-port", "0"], env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    time.sleep(2.0)
    alive = proc.poll() is None
    res: dict[str, Any] = {"running_with_receiving_off": alive, "startup_ms": round((time.perf_counter() - t0) * 1000, 1)}
    if alive:
        res.update(sample_process(proc, seconds))
    else:
        res["exit_code"] = proc.returncode
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
    return res


def measure_addon_guard(home: Path) -> dict[str, Any]:
    env = dict(os.environ, SIOS_HOME=str(home / "guard_state"), HOME=str(home), SIOS_WINDOWS_SUPPORT_DELAY="0")
    t0 = time.perf_counter()
    p = subprocess.run([sys.executable, "-m", "sios.opener.wine_ready"], env=env, capture_output=True,
                       text=True, timeout=300)
    wall = (time.perf_counter() - t0) * 1000
    return {"wall_ms": round(wall, 1), "rc": p.returncode}


def measure_indexer(home: Path) -> dict[str, Any]:
    root = home / "index_files"
    root.mkdir(parents=True, exist_ok=True)
    for i in range(300):
        (root / f"note_{i:03d}.txt").write_text(f"ProjectAlpha note {i} about files and folders\n" * 20, encoding="utf-8")
    code = (
        "import time, sys, json\n"
        "from sios.files.index import LocalFileIndex\n"
        "t0 = time.perf_counter()\n"
        "ix = LocalFileIndex(base_dir=sys.argv[2])\n"
        "r = ix.index_directory(sys.argv[1])\n"
        "print('IDX', round((time.perf_counter()-t0)*1000, 1))\n"
    )
    env = dict(os.environ, SIOS_HOME=str(home / "idx_state"))
    p = subprocess.run([sys.executable, "-c", code, str(root), str(home / "idx_state")], env=env,
                       capture_output=True, text=True, timeout=300)
    line = next((ln for ln in p.stdout.splitlines() if ln.startswith("IDX ")), "")
    return {"files": 300, "wall_ms": float(line.split()[1]) if line else None,
            "error": None if line else (p.stderr[-200:])}


def measure_prewarm(home: Path) -> dict[str, Any]:
    code = (
        "import time, json, sys\n"
        "from pathlib import Path\n"
        "t0 = time.perf_counter()\n"
        "from sios.opener import wine_spaces as ws\n"
        "r = ws.prewarm_wine_base_async(Path(sys.argv[1]))\n"
        "time.sleep(1.0)\n"
        "print('PRE', round((time.perf_counter()-t0)*1000, 1), json.dumps(r, default=str)[:160])\n"
    )
    env = dict(os.environ, SIOS_HOME=str(home / "pre_state"))
    p = subprocess.run([sys.executable, "-c", code, str(home / "pre_state")], env=env, capture_output=True, text=True, timeout=300)
    line = next((ln for ln in p.stdout.splitlines() if ln.startswith("PRE ")), "")
    if not line:
        return {"error": p.stderr[-200:]}
    parts = line.split(" ", 2)
    return {"call_plus_1s_ms": float(parts[1]), "result": parts[2] if len(parts) > 2 else ""}


def measure_voice() -> dict[str, Any]:
    bench = REPO / "tests" / "bench" / "voice_latency_bench.py"
    if not bench.is_file():
        bench = Path("/opt/sios/tests/bench/voice_latency_bench.py")
    if not bench.is_file():
        return {"available": False}
    t0 = time.perf_counter()
    p = subprocess.run([sys.executable, str(bench), "after"], capture_output=True, text=True, timeout=1800,
                       cwd=str(bench.parents[2]))
    try:
        data = json.loads(p.stdout[p.stdout.index("{"):])
    except Exception:
        return {"available": False, "error": (p.stderr or p.stdout)[-300:]}
    weak = (data.get("tiers") or {}).get("weak") or {}
    med = weak.get("median") or {}
    return {
        "available": True,
        "weak_end_of_speech_to_first_audio_ms": med.get("end_of_speech_to_first_audio_ms"),
        "weak_median_en_ms": weak.get("median_en"),
        "weak_stt_ms": med.get("stt_ms"),
        "weak_tts_first_chunk_ms": med.get("tts_first_chunk_ms"),
        "bench_wall_s": round(time.perf_counter() - t0, 1),
    }


CC_JS = """
(async () => {
  const t0 = performance.now();
  const btn = document.getElementById('btn-control-center');
  if (!btn) return JSON.stringify({error: 'no button'});
  btn.click();
  const drawer = document.getElementById('control-center-drawer');
  for (let i = 0; i < 200; i++) {
    if (drawer && !drawer.hidden) break;
    await new Promise(r => setTimeout(r, 5));
  }
  await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
  return JSON.stringify({open_ms: performance.now() - t0, hidden: drawer ? drawer.hidden : null});
})()
"""


def measure_control_center(home: Path) -> dict[str, Any]:
    chrome = shutil.which("google-chrome") or shutil.which("chromium") or shutil.which("chromium-browser")
    if not chrome:
        return {"available": False, "reason": "no chrome"}
    try:
        import urllib.request

        sys.path.insert(0, str(REPO / "src"))
        from sios.ui.web_shell import BreathShellServer
    except Exception as exc:  # pragma: no cover
        return {"available": False, "reason": str(exc)[:200]}
    os.environ["SIOS_HOME"] = str(home / "cc_state")
    srv = BreathShellServer(host="127.0.0.1", port=0)
    try:
        srv.start()
    except Exception:
        try:
            import threading

            threading.Thread(target=srv.serve_forever, daemon=True).start()
        except Exception as exc:
            return {"available": False, "reason": str(exc)[:200]}
    url = srv.launch_url() if hasattr(srv, "launch_url") else f"http://127.0.0.1:{srv.port}/"
    port = 9333 + (os.getpid() % 500)
    prof = tempfile.mkdtemp(prefix="u128-chrome-")
    ch = subprocess.Popen([chrome, "--headless=new", "--no-sandbox", "--disable-gpu", f"--remote-debugging-port={port}",
                           f"--user-data-dir={prof}", "about:blank"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        ws_url = ""
        for _ in range(60):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/json", timeout=2) as r:
                    tabs = json.loads(r.read().decode())
                pages = [t for t in tabs if t.get("type") == "page"]
                if pages:
                    ws_url = pages[0]["webSocketDebuggerUrl"]
                    break
            except Exception:
                time.sleep(0.5)
        if not ws_url:
            return {"available": False, "reason": "chrome debug port not ready"}
        return _cc_via_cdp(ws_url, url)
    finally:
        ch.terminate()
        try:
            ch.wait(timeout=5)
        except subprocess.TimeoutExpired:
            ch.kill()
        shutil.rmtree(prof, ignore_errors=True)
        try:
            srv.stop()
        except Exception:
            pass


def _cc_via_cdp(ws_url: str, url: str) -> dict[str, Any]:
    import base64
    import socket as sk
    from urllib.parse import urlparse

    u = urlparse(ws_url)
    s = sk.create_connection((u.hostname, u.port), timeout=20)
    key = base64.b64encode(os.urandom(16)).decode()
    s.sendall((f"GET {u.path} HTTP/1.1\r\nHost: {u.hostname}:{u.port}\r\nUpgrade: websocket\r\n"
               f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
    buf = b""
    while b"\r\n\r\n" not in buf:
        buf += s.recv(4096)
    state = {"buf": buf.split(b"\r\n\r\n", 1)[1]}

    def send(obj: dict[str, Any]) -> None:
        data = json.dumps(obj).encode()
        mask = os.urandom(4)
        n = len(data)
        hdr = bytes([0x81])
        if n < 126:
            hdr += bytes([0x80 | n])
        elif n < 65536:
            hdr += bytes([0x80 | 126]) + n.to_bytes(2, "big")
        else:
            hdr += bytes([0x80 | 127]) + n.to_bytes(8, "big")
        s.sendall(hdr + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    def recv() -> dict[str, Any]:
        def rd(n: int) -> bytes:
            while len(state["buf"]) < n:
                chunk = s.recv(65536)
                if not chunk:
                    raise OSError("closed")
                state["buf"] += chunk
            out, state["buf"] = state["buf"][:n], state["buf"][n:]
            return out

        msg = b""
        while True:
            h = rd(2)
            ln = h[1] & 0x7F
            if ln == 126:
                ln = int.from_bytes(rd(2), "big")
            elif ln == 127:
                ln = int.from_bytes(rd(8), "big")
            msg += rd(ln)
            if h[0] & 0x80:
                return json.loads(msg.decode())

    mid = {"n": 0}

    def call(method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        mid["n"] += 1
        send({"id": mid["n"], "method": method, "params": params or {}})
        while True:
            m = recv()
            if m.get("id") == mid["n"]:
                return m

    call("Page.enable")
    results = []
    loads = []
    for _ in range(7):
        t0 = time.perf_counter()
        call("Page.navigate", {"url": url})
        for _ in range(100):
            r = call("Runtime.evaluate", {"expression": "!!document.getElementById('btn-control-center')", "returnByValue": True})
            if r.get("result", {}).get("result", {}).get("value") is True:
                break
            time.sleep(0.1)
        loads.append((time.perf_counter() - t0) * 1000)
        time.sleep(1.0)
        r = call("Runtime.evaluate", {"expression": CC_JS, "awaitPromise": True, "returnByValue": True})
        val = r.get("result", {}).get("result", {}).get("value")
        try:
            results.append(json.loads(val))
        except Exception:
            results.append({"error": str(val)[:200]})
    s.close()
    opens = [x["open_ms"] for x in results if isinstance(x.get("open_ms"), (int, float))]
    return {
        "available": bool(opens),
        "open_ms_median": round(statistics.median(opens), 1) if opens else None,
        "page_ready_ms_median": round(statistics.median(loads), 1),
        "runs": results,
    }


def run_host(args: argparse.Namespace) -> dict[str, Any]:
    work = Path(tempfile.mkdtemp(prefix="u128-bench-", dir=args.tmp))
    out: dict[str, Any] = {"mode": "host", "cpus": os.cpu_count(), "python": sys.version.split()[0]}
    try:
        out["calibration_ms"] = calibration_loop()
        out["cli_import_ms"] = measure_import()
        out["chat_mock"] = measure_chat(work / "chat", {"SIOS_LLM": "mock"})
        out["agent_mock"] = measure_agent(work / "chat", "mock", {"SIOS_LLM": "mock"}, reps=3)
        if not args.skip_model:
            out["chat_local_model"] = measure_local_model(work / "chatm")
        out["nearby_service"] = measure_nearby(work, args.service_seconds)
        out["addon_fetch_guard"] = measure_addon_guard(work)
        out["indexer"] = measure_indexer(work)
        out["prewarm"] = measure_prewarm(work)
        if not args.skip_cc:
            out["control_center"] = measure_control_center(work)
        if not args.skip_voice:
            out["voice"] = measure_voice()
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return out


def _guest_ready_marker(timeout_s: float = 240.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        txt = _read("/tmp/sios-session-ready").strip()
        if txt.startswith("ready"):
            up = None
            if "uptime=" in txt:
                try:
                    up = float(txt.split("uptime=", 1)[1].split()[0])
                except ValueError:
                    up = None
            return {"marker": txt, "glass_ready_uptime_s": up, "seen_at_uptime_s": float(_read("/proc/uptime").split()[0])}
        time.sleep(0.5)
    return {"marker": "", "glass_ready_uptime_s": None}


def _guest_idle(seconds: float) -> dict[str, Any]:
    procs = sios_processes()
    pids = [p["pid"] for p in procs]
    t0 = time.monotonic()
    tot0, idle0 = cpu_totals()
    c0 = {pid: proc_ticks(pid) for pid in pids}
    x0 = {pid: proc_ctxt(pid) for pid in pids}
    sx0 = system_ctxt()
    time.sleep(seconds)
    dt = time.monotonic() - t0
    tot1, idle1 = cpu_totals()
    sx1 = system_ctxt()
    busy = 0.0
    if tot1 > tot0:
        busy = (1.0 - (idle1 - idle0) / (tot1 - tot0)) * 100.0
    per = []
    sios_wake = 0
    for p in procs:
        pid = p["pid"]
        if not Path(f"/proc/{pid}").exists():
            continue
        c1 = proc_ticks(pid)
        x1 = proc_ctxt(pid)
        rss, pss = proc_mem_kb(pid)
        sios_wake += max(0, x1 - x0[pid])
        per.append({
            "cmd": p["cmd"],
            "rss_mib": round(rss / 1024, 2),
            "pss_mib": round(pss / 1024, 2),
            "cpu_pct_one_core": round((c1 - c0[pid]) / CLK / dt * 100, 2),
            "wakeups_per_s": round((x1 - x0[pid]) / dt, 2),
        })
    return {
        "sample_s": round(dt, 1),
        "idle_cpu_busy_pct": round(busy, 2),
        "system_ctxt_per_s": round((sx1 - sx0) / dt, 1),
        "sios_wakeups_per_s": round(sios_wake / dt, 2),
        "sios_rss_mib": round(sum(x["rss_mib"] for x in per), 2),
        "sios_pss_mib": round(sum(x["pss_mib"] for x in per), 2),
        "processes": sorted(per, key=lambda d: -d["pss_mib"]),
        "memory": mem_used_mib(),
    }


def _guest_units() -> dict[str, str]:
    out: dict[str, str] = {}
    env = dict(os.environ)
    env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    for unit in ("sios-nearby.service",):
        p = subprocess.run(["systemctl", "--user", "is-active", unit], capture_output=True, text=True, env=env)
        out[unit] = (p.stdout or p.stderr).strip()
    for unit in ("ollama.service",):
        p = subprocess.run(["systemctl", "is-active", unit], capture_output=True, text=True)
        out[unit] = (p.stdout or p.stderr).strip()
    p = subprocess.run(["systemd-analyze"], capture_output=True, text=True)
    out["systemd_analyze"] = (p.stdout or "").strip()[:200]
    return out


def _tier_info() -> dict[str, Any]:
    try:
        from sios.hardware import classify_tier, detect_hardware

        hw = detect_hardware()
        return {"tier": classify_tier(hw), "ram_mb": getattr(hw, "ram_mb", None), "cores": getattr(hw, "cpu_cores", None)}
    except Exception as exc:
        return {"error": str(exc)[:120]}


def run_guest(args: argparse.Namespace) -> dict[str, Any]:
    out: dict[str, Any] = {"mode": "guest", "cpus": os.cpu_count()}
    out["ready"] = _guest_ready_marker()
    out["tier"] = _tier_info()
    time.sleep(args.settle)
    out["idle"] = _guest_idle(args.idle_seconds)
    out["units"] = _guest_units()
    out["calibration_ms"] = calibration_loop()
    out["cli_import_ms"] = measure_import()
    home = Path(tempfile.mkdtemp(prefix="u128-guest-"))
    try:
        out["chat_mock"] = measure_chat(home / "chat", {"SIOS_LLM": "mock"})
        out["agent_mock"] = measure_agent(home / "chat", "mock", {"SIOS_LLM": "mock"}, reps=3)
        out["nearby_service"] = measure_nearby(home, min(args.service_seconds, 20.0))
        out["addon_fetch_guard"] = measure_addon_guard(home)
        out["indexer"] = measure_indexer(home)
        out["prewarm"] = measure_prewarm(home)
        if not args.skip_cc:
            out["control_center"] = measure_control_center(home)
    finally:
        shutil.rmtree(home, ignore_errors=True)
    out["after_memory"] = mem_used_mib()
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path, default=None)
    ap.add_argument("--guest", action="store_true")
    ap.add_argument("--skip-voice", action="store_true")
    ap.add_argument("--skip-model", action="store_true")
    ap.add_argument("--skip-cc", action="store_true")
    ap.add_argument("--service-seconds", type=float, default=20.0)
    ap.add_argument("--tmp", default=None)
    ap.add_argument("--settle", type=float, default=20.0)
    ap.add_argument("--idle-seconds", type=float, default=60.0)
    args = ap.parse_args()
    if args.guest:
        res = run_guest(args)
    else:
        res = run_host(args)
    text = json.dumps(res, indent=2)
    if args.out:
        args.out.write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
