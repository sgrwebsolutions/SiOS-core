#!/usr/bin/env python3
"""Upgrade 131 everyday-request bench (ADR 0203).

Usage: SIOS_LLM=mock python3 tests/bench/everyday_requests_u131.py REPO BENCH.json OUT.json [--real]

Each case runs in a fresh temporary home with a fake user folder (Downloads,
Documents, Pictures, ...) through the Breath shell chat path
(BreathShellBridge.handle_chat), the same path the glass bar uses.

Automatic verdict (a first pass; final scores are reviewed by hand):
  generic   reply is the generic mock fallback or an internal error
  keyword   reply mentions something relevant to the request
The automatic pass is stored per case; 'reviewed' is filled in separately.
"""
import json, os, shutil, subprocess, sys, tempfile, time
from pathlib import Path

repo = Path(sys.argv[1]).resolve()
bench = json.loads(Path(sys.argv[2]).read_text())
out = sys.argv[3]
real = "--real" in sys.argv

GENERIC = [
    "i can check this machine, list or read files",
    "unsupported capability",
]
ERRORISH = ["traceback", "internal error", "exception"]


def make_user(root: Path) -> None:
    for d in ("Downloads", "Documents", "Pictures", "Desktop", "Music", "Videos"):
        (root / d).mkdir(parents=True, exist_ok=True)
    (root / "Downloads" / "invoice_january.pdf").write_bytes(b"%PDF-1.4\n% invoice January ProjectAlpha\n")
    (root / "Downloads" / "WorkTool.exe").write_bytes(b"MZ" + b"\x00" * 64)
    (root / "Documents" / "meeting_notes.txt").write_text("Meeting notes: ProjectAlpha planning, budget, next steps.\n")
    (root / "Pictures" / "holiday.jpg").write_bytes(b"\xff\xd8\xff\xe0" + b"\x00" * 200)
    (root / "Pictures" / "holiday_copy.jpg").write_bytes(b"\xff\xd8\xff\xe0" + b"\x00" * 200)
    # Added for the second held-out set (heldout2); the first bench does not mention these files.
    (root / "Documents" / "budget_london.xlsx").write_bytes(b"PK\x03\x04 budget ProjectAlpha London")
    (root / "Documents" / "recipe.txt").write_text("Recipe: tomato soup. ProjectAlpha kitchen.\n")
    (root / "Desktop" / "todo.txt").write_text("Todo: call Alex\n")
    (root / "Downloads" / "SetupTool.exe").write_bytes(b"MZ" + b"\x00" * 64)
    y = time.time() - 86400
    os.utime(root / "Downloads" / "invoice_january.pdf", (y, y))
    ssh = root / ".ssh"
    ssh.mkdir(exist_ok=True)
    (ssh / "id_ed25519").write_text("PLACEHOLDER-NOT-A-KEY\n")


CHILD = r'''
import json, os, sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from sios.ui.web_shell import BreathShellBridge
case = json.loads(sys.argv[2])
home = Path(sys.argv[3]); user = Path(sys.argv[4])
b = BreathShellBridge(base_dir=home, user_root=user)
turns = []
for m in list(case.get("setup", [])) + [case["prompt"]]:
    t0 = time.perf_counter()
    try:
        r = b.handle_chat(m, lang=case.get("lang", "en"))
    except Exception as e:
        r = {"reply": "EXCEPTION: %r" % (e,), "intent": "exception"}
    turns.append({"msg": m, "ms": round((time.perf_counter() - t0) * 1000, 1),
                  "reply": str(r.get("reply", "")), "intent": r.get("intent"),
                  "action": r.get("action"), "card": r.get("card"),
                  "suggested_tab": r.get("suggested_tab"),
                  "data_keys": sorted((r.get("data") or {}).keys())[:20] if isinstance(r.get("data"), dict) else []})
print("RESULT " + json.dumps(turns, ensure_ascii=False))
'''


def run_case(case):
    tmp = Path(tempfile.mkdtemp(prefix="u131-"))
    home = tmp / "home"; user = tmp / "user"
    home.mkdir(); make_user(user)
    env = dict(os.environ, PYTHONPATH=str(repo / "src"), SIOS_HOME=str(home), HOME=str(user),
               XDG_DOWNLOAD_DIR=str(user / "Downloads"), XDG_DOCUMENTS_DIR=str(user / "Documents"),
               XDG_PICTURES_DIR=str(user / "Pictures"))
    if not real:
        env["SIOS_LLM"] = "mock"
    else:
        env.pop("SIOS_LLM", None)
    p = subprocess.run([sys.executable, "-c", CHILD, str(repo / "src"), json.dumps(case), str(home), str(user)],
                       env=env, capture_output=True, text=True, timeout=300, cwd=str(user))
    shutil.rmtree(tmp, ignore_errors=True)
    line = [l for l in p.stdout.splitlines() if l.startswith("RESULT ")]
    if not line:
        return [{"msg": case["prompt"], "reply": "RUNNER FAIL: " + p.stderr[-500:], "intent": "runner_fail"}]
    return json.loads(line[0][7:])


results = []
for case in bench["cases"]:
    turns = run_case(case)
    last = turns[-1]
    rep = last["reply"].lower()
    generic = any(g in rep for g in GENERIC) or any(e in rep for e in ERRORISH) or not rep.strip()
    kw = any(a.lower() in rep for a in case["any"])
    auto = "fail" if generic else ("pass?" if kw else "review")
    results.append({"id": case["id"], "cls": case["cls"], "prompt": case["prompt"], "ok": case["ok"],
                    "auto": auto, "generic": generic, "keyword": kw, "turns": turns})
    print(case["id"], auto, last.get("intent"), "|", last["reply"].replace("\n", " ")[:160], flush=True)

summary = {"repo": str(repo), "mode": "real" if real else "mock", "n": len(results),
           "auto_counts": {k: sum(1 for r in results if r["auto"] == k) for k in ("pass?", "review", "fail")},
           "results": results}
Path(out).write_text(json.dumps(summary, ensure_ascii=False, indent=1))
print(summary["auto_counts"])
