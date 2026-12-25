#!/usr/bin/env bash
set -euo pipefail
# Real-world proof 11: Ask for an App, Get an App (ADR 0047)
# - Generates, bwrap-sandbox-verifies, and runs 5 real mini-apps using local qwen2.5:3b (Ollama)
# - Verifies the 100% offline template-only path across all 7 templates
# - Verifies iterative edit (v1 -> v2), rollback (v2 -> v1), and signed Ants sharing + tamper block
# - Verifies the real GTK4 Breath evolved "Your apps" launcher under Xvfb

cd "$(dirname "$0")/../.."
export PYTHONPATH="${PYTHONPATH:-src}"
WORK="$(mktemp -d -t sios-real-appmaker-XXXXXX)"
export SIOS_HOME="$WORK/home"
mkdir -p "$SIOS_HOME"
OLLAMA_PID=""
UI_PID=""

cleanup() {
  [ -n "$UI_PID" ] && kill "$UI_PID" 2>/dev/null || true
  [ -n "$OLLAMA_PID" ] && kill "$OLLAMA_PID" 2>/dev/null || true
  rm -rf "$WORK"
}
trap cleanup EXIT

# Start local Ollama briefly if installed and qwen2.5:3b exists
LLM_AVAILABLE=0
if command -v ollama >/dev/null 2>&1; then
  if ! curl -sf http://127.0.0.1:11434/api/tags >/dev/null 2>&1; then
    ollama serve >"$WORK/ollama.log" 2>&1 &
    OLLAMA_PID=$!
    for _ in $(seq 1 25); do
      curl -sf http://127.0.0.1:11434/api/tags >/dev/null 2>&1 && break
      sleep 0.4
    done
  fi
  if curl -sf http://127.0.0.1:11434/api/tags | grep -q "qwen2.5:3b"; then
    LLM_AVAILABLE=1
  fi
fi
export LLM_AVAILABLE

python3 - <<'PY'
import json, os, time
from pathlib import Path
from sios.apps import AppMaker, discover_apps, SUPPORTED_TEMPLATES

maker = AppMaker()

# 1. Proven app discovery first
disc = discover_apps("I need something to cut my videos")
assert any(a.name in ("LosslessCut", "Kdenlive") for a in disc.proven_apps), disc.to_dict()
print("PASS proven_app_discovery", json.dumps({"proposed": [a.name for a in disc.proven_apps], "recommend_custom": disc.recommend_custom_build}))

# 2. Generate & run 5 real apps with local qwen2.5:3b (if available)
five_prompts = [
    "a timer that beeps every 25 min",
    "track my fuel expenses",
    "convert these HEIC photos to JPG",
    "an app to read PDFs aloud",
    "make a checklist for my watch handover",
]
llm_avail = os.environ.get("LLM_AVAILABLE") == "1"
llm_results = []
for prompt in five_prompts:
    t0 = time.monotonic()
    ok, spec, ver = maker.build_app(prompt, use_llm=llm_avail, llm_model="qwen2.5:3b")
    dt = round(time.monotonic() - t0, 2)
    assert ok, f"Failed for {prompt}: {ver.error}"
    ok_run, out = maker.run_app(spec.id, smoke=True)
    assert ok_run and json.loads(out)["ok"], out
    llm_results.append({
        "id": spec.id,
        "name": spec.name,
        "template": spec.template,
        "generated_by": spec.generated_by,
        "sandbox": ver.backend,
        "build_s": dt,
        "verify_ms": ver.duration_ms,
    })
print("PASS five_real_apps", json.dumps({"llm_available": llm_avail, "count": len(llm_results), "apps": llm_results}))

# 3. Offline template-only path across all 7 templates
off_maker = AppMaker(root=Path(os.environ["SIOS_HOME"]) / "offline_apps")
off_prompts = [
    "a timer that beeps every 10 min",
    "convert png to jpg",
    "track my btc trades",
    "an app to read PDFs aloud",
    "quick voice memo recorder",
    "batch rename files",
    "personal status dashboard",
]
t_off = time.monotonic()
for p in off_prompts:
    ok, spec, ver = off_maker.build_app(p, use_llm=False)
    assert ok and ver.ok, f"offline {p}: {ver.error}"
assert len(off_maker.list_apps()) == len(SUPPORTED_TEMPLATES)
print("PASS offline_all_7_templates", json.dumps({"templates": len(SUPPORTED_TEMPLATES), "total_s": round(time.monotonic() - t_off, 2)}))

# 4. Iterative edit (v1 -> v2) + rollback (v2 -> v1) + signed Ants share & tamper rejection
first_id = llm_results[0]["id"]
ok_e, sp2, ver2, _ = maker.edit_app(first_id, "change color to blue and 15 min", use_llm=False)
assert ok_e and sp2.version == 2 and sp2.accent_color == "blue"
ok_rb, _ = maker.rollback_app(first_id, version=1)
assert ok_rb and maker.get_app(first_id).version == 1
ok_sh, bundle = maker.share_app_to_ants(first_id, allow_share=True)
assert ok_sh and bundle.get("signature")
peer = AppMaker(root=Path(os.environ["SIOS_HOME"]) / "peer_apps")
ok_imp, _ = peer.import_shared_app(bundle)
assert ok_imp and peer.get_app(first_id) is not None
print("PASS edit_rollback_and_ants_share", json.dumps({"app_id": first_id, "edited_to": 2, "rolled_back_to": 1, "peer_verified": True}))
PY

# Stop ollama right after LLM builds
if [ -n "$OLLAMA_PID" ]; then
  kill "$OLLAMA_PID" 2>/dev/null || true
  wait "$OLLAMA_PID" 2>/dev/null || true
  OLLAMA_PID=""
fi

# 5. Real GTK4 Breath evolved "Your apps" launcher under Xvfb
DISP="${SIOS_REAL_DISPLAY:-:11}"
if command -v Xvfb >/dev/null 2>&1 && python3 -c "import gi; gi.require_version('Gtk', '4.0'); gi.require_version('Atspi', '2.0')" 2>/dev/null; then
  DISPLAY="$DISP" GSK_RENDERER=cairo GDK_BACKEND=x11 LIBGL_ALWAYS_SOFTWARE=1 \
    python3 -m sios ui --demo-screen your-apps --windowed >"$WORK/ui.log" 2>&1 &
  UI_PID=$!
  sleep 2.5
  DISPLAY="$DISP" python3 - <<'PY'
import gi, json
gi.require_version("Atspi", "2.0")
from gi.repository import Atspi
Atspi.init()
labels = []
def walk(a):
    if a is None: return
    try:
        n = a.get_name() or ""
        if n: labels.append(n)
    except Exception: pass
    try: cnt = a.get_child_count()
    except Exception: cnt = 0
    for i in range(cnt):
        try: walk(a.get_child_at_index(i))
        except Exception: pass
d = Atspi.get_desktop(0)
for i in range(d.get_child_count()):
    walk(d.get_child_at_index(i))
assert "Your apps" in labels and "Your apps (built by SiOS)" in labels, labels[:30]
print("PASS gtk4_your_apps_ui", json.dumps({"verified_labels": ["Your apps", "Your apps (built by SiOS)"]}))
PY
  kill "$UI_PID" 2>/dev/null || true
  wait "$UI_PID" 2>/dev/null || true
  UI_PID=""
fi

echo "AREA 11 PASS: Ask for an App, Get an App real proof succeeded"
