#!/usr/bin/env python3
"""Upgrade 128 QEMU weak-tier measurement mode (ADR 0200).

Installs a SiOS ISO onto a fresh qcow2 (or reuses --disk), then cold-boots the
installed disk as a weak PC (2 vCPU, 2 GiB) and runs
tests/bench/weak_pc_bench_u128.py --guest inside it over the serial console.

This host cannot open /dev/kvm, so runs use TCG software emulation. Absolute
times are slower than bare metal; compare before/after on the same host and
use the calibration loop ratio guest/host to attribute TCG overhead.

Usage:
  python3 tools/e2e/qemu_weak_pc_bench_u128.py --iso ISO --disk DISK --out result.json
  python3 tools/e2e/qemu_weak_pc_bench_u128.py --disk DISK --skip-install --out result.json
"""

from __future__ import annotations

import argparse
import base64
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
sys.path.insert(0, str(HERE))

from qemu_iso_proof import (  # noqa: E402
    SerialClient,
    _kvm_usable,
    login_ttyS0,
    mon_cmd,
    qemu_base_args,
    run_live_install_phase,
    send_text_mon,
    wait_for_sock,
)


def upload(sc: SerialClient, local: Path, remote: str) -> None:
    data = base64.b64encode(local.read_bytes()).decode("ascii")
    sc.send(f": > {remote}.b64\n")
    sc.read_until(["$ "], timeout=20)
    step = 1500
    for i in range(0, len(data), step):
        sc.send(f"printf '%s' '{data[i:i + step]}' >> {remote}.b64\n")
        time.sleep(0.05)
    time.sleep(1.0)
    sc.send(f"base64 -d {remote}.b64 > {remote} && wc -c {remote}; echo '__UP''_DONE__'\n")
    sc.read_until(["__UP_DONE__"], timeout=30)


def boot_and_measure(disk: Path, workdir: Path, password: str, memory: int, cpus: int, label: str) -> dict:
    overlay = workdir / f"weak-{label}.qcow2"
    overlay.unlink(missing_ok=True)
    subprocess.run(["qemu-img", "create", "-f", "qcow2", "-F", "qcow2", "-b", str(disk.resolve()), str(overlay)], check=True)
    mon = workdir / "weak-mon.sock"
    ser = workdir / "weak-ser.sock"
    for s in (mon, ser):
        s.unlink(missing_ok=True)
    cmd = qemu_base_args(mon, ser, memory_mb=memory, cpus=cpus) + [
        "-drive", f"file={overlay},format=qcow2,if=virtio",
        "-boot", "c",
    ]
    t_start = time.monotonic()
    qemu = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    result: dict = {"accel": "kvm" if "-enable-kvm" in cmd else "tcg", "memory_mb": memory, "cpus": cpus}
    try:
        wait_for_sock(mon)
        wait_for_sock(ser)
        sc = SerialClient(str(ser))
        boot_out = sc.read_until(["sios login:"], timeout=600)
        if "sios login:" not in boot_out:
            raise RuntimeError("installed disk did not reach login")
        result["wall_boot_to_login_s"] = round(time.monotonic() - t_start, 2)
        time.sleep(6)
        send_text_mon(str(mon), f"{password}\n")
        time.sleep(1.5)
        send_text_mon(str(mon), f"{password}\n")
        time.sleep(5)
        login_ttyS0(sc, mon, password)
        sc.send("stty cols 400; export PYTHONPATH=/opt/sios/src; echo '__LO''GIN_OK__'\n")
        sc.read_until(["__LOGIN_OK__"], timeout=20)
        upload(sc, REPO / "tests" / "bench" / "weak_pc_bench_u128.py", "/tmp/u128_bench.py")
        t_guest0 = time.monotonic()
        sc.send("cd /tmp && SIOS_LLM=mock python3 /tmp/u128_bench.py --guest --skip-voice > /tmp/u128_guest.json 2>/tmp/u128_guest.err; echo '__GUEST''_DONE__'\n")
        done = sc.read_until(["__GUEST_DONE__"], timeout=1500)
        result["guest_bench_wall_s"] = round(time.monotonic() - t_guest0, 1)
        if "__GUEST_DONE__" not in done:
            result["guest_timeout"] = True
        sc.send("echo '__JS''ON_BEGIN__'; cat /tmp/u128_guest.json; echo '__JS''ON_END__'; tail -c 600 /tmp/u128_guest.err; echo '__ER''R_END__'\n")
        out = sc.read_until(["__ERR_END__"], timeout=60)
        body = out.split("__JSON_BEGIN__", 1)[-1].split("__JSON_END__", 1)[0]
        body = body.replace("\r", "")
        try:
            result["guest"] = json.loads(body[body.index("{"):body.rindex("}") + 1])
        except Exception as exc:
            result["guest_parse_error"] = str(exc)
            result["guest_raw"] = body[-1500:]
        result["guest_stderr_tail"] = out.split("__JSON_END__", 1)[-1][-600:]
        sc.send("cat /tmp/sios-session-ready 2>/dev/null; echo; ps -eo rss,pcpu,etime,args --sort=-rss | head -25; echo '__PS''_END__'\n")
        ps = sc.read_until(["__PS_END__"], timeout=30)
        result["ps_snapshot"] = ps.replace("\r", "")[-2500:]
        sc.close()
        mon_cmd(str(mon), "quit")
        return result
    finally:
        try:
            qemu.wait(timeout=20)
        except subprocess.TimeoutExpired:
            qemu.kill()
        overlay.unlink(missing_ok=True)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--iso", type=Path)
    ap.add_argument("--disk", type=Path, required=True)
    ap.add_argument("--skip-install", action="store_true")
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--memory", type=int, default=2048)
    ap.add_argument("--cpus", type=int, default=2)
    ap.add_argument("--boots", type=int, default=1)
    ap.add_argument("--password", default="sios1234")
    ap.add_argument("--workdir", type=Path, default=None)
    args = ap.parse_args()
    workdir = args.workdir or Path(tempfile.mkdtemp(prefix="u128-qemu-", dir="/workspace/u128-work"))
    workdir.mkdir(parents=True, exist_ok=True)
    report: dict = {"kvm_usable": _kvm_usable(), "boots": []}
    if not args.skip_install:
        if not args.iso:
            print("--iso required unless --skip-install", file=sys.stderr)
            return 2
        args.disk.unlink(missing_ok=True)
        t0 = time.monotonic()
        inst = run_live_install_phase(
            iso=args.iso, disk=args.disk, workdir=workdir, disk_size="50G", password=args.password,
            memory_mb=4096, cpus=4, boot_timeout=400, install_timeout=1500,
        )
        report["install"] = inst
        report["install_wall_s"] = round(time.monotonic() - t0, 1)
        print("install:", inst, flush=True)
    for i in range(args.boots):
        r = boot_and_measure(args.disk, workdir, args.password, args.memory, args.cpus, str(i))
        report["boots"].append(r)
        print(json.dumps({k: v for k, v in r.items() if k != "ps_snapshot"}, indent=1)[:6000], flush=True)
    args.out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
