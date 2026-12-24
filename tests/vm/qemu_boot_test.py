#!/usr/bin/env python3
"""QEMU boot & command harness for SiOS ISO and installed disk images.

Supports firmware modes:
  - uefi-secboot : OVMF Secure Boot (Microsoft keys, verifies Debian signed shim+GRUB)
  - uefi         : Standard OVMF UEFI
  - bios         : Legacy SeaBIOS (verifies El Torito / isohybrid BIOS boot)

Supports boot kinds:
  - cdrom              : Boot ISO as CD-ROM
  - disk               : Boot raw disk image (virtio)
  - cdrom+disk:<path>  : Boot ISO as CD-ROM with target disk attached as /dev/vda
  - usb:<path>         : Boot raw USB image as USB mass storage / virtio disk
"""

from __future__ import annotations

import argparse
import os
import select
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path


def build_qemu_cmd(
    *,
    mode: str,
    kind: str,
    image: str,
    ram_mb: int,
    cpus: int,
    ovmf_vars_copy: Path | None,
) -> list[str]:
    has_kvm = os.path.exists("/dev/kvm") and os.access("/dev/kvm", os.R_OK | os.W_OK)
    cmd = [
        "qemu-system-x86_64",
        "-m", str(ram_mb),
        "-smp", str(cpus),
        "-nographic",
        "-no-reboot",
        "-serial", "stdio",
        "-monitor", "none",
    ]
    if has_kvm:
        cmd += ["-enable-kvm", "-cpu", "host"]
    else:
        cmd += ["-cpu", "qemu64"]

    if mode == "uefi-secboot":
        cmd += [
            "-machine", "q35,smm=on",
            "-global", "driver=cfi.pflash01,property=secure,value=on",
            "-drive", "if=pflash,format=raw,unit=0,readonly=on,file=/usr/share/OVMF/OVMF_CODE_4M.secboot.fd",
            "-drive", f"if=pflash,format=raw,unit=1,file={ovmf_vars_copy}",
        ]
    elif mode == "uefi":
        cmd += [
            "-machine", "q35",
            "-drive", "if=pflash,format=raw,unit=0,readonly=on,file=/usr/share/OVMF/OVMF_CODE_4M.fd",
            "-drive", f"if=pflash,format=raw,unit=1,file={ovmf_vars_copy}",
        ]
    elif mode == "bios":
        cmd += ["-machine", "pc"]
    else:
        raise ValueError(f"Unknown mode: {mode}")

    if kind == "cdrom":
        cmd += ["-cdrom", image, "-boot", "d"]
    elif kind == "disk":
        cmd += ["-drive", f"file={image},format=raw,if=virtio", "-boot", "c"]
    elif kind.startswith("cdrom+disk:"):
        disk_path = kind.split(":", 1)[1]
        cmd += [
            "-cdrom", image,
            "-drive", f"file={disk_path},format=raw,if=virtio",
            "-boot", "order=dc",
        ]
    elif kind == "usb":
        cmd += [
            "-device", "qemu-xhci,id=xhci",
            "-drive", f"if=none,id=usbdisk,format=raw,file={image}",
            "-device", "usb-storage,bus=xhci.0,drive=usbdisk,bootindex=1",
        ]
    else:
        raise ValueError(f"Unknown kind: {kind}")

    return cmd


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["uefi-secboot", "uefi", "bios"], default="uefi-secboot")
    ap.add_argument("--kind", default="cdrom", help="cdrom | disk | cdrom+disk:<path> | usb")
    ap.add_argument("--image", required=True, help="ISO or disk image path")
    ap.add_argument("--ram", type=int, default=2048)
    ap.add_argument("--cpus", type=int, default=4)
    ap.add_argument("--timeout", type=int, default=240)
    ap.add_argument("--cmd", default="uname -a && cat /etc/hostname && lsblk", help="Command to run after login")
    ap.add_argument("--script-file", help="Host shell script to execute inside VM via base64")
    ap.add_argument("--log", help="Optional path to save full serial log")
    args = ap.parse_args()

    tmp_dir = Path(tempfile.mkdtemp(prefix="sios-qemu-ovmf-"))
    ovmf_vars = None
    if args.mode == "uefi-secboot":
        ovmf_vars = tmp_dir / "OVMF_VARS.fd"
        shutil.copy2("/usr/share/OVMF/OVMF_VARS_4M.ms.fd", ovmf_vars)
    elif args.mode == "uefi":
        ovmf_vars = tmp_dir / "OVMF_VARS.fd"
        shutil.copy2("/usr/share/OVMF/OVMF_VARS_4M.fd", ovmf_vars)

    cmd = build_qemu_cmd(
        mode=args.mode,
        kind=args.kind,
        image=args.image,
        ram_mb=args.ram,
        cpus=args.cpus,
        ovmf_vars_copy=ovmf_vars,
    )

    import base64
    import re

    if args.script_file:
        script_bytes = Path(args.script_file).read_bytes()
        b64 = base64.b64encode(script_bytes).decode("ascii")
        run_payload = (
            f"echo '{b64}' | base64 -d > /tmp/vm-script.sh && "
            f"chmod +x /tmp/vm-script.sh && "
            f"bash /tmp/vm-script.sh; printf '__SIOS_DONE__:%d:__\\n' $?"
        )
    else:
        run_payload = f"({args.cmd}); printf '__SIOS_DONE__:%d:__\\n' $?"

    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        bufsize=0,
    )

    buf = bytearray()
    sent_cmd = False
    rc: int | None = None
    deadline = time.monotonic() + args.timeout
    last_nudge = 0.0

    try:
        assert proc.stdout is not None and proc.stdin is not None
        fd = proc.stdout.fileno()
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                rem = proc.stdout.read()
                if rem:
                    buf.extend(rem)
                break
            r, _, _ = select.select([fd], [], [], 0.5)
            if r:
                chunk = os.read(fd, 4096)
                if not chunk:
                    break
                buf.extend(chunk)
                text = buf.decode("utf-8", errors="replace")
                if not sent_cmd and "root@sios:" in text:
                    sent_cmd = True
                    time.sleep(0.3)
                    proc.stdin.write(b"\n" + run_payload.encode("utf-8") + b"\n")
                    proc.stdin.flush()
                if sent_cmd:
                    m = re.search(r"__SIOS_DONE__:(\d+):__", text)
                    if m:
                        rc = int(m.group(1))
                        proc.stdin.write(b"sync; poweroff -f\n")
                        proc.stdin.flush()
                        time.sleep(1.5)
                        break
            else:
                # Periodically send newline if booted past kernel to trigger prompt
                now = time.monotonic()
                text = buf.decode("utf-8", errors="replace")
                if not sent_cmd and now - last_nudge > 8.0 and ("Welcome to SiOS" in text or "systemd" in text):
                    proc.stdin.write(b"\n")
                    proc.stdin.flush()
                    last_nudge = now
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
        shutil.rmtree(tmp_dir, ignore_errors=True)

    full_text = buf.decode("utf-8", errors="replace")
    if args.log:
        Path(args.log).write_text(full_text, encoding="utf-8")

    # Print tail for concise diagnostics
    lines = full_text.splitlines()
    print("\n".join(lines[-80:]))
    if rc is None:
        print(f"ERROR: VM timed out or exited before command completed (mode={args.mode}, kind={args.kind})", file=sys.stderr)
        return 124
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
