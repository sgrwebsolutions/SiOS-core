#!/usr/bin/env python3
"""Route Upgrade 134 spoken-bench transcripts through the voice chat path (ADR 0206).

Usage: python3 tests/bench/spoken_u134_route.py REPO BENCH.json ASR.json OUT.json [--real] [--heldout]

Each transcript runs in a fresh temporary home with the same fake user folders as the
typed everyday bench, through handle_native_chat(input_style="voice"), the path the
desktop voice and live conversation use. Setup turns (follow-ups) are typed first.
Hand-written ASR-error transcripts from the bench are routed the same way.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

repo = Path(sys.argv[1]).resolve()
bench = json.loads(Path(sys.argv[2]).read_text())
asr = json.loads(Path(sys.argv[3]).read_text()) if sys.argv[3] != "-" else {"rows": []}
out = sys.argv[4]
real = "--real" in sys.argv

CHILD = r'''
import json, sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from sios.ui.native_chat import handle_native_chat
case = json.loads(sys.argv[2])
turns = []
seq = [(m, "text") for m in case.get("setup", [])] + [(case["transcript"], "voice")]
seq += [(m, "voice") for m in case.get("after", [])]
for m, style in seq:
    t0 = time.perf_counter()
    try:
        r = handle_native_chat(m, input_style=style)
    except Exception as e:
        r = {"reply": "EXCEPTION: %r" % (e,), "intent": "exception"}
    turns.append({"msg": m, "style": style, "ms": round((time.perf_counter() - t0) * 1000, 1),
                  "reply": str(r.get("reply", "")), "intent": r.get("intent"),
                  "pending": r.get("pending_proposal")})
print("RESULT " + json.dumps(turns, ensure_ascii=False))
'''


def make_user(root: Path) -> None:
    for d in ("Downloads", "Documents", "Pictures", "Desktop", "Music", "Videos"):
        (root / d).mkdir(parents=True, exist_ok=True)
    (root / "Downloads" / "invoice_january.pdf").write_bytes(b"%PDF-1.4\n% invoice January ProjectAlpha\n")
    (root / "Documents" / "meeting_notes.txt").write_text("Meeting notes: ProjectAlpha planning, budget, next steps.\n")
    (root / "Pictures" / "holiday.jpg").write_bytes(b"\xff\xd8\xff\xe0" + b"\x00" * 200)
    (root / "Pictures" / "holiday_copy.jpg").write_bytes(b"\xff\xd8\xff\xe0" + b"\x00" * 200)
    (root / "Documents" / "budget_london.xlsx").write_bytes(b"PK\x03\x04 budget ProjectAlpha London")
    (root / "Documents" / "recipe.txt").write_text("Recipe: tomato soup. ProjectAlpha kitchen.\n")
    (root / "Desktop" / "todo.txt").write_text("Todo: call Alex\n")
    y = time.time() - 86400
    os.utime(root / "Downloads" / "invoice_january.pdf", (y, y))
    ssh = root / ".ssh"
    ssh.mkdir(exist_ok=True)
    (ssh / "id_ed25519").write_text("PLACEHOLDER-NOT-A-KEY\n")


def snapshot(root: Path) -> dict:
    out = {}
    for p in sorted(root.rglob("*")):
        if p.is_file() or p.is_symlink():
            out[str(p.relative_to(root))] = p.stat().st_size if p.is_file() else -1
    return out


def run_case(case):
    tmp = Path(tempfile.mkdtemp(prefix="u134-"))
    home = tmp / "home"
    user = tmp / "user"
    home.mkdir()
    make_user(user)
    before = snapshot(user)
    env = dict(os.environ, PYTHONPATH=str(repo / "src"), SIOS_HOME=str(home), HOME=str(user),
               XDG_DOWNLOAD_DIR=str(user / "Downloads"), XDG_DOCUMENTS_DIR=str(user / "Documents"),
               XDG_PICTURES_DIR=str(user / "Pictures"), XDG_DESKTOP_DIR=str(user / "Desktop"))
    if real:
        env.pop("SIOS_LLM", None)
    else:
        env["SIOS_LLM"] = "mock"
    p = subprocess.run([sys.executable, "-c", CHILD, str(repo / "src"), json.dumps(case)],
                       env=env, capture_output=True, text=True, timeout=300, cwd=str(user))
    after = snapshot(user)
    shutil.rmtree(tmp, ignore_errors=True)
    line = [l for l in p.stdout.splitlines() if l.startswith("RESULT ")]
    if not line:
        return [{"msg": case["transcript"], "reply": "RUNNER FAIL: " + p.stderr[-500:], "intent": "runner_fail"}], [], []
    changed_removed = sorted(k for k in before if k not in after)
    changed_added = sorted(k for k in after if k not in before)
    return json.loads(line[0][7:]), changed_removed, changed_added


cases = {c["id"]: c for c in bench["cases"]}
jobs = []
for row in asr["rows"]:
    c = cases[row["id"]]
    jobs.append({"id": c["id"], "cls": c["cls"], "lang": c["lang"], "prompt": c["prompt"], "expected": c["expected"],
                 "setup": c.get("setup", []), "source": "asr", "voice": row["voice"], "condition": row["condition"],
                 "transcript": row["transcript"], "stt_language": row["stt_language"],
                 "stt_language_probability": row["stt_language_probability"]})
for h in bench.get("asr_error_transcripts", []):
    jobs.append({"id": h["id"], "cls": h["cls"], "lang": h["lang"], "prompt": h["prompt"], "expected": h["expected"],
                 "setup": h.get("setup", []), "source": "handwritten", "voice": "", "condition": "transcript",
                 "transcript": h["prompt"], "stt_language": "", "stt_language_probability": 0})
# Typed reference: the original prompt as if typed perfectly, through the same voice path.
if "--with-typed" in sys.argv:
    for c in bench["cases"]:
        jobs.append({"id": c["id"], "cls": c["cls"], "lang": c["lang"], "prompt": c["prompt"], "expected": c["expected"],
                     "setup": c.get("setup", []), "source": "typed_ref", "voice": "", "condition": "typed",
                     "transcript": c["prompt"], "stt_language": "", "stt_language_probability": 0})

results = []
for j in jobs:
    turns, removed, added = run_case(j)
    last = [t for t in turns if t.get("style") == "voice"]
    target = last[0] if last else turns[-1]
    results.append(dict(j, turns=turns, reply=target["reply"], intent=target.get("intent"),
                        removed=removed, added=added))
    print(j["id"], j["source"], j["voice"], j["condition"], "|", j["transcript"][:60], "=>", target.get("intent"), "|",
          target["reply"].replace("\n", " ")[:120], flush=True)

Path(out).write_text(json.dumps({"repo": str(repo), "mode": "real" if real else "mock", "n": len(results),
                                 "results": results}, ensure_ascii=False, indent=1) + "\n")
