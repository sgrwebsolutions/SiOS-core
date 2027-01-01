#!/usr/bin/env python3
"""Upgrade 129 repeated latency benchmark (ADR 0201).

Usage: python3 tests/bench/latency_repeat_u129.py REPO REPS OUT.json
Runs fresh child processes for the cold rules-only chat, the mock agent, the
300-file indexer and the CLI import, and reports median/min/max per metric.
"""
import json, os, statistics, subprocess, sys, tempfile, time
from pathlib import Path

repo = Path(sys.argv[1]); reps = int(sys.argv[2]); out = sys.argv[3]
env0 = dict(os.environ, PYTHONPATH=str(repo / "src"), SIOS_LLM="mock", SIOS_COMFORT="off")
work = Path(tempfile.mkdtemp(prefix="u129-rep-"))
idx = work / "files"; idx.mkdir()
for i in range(300):
    (idx / f"note_{i:03d}.txt").write_text(f"ProjectAlpha note {i} about files and folders\n" * 20)

CHAT = (
    "import time, sys\n"
    "from pathlib import Path\n"
    "t0 = time.perf_counter()\n"
    "from sios.core.chat_router import route_chat_message\n"
    "t1 = time.perf_counter()\n"
    "r = route_chat_message('what is my disk space', base_dir=Path(sys.argv[1]))\n"
    "t2 = time.perf_counter()\n"
    "r2 = route_chat_message('what time is it', base_dir=Path(sys.argv[1]))\n"
    "t3 = time.perf_counter()\n"
    "print('CHAT %.2f %.2f %.2f' % ((t1-t0)*1000, (t2-t1)*1000, (t3-t2)*1000))\n"
)
AGENT = (
    "import time, sys\n"
    "t0 = time.perf_counter()\n"
    "from sios.agent import build_agent\n"
    "a = build_agent(mock=True)\n"
    "t1 = time.perf_counter()\n"
    "r = a.handle('tell me a short joke about computers')\n"
    "t2 = time.perf_counter()\n"
    "r2 = a.handle('why is the sky blue')\n"
    "t3 = time.perf_counter()\n"
    "print('AGENT %.2f %.2f %.2f' % ((t1-t0)*1000, (t2-t1)*1000, (t3-t2)*1000))\n"
)
INDEX = (
    "import time, sys\n"
    "from sios.files.index import LocalFileIndex\n"
    "t0 = time.perf_counter()\n"
    "ix = LocalFileIndex(base_dir=sys.argv[2])\n"
    "r = ix.index_directory(sys.argv[1])\n"
    "print('IDX %.2f' % ((time.perf_counter()-t0)*1000))\n"
)
CLI = "import sios.cli\n"

def run(code, *args):
    env = dict(env0, SIOS_HOME=str(work / "home"))
    p = subprocess.run([sys.executable, "-c", code, *args], env=env, capture_output=True, text=True, timeout=600, cwd=str(repo))
    return p.stdout

res = {"repo": str(repo), "chat_import": [], "chat_first": [], "chat_warm": [], "agent_build": [], "agent_first": [], "agent_second": [], "index": [], "cli_import": []}
for k in range(reps):
    o = run(CHAT, str(work / "home"))
    ln = [l for l in o.splitlines() if l.startswith("CHAT ")][0].split()
    res["chat_import"].append(float(ln[1])); res["chat_first"].append(float(ln[2])); res["chat_warm"].append(float(ln[3]))
    o = run(AGENT)
    ln = [l for l in o.splitlines() if l.startswith("AGENT ")][0].split()
    res["agent_build"].append(float(ln[1])); res["agent_first"].append(float(ln[2])); res["agent_second"].append(float(ln[3]))
    o = run(INDEX, str(idx), str(work / f"idx{k}"))
    ln = [l for l in o.splitlines() if l.startswith("IDX ")][0].split()
    res["index"].append(float(ln[1]))
    t0 = time.perf_counter(); run(CLI); res["cli_import"].append((time.perf_counter()-t0)*1000)
summ = {}
for k, v in res.items():
    if isinstance(v, list):
        summ[k] = {"median": round(statistics.median(v), 1), "min": round(min(v), 1), "max": round(max(v), 1), "n": len(v), "vals": [round(x, 1) for x in v]}
summ["repo"] = str(repo)
summ["load"] = os.getloadavg()
json.dump(summ, open(out, "w"), indent=1)
for k, v in summ.items():
    if isinstance(v, dict):
        print(k, v["median"], v["min"], v["max"], v["vals"])
