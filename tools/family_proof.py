#!/usr/bin/env python3
"""Real proofs for ADR 0062: Unix-user isolation, guest wipe, AT-SPI audit."""

from __future__ import annotations

import json
import os
import pwd
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from sios.family.guest import GuestSession
from sios.family.profiles import FamilyStore


def run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, capture_output=True, text=True, check=False)


def isolation_proof(base: Path) -> dict:
    store = FamilyStore(base, create_unix_users=True)
    owner = store.add_profile("OwnerProof", "1111", role="owner")
    leo = store.add_profile("LeoProof", "2222", role="kid")
    secret = Path(owner.home) / "Documents" / "owner-secret.txt"
    run(["sudo", "-n", "bash", "-lc", f"printf owner-only > {secret} && chown {owner.unix_user}:{owner.unix_user} {secret} && chmod 600 {secret}"])
    denied = run(["sudo", "-n", "-u", leo.unix_user, "cat", str(secret)])
    allowed = run(["sudo", "-n", "-u", owner.unix_user, "cat", str(secret)])
    leo_home = run(["sudo", "-n", "-u", leo.unix_user, "stat", "-c", "%a %U", leo.home])
    owner_mode = run(["sudo", "-n", "stat", "-c", "%a %U", owner.home])
    return {
        "owner_user": owner.unix_user,
        "leo_user": leo.unix_user,
        "owner_home_mode": owner_mode.stdout.strip(),
        "leo_home_mode": leo_home.stdout.strip(),
        "leo_read_owner_secret_exit": denied.returncode,
        "leo_read_denied": denied.returncode != 0,
        "owner_read_ok": allowed.returncode == 0 and "owner-only" in allowed.stdout,
        "distinct_users": owner.unix_user != leo.unix_user,
    }


def guest_proof(base: Path) -> dict:
    guest = GuestSession(base, create_unix_users=True)
    info = guest.start()
    marker = Path(info["home"]) / "guest-note.txt"
    run(["sudo", "-n", "bash", "-lc", f"printf guest-secret > {marker}"])
    existed = run(["sudo", "-n", "test", "-f", str(marker)]).returncode == 0
    ended = guest.end()
    home_left = Path(info["home"]).exists()
    user_left = True
    try:
        pwd.getpwnam("sios-guest")
    except KeyError:
        user_left = False
    leftover = run(["sudo", "-n", "find", "/home", "/tmp", "/var/tmp", "-name", "guest-note.txt", "-o", "-name", "sios-guest"]).stdout.strip()
    return {
        "marker_existed_during_session": existed,
        "end": ended,
        "home_left": home_left,
        "user_left": user_left,
        "leftover_paths": leftover,
        "nothing_survives": existed and ended.get("wiped") and not home_left and not user_left and leftover == "",
    }


def atspi_proof(base: Path) -> dict:
    display = ":92"
    xvfb = subprocess.Popen(["Xvfb", display, "-screen", "0", "1280x800x24"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(0.6)
    env = os.environ.copy()
    env["DISPLAY"] = display
    dbus = subprocess.run(["dbus-launch", "--sh-syntax"], capture_output=True, text=True, check=False)
    for line in dbus.stdout.splitlines():
        if line.startswith("DBUS_SESSION_BUS_ADDRESS="):
            env["DBUS_SESSION_BUS_ADDRESS"] = line.split("=", 1)[1].strip().strip(";'")
        if line.startswith("DBUS_SESSION_BUS_PID="):
            env["DBUS_SESSION_BUS_PID"] = line.split("=", 1)[1].strip().strip(";'")
    env["SIOS_HOME"] = str(base / "ui-home")
    env["PYTHONPATH"] = str(ROOT / "src")
    env["GTK_A11Y"] = "atspi"
    env["NO_AT_BRIDGE"] = "0"
    Path(env["SIOS_HOME"]).mkdir(parents=True, exist_ok=True)
    (Path(env["SIOS_HOME"]) / "config.json").write_text('{"first_boot_onboarding_done": true}\n', encoding="utf-8")
    from sios.accessibility.settings import save_settings
    save_settings({"large_text": True, "high_contrast": True, "captions": True}, Path(env["SIOS_HOME"]))
    ui = subprocess.Popen(
        [sys.executable, "-m", "sios", "ui", "--windowed", "--demo-screen", "home"],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    time.sleep(3.0)
    audit = r'''
import gi
gi.require_version("Atspi", "2.0")
from gi.repository import Atspi
Atspi.init()
desktop = Atspi.get_desktop(0)
found = []
interactive = []
missing = []

def walk(node, depth=0):
    if node is None or depth > 30:
        return
    try:
        name = node.get_name() or ""
        role = node.get_role_name() or ""
    except Exception:
        return
    found.append((role, name))
    if role in {"push button", "button", "text", "entry", "toggle button"}:
        interactive.append((role, name))
        if not name.strip():
            missing.append(role)
    try:
        count = node.get_child_count()
    except Exception:
        count = 0
    for i in range(count):
        try:
            walk(node.get_child_at_index(i), depth + 1)
        except Exception:
            pass

for i in range(desktop.get_child_count()):
    walk(desktop.get_child_at_index(i))
import json
print(json.dumps({"nodes": len(found), "interactive": interactive, "missing": missing, "sample": found[:40]}))
'''
    proc = run_env = subprocess.run([sys.executable, "-c", audit], env=env, capture_output=True, text=True, check=False)
    ui.terminate()
    try:
        ui.wait(timeout=3)
    except Exception:
        ui.kill()
    xvfb.terminate()
    try:
        data = json.loads(proc.stdout.strip().splitlines()[-1])
    except Exception:
        data = {"error": proc.stdout + proc.stderr, "ui_stderr": (ui.stderr.read() if ui.stderr else "")}
    labels = [name for _role, name in data.get("interactive", [])]
    wanted = ["Talk to SiOS", "Ask SiOS", "Mic", "Guest", "Manual mode", "Settings"]
    data["wanted_present"] = {w: any(w == n or w in n for n in labels) for w in wanted}
    data["audit_exit"] = proc.returncode
    return data


def main() -> int:
    base = Path("/tmp/sios-family-proof")
    base.mkdir(parents=True, exist_ok=True)
    report = {
        "isolation": isolation_proof(base),
        "guest": guest_proof(base),
        "atspi": atspi_proof(base),
    }
    out = ROOT / "artifacts" / "family"
    out.mkdir(parents=True, exist_ok=True)
    (out / "proof.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=2))
    ok = (
        report["isolation"]["leo_read_denied"]
        and report["isolation"]["owner_read_ok"]
        and report["guest"]["nothing_survives"]
        and all(report["atspi"].get("wanted_present", {}).values())
        and not report["atspi"].get("missing")
    )
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
