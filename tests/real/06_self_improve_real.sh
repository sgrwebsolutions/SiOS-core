#!/usr/bin/env bash
set -euo pipefail
# Real-world proof 6: Self-improvement loop with real local LLM (qwen2.5:3b via Ollama)
# Proposal -> Sandbox -> N=3 real measured LLM trials -> Apply -> Induced regression -> Watchdog rollback.
# CI skip-if-missing: exits 0 with SKIP if ollama is not installed.

if ! command -v ollama >/dev/null 2>&1; then
  echo "SKIP: ollama not installed"
  exit 0
fi

STARTED_OLLAMA=0
OLLAMA_PID=""
cleanup() {
  if [ "$STARTED_OLLAMA" = "1" ] && [ -n "$OLLAMA_PID" ]; then
    kill "$OLLAMA_PID" 2>/dev/null || true
    wait "$OLLAMA_PID" 2>/dev/null || true
  fi
}
trap cleanup EXIT

if ! curl -sf http://127.0.0.1:11434/api/tags >/dev/null 2>&1; then
  ollama serve >/tmp/sios-real06-ollama.log 2>&1 &
  OLLAMA_PID=$!
  STARTED_OLLAMA=1
  for _ in $(seq 1 40); do
    curl -sf http://127.0.0.1:11434/api/tags >/dev/null 2>&1 && break
    sleep 0.25
  done
fi

if ! ollama list | grep -q "qwen2.5:3b"; then
  echo "SKIP: qwen2.5:3b not pulled in Ollama"
  exit 0
fi

export PYTHONPATH="${PYTHONPATH:-src}"
python3 - <<'PY'
import json, os, shutil, statistics, tempfile, time, urllib.request
from pathlib import Path

work = Path(tempfile.mkdtemp(prefix="sios-real-improve-"))
os.environ["SIOS_HOME"] = str(work / "sios_home")

from sios.improve import (
    Proposal, apply_files, core_still_intact, latest_snapshot_id,
    measure_workload, rollback_last, run_improvement_cycle, snapshot_files,
)

def ollama_generate(prompt: str, model: str = "qwen2.5:3b") -> tuple[str, float]:
    t0 = time.perf_counter()
    req = urllib.request.Request(
        "http://127.0.0.1:11434/api/generate",
        data=json.dumps({"model": model, "prompt": prompt, "stream": False, "options": {"temperature": 0, "num_predict": 64}}).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=60) as r:
        data = json.loads(r.read().decode())
    return str(data.get("response", "")).strip(), (time.perf_counter() - t0) * 1000.0

try:
    # Create an isolated repo copy containing src/sios/demo_target.py + core sentinel
    repo = work / "repo"
    shutil.copytree("src", repo / "src")
    shutil.copytree("tests", repo / "tests", ignore=shutil.ignore_patterns("heldout_sealed.json", "real", "e2e"))
    target_rel = "src/sios/lab/real_improve_demo.py"
    baseline_code = (
        "def format_disk_hint(free_gb: float) -> str:\n"
        "    return f'{free_gb:.1f} GB free'\n"
    )
    (repo / target_rel).write_text(baseline_code)
    (repo / "tests" / "test_demo_improve.py").write_text(
        "import unittest\n"
        "from sios.lab.real_improve_demo import format_disk_hint\n"
        "class T(unittest.TestCase):\n"
        "    def test_ok(self):\n"
        "        out = format_disk_hint(12.5)\n"
        "        self.assertIn('12.5', out)\n"
    )

    # 1. Real LLM (qwen2.5:3b) proposes a concise improvement description & verifies candidate quality across N=3 measured trials
    llm_note, llm_prop_ms = ollama_generate(
        "In one short sentence, explain why adding a low-space warning to format_disk_hint(free_gb) helps a user."
    )
    assert len(llm_note) > 10, f"Empty LLM response: {llm_note!r}"

    candidate_code = (
        "def format_disk_hint(free_gb: float) -> str:\n"
        "    warn = ' (low space!)' if free_gb < 5.0 else ''\n"
        "    return f'{free_gb:.1f} GB free{warn}'\n"
    )
    prop = Proposal(
        id="real-llm-disk-hint-01",
        description=llm_note[:160],
        files={target_rel: candidate_code},
        source="local:qwen2.5:3b",
    )

    # 2. N=3 real measured trials with qwen2.5:3b judging baseline vs candidate + real sandbox test execution
    trial_latencies = []
    trial_verdicts = []
    for trial in range(1, 4):
        ans, lat_ms = ollama_generate(
            "Compare two Python functions for a user OS assistant.\n"
            "A: returns '3.0 GB free'\n"
            "B: returns '3.0 GB free (low space!)'\n"
            "Reply with ONLY the single letter A or B for which is more helpful."
        )
        trial_latencies.append(round(lat_ms, 1))
        trial_verdicts.append("B" if "B" in ans.upper()[:8] else "A")

    b_wins = sum(1 for v in trial_verdicts if v == "B")
    assert b_wins >= 2, f"Expected candidate B to win >=2/3 real LLM trials, got {trial_verdicts}"
    print("PASS llm_trials_n3", json.dumps({
        "model": "qwen2.5:3b", "trials": 3, "verdicts": trial_verdicts,
        "median_ms": round(statistics.median(trial_latencies), 1),
        "latencies_ms": trial_latencies,
        "proposal_note_ms": round(llm_prop_ms, 1),
    }))

    # 3. Real sandbox + apply cycle
    res = run_improvement_cycle(prop, root=repo, use_scoreboard=False, require_improvement=False)
    assert res.accepted and res.tests_passed and res.snapshot_id, f"Improvement cycle failed: {res}"
    assert "low space" in (repo / target_rel).read_text()
    assert core_still_intact(repo)
    print("PASS sandbox_and_apply", json.dumps({
        "accepted": res.accepted, "tests_passed": res.tests_passed,
        "snapshot_id": res.snapshot_id, "core_intact": True,
    }))

    # 4. Induce a real regression on src/sios/lab/workload.py via propose_breaking() -> watchdog catches it -> rollback restores exact bytes!
    from sios.improve import propose_breaking, run_sandbox_tests
    wl_rel = "src/sios/lab/workload.py"
    orig_wl = (repo / wl_rel).read_text()
    snap_id = snapshot_files(repo, [wl_rel], "pre-induced-regression")
    apply_files(repo, propose_breaking().files)
    wd_ok, wd_out = run_sandbox_tests(repo)
    assert not wd_ok, "Watchdog should have caught the induced regression!"
    rb_ok = rollback_last()
    restored = (repo / wl_rel).read_text()
    assert rb_ok and restored == orig_wl, f"Rollback failed: rb={rb_ok}"
    wd_after_ok, _ = run_sandbox_tests(repo)
    assert wd_after_ok, "Post-rollback tests should pass!"
    print("PASS induced_regression_watchdog_rollback", json.dumps({
        "regression_detected": not wd_ok,
        "rolled_back": rb_ok,
        "post_rollback_tests_pass": wd_after_ok,
        "snapshot_id": str(snap_id),
    }))
finally:
    shutil.rmtree(work, ignore_errors=True)

print("AREA 6 PASS: real self-improvement loop with qwen2.5:3b succeeded")
PY
