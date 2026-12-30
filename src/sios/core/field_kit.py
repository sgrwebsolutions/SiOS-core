"""Real-Hardware Field Kit & Privacy-Scrubbed Field Report (ADR 0173).

Strictly read-only hardware diagnostics designed to run from the live USB
before anything is installed (no network required, zero sudo, zero shell=True).
All filesystem and command sources are dependency-injected via FieldKitRoots
so unit tests run against realistic fixture /sys, /proc, and dmesg trees with
no test-mode branches in production code.
"""

from __future__ import annotations

import array
import getpass
import ipaddress
import json
import math
import os
import platform
import re
import shutil
import socket
import subprocess
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

from sios.brain.tiers import recommend_model_stack
from sios.hardware import GpuInfo, HardwareProfile
from sios.security.guard import is_secret_path

GIB = 1024 ** 3
MIB = 1024 ** 2

_PCI_VENDORS: dict[str, str] = {
    "0x10de": "NVIDIA",
    "0x1002": "AMD",
    "0x8086": "Intel",
    "0x14e4": "Broadcom",
    "0x10ec": "Realtek",
    "0x168c": "Qualcomm Atheros",
    "0x17cb": "Qualcomm",
    "0x14c3": "MediaTek",
    "0x1af4": "Red Hat VirtIO",
    "0x1234": "QEMU",
    "0x1b36": "QEMU",
    "0x15ad": "VMware",
    "0x80ee": "VirtualBox",
}

_VM_SIGNATURES = ("qemu", "kvm", "bochs", "virtio", "vmware", "virtualbox", "hyper-v", "xen")

_MAC_RE = re.compile(r"\b(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}\b")
_UUID_RE = re.compile(
    r"\b[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}\b"
)
_IPV4_RE = re.compile(
    r"\b(?:(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\.){3}(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\b"
)
_IPV6_RE = re.compile(
    r"(?<![0-9A-Fa-f:])(?:[0-9A-Fa-f]{1,4}:){2,7}[0-9A-Fa-f]{1,4}(?![0-9A-Fa-f:])"
    r"|(?<![0-9A-Fa-f:])::(?:[0-9A-Fa-f]{1,4}:){0,5}[0-9A-Fa-f]{1,4}(?![0-9A-Fa-f:])"
    r"|(?<![0-9A-Fa-f:])fe80::[0-9A-Fa-f:]+(?:%\w+)?(?![0-9A-Fa-f:])",
    re.IGNORECASE,
)
_ISO_TIMESTAMP_RE = re.compile(
    r"(?<![0-9A-Za-z:])[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt ]"
    r"(?:[01][0-9]|2[0-3]):[0-5][0-9]:(?:[0-5][0-9]|60)"
    r"(?:[.,][0-9]+)?(?:[Zz]|[+-](?:[01][0-9]|2[0-3])(?::?[0-5][0-9])?)?"
    r"(?![0-9A-Za-z:])"
)
_IPV6_CANDIDATE_RE = re.compile(
    r"(?:(?<![0-9A-Za-z_:.])|(?<=[A-Za-z]:))(?:[0-9A-Fa-f]{0,4}:){2,7}"
    r"(?:(?:[0-9]{1,3}\.){3}[0-9]{1,3}|[0-9A-Fa-f]{0,4})"
    r"(?:%[A-Za-z0-9_.-]+)?(?![0-9A-Za-z_:])"
)
_SERIAL_KV_RE = re.compile(
    r"(?i)\b((?:product_|board_|chassis_|disk_|system_)?serial(?:[_-]?(?:no|num|number))?|s/n)\s*([:=])\s*([^\s,;\]\)]+)"
)
_HOSTNAME_KV_RE = re.compile(r"(?i)\b(host(?:name)?)\s*([:=])\s*([^\s,;\]\)]+)")
_SSID_KV_RE = re.compile(r"(?i)\b(e?ssid)\s*([:=])\s*([^\n,;\]\)]+)")
_HOME_USER_RE = re.compile(r"(/home/)([A-Za-z0-9._-]+)")
_DMESG_FW_RE = re.compile(
    r"(?i)(?:direct firmware load for\s+(\S+)\s+failed|"
    r"firmware:\s*failed to load\s+(\S+)|"
    r"failed to load firmware\s+(\S+)|"
    r"missing firmware\s*[:\s]+(\S+)|"
    r"request_firmware[^\n]*failed[^\n]*?([A-Za-z0-9_./-]+\.(?:bin|ucode|fw|elf|zst)))"
)


@dataclass
class FieldKitRoots:
    """Dependency-injected roots and runners for read-only hardware inspection."""

    sys_root: Path = Path("/sys")
    proc_root: Path = Path("/proc")
    dev_root: Path = Path("/dev")
    etc_root: Path = Path("/etc")
    boot_root: Path = Path("/boot")
    usr_root: Path = Path("/usr")
    home_dir: Path | None = None
    usb_mount_roots: tuple[Path, ...] = (
        Path("/run/live/medium"),
        Path("/media"),
        Path("/mnt"),
        Path("/run/media"),
    )
    env: Mapping[str, str] | None = None
    arch: str | None = None
    dmesg_text: str | None = None
    cmd_runner: Callable[[list[str]], tuple[int, str, str]] | None = None
    mic_probe_fn: Callable[[float], dict[str, Any]] | None = None


def _default_cmd_runner(cmd: list[str]) -> tuple[int, str, str]:
    """Run a safe, read-only command without sudo or shell=True."""
    if not cmd or cmd[0] == "sudo":
        return (126, "", "sudo is not permitted")
    exe = shutil.which(cmd[0])
    if not exe:
        return (127, "", f"command not found: {cmd[0]}")
    try:
        proc = subprocess.run(
            [exe, *cmd[1:]],
            capture_output=True,
            text=True,
            timeout=2.5,
            check=False,
        )
        return (int(proc.returncode), proc.stdout or "", proc.stderr or "")
    except (OSError, subprocess.TimeoutExpired) as exc:
        return (124, "", str(exc))


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""


def _is_file(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError:
        return False


def _read_bytes(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except OSError:
        return b""


def _run_cmd(roots: FieldKitRoots, cmd: list[str]) -> tuple[int, str, str]:
    runner = roots.cmd_runner or _default_cmd_runner
    return runner(cmd)


def _env_map(roots: FieldKitRoots) -> Mapping[str, str]:
    return roots.env if roots.env is not None else os.environ


def _vendor_name(vendor_id: str) -> str:
    key = vendor_id.strip().lower()
    if key and not key.startswith("0x") and re.fullmatch(r"[0-9a-f]{4}", key):
        key = "0x" + key
    return _PCI_VENDORS.get(key, vendor_id.strip() or "Unknown")


def _driver_from_device(device_dir: Path) -> str:
    uevent = _read_text(device_dir / "uevent")
    for line in uevent.splitlines():
        if line.startswith("DRIVER="):
            return line.split("=", 1)[1].strip()
    driver_link = device_dir / "driver"
    if driver_link.is_symlink():
        try:
            return Path(os.readlink(driver_link)).name
        except OSError:
            pass
    return ""


def _collect_sensitive_literals(roots: FieldKitRoots) -> dict[str, set[str]]:
    """Collect host-specific identifiers to scrub before any report is shown or saved."""
    env = _env_map(roots)
    serials: set[str] = set()
    hostnames: set[str] = set()
    usernames: set[str] = set()
    ssids: set[str] = set()

    dmi_dir = roots.sys_root / "class" / "dmi" / "id"
    for fname in ("product_serial", "board_serial", "chassis_serial", "product_uuid"):
        val = _read_text(dmi_dir / fname)
        if val and len(val) >= 4 and val.lower() not in {"none", "to be filled by o.e.m.", "not specified", "default string"}:
            serials.add(val)

    hn = _read_text(roots.etc_root / "hostname")
    if hn and len(hn) >= 2:
        hostnames.add(hn)
    if roots.etc_root == Path("/etc"):
        try:
            sys_hn = socket.gethostname()
            if sys_hn and len(sys_hn) >= 2:
                hostnames.add(sys_hn)
        except OSError:
            pass

    for key in ("USER", "LOGNAME", "USERNAME"):
        u = str(env.get(key) or "").strip()
        if u and len(u) >= 2 and u.lower() not in {"root", "sios", "live", "user"}:
            usernames.add(u)
    if roots.env is None:
        try:
            gu = getpass.getuser()
            if gu and len(gu) >= 2 and gu.lower() not in {"root", "sios", "live", "user"}:
                usernames.add(gu)
        except Exception:
            pass
    if roots.home_dir is not None:
        hname = roots.home_dir.name
        if hname and len(hname) >= 2 and hname.lower() not in {"root", "sios", "live", "user", "tmp"}:
            usernames.add(hname)

    return {
        "serials": serials,
        "hostnames": hostnames,
        "usernames": usernames,
        "ssids": ssids,
    }


def _check_firmware(roots: FieldKitRoots) -> dict[str, Any]:
    arch = (roots.arch or platform.machine() or "unknown").lower()
    efi_dir = roots.sys_root / "firmware" / "efi"
    is_uefi = efi_dir.is_dir()
    firmware_mode = "UEFI" if is_uefi else "BIOS (Legacy)"

    secure_boot = "unknown"
    if is_uefi:
        efivars = efi_dir / "efivars"
        if efivars.is_dir():
            for p in sorted(efivars.glob("SecureBoot-*")):
                raw = _read_bytes(p)
                if len(raw) >= 5:
                    secure_boot = "enabled" if raw[-1] == 1 else "disabled"
                    break
        if secure_boot == "unknown":
            sb_file = efi_dir / "secure_boot"
            val = _read_text(sb_file)
            if val in {"1", "enabled", "true"}:
                secure_boot = "enabled"
            elif val in {"0", "disabled", "false"}:
                secure_boot = "disabled"
    else:
        secure_boot = "not_applicable"

    signed_candidates = [
        roots.boot_root / "efi" / "EFI" / "BOOT" / "BOOTX64.EFI",
        roots.boot_root / "efi" / "EFI" / "debian" / "shimx64.efi",
        roots.boot_root / "efi" / "EFI" / "sios" / "shimx64.efi",
        roots.usr_root / "lib" / "shim" / "shimx64.efi.signed",
        roots.usr_root / "lib" / "grub" / "x86_64-efi-signed" / "grubx64.efi.signed",
        roots.usr_root / "lib" / "grub" / "x86_64-efi-signed" / "gcdx64.efi.signed",
    ]
    for mroot in roots.usb_mount_roots:
        signed_candidates.append(mroot / "EFI" / "BOOT" / "BOOTX64.EFI")
    signed_paths = [str(p) for p in signed_candidates if _is_file(p)]
    shim_signed = len(signed_paths) > 0

    if arch in {"arm64", "aarch64"}:
        status = "red"
        summary = f"Unsupported architecture ({arch}); SiOS currently supports 64-bit Intel/AMD PCs."
        meaning = "Apple Silicon and ARM PCs are skipped for now."
    elif is_uefi and secure_boot == "enabled" and not shim_signed:
        status = "yellow"
        summary = "UEFI with Secure Boot enabled, but no signed shim/GRUB binary was detected locally."
        meaning = "SiOS ships Debian signed shim + GRUB on the USB; if boot is blocked, enroll MOK or disable Secure Boot temporarily."
    elif is_uefi:
        sb_label = "Secure Boot on" if secure_boot == "enabled" else ("Secure Boot off" if secure_boot == "disabled" else "Secure Boot state unreadable")
        shim_label = "signed shim/GRUB present" if shim_signed else "signed shim not verified in this environment"
        status = "green" if (shim_signed or secure_boot == "disabled") else "yellow"
        summary = f"UEFI firmware ({sb_label}; {shim_label})."
        meaning = "Standard modern PC boot path — SiOS can install cleanly alongside or standalone."
    else:
        status = "green"
        summary = "Legacy BIOS firmware detected (Secure Boot not applicable)."
        meaning = "SiOS includes a hybrid BIOS + UEFI bootloader so older PCs boot cleanly too."

    return {
        "id": "firmware",
        "title": "Firmware & Secure Boot",
        "status": status,
        "summary": summary,
        "meaning": meaning,
        "details": {
            "arch": arch,
            "mode": firmware_mode,
            "secure_boot": secure_boot,
            "shim_grub_signed": shim_signed,
            "signed_artifacts_count": len(signed_paths),
        },
    }


def _parse_cpu_ram(roots: FieldKitRoots) -> dict[str, Any]:
    cpuinfo = _read_text(roots.proc_root / "cpuinfo")
    model = "Unknown CPU"
    cores = 0
    is_vm = False
    for line in cpuinfo.splitlines():
        low = line.lower()
        if low.startswith("model name") and ":" in line:
            model = line.split(":", 1)[1].strip()
        elif low.startswith("processor") and ":" in line:
            cores += 1
        elif low.startswith("flags") and "hypervisor" in low:
            is_vm = True
    if cores == 0:
        cores = 1

    dmi_dir = roots.sys_root / "class" / "dmi" / "id"
    dmi_product = _read_text(dmi_dir / "product_name")
    dmi_vendor = _read_text(dmi_dir / "sys_vendor")
    if any(sig in f"{dmi_product} {dmi_vendor} {model}".lower() for sig in _VM_SIGNATURES):
        is_vm = True

    meminfo = _read_text(roots.proc_root / "meminfo")
    mem_total_kb = 0
    mem_avail_kb = 0
    for line in meminfo.splitlines():
        if line.startswith("MemTotal:"):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                mem_total_kb = int(parts[1])
        elif line.startswith("MemAvailable:"):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                mem_avail_kb = int(parts[1])
    ram_mb = max(0, mem_total_kb // 1024)
    ram_avail_mb = max(0, mem_avail_kb // 1024) if mem_avail_kb else ram_mb
    return {
        "cpu_model": model,
        "cpu_cores": cores,
        "ram_mb": ram_mb,
        "ram_gb": round(ram_mb / 1024.0, 1),
        "ram_available_mb": ram_avail_mb,
        "is_virtual_machine": is_vm,
        "dmi_product": dmi_product or "Unknown",
    }


def _check_gpu_wayland(roots: FieldKitRoots) -> tuple[dict[str, Any], list[GpuInfo]]:
    env = _env_map(roots)
    drm_dir = roots.sys_root / "class" / "drm"
    gpus: list[dict[str, Any]] = []
    gpu_infos: list[GpuInfo] = []

    if drm_dir.is_dir():
        for entry in sorted(drm_dir.iterdir()):
            if not re.fullmatch(r"card\d+", entry.name):
                continue
            dev_dir = entry / "device"
            vendor_id = _read_text(dev_dir / "vendor")
            device_id = _read_text(dev_dir / "device")
            vendor = _vendor_name(vendor_id)
            driver = _driver_from_device(dev_dir) or "unknown"
            vram_mb: int | None = None
            vram_txt = _read_text(dev_dir / "mem_info_vram_total")
            if vram_txt.isdigit():
                vram_mb = int(vram_txt) // MIB
            gpus.append({
                "card": entry.name,
                "vendor": vendor,
                "vendor_id": vendor_id,
                "device_id": device_id,
                "driver": driver,
                "vram_mb": vram_mb,
            })
            gpu_infos.append(GpuInfo(name=f"{vendor} ({driver})", vendor=vendor.lower(), memory_mb=vram_mb))

    render_nodes = sorted((roots.dev_root / "dri").glob("renderD*")) if (roots.dev_root / "dri").is_dir() else []
    has_render_node = len(render_nodes) > 0
    wayland_display = str(env.get("WAYLAND_DISPLAY") or "").strip()
    wlr_renderer = str(env.get("WLR_RENDERER") or "").strip().lower()
    gsk_renderer = str(env.get("GSK_RENDERER") or "").strip().lower()
    sw_forced = (
        wlr_renderer == "pixman"
        or gsk_renderer == "cairo"
        or str(env.get("LIBGL_ALWAYS_SOFTWARE") or "").strip() == "1"
    )
    primary_driver = gpus[0]["driver"] if gpus else "software"
    primary_vendor = gpus[0]["vendor"] if gpus else "None"
    is_hw_driver = primary_driver in {"amdgpu", "i915", "xe", "nvidia", "radeon", "nouveau"}
    is_vm_driver = primary_driver in {"virtio_gpu", "virtio-pci", "bochs-drm", "qxl", "vmwgfx", "vboxvideo"}
    software_rendering = sw_forced or not has_render_node or primary_driver in {"simpledrm", "software", "unknown", "vesafb", "efifb"}
    wayland_accelerated = bool(wayland_display) and has_render_node and not software_rendering and is_hw_driver

    if not gpus and not has_render_node:
        status = "yellow"
        summary = "No hardware GPU detected; running with software rendering."
        meaning = "SiOS stays usable in safe graphics mode, though visual effects and local AI will run on the CPU."
    elif primary_driver == "nouveau":
        status = "yellow"
        summary = f"NVIDIA GPU using open-source nouveau driver (Wayland accelerated: {'yes' if wayland_accelerated else 'no'})."
        meaning = "Desktop works out of the box; for heavy 3D games or GPU AI acceleration, SiOS can install the proprietary NVIDIA driver on demand."
    elif software_rendering:
        status = "yellow"
        summary = f"{primary_vendor} GPU ({primary_driver}) — software rendering active."
        meaning = "Graphics are handled safely on the CPU; if the screen flickers on real hardware, use 'SiOS (safe graphics)'."
    elif is_vm_driver:
        status = "yellow"
        summary = f"Virtual GPU detected ({primary_vendor}, driver: {primary_driver})."
        meaning = "Virtual machine graphics work for testing, but real-hardware GPU drivers are only proven on bare metal."
    else:
        status = "green"
        accel_label = "Wayland hardware-accelerated" if wayland_accelerated else "hardware render node ready"
        summary = f"{primary_vendor} GPU using {primary_driver} ({accel_label})."
        meaning = "Smooth desktop graphics and display scaling are ready."

    return (
        {
            "id": "gpu_wayland",
            "title": "GPU & Wayland Graphics",
            "status": status,
            "summary": summary,
            "meaning": meaning,
            "details": {
                "gpus": gpus,
                "driver": primary_driver,
                "vendor": primary_vendor,
                "software_rendering": software_rendering,
                "wayland_session": bool(wayland_display),
                "wayland_accelerated": wayland_accelerated,
                "has_render_node": has_render_node,
            },
        },
        gpu_infos,
    )


def _check_cpu_ram_ai(roots: FieldKitRoots, gpu_infos: list[GpuInfo], free_disk_gb: float) -> dict[str, Any]:
    info = _parse_cpu_ram(roots)
    arch = (roots.arch or platform.machine() or "x86_64").lower()
    hw = HardwareProfile(
        hostname="field-kit",
        os_name="Linux",
        os_version="",
        kernel="",
        arch=arch,
        cpu_model=info["cpu_model"],
        cpu_cores=info["cpu_cores"],
        cpu_threads=info["cpu_cores"],
        ram_mb=info["ram_mb"],
        ram_available_mb=info["ram_available_mb"],
        gpus=gpu_infos,
        storage_total_gb=max(free_disk_gb, 32.0),
        storage_free_gb=max(free_disk_gb, 8.0),
        has_battery=False,
    )
    rec = recommend_model_stack(hw, on_ac=True, free_disk_gb=max(free_disk_gb, 8.0))
    ram_gb = info["ram_gb"]
    cores = info["cpu_cores"]
    vm_note = " (virtual machine)" if info["is_virtual_machine"] else ""

    if ram_gb < 2.0:
        status = "red"
        summary = f"{cores} CPU core(s), {ram_gb} GiB RAM{vm_note} -> tier '{rec.tier}' ({rec.llm_model})."
        meaning = "Under 2 GiB RAM is below the comfortable minimum for local AI; chat works best with lightweight rules."
    elif ram_gb < 6.0 or cores <= 2:
        status = "yellow"
        summary = f"{cores} CPU core(s), {ram_gb} GiB RAM{vm_note} -> tier '{rec.tier}' (expected model: {rec.llm_model})."
        meaning = "SiOS will run in cool, light Eco mode so older hardware stays responsive."
    else:
        status = "green"
        summary = f"{cores} CPU core(s), {ram_gb} GiB RAM{vm_note} -> tier '{rec.tier}' (expected model: {rec.llm_model})."
        meaning = "Plenty of room for smooth local AI and voice on this PC."

    return {
        "id": "cpu_ram_ai",
        "title": "CPU, RAM & Local AI Tier",
        "status": status,
        "summary": summary,
        "meaning": meaning,
        "details": {
            "cpu_model": info["cpu_model"],
            "cpu_cores": cores,
            "ram_mb": info["ram_mb"],
            "ram_gb": ram_gb,
            "ram_available_mb": info["ram_available_mb"],
            "ai_tier": rec.tier,
            "hardware_class": rec.hardware_class,
            "expected_model": rec.llm_model,
            "expected_stt": rec.stt_model,
            "expected_tts": rec.tts_model,
            "gpu_offload": rec.gpu_offload,
            "is_virtual_machine": info["is_virtual_machine"],
        },
    }


def _check_dmesg_firmware(roots: FieldKitRoots) -> tuple[dict[str, Any], list[str]]:
    dmesg_raw = roots.dmesg_text
    restricted = False
    if dmesg_raw is None:
        rc, out, err = _run_cmd(roots, ["dmesg"])
        if rc == 0:
            dmesg_raw = out
        else:
            dmesg_raw = ""
            if "not permitted" in err.lower() or "permission" in err.lower() or rc != 0:
                restricted = True

    missing_files: list[str] = []
    error_lines: list[str] = []
    for line in dmesg_raw.splitlines():
        m = _DMESG_FW_RE.search(line)
        if m:
            fname = next((g for g in m.groups() if g), "").strip(".,;:'\"")
            if fname and fname not in missing_files:
                missing_files.append(fname)
            if len(error_lines) < 12:
                error_lines.append(line.strip()[:220])

    if missing_files:
        status = "red"
        summary = f"Kernel reported {len(missing_files)} missing firmware file(s): {', '.join(missing_files[:4])}."
        meaning = "A hardware component (often Wi-Fi, Bluetooth, or GPU) could not load its firmware; include this report so SiOS can bundle it."
    elif restricted:
        status = "yellow"
        summary = "Kernel dmesg log is restricted for standard users (skipped safely without sudo)."
        meaning = "No firmware errors could be checked without elevated log access; run from the live USB session if Wi-Fi or audio is missing."
    else:
        status = "green"
        summary = "No missing firmware errors found in kernel log."
        meaning = "All detected devices that requested firmware loaded cleanly."

    return (
        {
            "id": "dmesg_firmware",
            "title": "Kernel Firmware Log (dmesg)",
            "status": status,
            "summary": summary,
            "meaning": meaning,
            "details": {
                "missing_firmware": missing_files,
                "error_count": len(error_lines),
                "sample_errors": error_lines,
                "dmesg_restricted": restricted,
            },
        },
        missing_files,
    )


def _check_network(
    roots: FieldKitRoots,
    missing_fw: list[str],
    sensitive: dict[str, set[str]],
) -> dict[str, Any]:
    net_dir = roots.sys_root / "class" / "net"
    wifi_ifaces: list[dict[str, Any]] = []
    eth_ifaces: list[dict[str, Any]] = []

    if net_dir.is_dir():
        for entry in sorted(net_dir.iterdir()):
            name = entry.name
            if name == "lo":
                continue
            dev_dir = entry / "device"
            uevent = _read_text(entry / "uevent")
            is_wifi = (
                (entry / "wireless").is_dir()
                or (entry / "phy80211").exists()
                or "DEVTYPE=wlan" in uevent
                or name.startswith(("wl", "wlan"))
            )
            vendor_id = _read_text(dev_dir / "vendor")
            device_id = _read_text(dev_dir / "device")
            driver = _driver_from_device(dev_dir)
            operstate = _read_text(entry / "operstate") or "unknown"
            item = {
                "interface": name,
                "vendor": _vendor_name(vendor_id) if vendor_id else "Unknown",
                "vendor_id": vendor_id,
                "device_id": device_id,
                "driver": driver or "unloaded",
                "operstate": operstate,
            }
            if is_wifi:
                wifi_ifaces.append(item)
            elif dev_dir.exists() or name.startswith(("en", "eth")):
                eth_ifaces.append(item)

    visible_wifi_count: int | None = None
    if wifi_ifaces:
        rc, out, _ = _run_cmd(roots, ["nmcli", "-t", "-f", "SSID,SIGNAL", "dev", "wifi", "list", "--rescan", "no"])
        if rc == 0:
            count = 0
            for line in out.splitlines():
                if not line.strip():
                    continue
                ssid = line.split(":", 1)[0].strip()
                if ssid:
                    sensitive["ssids"].add(ssid)
                count += 1
            visible_wifi_count = count

    wifi_fw_missing = [
        f for f in missing_fw
        if any(k in f.lower() for k in ("iwlwifi", "rtw", "brcm", "ath", "mt79", "mt76", "rtl", "wifi", "wlan"))
    ]
    unloaded_wifi = [w for w in wifi_ifaces if w["driver"] == "unloaded"]

    if wifi_fw_missing or unloaded_wifi:
        status = "red"
        summary = f"Wi-Fi firmware/driver issue detected ({', '.join(wifi_fw_missing[:3]) or 'no driver loaded'})."
        meaning = "Wi-Fi may not connect until the missing firmware package is installed; Ethernet or USB tethering can bridge the gap."
    elif wifi_ifaces and eth_ifaces:
        vis_txt = f", {visible_wifi_count} Wi-Fi network(s) visible" if visible_wifi_count is not None else ""
        status = "green"
        summary = f"Wi-Fi ({wifi_ifaces[0]['vendor']}/{wifi_ifaces[0]['driver']}{vis_txt}) and Ethernet ({eth_ifaces[0]['driver']}) ready."
        meaning = "Both wireless and wired networking drivers loaded cleanly."
    elif wifi_ifaces:
        vis_txt = f", {visible_wifi_count} network(s) visible" if visible_wifi_count is not None else ""
        status = "green" if (visible_wifi_count is None or visible_wifi_count > 0) else "yellow"
        summary = f"Wi-Fi ready ({wifi_ifaces[0]['vendor']}/{wifi_ifaces[0]['driver']}{vis_txt})."
        meaning = "Wi-Fi driver loaded cleanly." if status == "green" else "Wi-Fi driver loaded, but no networks are visible right now (check airplane mode or Wi-Fi switch)."
    elif eth_ifaces:
        status = "green"
        summary = f"Ethernet ready ({eth_ifaces[0]['vendor']}/{eth_ifaces[0]['driver']}); no Wi-Fi card detected."
        meaning = "Wired network is ready; this PC appears to have no wireless adapter."
    else:
        status = "red"
        summary = "No Wi-Fi or Ethernet adapters detected."
        meaning = "SiOS works offline, but internet setup will need a supported network adapter or USB tethering."

    return {
        "id": "network",
        "title": "Wi-Fi & Ethernet",
        "status": status,
        "summary": summary,
        "meaning": meaning,
        "details": {
            "wifi": wifi_ifaces,
            "ethernet": eth_ifaces,
            "wifi_networks_visible_count": visible_wifi_count,
            "missing_wifi_firmware": wifi_fw_missing,
        },
    }


def _check_bluetooth(roots: FieldKitRoots, missing_fw: list[str]) -> dict[str, Any]:
    bt_dir = roots.sys_root / "class" / "bluetooth"
    adapters = [p.name for p in sorted(bt_dir.glob("hci*"))] if bt_dir.is_dir() else []
    bt_fw_missing = [f for f in missing_fw if any(k in f.lower() for k in ("ibt-", "btusb", "btrtl", "qca/", "bluetooth"))]

    if bt_fw_missing:
        status = "red"
        summary = f"Bluetooth firmware missing ({', '.join(bt_fw_missing[:2])})."
        meaning = "Bluetooth headsets and mice will need this firmware before pairing."
    elif adapters:
        status = "green"
        summary = f"Bluetooth adapter ready ({', '.join(adapters)})."
        meaning = "Wireless headphones, speakers, and keyboards can pair."
    else:
        status = "yellow"
        summary = "No Bluetooth adapter detected."
        meaning = "Normal on desktops and virtual machines without a Bluetooth chip."

    return {
        "id": "bluetooth",
        "title": "Bluetooth",
        "status": status,
        "summary": summary,
        "meaning": meaning,
        "details": {
            "adapters": adapters,
            "missing_bt_firmware": bt_fw_missing,
        },
    }


def run_mic_level_test(
    *,
    duration_s: float = 3.0,
    confirmed: bool = False,
    roots: FieldKitRoots | None = None,
) -> dict[str, Any]:
    """Optional 3-second in-memory microphone level check. Requires explicit confirmation."""
    if not confirmed:
        return {
            "ok": False,
            "status": "awaiting_confirmation",
            "recorded": False,
            "saved_to_disk": False,
            "message": "Microphone test needs your explicit Yes before listening for 3 seconds (in memory only).",
        }
    rk = roots or FieldKitRoots()
    dur = max(1.0, min(5.0, float(duration_s)))
    if rk.mic_probe_fn is not None:
        res = dict(rk.mic_probe_fn(dur))
        res.setdefault("saved_to_disk", False)
        return res

    arecord = shutil.which("arecord")
    if not arecord:
        return {
            "ok": False,
            "status": "unavailable",
            "recorded": False,
            "saved_to_disk": False,
            "message": "arecord is not installed on this system; skipping live mic level test.",
        }
    try:
        proc = subprocess.run(
            [arecord, "-q", "-d", str(int(round(dur))), "-f", "S16_LE", "-r", "16000", "-c", "1", "-t", "raw"],
            capture_output=True,
            timeout=dur + 3.0,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {
            "ok": False,
            "status": "error",
            "recorded": False,
            "saved_to_disk": False,
            "message": f"Microphone capture could not run: {exc}",
        }
    raw = proc.stdout or b""
    if proc.returncode != 0 or len(raw) < 32:
        return {
            "ok": False,
            "status": "no_signal",
            "recorded": False,
            "saved_to_disk": False,
            "message": "No microphone audio was captured (device may be muted or absent).",
        }
    samples = array.array("h")
    usable = len(raw) - (len(raw) % 2)
    samples.frombytes(raw[:usable])
    if not samples:
        rms_db = -96.0
        peak_db = -96.0
    else:
        sq_sum = sum(s * s for s in samples)
        rms = math.sqrt(sq_sum / len(samples)) / 32768.0
        peak = max(abs(s) for s in samples) / 32768.0
        rms_db = round(20.0 * math.log10(max(rms, 1e-5)), 1)
        peak_db = round(20.0 * math.log10(max(peak, 1e-5)), 1)
    heard = peak_db > -55.0
    return {
        "ok": True,
        "status": "green" if heard else "yellow",
        "recorded": True,
        "saved_to_disk": False,
        "duration_s": dur,
        "rms_db": rms_db,
        "peak_db": peak_db,
        "signal_detected": heard,
        "message": (
            f"Microphone heard sound (peak {peak_db} dB, RMS {rms_db} dB; kept only in memory)."
            if heard
            else f"Microphone opened cleanly but stayed very quiet (peak {peak_db} dB; check mute switch)."
        ),
    }


def _check_audio_mic(
    roots: FieldKitRoots,
    *,
    run_mic_test: bool = False,
    mic_confirmed: bool = False,
) -> dict[str, Any]:
    asound = roots.proc_root / "asound"
    cards_txt = _read_text(asound / "cards")
    pcm_txt = _read_text(asound / "pcm")

    cards: list[str] = []
    for line in cards_txt.splitlines():
        if re.match(r"^\s*\d+\s+\[", line):
            cards.append(line.strip())

    has_playback = "playback" in pcm_txt.lower()
    has_capture = "capture" in pcm_txt.lower()

    if not has_playback and cards:
        rc, out, _ = _run_cmd(roots, ["pactl", "list", "short", "sinks"])
        if rc == 0 and out.strip():
            has_playback = True
    if not has_capture and cards:
        rc, out, _ = _run_cmd(roots, ["pactl", "list", "short", "sources"])
        if rc == 0 and any(".monitor" not in ln and ln.strip() for ln in out.splitlines()):
            has_capture = True

    mic_test_result: dict[str, Any] | None = None
    if run_mic_test:
        mic_test_result = run_mic_level_test(duration_s=3.0, confirmed=mic_confirmed, roots=roots)

    if cards and has_playback and has_capture:
        status = "green"
        summary = f"Audio output and microphone detected ({len(cards)} sound card(s))."
        meaning = "Voice replies and speaking to SiOS are ready."
    elif cards and has_playback:
        status = "yellow"
        summary = f"Audio output detected ({len(cards)} card(s)), but no microphone input was found."
        meaning = "SiOS can speak to you; plug in a headset or USB mic to use voice input."
    else:
        status = "yellow"
        summary = "No sound card detected."
        meaning = "Chat works normally in text mode; audio hardware is absent or disabled."

    return {
        "id": "audio_mic",
        "title": "Audio & Microphone",
        "status": status,
        "summary": summary,
        "meaning": meaning,
        "details": {
            "cards_count": len(cards),
            "cards": cards[:6],
            "has_output": has_playback,
            "has_microphone": has_capture,
            "mic_test": mic_test_result,
        },
    }


def _check_battery_suspend(roots: FieldKitRoots) -> dict[str, Any]:
    ps_dir = roots.sys_root / "class" / "power_supply"
    batteries: list[dict[str, Any]] = []
    ac_online: bool | None = None

    if ps_dir.is_dir():
        for entry in sorted(ps_dir.iterdir()):
            ptype = _read_text(entry / "type").lower()
            if ptype == "battery":
                cap_txt = _read_text(entry / "capacity")
                cap = int(cap_txt) if cap_txt.isdigit() else None
                bstatus = _read_text(entry / "status") or "Unknown"
                ef = _read_text(entry / "energy_full") or _read_text(entry / "charge_full")
                efd = _read_text(entry / "energy_full_design") or _read_text(entry / "charge_full_design")
                health_pct: int | None = None
                if ef.isdigit() and efd.isdigit() and int(efd) > 0:
                    health_pct = min(100, round(int(ef) * 100 / int(efd)))
                batteries.append({
                    "name": entry.name,
                    "capacity_pct": cap,
                    "status": bstatus,
                    "health_pct": health_pct,
                })
            elif ptype == "mains":
                online_txt = _read_text(entry / "online")
                if online_txt in {"0", "1"}:
                    ac_online = online_txt == "1"

    power_states = _read_text(roots.sys_root / "power" / "state").split()
    mem_sleep = _read_text(roots.sys_root / "power" / "mem_sleep")
    suspend_supported = "mem" in power_states or "freeze" in power_states

    if batteries:
        b = batteries[0]
        cap = b["capacity_pct"]
        discharging = b["status"].lower() == "discharging"
        low = discharging and cap is not None and cap < 30
        if low:
            status = "yellow"
            summary = f"Battery at {cap}% ({b['status']}); suspend supported: {'yes' if suspend_supported else 'no'}."
            meaning = "Plug in your charger before installing SiOS so the PC cannot power off mid-install."
        elif not suspend_supported:
            status = "yellow"
            summary = f"Battery at {cap if cap is not None else '?'}% ({b['status']}); sleep/suspend states not advertised."
            meaning = "SiOS can install safely, though lid-close sleep may fall back to screen-off only."
        else:
            status = "green"
            summary = f"Battery at {cap if cap is not None else '?'}% ({b['status']}); sleep/suspend ready ({mem_sleep or 'mem'})."
            meaning = "Power and sleep support look healthy (report only — SiOS did not suspend your PC)."
    else:
        status = "green" if suspend_supported else "yellow"
        summary = f"Desktop / AC power (no battery); suspend supported: {'yes' if suspend_supported else 'no'}."
        meaning = "Continuous AC power is ideal for installing SiOS."

    return {
        "id": "battery_suspend",
        "title": "Battery & Suspend",
        "status": status,
        "summary": summary,
        "meaning": meaning,
        "details": {
            "has_battery": bool(batteries),
            "batteries": batteries,
            "ac_online": ac_online,
            "suspend_supported": suspend_supported,
            "power_states": power_states,
            "mem_sleep": mem_sleep,
        },
    }


def _check_disks_dualboot(
    roots: FieldKitRoots,
    sensitive: dict[str, set[str]],
) -> tuple[dict[str, Any], float]:
    """Strictly read-only disk, partition, and other-OS inspection. Never writes to disks."""
    rc, out, _ = _run_cmd(
        roots,
        ["lsblk", "-J", "-b", "-o", "NAME,SIZE,TYPE,FSTYPE,MOUNTPOINT,LABEL,MODEL,TRAN,RM,SERIAL,UUID"],
    )
    disks: list[dict[str, Any]] = []
    detected_oses: list[str] = []
    bitlocker = False
    luks = False
    largest_internal_gb = 0.0

    if rc == 0 and out.strip():
        try:
            parsed = json.loads(out)
        except json.JSONDecodeError:
            parsed = {}
        for dev in parsed.get("blockdevices", []) if isinstance(parsed, dict) else []:
            if not isinstance(dev, dict) or dev.get("type") != "disk":
                continue
            serial = str(dev.get("serial") or "").strip()
            if serial and len(serial) >= 4:
                sensitive["serials"].add(serial)
            size_b = int(dev.get("size") or 0)
            size_gb = round(size_b / GIB, 1)
            is_rm = bool(dev.get("rm")) or str(dev.get("tran") or "").lower() == "usb"
            if not is_rm and size_gb > largest_internal_gb:
                largest_internal_gb = size_gb
            parts: list[dict[str, Any]] = []
            for ch in dev.get("children") or []:
                if not isinstance(ch, dict):
                    continue
                fstype = str(ch.get("fstype") or "").lower()
                label = str(ch.get("label") or "")
                ch_size_gb = round(int(ch.get("size") or 0) / GIB, 1)
                if fstype == "ntfs":
                    if "Windows (NTFS)" not in detected_oses:
                        detected_oses.append("Windows (NTFS)")
                elif fstype == "bitlocker":
                    bitlocker = True
                    if "Windows (BitLocker)" not in detected_oses:
                        detected_oses.append("Windows (BitLocker)")
                elif fstype == "crypto_luks":
                    luks = True
                    if "Encrypted Linux (LUKS)" not in detected_oses:
                        detected_oses.append("Encrypted Linux (LUKS)")
                elif fstype in {"ext4", "btrfs", "xfs"} and not is_rm:
                    if "Linux" not in detected_oses:
                        detected_oses.append("Linux")
                parts.append({
                    "name": str(ch.get("name") or ""),
                    "size_gb": ch_size_gb,
                    "fstype": fstype or "unknown",
                    "mountpoint": str(ch.get("mountpoint") or ""),
                    "label": label[:40],
                })
            disks.append({
                "name": str(dev.get("name") or ""),
                "size_gb": size_gb,
                "model": str(dev.get("model") or "").strip()[:60],
                "transport": str(dev.get("tran") or ""),
                "removable": is_rm,
                "partitions": parts,
            })

    if not disks:
        block_dir = roots.sys_root / "block"
        if block_dir.is_dir():
            for entry in sorted(block_dir.iterdir()):
                if entry.name.startswith(("loop", "ram", "zram", "sr")):
                    continue
                sectors = _read_text(entry / "size")
                size_gb = round((int(sectors) * 512) / GIB, 1) if sectors.isdigit() else 0.0
                rm = _read_text(entry / "removable") == "1"
                if not rm and size_gb > largest_internal_gb:
                    largest_internal_gb = size_gb
                disks.append({
                    "name": entry.name,
                    "size_gb": size_gb,
                    "model": _read_text(entry / "device" / "model")[:60],
                    "transport": "",
                    "removable": rm,
                    "partitions": [],
                })

    alongside_room = largest_internal_gb >= 64.0 and not bitlocker
    replace_room = largest_internal_gb >= 16.0

    if not disks or not replace_room:
        status = "red"
        summary = f"Largest internal disk is {largest_internal_gb} GiB (minimum 16 GiB needed to install)."
        meaning = "You can still try SiOS from the live USB, but installing needs at least a 16 GiB internal drive."
    elif bitlocker:
        status = "yellow"
        summary = f"Windows with BitLocker detected on {largest_internal_gb} GiB disk (read-only check)."
        meaning = "Pause BitLocker in Windows before choosing 'Alongside your current OS', or use Replace mode if you don't need Windows."
    elif not alongside_room:
        status = "yellow"
        summary = f"{largest_internal_gb} GiB internal disk detected; OSes: {', '.join(detected_oses) or 'none'}."
        meaning = "Enough room to replace the OS (16 GiB+), though 'Alongside' dual-boot is tight under 64 GiB."
    else:
        os_txt = ", ".join(detected_oses) if detected_oses else "no other OS detected"
        status = "green"
        summary = f"{largest_internal_gb} GiB internal disk ({os_txt}); room for 'Alongside' or 'Replace'."
        meaning = "Read-only scan complete — nothing was written to your disks."

    return (
        {
            "id": "disks_dualboot",
            "title": "Disks, Partitions & Dual-Boot",
            "status": status,
            "summary": summary,
            "meaning": meaning,
            "details": {
                "read_only": True,
                "disks_count": len(disks),
                "disks": disks,
                "largest_internal_gb": largest_internal_gb,
                "detected_other_os": detected_oses,
                "bitlocker_detected": bitlocker,
                "luks_detected": luks,
                "alongside_has_room": alongside_room,
                "replace_has_room": replace_room,
            },
        },
        largest_internal_gb,
    )


def _check_input_display(roots: FieldKitRoots) -> dict[str, Any]:
    input_txt = _read_text(roots.proc_root / "bus" / "input" / "devices")
    keyboards: list[str] = []
    touchpads: list[str] = []
    pointers: list[str] = []
    current_name = ""
    for line in input_txt.splitlines():
        if line.startswith("N: Name="):
            current_name = line.split("=", 1)[1].strip().strip('"')
        elif line.startswith("H: Handlers="):
            low = f"{current_name} {line}".lower()
            if "kbd" in line.lower() and "power" not in low and "button" not in low:
                keyboards.append(current_name or "Keyboard")
            if any(k in low for k in ("touchpad", "synaptics", "elan", "trackpad", "alps")):
                touchpads.append(current_name or "Touchpad")
            elif "mouse" in line.lower():
                pointers.append(current_name or "Pointer")

    drm_dir = roots.sys_root / "class" / "drm"
    displays: list[dict[str, Any]] = []
    if drm_dir.is_dir():
        for entry in sorted(drm_dir.iterdir()):
            if not re.match(r"card\d+-", entry.name):
                continue
            st = _read_text(entry / "status")
            if st != "connected":
                continue
            modes = [m.strip() for m in _read_text(entry / "modes").splitlines() if m.strip()]
            displays.append({
                "connector": entry.name,
                "resolution": modes[0] if modes else "unknown",
                "scale": "1.0",
            })

    rc, out, _ = _run_cmd(roots, ["wlr-randr"])
    if rc == 0 and out.strip():
        cur_scale = None
        for line in out.splitlines():
            m = re.search(r"Scale:\s*([0-9.]+)", line)
            if m:
                cur_scale = m.group(1)
                if displays:
                    displays[0]["scale"] = cur_scale

    res_label = displays[0]["resolution"] if displays else "unknown"
    scale_label = displays[0]["scale"] if displays else "1.0"
    if keyboards and (touchpads or pointers) and displays:
        status = "green"
        tp_txt = f"touchpad ({touchpads[0]})" if touchpads else f"pointer ({pointers[0]})"
        summary = f"Keyboard, {tp_txt}, and display ({res_label} @ {scale_label}x) detected."
        meaning = "Typing, cursor control, and screen resolution are ready."
    elif displays or keyboards:
        status = "yellow"
        summary = f"Display: {res_label} @ {scale_label}x; keyboards: {len(keyboards)}, touchpads: {len(touchpads)}, mice: {len(pointers)}."
        meaning = "Basic input/display detected; if your laptop touchpad does not move, plug in a USB mouse and save this report."
    else:
        status = "yellow"
        summary = "No connected display or input devices reported in /sys and /proc."
        meaning = "Normal in headless environments; on a real PC, check the display cable or try safe graphics."

    return {
        "id": "input_display",
        "title": "Keyboard, Touchpad & Display",
        "status": status,
        "summary": summary,
        "meaning": meaning,
        "details": {
            "keyboards": keyboards[:4],
            "touchpads": touchpads[:4],
            "pointers": pointers[:4],
            "displays": displays[:4],
        },
    }


def _redact_ip_addresses(text: str) -> str:
    text = _IPV6_CANDIDATE_RE.sub(_redact_extra_ipv6, text)
    out = _IPV4_RE.sub("[REDACTED_IP]", text)
    out = _IPV6_RE.sub("[REDACTED_IP]", out)
    return _IPV6_CANDIDATE_RE.sub(_redact_extra_ipv6, out)


def _redact_extra_ipv6(match: re.Match[str]) -> str:
    candidate = match.group(0)
    # Ignore trailing sentence colons without losing an address ending in "::".
    trimmed = candidate
    while trimmed.endswith(":") and not trimmed.endswith("::"):
        trimmed = trimmed[:-1]
    suffix = candidate[len(trimmed):]
    if trimmed.count(":") < 2:
        return candidate
    try:
        ipaddress.IPv6Address(trimmed)
    except ValueError:
        return candidate
    return "[REDACTED_IP]" + suffix


def scrub_text(text: str, *, extra_literals: Mapping[str, set[str]] | None = None) -> str:
    """Remove MACs, UUIDs, IPs, serials, hostnames, usernames, and Wi-Fi SSIDs."""
    out = text
    out = _UUID_RE.sub("[REDACTED_UUID]", out)
    out = _MAC_RE.sub("[REDACTED_MAC]", out)

    pieces: list[str] = []
    position = 0
    for match in _ISO_TIMESTAMP_RE.finditer(out):
        timestamp = match.group(0)
        try:
            datetime.fromisoformat(timestamp[:10])
        except ValueError:
            continue
        pieces.append(_redact_ip_addresses(out[position:match.start()]))
        pieces.append(timestamp)
        position = match.end()
    pieces.append(_redact_ip_addresses(out[position:]))
    out = "".join(pieces)
    out = _SERIAL_KV_RE.sub(r"\1\2[REDACTED_SERIAL]", out)
    out = _HOSTNAME_KV_RE.sub(r"\1\2[REDACTED_HOSTNAME]", out)
    out = _SSID_KV_RE.sub(r"\1\2[REDACTED_SSID]", out)
    out = _HOME_USER_RE.sub(r"\1[REDACTED_USER]", out)

    if extra_literals:
        mapping = (
            ("serials", "[REDACTED_SERIAL]"),
            ("ssids", "[REDACTED_SSID]"),
            ("hostnames", "[REDACTED_HOSTNAME]"),
            ("usernames", "[REDACTED_USER]"),
        )
        for key, token in mapping:
            for val in sorted(extra_literals.get(key, set()), key=len, reverse=True):
                if len(val) >= 2:
                    out = re.sub(re.escape(val), token, out, flags=re.IGNORECASE)
    return out


def scrub_field_report(
    payload: Any,
    *,
    extra_literals: Mapping[str, set[str]] | None = None,
) -> Any:
    """Recursively scrub all strings inside a field report structure."""
    if isinstance(payload, str):
        return scrub_text(payload, extra_literals=extra_literals)
    if isinstance(payload, list):
        return [scrub_field_report(item, extra_literals=extra_literals) for item in payload]
    if isinstance(payload, dict):
        return {
            str(k): scrub_field_report(v, extra_literals=extra_literals)
            for k, v in payload.items()
        }
    return payload


def render_field_report_markdown(report: dict[str, Any]) -> str:
    """Render a scrubbed field report as calm, plain-English Markdown."""
    lines = [
        "# SiOS Real-Hardware Field Report",
        "",
        f"- **Generated (UTC):** {report.get('checked_at', '')}",
        f"- **Overall verdict:** {report.get('verdict_label', '')} ({report.get('verdict', '')})",
        f"- **Read-only scan:** yes (zero disk writes, zero network traffic)",
        f"- **Privacy scrubbed:** yes ({', '.join(report.get('redacted_categories', []))})",
        "",
        "## Summary",
        "",
        str(report.get("plain_summary", "")),
        "",
        "## Checks",
        "",
    ]
    badge_map = {"green": "[GREEN]", "yellow": "[YELLOW]", "red": "[RED]"}
    for chk in report.get("checks", []):
        badge = badge_map.get(str(chk.get("status", "")), "[INFO]")
        lines.append(f"### {badge} {chk.get('title', chk.get('id', 'Check'))}")
        lines.append(f"- **Finding:** {chk.get('summary', '')}")
        lines.append(f"- **What it means:** {chk.get('meaning', '')}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _find_writable_usb_dir(roots: FieldKitRoots) -> Path | None:
    """Locate a writable mounted USB/removable partition if one exists."""
    for base in roots.usb_mount_roots:
        if not base.is_dir():
            continue
        candidates = [base]
        try:
            for child in sorted(base.iterdir()):
                if child.is_dir():
                    candidates.append(child)
        except OSError:
            pass
        for cand in candidates:
            if os.access(cand, os.W_OK | os.X_OK):
                return cand
    return None


def resolve_report_target_dir(
    roots: FieldKitRoots | None = None,
    output_dir: Path | str | None = None,
) -> tuple[Path, str]:
    """Choose the save directory: explicit output_dir, else writable USB partition, else ~/Documents."""
    rk = roots or FieldKitRoots()
    if output_dir is not None:
        return (Path(output_dir), "custom")
    usb_dir = _find_writable_usb_dir(rk)
    if usb_dir is not None:
        return (usb_dir, "usb")
    home = rk.home_dir if rk.home_dir is not None else Path.home()
    return (home / "Documents", "documents")


def run_field_kit(
    *,
    roots: FieldKitRoots | None = None,
    run_mic_test: bool = False,
    mic_confirmed: bool = False,
) -> dict[str, Any]:
    """Run the complete 10-pillar read-only Real-Hardware Field Kit."""
    rk = roots or FieldKitRoots()
    sensitive = _collect_sensitive_literals(rk)

    fw_check = _check_firmware(rk)
    dmesg_check, missing_fw = _check_dmesg_firmware(rk)
    gpu_check, gpu_infos = _check_gpu_wayland(rk)
    disk_check, largest_gb = _check_disks_dualboot(rk, sensitive)
    cpu_check = _check_cpu_ram_ai(rk, gpu_infos, largest_gb)
    net_check = _check_network(rk, missing_fw, sensitive)
    bt_check = _check_bluetooth(rk, missing_fw)
    audio_check = _check_audio_mic(rk, run_mic_test=run_mic_test, mic_confirmed=mic_confirmed)
    batt_check = _check_battery_suspend(rk)
    input_check = _check_input_display(rk)

    checks = [
        fw_check,
        cpu_check,
        gpu_check,
        net_check,
        bt_check,
        audio_check,
        batt_check,
        disk_check,
        input_check,
        dmesg_check,
    ]

    statuses = [c["status"] for c in checks]
    red_count = statuses.count("red")
    yellow_count = statuses.count("yellow")
    green_count = statuses.count("green")
    if red_count > 0:
        verdict = "attention_needed"
        verdict_label = "Needs attention"
        plain_summary = (
            f"Checked this PC (read-only): {green_count} green, {yellow_count} yellow, {red_count} red. "
            "Review the red item(s) below before installing."
        )
    elif yellow_count > 0:
        verdict = "ready_with_notes"
        verdict_label = "Ready with notes"
        plain_summary = (
            f"Checked this PC (read-only): {green_count} green, {yellow_count} yellow, 0 red. "
            "SiOS can run here — check the yellow notes for any quirks."
        )
    else:
        verdict = "ready"
        verdict_label = "Ready"
        plain_summary = f"Checked this PC (read-only): all {green_count} checks are green. Ready for SiOS."

    redacted_categories = [
        "serial_numbers",
        "mac_addresses",
        "uuids",
        "hostnames",
        "usernames",
        "wifi_ssids",
        "ip_addresses",
    ]
    raw_report: dict[str, Any] = {
        "ok": True,
        "schema_version": 1,
        "read_only": True,
        "network_sent": False,
        "scrubbed": True,
        "redacted_categories": redacted_categories,
        "checked_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "verdict": verdict,
        "verdict_label": verdict_label,
        "counts": {"green": green_count, "yellow": yellow_count, "red": red_count},
        "plain_summary": plain_summary,
        "checks": checks,
    }
    scrubbed = scrub_field_report(raw_report, extra_literals=sensitive)
    target_dir, target_kind = resolve_report_target_dir(rk)
    scrubbed["suggested_target"] = target_kind
    scrubbed["suggested_target_label"] = "USB writable partition" if target_kind == "usb" else "~/Documents"
    scrubbed["markdown_preview"] = render_field_report_markdown(scrubbed)
    return scrubbed


def build_field_report_preview(
    report: dict[str, Any],
    *,
    roots: FieldKitRoots | None = None,
    output_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Build the exact scrubbed Markdown and JSON preview shown to the user before saving."""
    clean = {k: v for k, v in report.items() if k != "markdown_preview"}
    clean = scrub_field_report(clean)
    md_text = render_field_report_markdown(clean)
    json_text = json.dumps(clean, indent=2, sort_keys=True) + "\n"
    target_dir, target_kind = resolve_report_target_dir(roots, output_dir=output_dir)
    return {
        "ok": True,
        "scrubbed": True,
        "network_sent": False,
        "redacted_categories": list(clean.get("redacted_categories", [])),
        "target_kind": target_kind,
        "target_dir": str(target_dir),
        "markdown": md_text,
        "json_text": json_text,
    }


def _atomic_write_0600(path: Path, content: str) -> None:
    sec = is_secret_path(path)
    if (sec[0] if isinstance(sec, tuple) else bool(sec)):
        raise PermissionError(f"Refusing to write field report to secret path: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".sios-field-", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
        os.chmod(path, 0o600)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def save_field_report(
    report: dict[str, Any] | None = None,
    *,
    roots: FieldKitRoots | None = None,
    output_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Save the privacy-scrubbed field report as Markdown + JSON (mode 0600)."""
    rk = roots or FieldKitRoots()
    rep = report if report is not None else run_field_kit(roots=rk)
    preview = build_field_report_preview(rep, roots=rk, output_dir=output_dir)
    target_dir = Path(preview["target_dir"])
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    md_path = target_dir / f"sios-field-report-{stamp}.md"
    json_path = target_dir / f"sios-field-report-{stamp}.json"
    _atomic_write_0600(md_path, preview["markdown"])
    _atomic_write_0600(json_path, preview["json_text"])
    return {
        "ok": True,
        "scrubbed": True,
        "network_sent": False,
        "target_kind": preview["target_kind"],
        "md_path": str(md_path),
        "json_path": str(json_path),
        "permissions": "0600",
        "redacted_categories": preview["redacted_categories"],
        "markdown": preview["markdown"],
        "json_text": preview["json_text"],
    }
