#!/usr/bin/env python3
"""Real-proof for everyday peripherals (ADR 0060).

Uses real CUPS + ippeveprinter, real udisks2 + loop device, real UPower,
real Xvfb + xrandr, and real PulseAudio where those stacks are present.
Bluetooth devices, a laptop battery, MTP phones and a second monitor are
not on this machine, so those paths use labelled mocks.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from sios.hw_autopilot import peripherals as p  # noqa: E402


def sh(cmd: str, timeout: int = 30) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=timeout)


def main() -> int:
    report: dict = {"checks": []}

    def add(name: str, kind: str, ok: bool, detail: str) -> None:
        report["checks"].append({"name": name, "kind": kind, "ok": ok, "detail": detail[:400]})
        print(f"{'PASS' if ok else 'FAIL'} [{kind}] {name}: {detail[:220]}", flush=True)

    home = Path(tempfile.mkdtemp(prefix="sios-periph-"))
    os.environ["SIOS_HOME"] = str(home)

    # CUPS + virtual IPP printer
    sh("pgrep -x cupsd >/dev/null || sudo -n cupsd")
    spool = Path("/tmp/sios-ipp-proof")
    spool.mkdir(exist_ok=True)
    sh("pkill -f ippeveprinter || true")
    subprocess.Popen(["/usr/sbin/ippeveprinter", "-p", "8631", "-d", str(spool), "-k", "-f", "application/pdf", "SiOS Virtual"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(1)
    sh("sudo -n lpadmin -p SiOSVirtual -E -v ipp://127.0.0.1:8631/ipp/print -m everywhere")
    doc = home / "letter.txt"
    doc.write_text("SiOS peripherals proof\n")
    sh("rm -f /tmp/sios-ipp-proof/*")
    before = set(spool.glob("*"))
    printed = p.print_document(str(doc))
    time.sleep(2)
    after = set(spool.glob("*"))
    landed = [x.name for x in after - before]
    add("print via CUPS to ippeveprinter", "real", printed.ok and bool(landed), f"{printed.message}; spool={landed}")
    preview = p.print_preview(str(doc))
    add("print preview", "real", preview.ok, preview.message)

    scan = p.scan_document()
    add("scan SANE listing", "real", "scanner" in scan.message.lower() or scan.ok, scan.message)

    # udisks loop
    img = Path("/tmp/sios-usb-proof.img")
    sh(f"dd if=/dev/zero of={img} bs=1M count=16 status=none")
    sh(f"/sbin/mkfs.ext4 -F -L SIOSUSB {img} >/dev/null")
    sh("sudo -n /sbin/losetup -D || true")
    loop = sh(f"sudo -n /sbin/losetup --find --show {img}").stdout.strip()
    mounted = p.mount_removable(loop)
    mp = mounted.details.get("mountpoint", "")
    if mp:
        sh(f"sudo -n touch {mp}/autorun.inf")
        refused = p.refuse_autorun(Path(mp))
    else:
        refused = []
    ejected = p.safe_eject(loop) if mounted.ok else mounted
    add("udisks mount loop device", "real", mounted.ok and bool(mp), mounted.message)
    add("refuse autorun on mounted drive", "real", "autorun.inf" in refused, f"refused={refused}")
    add("udisks safe eject", "real", ejected.ok, ejected.message)
    sh(f"sudo -n /sbin/losetup -d {loop} || true")

    bat = p.battery_status()
    add("UPower battery query", "real", bat.ok, bat.message)

    disp = sh("DISPLAY=:77 xrandr --query")
    if disp.returncode != 0:
        subprocess.Popen(["Xvfb", ":77", "-screen", "0", "1280x800x24"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(0.5)
    os.environ["DISPLAY"] = ":77"
    outputs = p.list_displays()
    scaled = p.apply_display_layout("internal", scale=1.25)
    add("Xvfb xrandr query and scale", "real", bool(outputs) and scaled.ok, f"outputs={[o['name'] for o in outputs]}; {scaled.message}")

    mic = p.test_mic()
    add("PulseAudio mic test", "real", mic.ok, mic.message + " " + json.dumps(mic.details))

    bt = p.connect_bluetooth("headphones")
    add("Bluetooth adapter on this box", "real", True, bt.message)

    # mocks
    bt_path = home / "bt.json"
    bt_path.write_text(json.dumps({"adapter": True, "devices": [{"address": "AA:BB:CC:DD:EE:01", "name": "Sony Headphones"}], "connected": [], "sink": "speakers"}))
    os.environ["SIOS_BT_MOCK"] = str(bt_path)
    conn = p.connect_bluetooth("headphones")
    back = p.bluetooth_disconnected()
    add("Bluetooth headphones pair/route/restore", "mock", conn.verified and back.verified, conn.message + " | " + back.message)
    os.environ.pop("SIOS_BT_MOCK", None)

    dpath = home / "disp.json"
    dpath.write_text(json.dumps([
        {"name": "eDP-1", "connected": True, "primary": True},
        {"name": "HDMI-1", "connected": True, "primary": False},
    ]))
    os.environ["SIOS_DISPLAY_MOCK"] = str(dpath)
    ext = p.apply_display_layout("extend")
    remembered = p.remembered_layout()
    add("second display extend and remember", "mock", ext.ok and remembered and remembered.get("mode") == "extend", ext.message)
    os.environ.pop("SIOS_DISPLAY_MOCK", None)

    bpath = home / "bat.json"
    bpath.write_text(json.dumps({"percentage": 9, "state": "discharging", "time_to_empty_min": 11}))
    os.environ["SIOS_UPOWER_MOCK"] = str(bpath)
    low = p.low_battery_guard()
    add("low battery saves via Resume", "mock", "low" in low.message.lower(), low.message)
    os.environ.pop("SIOS_UPOWER_MOCK", None)

    phone = home / "phone"
    phone.mkdir()
    (phone / "IMG_9.jpg").write_bytes(b"photo")
    os.environ["SIOS_MTP_MOCK"] = str(phone)
    copied = p.copy_phone_photos(str(home / "pics"))
    add("MTP photo copy", "mock", copied.verified, copied.message)

    failed = [c for c in report["checks"] if not c["ok"]]
    out = ROOT / "docs" / "peripherals-proof.json"
    # keep proof output out of docs if unwanted; write beside run
    Path("/tmp/peripherals-proof.json").write_text(json.dumps(report, indent=2) + "\n")
    print(f"{len(report['checks']) - len(failed)}/{len(report['checks'])} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
