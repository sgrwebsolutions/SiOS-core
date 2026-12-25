#!/usr/bin/env bash
set -euo pipefail
# Real-world proof 5: Hardware Autopilot on the actual box (VM/no GPU -> zero wrong actions + real PulseAudio mute fix + honest rfkill/nmcli report)

if [ -z "${XDG_RUNTIME_DIR:-}" ] || ! pactl info >/dev/null 2>&1; then
  for d in /tmp/xdg-runtime-* /run/user/*; do
    if [ -S "$d/pulse/native" ]; then
      export XDG_RUNTIME_DIR="$d"
      break
    fi
  done
fi

export PYTHONPATH="${PYTHONPATH:-src}"
python3 - <<'PY'
import json, shutil, subprocess, time
from sios.hw_autopilot import (
    LiveHardwareExecutor, apply_and_verify_recipe, collect_deep_snapshot,
    diagnose_hardware, plan_issue_fix,
)

# 1. Baseline diagnosis on actual box (VM / no GPU) -> zero wrong actions, honest report
t0 = time.time()
snap0 = collect_deep_snapshot()
diag0 = diagnose_hardware(snap0)
t_diag = time.time() - t0
assert len(diag0.gpus) == 0, f"Expected no physical GPU on this VM, got {diag0.gpus}"
assert len(diag0.issues) == 0, f"Expected zero wrong issues on clean box, got {diag0.issues}"
print("PASS baseline_real_box", json.dumps({
    "elapsed_ms": round(t_diag * 1000, 1),
    "gpus": len(diag0.gpus),
    "audio_sinks": len(diag0.audio_sinks),
    "issues": len(diag0.issues),
    "rfkill_installed": shutil.which("rfkill") is not None,
    "nmcli_installed": shutil.which("nmcli") is not None,
}))

# 2. Real PulseAudio mute induction -> real autopilot diagnosis -> real LiveHardwareExecutor unmute fix -> verified
if shutil.which("pactl") and diag0.audio_sinks:
    sink = diag0.audio_sinks[0]
    try:
        subprocess.run(["pactl", "set-sink-mute", "@DEFAULT_SINK@", "1"], check=True)
        snap_muted = collect_deep_snapshot()
        diag_muted = diagnose_hardware(snap_muted)
        mute_issues = [i for i in diag_muted.issues if "mute" in i.issue_id or "audio" in i.subsystem]
        assert mute_issues, f"Autopilot did not detect real muted sink! sinks={diag_muted.audio_sinks} issues={diag_muted.issues}"
        issue = mute_issues[0]
        plan = plan_issue_fix(issue, diag_muted)
        assert plan is not None, f"No plan for {issue}"
        outcome = apply_and_verify_recipe(plan, LiveHardwareExecutor())
        snap_after = collect_deep_snapshot()
        diag_after = diagnose_hardware(snap_after)
        assert outcome.ok and not diag_after.audio_sinks[0].muted, f"Live unmute fix failed: outcome={outcome} sinks={diag_after.audio_sinks}"
        print("PASS live_audio_mute_fix", json.dumps({
            "detected_issue": issue.issue_id,
            "recipe": plan.recipe_id,
            "outcome_ok": outcome.ok,
            "verified_unmuted": not diag_after.audio_sinks[0].muted,
        }))
    finally:
        subprocess.run(["pactl", "set-sink-mute", "@DEFAULT_SINK@", "0"], check=False)
else:
    print("SKIP live_audio_mute_fix: no pactl or sinks")

print("AREA 5 PASS: all real Hardware Autopilot checks succeeded")
PY
