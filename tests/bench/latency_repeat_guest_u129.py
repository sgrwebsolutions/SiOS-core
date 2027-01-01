"""Upgrade 129 repeated guest latency benchmark for the weak VM (ADR 0201).

Usage inside the installed guest: python3 latency_repeat_guest_u129.py REPS
"""
import json, os, statistics, subprocess, sys, tempfile, time
from pathlib import Path
reps = int(sys.argv[1]) if len(sys.argv) > 1 else 7
work = Path(tempfile.mkdtemp(prefix="u129-guest-"))
env = dict(os.environ, PYTHONPATH="/opt/sios/src", SIOS_LLM="mock", SIOS_COMFORT="off", SIOS_HOME=str(work))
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
    "print('CHAT %.1f %.1f %.1f' % ((t1-t0)*1000, (t2-t1)*1000, (t3-t2)*1000))\n"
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
    "print('AGENT %.1f %.1f %.1f' % ((t1-t0)*1000, (t2-t1)*1000, (t3-t2)*1000))\n"
)
idx = work / "files"; idx.mkdir()
for i in range(300):
    (idx / ("note_%03d.txt" % i)).write_text("ProjectAlpha note %d about files and folders\n" % i * 20)
INDEX = (
    "import time, sys\n"
    "from sios.files.index import LocalFileIndex\n"
    "t0 = time.perf_counter()\n"
    "ix = LocalFileIndex(base_dir=sys.argv[2])\n"
    "r = ix.index_directory(sys.argv[1])\n"
    "print('IDX %.1f' % ((time.perf_counter()-t0)*1000))\n"
)
def run(code, *a):
    p = subprocess.run([sys.executable, "-c", code, *a], env=env, capture_output=True, text=True, timeout=900)
    return p.stdout
res = {"chat_import": [], "chat_first": [], "chat_warm": [], "agent_build": [], "agent_first": [], "index": [], "cli_import": []}
for k in range(reps):
    ln = [l for l in run(CHAT, str(work)).splitlines() if l.startswith("CHAT ")][0].split()
    res["chat_import"].append(float(ln[1])); res["chat_first"].append(float(ln[2])); res["chat_warm"].append(float(ln[3]))
    ln = [l for l in run(AGENT).splitlines() if l.startswith("AGENT ")][0].split()
    res["agent_build"].append(float(ln[1])); res["agent_first"].append(float(ln[2]))
    ln = [l for l in run(INDEX, str(idx), str(work / ("i%d" % k))).splitlines() if l.startswith("IDX ")][0].split()
    res["index"].append(float(ln[1]))
    t0 = time.perf_counter(); run("import sios.cli\n"); res["cli_import"].append(round((time.perf_counter()-t0)*1000, 1))
out = {}
for k, v in res.items():
    out[k] = {"median": round(statistics.median(v), 1), "min": round(min(v), 1), "max": round(max(v), 1), "vals": v}
out["version"] = ""
try:
    out["version"] = open("/opt/sios/src/sios/__init__.py").read().count("\n")
except Exception:
    pass
print("U129JSON " + json.dumps(out))
