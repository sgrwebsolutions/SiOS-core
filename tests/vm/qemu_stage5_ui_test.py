#!/usr/bin/env python3
"""Boot the Stage 5 SiOS ISO in QEMU (UEFI) and capture Breath evolved UI screendumps."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from pathlib import Path

ISO_PATH = Path(os.environ.get("SIOS_ISO", "/workspace/sios-iso/sios-0.2.0-stage5-amd64.iso"))
OUT_DIR = Path(os.environ.get("SIOS_STAGE5_OUT", "/workspace/sios-runs/stage5"))
OUT_DIR.mkdir(parents=True, exist_ok=True)

OVMF = next(
    (p for p in ("/usr/share/OVMF/OVMF_CODE_4M.fd", "/usr/share/OVMF/OVMF_CODE.fd") if Path(p).is_file()),
    None,
)
if not OVMF:
    sys.exit("OVMF not found")

MON_SOCK = Path("/tmp/sios-stage5-mon.sock")
SER_SOCK = Path("/tmp/sios-stage5-ser.sock")
for s in (MON_SOCK, SER_SOCK):
    s.unlink(missing_ok=True)

kvm_args = ["-enable-kvm", "-cpu", "host"] if os.path.exists("/dev/kvm") and os.access("/dev/kvm", os.R_OK | os.W_OK) else ["-cpu", "max"]

cmd = [
    "qemu-system-x86_64",
    *kvm_args,
    "-m", "3072",
    "-smp", "4",
    "-drive", f"if=pflash,format=raw,readonly=on,file={OVMF}",
    "-cdrom", str(ISO_PATH),
    "-boot", "d",
    "-vga", "std",
    "-display", "none",
    "-monitor", f"unix:{MON_SOCK},server,nowait",
    "-serial", f"unix:{SER_SOCK},server,nowait",
]

print("Launching QEMU UEFI:", " ".join(cmd), flush=True)
proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)

def connect_sock(path: Path, timeout: float = 15.0) -> socket.socket:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if path.exists():
            try:
                s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                s.connect(str(path))
                s.settimeout(0.5)
                return s
            except OSError:
                pass
        time.sleep(0.2)
    raise TimeoutError(f"Could not connect to {path}")

try:
    mon = connect_sock(MON_SOCK)
    ser = connect_sock(SER_SOCK)

    def run_cmd(c: str, timeout: float = 25.0) -> str:
        marker = f"__DONE_{int(time.time()*1000)%100000}__"
        # Use printf so the marker never appears literally in the echoed command
        ser.sendall(f"{c}; printf '%s%s\n' '__DO' 'NE_{marker[7:]}'\n".encode("utf-8"))
        buf = ""
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                chunk = ser.recv(4096)
                if chunk:
                    buf += chunk.decode("utf-8", errors="replace")
                    if marker in buf:
                        return buf
            except socket.timeout:
                pass
        raise TimeoutError(f"Command timed out: {c!r}. Tail: {buf[-300:]}")

    def send_mon(line: str) -> str:
        mon.sendall((line + "\n").encode("utf-8"))
        time.sleep(0.5)
        out = b""
        while True:
            try:
                c = mon.recv(4096)
                if not c:
                    break
                out += c
            except socket.timeout:
                break
        return out.decode("utf-8", errors="replace")

    print("Waiting for UEFI boot & serial shell...", flush=True)
    buf = ""
    deadline = time.time() + 140.0
    while time.time() < deadline:
        try:
            chunk = ser.recv(4096)
            if chunk:
                buf += chunk.decode("utf-8", errors="replace")
                if "root@sios:" in buf:
                    break
        except socket.timeout:
            pass
    else:
        raise TimeoutError("Timed out waiting for root@sios:")
    print("Serial shell ready!", flush=True)

    # Wait up to 90s for GTK4 window to present (/tmp/sios-ui-ready)
    ui_up = False
    for attempt in range(45):
        out = run_cmd("test -f /tmp/sios-ui-ready && printf 'READY_OK' || printf 'WAIT'")
        if "READY_OK" in out:
            ui_up = True
            print(f"Breath evolved UI presented on tty1 (after {attempt*2}s)!", flush=True)
            break
        time.sleep(2.0)

    print("Processes:", run_cmd("ps -o pid,rss,%cpu,comm -C labwc,python3")[-400:], flush=True)
    if not ui_up:
        raise RuntimeError("Breath evolved UI did not write /tmp/sios-ui-ready")

    time.sleep(2.0)

    screens = ["home", "working", "ready", "manual", "helper"]
    for sc in screens:
        run_cmd(f"rm -f /tmp/sios-ui-screen-done && echo {sc} > /tmp/sios-ui-screen && for i in $(seq 1 40); do [ -f /tmp/sios-ui-screen-done ] && break; sleep 0.3; done")
        time.sleep(1.5)
        ppm_path = OUT_DIR / f"qemu-{sc}.ppm"
        png_path = OUT_DIR / f"qemu-{sc}.png"
        send_mon(f"screendump {ppm_path}")
        time.sleep(0.5)
        subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", "-i", str(ppm_path), str(png_path)],
            check=True,
        )
        ppm_path.unlink(missing_ok=True)
        print(f"Captured {png_path} ({png_path.stat().st_size} bytes)", flush=True)

    send_mon("quit")
finally:
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
