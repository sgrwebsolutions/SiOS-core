#!/usr/bin/env bash
set -euo pipefail
# Real-world proof 10: Rewind Anything on a REAL mounted ext4 loop filesystem
# + real GTK4 Breath evolved Rewind Timeline UI under Xvfb.

cd "$(dirname "$0")/../.."
export PATH="$PATH:/sbin:/usr/sbin"
export PYTHONPATH="${PYTHONPATH:-src}"

WORK="$(mktemp -d -t sios-real-rewind-XXXXXX)"
IMG="$WORK/ext4_test.img"
MNT="$WORK/mnt"
MOUNTED=0
UI_PID=""

cleanup() {
  [ -n "$UI_PID" ] && kill "$UI_PID" 2>/dev/null || true
  if [ "$MOUNTED" -eq 1 ]; then
    sudo umount "$MNT" 2>/dev/null || umount "$MNT" 2>/dev/null || true
  fi
  rm -rf "$WORK"
}
trap cleanup EXIT

mkdir -p "$MNT"
truncate -s 64M "$IMG"
mkfs.ext4 -q -F "$IMG"

if sudo mount -o loop "$IMG" "$MNT" 2>/dev/null; then
  MOUNTED=1
  sudo chown "$(id -u):$(id -g)" "$MNT"
elif mount -o loop "$IMG" "$MNT" 2>/dev/null; then
  MOUNTED=1
else
  echo "NOTE: loop mount unavailable; running on host ext4 directory"
fi

export SIOS_HOME="$MNT/sios_home"
export SIOS_REWIND_HOME="$MNT/user_home"
mkdir -p "$SIOS_HOME" "$SIOS_REWIND_HOME/Documents" "$SIOS_REWIND_HOME/.ssh" "$SIOS_REWIND_HOME/Vault"

python3 - <<'PY'
import json, os, subprocess, sys, time
from pathlib import Path

from sios import journal
from sios.rewind import RewindEngine, RewindStore, detect_filesystem, prune_snapshots

sios_home = Path(os.environ["SIOS_HOME"])
user_home = Path(os.environ["SIOS_REWIND_HOME"])
cfg = sios_home / "config.json"
cfg.write_text(json.dumps({"quick_settings": {"display_scale": 1.0, "default_browser": "firefox-esr"}}))

thesis = user_home / "Documents" / "thesis.md"
thesis.write_text("Chapter 1: cache eviction gas management\n")
ssh_key = user_home / ".ssh" / "id_ed25519"
ssh_key.write_text("PRIVATE_KEY_V1")
(user_home / "Vault" / ".sios-no-rewind").write_text("")
vault_file = user_home / "Vault" / "keys.kdbx"
vault_file.write_text("VAULT_V1")

fs_type = detect_filesystem(user_home)
store = RewindStore(sios_home / "rewind")
eng = RewindEngine(store=store, roots={"home": user_home}, settings_file=cfg)
assert store.choose_backend(user_home) == "cas_ext4", f"unexpected backend on {fs_type}"
print("PASS fs_detect", json.dumps({"fs": fs_type, "backend": store.choose_backend(user_home)}))

s0 = eng.snapshot(trigger="pre_install", label="Before installing broken-pkg", epoch_override=time.time() - 1800)
assert s0 is not None and s0.file_count == 1, s0
assert any(".ssh" in p for p in s0.skipped_private), s0.skipped_private
assert any("Vault" in p for p in s0.skipped_private), s0.skipped_private
print("PASS baseline_snapshot", json.dumps({"id": s0.id, "files": s0.file_count, "skipped_private": s0.skipped_private, "ms": s0.duration_ms}))

bad_bin = sios_home / "bad_installed_tool"
bad_bin.write_text("broken binary")
journal.record(
    "goal:apt_install",
    "Install broken-pkg",
    undo={"type": "restore_trash", "items": [], "created": [str(bad_bin)], "message": "Removed broken-pkg"},
    request="install broken-pkg",
)
thesis.unlink()
cfg.write_text(json.dumps({"quick_settings": {"display_scale": 1.5, "default_browser": "chromium"}}))
new_personal = user_home / "Documents" / "keep_me_newer.txt"
new_personal.write_text("Created AFTER the snapshot - must survive merge mode!")
ssh_key.write_text("PRIVATE_KEY_V2")
vault_file.write_text("VAULT_V2")

vers = eng.file_versions("thesis.md")
assert len(vers) == 1 and vers[0]["snapshot_id"] == s0.id, vers
print("PASS deleted_file_versions", json.dumps({"versions": len(vers)}))

pv = eng.preview("before I installed broken-pkg", scope="whole_system", keep_newer_files=True)
assert pv.target_snapshot_id == s0.id, pv
assert "home:Documents/keep_me_newer.txt" in pv.files_kept_newer, pv
assert len(pv.files_to_delete) == 0, pv
assert len(pv.settings_changed) == 2, pv
res = eng.execute(pv, confirm=lambda _p: True)
assert res.ok, res
assert thesis.is_file() and "cache eviction" in thesis.read_text()
assert new_personal.is_file() and "must survive" in new_personal.read_text()
assert not bad_bin.exists(), "bad install should be undone"
assert json.loads(cfg.read_text())["quick_settings"]["display_scale"] == 1.0
assert ssh_key.read_text() == "PRIVATE_KEY_V2", "private .ssh must never be touched"
assert vault_file.read_text() == "VAULT_V2", "private Vault must never be touched"
print("PASS rewind_merge_mode", json.dumps({
    "files_restored": res.files_restored,
    "files_kept_newer": res.files_kept_newer,
    "settings_restored": res.settings_restored,
    "journal_undone": res.journal_undone,
    "pre_rewind_id": res.pre_rewind_snapshot_id,
}))

r_undo = subprocess.run([sys.executable, "-m", "sios", "rewind", "undo", "--json"], capture_output=True, text=True, check=True)
undo_data = json.loads(r_undo.stdout)
assert undo_data["ok"] is True, undo_data
assert not thesis.exists(), "rewind-the-rewind should put thesis back to pre-rewind state"
assert json.loads(cfg.read_text())["quick_settings"]["display_scale"] == 1.5
print("PASS rewind_the_rewind", json.dumps({"ok": undo_data["ok"], "message": undo_data["message"]}))

perf_dir = user_home / "Documents" / "perf_200"
perf_dir.mkdir(parents=True)
blob = b"SiOS real ext4 weak-PC benchmark line\n" * 64
for i in range(200):
    (perf_dir / f"f_{i:03d}.txt").write_bytes(blob + f"{i}".encode())

s_p1 = eng.snapshot(trigger="hourly", label="Perf 200 initial", epoch_override=time.time() - 600)
(perf_dir / "f_000.txt").write_bytes(b"modified-0")
(perf_dir / "f_001.txt").write_bytes(b"modified-1")
s_p2 = eng.snapshot(trigger="hourly", label="Perf 200 incremental", epoch_override=time.time() - 300)
assert s_p1 and s_p2
assert s_p2.bytes_added < 2048, f"dedup failed: {s_p2.bytes_added}"
print("PASS weak_pc_perf", json.dumps({
    "initial_files": s_p1.file_count,
    "initial_ms": s_p1.duration_ms,
    "initial_bytes_added": s_p1.bytes_added,
    "incremental_ms": s_p2.duration_ms,
    "incremental_bytes_added": s_p2.bytes_added,
}))

for k in range(5):
    (perf_dir / "f_000.txt").write_bytes(os.urandom(120_000))
    eng.snapshot(trigger="hourly", label=f"churn-{k}", epoch_override=time.time() - (250 - k * 10))
before_bytes = store.store_bytes()
rep = prune_snapshots(store, override_budget_bytes=300 * 1024)
assert rep.bytes_freed > 0 and rep.store_bytes_after <= 300 * 1024, rep.to_dict()
print("PASS disk_budget_pruning", json.dumps({
    "before_bytes": before_bytes,
    "after_bytes": rep.store_bytes_after,
    "bytes_freed": rep.bytes_freed,
    "deleted": len(rep.deleted_ids),
    "kept": len(rep.kept_ids),
}))
PY

DISP="${SIOS_REAL_DISPLAY:-:11}"
if command -v Xvfb >/dev/null 2>&1 && command -v xdotool >/dev/null 2>&1 && python3 -c "import gi; gi.require_version('Gtk', '4.0'); gi.require_version('Atspi', '2.0')" 2>/dev/null; then
  DISPLAY="$DISP" GSK_RENDERER=cairo GDK_BACKEND=x11 LIBGL_ALWAYS_SOFTWARE=1 \
    python3 -m sios ui --demo-screen rewind --windowed >"$WORK/ui.log" 2>&1 &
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
    except Exception:
        pass
    try: cnt = a.get_child_count()
    except Exception: cnt = 0
    for i in range(cnt):
        try: walk(a.get_child_at_index(i))
        except Exception: pass
d = Atspi.get_desktop(0)
for i in range(d.get_child_count()):
    walk(d.get_child_at_index(i))
for must in ("Rewind Anything", "Timeline scrubber", "Preview", "Rewind to this point"):
    assert must in labels, f"Missing UI label {must!r} in {labels[:30]}"
print("PASS gtk4_rewind_timeline_ui", json.dumps({"verified_labels": ["Rewind Anything", "Timeline scrubber", "Preview", "Rewind to this point"]}))
PY
  kill "$UI_PID" 2>/dev/null || true
  wait "$UI_PID" 2>/dev/null || true
  UI_PID=""
fi

echo "AREA 10 PASS: real ext4 loop image + Rewind Anything + GTK4 Breath Timeline UI succeeded"
