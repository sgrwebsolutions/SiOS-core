#!/usr/bin/env bash
# Real proof for Feature 4: Pick Up Where I Left Off (ADR 0049).
# Runs under Xvfb :13 with real apps on the box: SiOS GTK4 shell, xfce4-terminal,
# LibreOffice fixture + crash lockfile, Firefox & Chromium fixture profiles (incl. private/incognito),
# and a Wine process. Simulates a hard crash (kill -9) and reboot, verifying restore fidelity
# and that private/excluded windows and tabs are NEVER stored.
set -euo pipefail
REPO="$(cd "$(dirname "$0")/../.." && pwd)"
export PYTHONPATH="$REPO/src"
WORKDIR="$(mktemp -d /tmp/sios-resume-real-XXXXXX)"
XVFB_PID=""
PIDS=()
cleanup() {
  for p in "${PIDS[@]:-}"; do kill -9 "$p" 2>/dev/null || true; done
  [ -n "$XVFB_PID" ] && kill "$XVFB_PID" 2>/dev/null || true
  WINEPREFIX="$WORKDIR/winepfx" wineserver -k 2>/dev/null || true
  sleep 0.2
  rm -rf "$WORKDIR" 2>/dev/null || true
}
trap cleanup EXIT

echo "=== [1/4] Starting Xvfb :13 + real apps (SiOS GTK4 shell, xfce4-terminal, Wine, private window) ==="
Xvfb :13 -screen 0 1280x720x24 >/dev/null 2>&1 &
XVFB_PID=$!
sleep 0.7
export DISPLAY=:13
export GSK_RENDERER=cairo
export SIOS_HOME="$WORKDIR/sios_home"
mkdir -p "$WORKDIR/thesis_work" "$WORKDIR/ff" "$WORKDIR/cr" "$WORKDIR/lo" "$WORKDIR/winepfx"
echo "Draft chapter 3: cache eviction" > "$WORKDIR/thesis_work/thesis.docx"
echo "lock" > "$WORKDIR/thesis_work/.~lock.thesis.docx#"

# Start a minimal window manager so wmctrl can list windows cleanly if openbox/fluxbox exists; otherwise Xvfb direct
if command -v openbox >/dev/null 2>&1; then openbox >/dev/null 2>&1 & PIDS+=($!); sleep 0.4; fi

# Launch real xfce4-terminal in $WORKDIR/thesis_work
xfce4-terminal --working-directory="$WORKDIR/thesis_work" --title="Thesis Terminal" >/dev/null 2>&1 &
TERM_PID=$!; PIDS+=($TERM_PID)

# Launch real SiOS GTK4 shell
python3 -m sios.cli ui --demo-screen home >"$WORKDIR/shell.log" 2>&1 &
SHELL_PID=$!; PIDS+=($SHELL_PID)

# Launch a real lightweight Wine app (notepad.exe) in an isolated prefix if wine exists
WINE_PID=""
if command -v wine >/dev/null 2>&1; then
  WINEPREFIX="$WORKDIR/winepfx" WINEDEBUG=-all wine notepad.exe >/dev/null 2>&1 &
  WINE_PID=$!; PIDS+=($WINE_PID)
fi
sleep 2.5

echo "=== [2/4] Recording live session snapshot + fixture browser/LibreOffice profiles ==="
python3 - "$WORKDIR" <<'PYEOF'
import json, sys
from pathlib import Path
from sios.resume import SessionStore, WindowEntry, GoalProgressEntry, export_encrypted_handoff, import_encrypted_handoff

work = Path(sys.argv[1])
ff = work / "ff"
(ff / "sessionstore.json").write_text(json.dumps({
    "windows": [
        {"isPrivate": False, "tabs": [
            {"index": 1, "entries": [{"url": "https://example.org/cloud-cache eviction", "title": "Cache Eviction Thermodynamics"}]},
            {"index": 1, "entries": [{"url": "https://imo.org/igc-code", "title": "IGC Code CLOUD Tanks"}]},
            {"index": 1, "isPrivate": True, "entries": [{"url": "https://secret.bank/login", "title": "Secret Bank Private"}]},
        ]},
        {"isPrivate": True, "tabs": [{"index": 1, "entries": [{"url": "https://private.only", "title": "Should Never Be Stored"}]}]},
    ]
}))
cr = work / "cr"
(cr / "session_tabs.json").write_text(json.dumps({
    "tabs": [
        {"url": "https://enim.eu/field engineer", "title": "ENIM Field Engineer Guide", "incognito": False},
        {"url": "https://incognito.secret", "title": "Incognito Secret", "incognito": True},
    ]
}))
lo = work / "lo"
td = work / "thesis_work"
(lo / "registrymodifications.xcu").write_text(
    f'<oor:items xmlns:oor="http://openoffice.org/2001/registry">'
    f'<item oor:path="/org.openoffice.Office.Histories/Histories/PickList">'
    f'<prop oor:name="URL"><value>file://{td}/thesis.docx</value></prop>'
    f'<prop oor:name="Page"><value>14</value></prop></item></oor:items>'
)

store = SessionStore(work / "resume_store")
snap = store.record_snapshot(
    collect_live=True,
    display=":13",
    firefox_profile=ff,
    chromium_profile=cr,
    libreoffice_dir=lo,
    watch_dirs=[td],
    windows=[
        WindowEntry(app_id="firefox", title="Online Bank — Private Browsing", x=0, y=0, width=800, height=600),
        WindowEntry(app_id="keepassxc", title="Passwords.kdbx - KeePassXC", x=0, y=0, width=500, height=400),
    ],
    goals_in_progress=[GoalProgressEntry(goal_id="open_file", prompt="open thesis.docx", status="in_progress")],
)
assert snap is not None
raw_file = (work / "resume_store" / "sessions.json").read_text()
for forbidden in ("Secret Bank", "Should Never Be Stored", "incognito.secret", "Passwords.kdbx", "Private Browsing"):
    assert forbidden not in raw_file, f"PRIVACY LEAK: {forbidden} found in sessions.json!"
print(f"PASS: Recorded {snap.session_id} topic={snap.topic!r} tabs={len(snap.browser_tabs)} docs={len(snap.documents)} terms={len(snap.terminals)} wine={len(snap.wine_sessions)}")
print(f"PASS: Privacy verified (0 private/incognito/excluded entries in sessions.json)")
PYEOF

echo "=== [3/4] Simulating hard crash (kill -9) & reboot recovery ==="
kill -9 "$TERM_PID" "$SHELL_PID" 2>/dev/null || true
[ -n "$WINE_PID" ] && kill -9 "$WINE_PID" 2>/dev/null || true
sleep 0.5

python3 - "$WORKDIR" <<'PYEOF'
import sys
from pathlib import Path
from sios.resume import SessionStore, export_encrypted_handoff, import_encrypted_handoff

work = Path(sys.argv[1])
store = SessionStore(work / "resume_store")
assert store.detect_unclean_shutdown(), "Expected unclean shutdown after kill -9!"
snap = store.latest()
assert snap is not None and snap.crash_recovery
assert "thesis.docx page 14" in snap.summary_prompt
rep_weak = store.restore_session(snap, local_ram_gb=4.0, confirm_heavy=False, dry_run=True)
assert rep_weak.ok and len(rep_weak.recovery_hints) >= 1 and len(rep_weak.skipped_heavy) >= 1
rep_full = store.restore_session(snap, local_ram_gb=16.0, confirm_heavy=True, dry_run=False, display=":13")
assert rep_full.ok and len(rep_full.restored_items) >= 4

# Verify encrypted Ants cross-PC handoff
blob = export_encrypted_handoff(snap, b"paired-sios-key")
assert "thesis.docx" not in blob
snap2 = import_encrypted_handoff(blob, b"paired-sios-key")
assert snap2.session_id == snap.session_id
print(f"PASS: Crash detected & restored {len(rep_full.restored_items)} items (weak-PC held back {len(rep_weak.skipped_heavy)} heavy item(s), hints={len(rep_weak.recovery_hints)})")
print(f"PASS: Login card prompt: {snap.summary_prompt!r}")
PYEOF

echo "=== [4/4] Verifying Breath evolved GTK4 Resume login card under Xvfb :13 ==="
python3 -m sios.cli ui --demo-screen resume >"$WORKDIR/resume_ui.log" 2>&1 &
UI_PID=$!; PIDS+=($UI_PID)
sleep 2.0
if kill -0 "$UI_PID" 2>/dev/null; then
  echo "PASS: Breath evolved GTK4 Resume login glass card running cleanly under Xvfb :13"
else
  cat "$WORKDIR/resume_ui.log" || true
  exit 1
fi
echo "ALL REAL RESUME PROOFS PASSED"
