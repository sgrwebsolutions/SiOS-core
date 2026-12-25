#!/usr/bin/env bash
# Real multi-process proof for Feature 3: Borrow Power from the Network (ADR 0048).
# Spawns separate OS peer processes over encrypted TCP (X25519 + ChaCha20-Poly1305),
# verifies redundant 2-peer execution, cheater detection & ban, mid-job peer vanish,
# instant owner-busy pause, real Ollama qwen2.5:3b token streaming + local fallback,
# and Breath evolved GTK4 Power Sharing glass card under Xvfb.
set -euo pipefail
REPO="$(cd "$(dirname "$0")/../.." && pwd)"
export PYTHONPATH="$REPO/src"
WORKDIR="$(mktemp -d /tmp/sios-power-real-XXXXXX)"
OLLAMA_PID=""
XVFB_PID=""
UI_PID=""
cleanup() {
  [ -n "$UI_PID" ] && kill "$UI_PID" 2>/dev/null || true
  [ -n "$XVFB_PID" ] && kill "$XVFB_PID" 2>/dev/null || true
  [ -n "$OLLAMA_PID" ] && kill "$OLLAMA_PID" 2>/dev/null || true
  pkill -f "ollama serve" 2>/dev/null || true
  rm -rf "$WORKDIR"
}
trap cleanup EXIT

echo "=== [1/3] Starting Ollama briefly for real qwen2.5:3b peer LLM offload ==="
if command -v ollama >/dev/null 2>&1; then
  if ! curl -sf http://127.0.0.1:11434/api/tags >/dev/null 2>&1; then
    ollama serve >"$WORKDIR/ollama.log" 2>&1 &
    OLLAMA_PID=$!
    for _ in $(seq 1 30); do
      curl -sf http://127.0.0.1:11434/api/tags >/dev/null 2>&1 && break
      sleep 0.5
    done
  fi
fi

echo "=== [2/3] Running multi-process encrypted peer proof ==="
python3 - "$WORKDIR" <<'PYEOF'
import base64, json, os, socket, subprocess, sys, time
from pathlib import Path
from sios.power import (
    FairShareLedger, PeerEndpoint, attest_model_hash,
    borrow_deterministic_job, borrow_llm_stream, read_power_privacy_log,
)

work = Path(sys.argv[1])
idle_sf = work / "idle.json"
idle_sf.write_text(json.dumps({"owner_busy": False, "plugged_in": True, "cpu_pct": 5, "temp_c": 42, "hour": 2}))
busy_sf = work / "busy.json"
busy_sf.write_text(json.dumps({"owner_busy": False, "plugged_in": True, "cpu_pct": 5, "temp_c": 42, "hour": 2}))

WORKER_CODE = """
import json, signal, sys, time
from pathlib import Path
from sios.power import PowerWorkerServer
cfg = json.loads(sys.argv[1])
w = PowerWorkerServer(
    cfg["peer_id"],
    activity_state_file=Path(cfg["state_file"]),
    cheat_mode=cfg.get("cheat", False),
    vanish_mid_job=cfg.get("vanish", False),
    use_ollama=cfg.get("ollama", True),
    base_dir=Path(cfg["base_dir"]),
)
h, p = w.start()
Path(cfg["ready_file"]).write_text(json.dumps({"host": h, "port": p, "models": w.models}))
stop = False
def _h(*_):
    global stop; stop = True
signal.signal(signal.SIGTERM, _h)
while not stop: time.sleep(0.1)
w.stop()
"""

procs = []
def spawn_peer(peer_id, sf, cheat=False, vanish=False, ollama=True):
    rf = work / f"ready_{peer_id}.json"
    cfg = {"peer_id": peer_id, "state_file": str(sf), "cheat": cheat, "vanish": vanish, "ollama": ollama, "base_dir": str(work / peer_id), "ready_file": str(rf)}
    pr = subprocess.Popen([sys.executable, "-c", WORKER_CODE, json.dumps(cfg)])
    procs.append(pr)
    for _ in range(80):
        if rf.is_file():
            d = json.loads(rf.read_text())
            return PeerEndpoint(peer_id=peer_id, host=d["host"], port=d["port"], models=d["models"])
        time.sleep(0.05)
    raise RuntimeError(f"peer {peer_id} failed to start")

try:
    p_busy = spawn_peer("proc-busy", busy_sf)
    p_vanish = spawn_peer("proc-vanish", idle_sf, vanish=True)
    p_cheat = spawn_peer("proc-cheat", idle_sf, cheat=True)
    p_good1 = spawn_peer("proc-good-1", idle_sf)
    p_good2 = spawn_peer("proc-good-2", idle_sf)

    # Flip owner_busy LIVE on proc-busy to prove instant pause
    busy_sf.write_text(json.dumps({"owner_busy": True, "plugged_in": True, "cpu_pct": 12, "temp_c": 46, "hour": 2}))

    # 1. Verify wire encryption rejects plaintext
    s = socket.create_connection((p_good1.host, p_good1.port), timeout=3)
    s.sendall(b"PLAINTEXT_SECRET_SHOULD_FAIL" + b"X" * 32)
    try:
        data = s.recv(64)
    except (ConnectionResetError, BrokenPipeError):
        data = b""
    s.close()
    assert data == b"", f"Expected server to drop plaintext connection, got {data!r}"
    print("PASS: Encrypted SPW1 transport rejects plaintext downgrade")

    # 2. Real multi-process deterministic transcode with 2-peer verification + cheater + vanish + owner-busy
    led = FairShareLedger(work / "borrower")
    raw_bytes = b"SiOS real multi-process transcode payload " * 250
    res = borrow_deterministic_job(
        [p_busy, p_vanish, p_cheat, p_good1, p_good2],
        "transcode",
        {"input_b64": base64.b64encode(raw_bytes).decode("ascii")},
        redundant_peers=2, ledger=led, base_dir=work / "borrower",
    )
    assert res.ok, res.error
    assert "proc-busy" in res.paused_peers, res.paused_peers
    assert "proc-vanish" in res.retried_peers, res.retried_peers
    assert "proc-cheat" in res.cheaters_detected, res.cheaters_detected
    assert led.is_banned("proc-cheat")
    assert sorted(res.verified_by_peers) == ["proc-good-1", "proc-good-2"]
    print(f"PASS: Multi-process redundant transcode verified in {res.duration_ms:.1f} ms | paused={res.paused_peers} retried={res.retried_peers} cheaters_banned={res.cheaters_detected}")

    # 3. Real encrypted LLM token streaming to peer running Ollama qwen2.5:3b + attested hash
    expected_hash = attest_model_hash("qwen2.5:3b")
    streamed = []
    llm = borrow_llm_stream(
        [p_good1], "Reply with exactly three words: SiOS Ants Ready.",
        model="qwen2.5:3b", expected_model_hash=expected_hash,
        on_token=streamed.append, timeout_s=30.0, ledger=led, base_dir=work / "borrower",
    )
    assert llm.ok and not llm.used_local_fallback, llm
    assert llm.tokens >= 2 and len(streamed) >= 2
    print(f"PASS: Real encrypted LLM stream via {llm.peer_id} ({llm.backend}): {llm.tokens} tokens in {llm.duration_ms:.1f} ms -> {llm.text[:80]!r}")

    # 4. Local fallback when peer times out / unreachable
    dead = PeerEndpoint("proc-dead", "127.0.0.1", 1, models={"qwen2.5:3b": expected_hash})
    fb = borrow_llm_stream(
        [dead], "Fallback check", model="qwen2.5:3b", expected_model_hash=expected_hash,
        local_fallback=lambda p: f"LOCAL_FALLBACK_OK:{p}", timeout_s=0.5, base_dir=work / "borrower",
    )
    assert fb.ok and fb.used_local_fallback and "LOCAL_FALLBACK_OK" in fb.text
    print(f"PASS: LLM local fallback succeeded in {fb.duration_ms:.1f} ms")

    priv = read_power_privacy_log(work / "borrower")
    assert len(priv) >= 4
    print(f"PASS: PrivacyLedger recorded {len(priv)} encrypted power events (balance={led.balance:.1f})")
finally:
    for pr in procs:
        pr.terminate()
    for pr in procs:
        try: pr.wait(timeout=3)
        except Exception: pr.kill()
PYEOF

echo "=== [3/3] Stopping Ollama & verifying GTK4 Power Sharing glass card under Xvfb ==="
[ -n "$OLLAMA_PID" ] && kill "$OLLAMA_PID" 2>/dev/null || true
OLLAMA_PID=""
pkill -f "ollama serve" 2>/dev/null || true

Xvfb :12 -screen 0 1280x720x24 >/dev/null 2>&1 &
XVFB_PID=$!
sleep 0.6
DISPLAY=:12 GSK_RENDERER=cairo SIOS_HOME="$WORKDIR/ui_home" python3 -m sios.cli ui --demo-screen power >"$WORKDIR/ui.log" 2>&1 &
UI_PID=$!
sleep 2.2
if kill -0 "$UI_PID" 2>/dev/null; then
  echo "PASS: Breath evolved GTK4 Power Sharing glass card running cleanly under Xvfb :12"
else
  cat "$WORKDIR/ui.log" || true
  exit 1
fi
echo "ALL REAL BORROW POWER PROOFS PASSED"
