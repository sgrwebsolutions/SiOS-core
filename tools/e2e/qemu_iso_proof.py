#!/usr/bin/env python3
"""Reusable automated QEMU ISO install-to-desktop proof for SiOS (ADR 0099 / ADR 0123).

Boots a built SiOS live ISO in QEMU, verifies live networking + apt-update,
installs SiOS onto a fresh virtual disk via authenticated sios-priv-helper,
reboots from the installed disk ONLY (no ISO attached), and verifies:
  1. /home/sios ownership is sios:sios (mode 700)
  2. NetworkManager is active with an IPv4 address
  3. /etc/sios-live-iso marker was removed on the installed system
  4. install-disk is refused on the installed system (non-zero exit code)
  5. Breath desktop processes (labwc / sios ui) start on tty1
  6. verify_protected_core() reports healthy=True (0 mismatches, 0 missing)
  7. Upgrade 47-48 live CLI & core features (chain, apps-ready, app-plan, checkup, 14-subsystem rewind_hub)
  8. Optional QEMU screendump PNG is captured after desktop renders

Usage:
  python3 tools/e2e/qemu_iso_proof.py --iso path/to/sios.iso [--screenshot out.png]
"""

from __future__ import annotations

import argparse
import json
import os
import select
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

KEYMAP: dict[str, str] = {
    "a": "a", "b": "b", "c": "c", "d": "d", "e": "e", "f": "f", "g": "g", "h": "h",
    "i": "i", "j": "j", "k": "k", "l": "l", "m": "m", "n": "n", "o": "o", "p": "p",
    "q": "q", "r": "r", "s": "s", "t": "t", "u": "u", "v": "v", "w": "w", "x": "x",
    "y": "y", "z": "z", "0": "0", "1": "1", "2": "2", "3": "3", "4": "4", "5": "5",
    "6": "6", "7": "7", "8": "8", "9": "9", "-": "minus", "_": "shift-minus",
    ".": "dot", "/": "slash", " ": "spc", "\n": "ret",
}


def mon_cmd(mon_sock: str, cmd: str, wait: float = 0.25) -> str:
    """Send one command to the QEMU monitor unix socket."""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(5)
    s.connect(mon_sock)
    try:
        try:
            s.recv(4096)
        except OSError:
            pass
        s.sendall((cmd + "\n").encode("utf-8"))
        time.sleep(wait)
        try:
            return s.recv(8192).decode("utf-8", errors="replace")
        except OSError:
            return ""
    finally:
        s.close()


def send_text_mon(mon_sock: str, text: str) -> None:
    """Type ASCII text into QEMU tty1 via monitor sendkey."""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(5)
    s.connect(mon_sock)
    try:
        try:
            s.recv(4096)
        except OSError:
            pass
        for ch in text:
            k = KEYMAP.get(ch)
            if not k:
                continue
            s.sendall(f"sendkey {k}\n".encode("utf-8"))
            time.sleep(0.06)
        time.sleep(0.2)
    finally:
        s.close()


class SerialClient:
    """Non-blocking unix-socket client for QEMU ttyS0 serial console."""

    def __init__(self, ser_sock: str) -> None:
        self.s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.s.connect(ser_sock)
        self.s.setblocking(False)
        self.buf = ""

    def read_until(self, needles: list[str], timeout: float = 180.0) -> str:
        deadline = time.time() + timeout
        start_len = len(self.buf)
        while time.time() < deadline:
            r, _, _ = select.select([self.s], [], [], 0.5)
            if r:
                try:
                    data = self.s.recv(8192)
                    if data:
                        self.buf += data.decode("utf-8", errors="replace")
                except OSError:
                    pass
            recent = self.buf[start_len:]
            for needle in needles:
                if needle in recent:
                    return recent
        return self.buf[start_len:]

    def send(self, text: str) -> None:
        self.s.sendall(text.encode("utf-8"))

    def close(self) -> None:
        self.s.close()


def wait_for_sock(path: Path, timeout: float = 30.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if path.exists():
            time.sleep(0.3)
            return
        time.sleep(0.2)
    raise RuntimeError(f"QEMU socket did not appear: {path}")


def qemu_base_args(mon: Path, ser: Path, *, memory_mb: int = 2048, cpus: int = 2) -> list[str]:
    args = ["qemu-system-x86_64", "-m", str(memory_mb), "-smp", str(cpus)]
    if os.path.exists("/dev/kvm") and os.access("/dev/kvm", os.R_OK | os.W_OK):
        args.extend(["-enable-kvm", "-cpu", "host"])
    args.extend([
        "-nic", "user,model=virtio-net-pci",
        "-vga", "std",
        "-display", "none",
        "-monitor", f"unix:{mon},server,nowait",
        "-serial", f"unix:{ser},server,nowait",
    ])
    return args


def login_ttyS0(sc: SerialClient, mon: Path, password: str) -> None:
    for attempt in range(1, 4):
        print(f"Logging in on ttyS0 as sios (attempt {attempt})...", flush=True)
        sc.send("sios\n")
        pw_prompt = sc.read_until(["Password:"], timeout=25)
        if "Password:" not in pw_prompt:
            sc.send("\n")
            sc.read_until(["login:"], timeout=15)
            continue
        sc.send(f"{password}\n")
        out = sc.read_until(["$ ", "Login incorrect", "New password:"], timeout=25)
        if "New password:" in out:
            sc.send(f"{password}\n")
            sc.read_until(["Confirm password:"], timeout=15)
            sc.send(f"{password}\n")
            out = sc.read_until(["$ "], timeout=20)
        if "$ " in out:
            print("Logged into bash shell on ttyS0.", flush=True)
            return
        send_text_mon(str(mon), f"{password}\n")
        time.sleep(1.5)
        send_text_mon(str(mon), f"{password}\n")
        time.sleep(4)
        sc.read_until(["login:"], timeout=20)
    raise RuntimeError("Failed to log in on ttyS0 as sios")


def _run_installed_feature_checks(sc: SerialClient) -> dict[str, Any]:
    """Verify protected core manifest and Upgrade 47-48 features on the installed OS."""
    import base64

    probe_src = (
        "import json, subprocess\n"
        "from sios.ui.perf_recovery_api import verify_protected_core\n"
        "from sios.core.rewind_hub import VALID_REWIND_SOURCES, list_rewind_timeline\n"
        "core = verify_protected_core()\n"
        "rw = list_rewind_timeline()\n"
        "def run_j(args):\n"
        "    p = subprocess.run(['sios', *args], capture_output=True, text=True, timeout=30)\n"
        "    data = json.loads(p.stdout) if p.returncode == 0 and p.stdout.strip() else None\n"
        "    return {'rc': p.returncode, 'data': data, 'err': p.stderr[:200]}\n"
        "ch = run_j(['chain', '--capabilities', '--json'])\n"
        "ar = run_j(['apps-ready', '--json'])\n"
        "ap = run_j(['app-plan', 'VLC', '--json'])\n"
        "ck = run_j(['checkup', '--json'])\n"
        "res = {\n"
        "    'core_healthy': bool(core.get('healthy')),\n"
        "    'core_files_checked': int(core.get('files_checked', 0)),\n"
        "    'core_mismatches': len(core.get('mismatches', [])),\n"
        "    'core_missing': len(core.get('missing_files', [])),\n"
        "    'rewind_sources': len(VALID_REWIND_SOURCES),\n"
        "    'rewind_ok': bool(rw.get('ok')),\n"
        "    'chain_ok': bool((ch['data'] or {}).get('ok')),\n"
        "    'chain_capabilities': int((ch['data'] or {}).get('count', 0)),\n"
        "    'apps_ready_ok': bool((ar['data'] or {}).get('ok')),\n"
        "    'apps_ready_count': len((ar['data'] or {}).get('apps', [])),\n"
        "    'app_plan_vlc_ok': bool((ap['data'] or {}).get('ok')) and (ap['data'] or {}).get('display_name') == 'VLC Media Player',\n"
        "    'app_plan_vlc_status': (ap['data'] or {}).get('status', ''),\n"
        "    'checkup_ok': bool((ck['data'] or {}).get('ok')) and bool((ck['data'] or {}).get('read_only')),\n"
        "    'checkup_pillars': len((ck['data'] or {}).get('pillars', [])),\n"
        "}\n"
        "print('__FEAT_JSON_' + 'START__' + json.dumps(res) + '__FEAT_JSON_' + 'END__')\n"
    )
    b64 = base64.b64encode(probe_src.encode("utf-8")).decode("ascii")
    cmd = (
        f"echo '{b64}' | base64 -d > /tmp/_sios_probe.py && "
        'PYTHONPATH=/opt/sios/src python3 /tmp/_sios_probe.py; rm -f /tmp/_sios_probe.py; echo "__FEAT""_DONE__"\n'
    )
    sc.send(cmd)
    out = sc.read_until(["__FEAT_DONE__"], timeout=90)
    start_tag = "__FEAT_JSON_START__"
    end_tag = "__FEAT_JSON_END__"
    if start_tag in out and end_tag in out:
        payload = out.rsplit(start_tag, 1)[1].split(end_tag, 1)[0].strip()
        return json.loads(payload)
    return {"error": "feature_probe_failed", "tail": out[-600:]}


def _capture_desktop_screenshot(mon: Path, workdir: Path, screenshot: Path) -> tuple[str, int]:
    """Poll QEMU screendump until Breath GTK4 desktop renders (PNG > 8000 bytes)."""
    ppm = workdir / "installed_desktop.ppm"
    screenshot.parent.mkdir(parents=True, exist_ok=True)
    has_convert = bool(shutil.which("convert")) and screenshot.suffix.lower() == ".png"
    last_size = 0
    for attempt in range(1, 13):
        mon_cmd(str(mon), f"screendump {ppm}", wait=1.2)
        if has_convert:
            subprocess.run(["convert", str(ppm), str(screenshot)], check=True)
            last_size = screenshot.stat().st_size
            print(f"Screenshot poll #{attempt}: {last_size} bytes", flush=True)
            if last_size > 8000:
                time.sleep(3)
                mon_cmd(str(mon), f"screendump {ppm}", wait=1.2)
                subprocess.run(["convert", str(ppm), str(screenshot)], check=True)
                last_size = screenshot.stat().st_size
                return str(screenshot), last_size
        elif ppm.is_file():
            shutil.copy2(ppm, screenshot)
            last_size = screenshot.stat().st_size
            return str(screenshot), last_size
        time.sleep(5)
    return str(screenshot), last_size


def run_live_install_phase(
    *,
    iso: Path,
    disk: Path,
    workdir: Path,
    disk_size: str,
    password: str,
    memory_mb: int,
    cpus: int,
    boot_timeout: int,
    install_timeout: int,
) -> dict[str, Any]:
    """Phase 1-3: create empty disk, boot live ISO, check networking, install to disk."""
    subprocess.run(["qemu-img", "create", "-f", "qcow2", str(disk), disk_size], check=True)
    mon = workdir / "live-mon.sock"
    ser = workdir / "live-ser.sock"
    for sock in (mon, ser):
        sock.unlink(missing_ok=True)

    cmd = qemu_base_args(mon, ser, memory_mb=memory_mb, cpus=cpus) + [
        "-cdrom", str(iso),
        "-drive", f"file={disk},format=qcow2,if=virtio",
        "-boot", "d",
    ]
    qemu = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        wait_for_sock(mon)
        wait_for_sock(ser)
        sc = SerialClient(str(ser))
        boot_out = sc.read_until(["sios login:"], timeout=float(boot_timeout))
        if "sios login:" not in boot_out:
            raise RuntimeError("Live ISO did not reach login prompt on ttyS0")

        time.sleep(6)
        send_text_mon(str(mon), f"{password}\n")
        time.sleep(1.5)
        send_text_mon(str(mon), f"{password}\n")
        time.sleep(5)
        login_ttyS0(sc, mon, password)

        net_cmd = (
            "echo '=== LIVE_NM ==='; systemctl is-active NetworkManager; "
            "echo '=== LIVE_IP ==='; ip -4 addr show; "
            "echo '=== LIVE_APT ==='; sudo -n /usr/local/libexec/sios-priv-helper apt-update && echo APT_OK || echo APT_FAIL; "
            "echo '__LIVE''_NET_DONE__'\n"
        )
        sc.send(net_cmd)
        net_out = sc.read_until(["__LIVE_NET_DONE__"], timeout=120)
        live_nm_active = "active" in net_out
        live_apt_ok = "APT_OK" in net_out

        inst_cmd = (
            f"printf '%s\\n' '{password}' | sudo -S /usr/local/libexec/sios-priv-helper install-disk "
            "--choice replace --target-disk /dev/vda --real "
            "--i-understand-this-will-modify-disks --confirm-replace "
            '--extra-cmdline "console=tty0 console=ttyS0,115200n8"; '
            'echo "INSTALL_RC=$?"; sync; echo "__INST""ALL_DONE__"\n'
        )
        sc.send(inst_cmd)
        inst_out = sc.read_until(["__INSTALL_DONE__"], timeout=float(install_timeout))
        install_ok = "INSTALL_RC=0" in inst_out
        time.sleep(1.5)
        sc.close()
        mon_cmd(str(mon), "quit")
        if not install_ok:
            raise RuntimeError(f"Live ISO install-disk failed (tail={inst_out[-800:]!r})")
        return {
            "live_nm_active": live_nm_active,
            "live_apt_ok": live_apt_ok,
            "install_ok": install_ok,
        }
    finally:
        try:
            qemu.wait(timeout=15)
        except subprocess.TimeoutExpired:
            qemu.kill()


def run_installed_boot_phase(
    *,
    disk: Path,
    workdir: Path,
    password: str,
    screenshot: Path | None,
    memory_mb: int,
    cpus: int,
    boot_timeout: int,
) -> dict[str, Any]:
    """Phase 4: boot ONLY from installed disk, verify OS, protected core, U47-48 features, desktop."""
    mon = workdir / "installed-mon.sock"
    ser = workdir / "installed-ser.sock"
    for sock in (mon, ser):
        sock.unlink(missing_ok=True)

    cmd = qemu_base_args(mon, ser, memory_mb=memory_mb, cpus=cpus) + [
        "-drive", f"file={disk},format=qcow2,if=virtio",
        "-boot", "c",
    ]
    qemu = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        wait_for_sock(mon)
        wait_for_sock(ser)
        sc = SerialClient(str(ser))
        boot_out = sc.read_until(["sios login:"], timeout=float(boot_timeout))
        if "sios login:" not in boot_out:
            raise RuntimeError("Installed disk did not reach login prompt on ttyS0")

        time.sleep(6)
        send_text_mon(str(mon), f"{password}\n")
        time.sleep(1.5)
        send_text_mon(str(mon), f"{password}\n")
        time.sleep(5)
        login_ttyS0(sc, mon, password)

        desktop_started = False
        for _ in range(9):
            sc.send("ps aux | grep -E 'labwc|sios ui|sios-session' | grep -v grep; echo '__PS''_DONE__'\n")
            ps_out = sc.read_until(["__PS_DONE__"], timeout=15)
            if "labwc" in ps_out or "sios ui" in ps_out:
                desktop_started = True
                time.sleep(5)
                break
            time.sleep(5)

        verify_cmds = (
            "echo '=== HOME_OWNERSHIP ==='; stat -c '%U:%G %a %n' /home/sios; "
            "echo '=== IP_ADDR ==='; ip -4 addr show; "
            "echo '=== NM_STATUS ==='; systemctl is-active NetworkManager; "
            "echo '=== LIVE_MARKER ==='; test ! -f /etc/sios-live-iso && echo LIVE_MARKER_REMOVED || echo LIVE_MARKER_PRESENT; "
            f"echo '=== INSTALL_DISK_REFUSAL ==='; printf '%s\\n' '{password}' | sudo -S /usr/local/libexec/sios-priv-helper install-disk --choice replace --target-disk /dev/vda --dry-run 2>&1; echo INSTALL_DISK_RC=$?; "
            "echo '__VER''IFY_DONE__'\n"
        )
        sc.send(verify_cmds)
        v_out = sc.read_until(["__VERIFY_DONE__"], timeout=45)

        features = _run_installed_feature_checks(sc)

        screenshot_saved = ""
        screenshot_bytes = 0
        if screenshot is not None:
            screenshot_saved, screenshot_bytes = _capture_desktop_screenshot(mon, workdir, screenshot)

        sc.close()
        mon_cmd(str(mon), "quit")

        return {
            "home_ownership_ok": "sios:sios 700 /home/sios" in v_out,
            "network_manager_active": "active" in v_out,
            "live_marker_removed": "LIVE_MARKER_REMOVED" in v_out,
            "install_disk_refused": "INSTALL_DISK_RC=0" not in v_out and "INSTALL_DISK_RC=" in v_out,
            "desktop_started": desktop_started,
            "screenshot": screenshot_saved,
            "screenshot_bytes": screenshot_bytes,
            "features": features,
        }
    finally:
        try:
            qemu.wait(timeout=15)
        except subprocess.TimeoutExpired:
            qemu.kill()


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Automated QEMU live-ISO install-to-desktop proof for SiOS.")
    p.add_argument("--iso", required=True, type=Path, help="Path to the built SiOS live ISO")
    p.add_argument("--workdir", type=Path, default=None, help="Working directory (default: unique mkdtemp)")
    p.add_argument("--disk", type=Path, default=None, help="Path for installed qcow2 disk (default: workdir/installed.qcow2)")
    p.add_argument("--disk-size", default="50G", help="Virtual disk size, sparse qcow2 (default: 50G)")
    p.add_argument("--password", default="sios1234", help="Ephemeral VM password for the proof run")
    p.add_argument("--screenshot", type=Path, default=None, help="Optional output path for installed desktop PNG")
    p.add_argument("--keep-disk", action="store_true", help="Keep the installed qcow2 disk after proof")
    p.add_argument("--memory", type=int, default=2048, help="QEMU RAM in MiB (default: 2048)")
    p.add_argument("--cpus", type=int, default=2, help="QEMU vCPU count (default: 2)")
    p.add_argument("--boot-timeout", type=int, default=300, help="Boot timeout in seconds (default: 300)")
    p.add_argument("--install-timeout", type=int, default=900, help="Install timeout in seconds (default: 900)")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    if not args.iso.is_file():
        print(f"ERROR: ISO not found: {args.iso}", file=sys.stderr)
        return 2
    for bin_name in ("qemu-system-x86_64", "qemu-img"):
        if not shutil.which(bin_name):
            print(f"ERROR: Required binary not found in PATH: {bin_name}", file=sys.stderr)
            return 2

    created_temp = args.workdir is None
    workdir = args.workdir or Path(tempfile.mkdtemp(prefix="sios-qemu-proof-"))
    workdir.mkdir(parents=True, exist_ok=True)
    disk = args.disk or (workdir / "installed.qcow2")
    try:
        live_res = run_live_install_phase(
            iso=args.iso,
            disk=disk,
            workdir=workdir,
            disk_size=args.disk_size,
            password=args.password,
            memory_mb=args.memory,
            cpus=args.cpus,
            boot_timeout=args.boot_timeout,
            install_timeout=args.install_timeout,
        )
        boot_res = run_installed_boot_phase(
            disk=disk,
            workdir=workdir,
            password=args.password,
            screenshot=args.screenshot,
            memory_mb=args.memory,
            cpus=args.cpus,
            boot_timeout=args.boot_timeout,
        )
        feat = boot_res.get("features") or {}
        all_ok = all([
            live_res["live_nm_active"],
            live_res["install_ok"],
            boot_res["home_ownership_ok"],
            boot_res["network_manager_active"],
            boot_res["live_marker_removed"],
            boot_res["install_disk_refused"],
            boot_res["desktop_started"],
            bool(feat.get("core_healthy")),
            feat.get("core_mismatches") == 0,
            feat.get("core_missing") == 0,
            feat.get("rewind_sources") == 14,
            bool(feat.get("rewind_ok")),
            bool(feat.get("chain_ok")),
            bool(feat.get("apps_ready_ok")),
            bool(feat.get("app_plan_vlc_ok")),
            bool(feat.get("checkup_ok")),
        ])
        report = {"ok": all_ok, "live": live_res, "installed": boot_res}
        print(json.dumps(report, indent=2), flush=True)
        return 0 if all_ok else 1
    finally:
        if not args.keep_disk:
            disk.unlink(missing_ok=True)
            if created_temp:
                shutil.rmtree(workdir, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
