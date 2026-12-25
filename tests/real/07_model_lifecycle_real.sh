#!/usr/bin/env bash
set -euo pipefail
# Real-world proof 7: Model lifecycle (real small-model <-> qwen2.5:3b switch with real Ollama inference + knowledge transfer + rollback)
# Uses qwen2.5:0.5b if present locally, otherwise qwen2.5:1.5b; stops ollama cleanly if started here.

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
  ollama serve >/tmp/sios-real07-ollama.log 2>&1 &
  OLLAMA_PID=$!
  STARTED_OLLAMA=1
  for _ in $(seq 1 40); do
    curl -sf http://127.0.0.1:11434/api/tags >/dev/null 2>&1 && break
    sleep 0.25
  done
fi

MODELS="$(ollama list)"
if ! echo "$MODELS" | grep -q "qwen2.5:3b"; then
  echo "SKIP: qwen2.5:3b not pulled in Ollama"
  exit 0
fi

SMALL_MODEL=""
if echo "$MODELS" | grep -q "qwen2.5:0.5b"; then
  SMALL_MODEL="qwen2.5:0.5b"
elif echo "$MODELS" | grep -q "qwen2.5:1.5b"; then
  SMALL_MODEL="qwen2.5:1.5b"
else
  echo "SKIP: neither qwen2.5:0.5b nor qwen2.5:1.5b present locally"
  exit 0
fi

export PYTHONPATH="${PYTHONPATH:-src}"
python3 - "$SMALL_MODEL" <<'PY'
import json, os, shutil, sys, tempfile, time, urllib.request
from pathlib import Path

small_model = sys.argv[1]
work = Path(tempfile.mkdtemp(prefix="sios-real-models-"))
os.environ["SIOS_HOME"] = str(work / "sios_home")

from sios.brain.knowledge import (
    build_knowledge_context, collect_knowledge_inventory,
    verify_knowledge_transfer,
)
from sios.brain.manager import brain_status, rollback_model, switch_model
from sios.brain.tryout import query_ollama_ram_mb, unload_ollama_model
from sios.memory import remember

def ask_ollama(model: str, prompt: str) -> tuple[str, float]:
    t0 = time.perf_counter()
    req = urllib.request.Request(
        "http://127.0.0.1:11434/api/generate",
        data=json.dumps({"model": model, "prompt": prompt, "stream": False, "options": {"temperature": 0, "num_predict": 40}}).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=60) as r:
        data = json.loads(r.read().decode())
    return str(data.get("response", "")).strip(), (time.perf_counter() - t0) * 1000.0

try:
    # Seed real user memory facts that MUST survive model switch intact
    remember("favorite_editor", "neovim")
    remember("preferred_city", "Harbor City")

    # 1. Start on small_model -> real inference + collect knowledge inventory
    sw0 = switch_model(small_model, force=True)
    assert sw0.get("status") == "switched", f"Initial switch to {small_model} failed: {sw0}"
    ctx0 = build_knowledge_context("editor city")
    ans_sm, ms_sm = ask_ollama(small_model, f"Context:\n{ctx0}\n\nQuestion: What is the user's preferred city? Answer in 1 word.")
    ram_sm = query_ollama_ram_mb(small_model)
    inv_before = collect_knowledge_inventory()
    unload_ollama_model(small_model)
    print("PASS active_small", json.dumps({"model": small_model, "ms": round(ms_sm, 1), "ram_mb": ram_sm, "facts": inv_before.facts_count, "reply": ans_sm[:60]}))

    # 2. Switch small_model -> qwen2.5:3b with real knowledge transfer verification + real 3b inference
    t0 = time.perf_counter()
    sw1 = switch_model("qwen2.5:3b", force=True, reindex_for_model=True)
    sw_ms = (time.perf_counter() - t0) * 1000.0
    assert sw1.get("status") == "switched", f"Switch {small_model}->3b failed: {sw1}"
    report = verify_knowledge_transfer(inv_before, "qwen2.5:3b")
    assert report.ok, f"Knowledge transfer failed: {report}"
    ctx1 = build_knowledge_context("editor city")
    ans_3b, ms_3b = ask_ollama("qwen2.5:3b", f"Context:\n{ctx1}\n\nQuestion: What is the user's preferred city? Answer in 1 word.")
    ram_3b = query_ollama_ram_mb("qwen2.5:3b")
    assert "harborcity" in ans_3b.lower(), f"3b did not recall transferred knowledge: {ans_3b!r}"
    unload_ollama_model("qwen2.5:3b")
    print("PASS switch_small_to_3b", json.dumps({
        "from": small_model, "to": "qwen2.5:3b",
        "switch_ms": round(sw_ms, 1), "transfer_ok": report.ok,
        "preserved_stores": report.preserved_stores,
        "3b_ms": round(ms_3b, 1), "3b_ram_mb": ram_3b, "3b_reply": ans_3b[:60],
    }))

    # 3. Rollback 3b -> small_model and switch back to 3b
    rb = rollback_model(reason="real_lifecycle_proof")
    assert rb.get("status") == "rolled_back" and brain_status().get("active_model") == small_model, f"Rollback failed: {rb}"
    sw2 = switch_model("qwen2.5:3b", force=True)
    assert sw2.get("status") == "switched" and brain_status().get("active_model") == "qwen2.5:3b", f"Re-switch failed: {sw2}"
    print("PASS rollback_and_reswitch", json.dumps({"rolled_back_to": small_model, "final_active": brain_status().get("active_model")}))
finally:
    shutil.rmtree(work, ignore_errors=True)

print(f"AREA 7 PASS: real {small_model} <-> qwen2.5:3b model lifecycle & knowledge transfer succeeded")
PY
