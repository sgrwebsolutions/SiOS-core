"""Real-Hardware & Dual-Boot Pre-Flight Readiness Engine (ADR 0138).

Strictly read-only, zero-sudo, no shell invocation pre-flight check that inspects a
real laptop or desktop in < 100 ms and explains in calm, plain English whether
SiOS is ready to try as a Linux app, dual-boot alongside Windows, or install
directly.

Evaluates 7 real-hardware readiness pillars:
  1. Architecture & Mac Guard (x86_64 vs arm64/Apple Silicon)
  2. Firmware & Secure Boot (UEFI vs Legacy BIOS, SecureBoot efivar)
  3. Windows / BitLocker / Dual-Boot Safety (read-only lsblk inspection)
  4. Battery & Power Safety (/sys/class/power_supply/*, low-battery < 30% note)
  5. Storage Space (Linux App ~2 GiB, Replace ~16 GiB+, Dual-Boot ~32 GiB+)
  6. Wi-Fi, GPU, Audio & Bluetooth Readiness (PCI vendors + kernel classes)
  7. Performance Tier & Mode Fit (Weak / Standard / Strong, zero hardware shaming)
"""

from __future__ import annotations

import json
import os
import platform
import shutil
import subprocess
from pathlib import Path
from typing import Any

_VENDOR_NAMES: dict[str, str] = {
    "0x8086": "Intel",
    "0x1002": "AMD",
    "0x10de": "NVIDIA",
    "0x14e4": "Broadcom",
    "0x10ec": "Realtek",
    "0x168c": "Qualcomm Atheros",
    "0x17cb": "Qualcomm",
    "0x14c3": "MediaTek",
}

_GIB = 1024 * 1024 * 1024


def _read_text_safe(path: Path, max_bytes: int = 4096) -> str:
    try:
        with path.open("rb") as fh:
            return fh.read(max_bytes).decode("utf-8", errors="ignore").strip()
    except OSError:
        return ""


def _probe_secure_boot(efi_exists: bool) -> bool | None:
    if not efi_exists:
        return False
    efivars = Path("/sys/firmware/efi/efivars")
    if not efivars.is_dir():
        return None
    try:
        for entry in efivars.iterdir():
            if entry.name.startswith("SecureBoot-"):
                raw = entry.read_bytes()
                if raw:
                    return raw[-1] == 1
    except OSError:
        return None
    return None


def _probe_lsblk_devices() -> list[dict[str, Any]]:
    lsblk_bin = shutil.which("lsblk")
    if not lsblk_bin:
        return []
    try:
        proc = subprocess.run(
            [lsblk_bin, "-J", "-b", "-o", "NAME,FSTYPE,SIZE,MOUNTPOINT,PARTTYPENAME,TYPE"],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return []
        parsed = json.loads(proc.stdout)
        devs = parsed.get("blockdevices")
        return devs if isinstance(devs, list) else []
    except (OSError, subprocess.SubprocessError, ValueError):
        return []


def _probe_power_supplies() -> list[dict[str, Any]]:
    base = Path("/sys/class/power_supply")
    if not base.is_dir():
        return []
    items: list[dict[str, Any]] = []
    try:
        for entry in sorted(base.iterdir()):
            ps_type = _read_text_safe(entry / "type")
            if not ps_type:
                continue
            item: dict[str, Any] = {"name": entry.name, "type": ps_type}
            online_txt = _read_text_safe(entry / "online")
            if online_txt.isdigit():
                item["online"] = int(online_txt)
            cap_txt = _read_text_safe(entry / "capacity")
            if cap_txt.isdigit():
                item["capacity"] = int(cap_txt)
            status_txt = _read_text_safe(entry / "status")
            if status_txt:
                item["status"] = status_txt
            items.append(item)
    except OSError:
        return []
    return items


def _probe_net_interfaces() -> list[dict[str, Any]]:
    base = Path("/sys/class/net")
    if not base.is_dir():
        return []
    out: list[dict[str, Any]] = []
    try:
        for entry in sorted(base.iterdir()):
            if entry.name == "lo":
                continue
            uevent = _read_text_safe(entry / "uevent")
            is_wifi = (entry / "wireless").is_dir() or "DEVTYPE=wlan" in uevent
            out.append({"name": entry.name, "wireless": is_wifi})
    except OSError:
        return []
    return out


def _probe_pci_vendors() -> list[str]:
    base = Path("/sys/bus/pci/devices")
    if not base.is_dir():
        return []
    vendors: set[str] = set()
    try:
        for entry in base.iterdir():
            v = _read_text_safe(entry / "vendor").lower()
            if v.startswith("0x"):
                vendors.add(v)
    except OSError:
        return []
    return sorted(vendors)


def _probe_drm_cards() -> list[str]:
    base = Path("/sys/class/drm")
    if not base.is_dir():
        return []
    cards: list[str] = []
    try:
        for entry in sorted(base.iterdir()):
            if entry.name.startswith("card") and "-" not in entry.name:
                cards.append(entry.name)
    except OSError:
        return []
    return cards


def _probe_audio_cards() -> list[str]:
    txt = _read_text_safe(Path("/proc/asound/cards"), max_bytes=8192)
    if not txt or "no soundcards" in txt.lower():
        return []
    cards: list[str] = []
    for line in txt.splitlines():
        s = line.strip()
        if s and s[0].isdigit() and "[" in s:
            cards.append(s)
    return cards


def _probe_bluetooth_adapters() -> list[str]:
    base = Path("/sys/class/bluetooth")
    if not base.is_dir():
        return []
    try:
        return sorted(entry.name for entry in base.iterdir())
    except OSError:
        return []


def _probe_ram_mb() -> int:
    txt = _read_text_safe(Path("/proc/meminfo"), max_bytes=4096)
    for line in txt.splitlines():
        if line.startswith("MemTotal:"):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                return max(256, int(parts[1]) // 1024)
    return 4096


def _collect_live_probes(overrides: dict[str, Any] | None = None) -> dict[str, Any]:
    ov = dict(overrides or {})
    efi_exists = bool(ov["efi_exists"]) if "efi_exists" in ov else Path("/sys/firmware/efi").exists()
    if "free_bytes" in ov and "total_disk_bytes" in ov:
        free_bytes = int(ov["free_bytes"])
        total_disk_bytes = int(ov["total_disk_bytes"])
    else:
        try:
            usage = shutil.disk_usage(str(Path.home()))
            free_bytes = int(ov.get("free_bytes", usage.free))
            total_disk_bytes = int(ov.get("total_disk_bytes", usage.total))
        except OSError:
            free_bytes = int(ov.get("free_bytes", 0))
            total_disk_bytes = int(ov.get("total_disk_bytes", 0))
    return {
        "arch": str(ov.get("arch") or platform.machine() or "unknown"),
        "system": str(ov.get("system") or platform.system() or "Linux"),
        "efi_exists": efi_exists,
        "secure_boot": ov["secure_boot"] if "secure_boot" in ov else _probe_secure_boot(efi_exists),
        "lsblk_devices": ov["lsblk_devices"] if "lsblk_devices" in ov else _probe_lsblk_devices(),
        "power_supplies": ov["power_supplies"] if "power_supplies" in ov else _probe_power_supplies(),
        "free_bytes": free_bytes,
        "total_disk_bytes": total_disk_bytes,
        "net_interfaces": ov["net_interfaces"] if "net_interfaces" in ov else _probe_net_interfaces(),
        "pci_vendors": ov["pci_vendors"] if "pci_vendors" in ov else _probe_pci_vendors(),
        "drm_cards": ov["drm_cards"] if "drm_cards" in ov else _probe_drm_cards(),
        "audio_cards": ov["audio_cards"] if "audio_cards" in ov else _probe_audio_cards(),
        "bluetooth_adapters": ov["bluetooth_adapters"] if "bluetooth_adapters" in ov else _probe_bluetooth_adapters(),
        "cpu_cores": int(ov["cpu_cores"]) if "cpu_cores" in ov else int(os.cpu_count() or 1),
        "ram_mb": int(ov["ram_mb"]) if "ram_mb" in ov else _probe_ram_mb(),
    }


def _flatten_lsblk(devices: list[dict[str, Any]]) -> list[dict[str, Any]]:
    flat: list[dict[str, Any]] = []
    stack = list(devices or [])
    while stack:
        node = stack.pop(0)
        if not isinstance(node, dict):
            continue
        flat.append(node)
        children = node.get("children")
        if isinstance(children, list):
            stack.extend(children)
    return flat


def _check_architecture(arch: str, system: str) -> dict[str, Any]:
    low = arch.strip().lower()
    if low in {"x86_64", "amd64"}:
        return {
            "id": "architecture",
            "title": "Architecture & PC Compatibility",
            "status": "ok",
            "summary": f"64-bit Intel/AMD PC detected ({arch}) — fully supported by SiOS.",
            "detail": f"OS host: {system}, architecture: {arch}.",
        }
    if low in {"arm64", "aarch64"}:
        return {
            "id": "architecture",
            "title": "Architecture & PC Compatibility",
            "status": "unsupported",
            "summary": (
                f"This looks like an ARM / Apple Silicon computer ({arch}). "
                "SiOS currently runs on 64-bit Intel and AMD PCs, so it cannot be installed on this machine yet."
            ),
            "detail": "Try SiOS on any 64-bit Intel or AMD laptop or desktop.",
        }
    return {
        "id": "architecture",
        "title": "Architecture & PC Compatibility",
        "status": "unsupported",
        "summary": (
            f"Processor architecture '{arch}' is not supported yet. "
            "SiOS requires a 64-bit Intel or AMD PC (x86_64)."
        ),
        "detail": f"Detected architecture: {arch}.",
    }


def _check_firmware(efi_exists: bool, secure_boot: bool | None) -> dict[str, Any]:
    if efi_exists:
        if secure_boot is True:
            return {
                "id": "firmware_secure_boot",
                "title": "Firmware & Secure Boot",
                "status": "note",
                "summary": (
                    "UEFI with Secure Boot is enabled — turn off Secure Boot once in BIOS/UEFI settings "
                    "if your PC blocks booting the SiOS USB installer."
                ),
                "detail": "Firmware: UEFI, Secure Boot: enabled.",
            }
        if secure_boot is False:
            return {
                "id": "firmware_secure_boot",
                "title": "Firmware & Secure Boot",
                "status": "ok",
                "summary": "UEFI firmware detected with Secure Boot off — ready to boot from USB.",
                "detail": "Firmware: UEFI, Secure Boot: disabled.",
            }
        return {
            "id": "firmware_secure_boot",
            "title": "Firmware & Secure Boot",
            "status": "ok",
            "summary": (
                "UEFI firmware detected. Secure Boot status was not exposed without admin access — "
                "if the USB installer does not boot, disable Secure Boot once in BIOS."
            ),
            "detail": "Firmware: UEFI, Secure Boot: unreadable without root.",
        }
    return {
        "id": "firmware_secure_boot",
        "title": "Firmware & Secure Boot",
        "status": "ok",
        "summary": "Legacy BIOS firmware detected — SiOS supports both UEFI and Legacy BIOS.",
        "detail": "Firmware: Legacy BIOS.",
    }


def _check_dual_boot(devices: list[dict[str, Any]]) -> tuple[dict[str, Any], dict[str, bool]]:
    flat = _flatten_lsblk(devices)
    has_windows = False
    has_bitlocker = False
    has_luks = False
    for dev in flat:
        fstype = str(dev.get("fstype") or "").lower()
        ptype = str(dev.get("parttypename") or "").lower()
        if "bitlocker" in fstype or "bitlocker" in ptype:
            has_bitlocker = True
            has_windows = True
        if fstype == "ntfs" or "microsoft" in ptype or "windows" in ptype:
            has_windows = True
        if "crypto_luks" in fstype or "luks" in ptype:
            has_luks = True

    flags = {
        "has_windows": has_windows,
        "has_bitlocker": has_bitlocker,
        "has_luks": has_luks,
    }
    if has_bitlocker:
        return (
            {
                "id": "dual_boot_safety",
                "title": "Windows, BitLocker & Dual-Boot Safety",
                "status": "note",
                "summary": (
                    "Windows BitLocker encryption was spotted — pause or turn off BitLocker in Windows "
                    "before resizing partitions for dual-boot, and keep your recovery key handy."
                ),
                "detail": "Read-only partition check; no disks were touched.",
            },
            flags,
        )
    if has_windows:
        return (
            {
                "id": "dual_boot_safety",
                "title": "Windows, BitLocker & Dual-Boot Safety",
                "status": "note",
                "summary": (
                    "Existing Windows partition detected — you can try SiOS as a Linux app or install "
                    "alongside Windows without erasing your files (32+ GiB free recommended)."
                ),
                "detail": "Read-only partition check; no disks were touched.",
            },
            flags,
        )
    if has_luks:
        return (
            {
                "id": "dual_boot_safety",
                "title": "Windows, BitLocker & Dual-Boot Safety",
                "status": "note",
                "summary": (
                    "Encrypted Linux partition (LUKS) detected — back up important files before resizing "
                    "partitions, or try SiOS safely in Linux App Mode first."
                ),
                "detail": "Read-only partition check; no disks were touched.",
            },
            flags,
        )
    return (
        {
            "id": "dual_boot_safety",
            "title": "Windows, BitLocker & Dual-Boot Safety",
            "status": "ok",
            "summary": "No Windows or BitLocker conflicts detected — clean disk layout for trying or installing SiOS.",
            "detail": "Read-only partition check; no disks were touched.",
        },
        flags,
    )


def _check_battery(supplies: list[dict[str, Any]]) -> tuple[dict[str, Any], dict[str, Any]]:
    ac_online = any(
        str(s.get("type") or "").lower() == "mains" and int(s.get("online") or 0) == 1
        for s in supplies
    )
    batteries = [s for s in supplies if str(s.get("type") or "").lower() == "battery"]
    if not batteries:
        return (
            {
                "id": "battery_power",
                "title": "Battery & Power Safety",
                "status": "ok",
                "summary": "Desktop or wall-powered system detected — safe power for installation.",
                "detail": "No laptop battery present.",
            },
            {"on_battery": False, "ac_online": True, "battery_percent": None},
        )
    bat = batteries[0]
    pct = bat.get("capacity")
    status_str = str(bat.get("status") or "").lower()
    charging = ac_online or status_str in {"charging", "full", "not charging"}
    pct_int = int(pct) if isinstance(pct, int) else None
    meta = {"on_battery": not charging, "ac_online": charging, "battery_percent": pct_int}
    if not charging and pct_int is not None and pct_int < 30:
        return (
            {
                "id": "battery_power",
                "title": "Battery & Power Safety",
                "status": "note",
                "summary": (
                    f"Battery is at {pct_int}% and unplugged — plug in your charger before installing "
                    "SiOS so power cannot cut out mid-install."
                ),
                "detail": f"Battery status: {bat.get('status') or 'Discharging'} ({pct_int}%).",
            },
            meta,
        )
    if charging:
        pct_note = f" ({pct_int}%)" if pct_int is not None else ""
        return (
            {
                "id": "battery_power",
                "title": "Battery & Power Safety",
                "status": "ok",
                "summary": f"Charger plugged in{pct_note} — safe power for installation.",
                "detail": f"Power status: {bat.get('status') or 'Charging'}.",
            },
            meta,
        )
    pct_note = f"{pct_int}%" if pct_int is not None else "adequate"
    return (
        {
            "id": "battery_power",
            "title": "Battery & Power Safety",
            "status": "ok",
            "summary": f"Battery is at {pct_note} — plugging in your charger is still recommended before installing.",
            "detail": f"Battery status: {bat.get('status') or 'Discharging'}.",
        },
        meta,
    )


def _check_storage(free_bytes: int, total_bytes: int) -> tuple[dict[str, Any], float]:
    free_gib = round(max(0, free_bytes) / _GIB, 1)
    total_gib = round(max(0, total_bytes) / _GIB, 1)
    if free_gib >= 32.0:
        return (
            {
                "id": "storage_space",
                "title": "Storage Space",
                "status": "ok",
                "summary": (
                    f"{free_gib} GiB free — plenty of room for Linux App Mode (~2 GiB), "
                    "Replace Mode (~16 GiB+), or Alongside Dual-Boot (~32 GiB+)."
                ),
                "detail": f"Free: {free_gib} GiB of {total_gib} GiB total.",
            },
            free_gib,
        )
    if free_gib >= 16.0:
        return (
            {
                "id": "storage_space",
                "title": "Storage Space",
                "status": "note",
                "summary": (
                    f"{free_gib} GiB free — ready for Linux App Mode (~2 GiB) or Replace Mode (~16 GiB+). "
                    "Free up to 32+ GiB if you want Alongside Dual-Boot."
                ),
                "detail": f"Free: {free_gib} GiB of {total_gib} GiB total.",
            },
            free_gib,
        )
    if free_gib >= 2.0:
        return (
            {
                "id": "storage_space",
                "title": "Storage Space",
                "status": "note",
                "summary": (
                    f"{free_gib} GiB free — enough to try SiOS in Linux App Mode (~2 GiB), "
                    "but tight for a full OS install (16–32+ GiB recommended)."
                ),
                "detail": f"Free: {free_gib} GiB of {total_gib} GiB total.",
            },
            free_gib,
        )
    return (
        {
            "id": "storage_space",
            "title": "Storage Space",
            "status": "note",
            "summary": (
                f"Only {free_gib} GiB free — free up at least 2 GiB to try Linux App Mode "
                "or 16+ GiB before installing SiOS."
            ),
            "detail": f"Free: {free_gib} GiB of {total_gib} GiB total.",
        },
        free_gib,
    )


def _check_peripherals(
    net_interfaces: list[dict[str, Any]],
    pci_vendors: list[str],
    drm_cards: list[str],
    audio_cards: list[str],
    bt_adapters: list[str],
) -> tuple[dict[str, Any], dict[str, Any]]:
    vendors_low = {str(v).lower() for v in pci_vendors}
    vendor_labels = sorted({_VENDOR_NAMES[v] for v in vendors_low if v in _VENDOR_NAMES})
    has_nvidia = "0x10de" in vendors_low
    has_broadcom = "0x14e4" in vendors_low
    wifi_ifaces = [str(n.get("name")) for n in net_interfaces if n.get("wireless")]

    notes: list[str] = []
    if has_nvidia:
        notes.append(
            "NVIDIA graphics detected — display works out of the box, and you can enable the "
            "optional NVIDIA driver after installing for heavy 3D or gaming."
        )
    if has_broadcom:
        notes.append(
            "Broadcom hardware detected — some Broadcom Wi-Fi chips need a quick firmware package "
            "over Ethernet or USB tethering after install."
        )

    parts: list[str] = []
    if vendor_labels:
        parts.append(f"Hardware vendors: {', '.join(vendor_labels)}")
    parts.append(f"Wi-Fi: {'detected (' + ', '.join(wifi_ifaces) + ')' if wifi_ifaces else 'not seen (wired/VM)'}")
    parts.append(f"Display: {len(drm_cards)} adapter(s)")
    parts.append(f"Audio: {len(audio_cards)} card(s)")
    parts.append(f"Bluetooth: {'ready' if bt_adapters else 'none detected'}")

    meta = {
        "vendors": vendor_labels,
        "has_nvidia": has_nvidia,
        "has_broadcom": has_broadcom,
        "wifi_interfaces": wifi_ifaces,
        "drm_cards": list(drm_cards),
        "audio_cards_count": len(audio_cards),
        "bluetooth_count": len(bt_adapters),
    }

    if notes:
        return (
            {
                "id": "peripherals_drivers",
                "title": "Wi-Fi, GPU, Audio & Bluetooth Readiness",
                "status": "note",
                "summary": " ".join(notes),
                "detail": " | ".join(parts),
            },
            meta,
        )
    return (
        {
            "id": "peripherals_drivers",
            "title": "Wi-Fi, GPU, Audio & Bluetooth Readiness",
            "status": "ok",
            "summary": "Graphics, Wi-Fi, audio, and Bluetooth look ready out of the box with built-in open drivers.",
            "detail": " | ".join(parts),
        },
        meta,
    )


def _check_performance_tier(cpu_cores: int, ram_mb: int) -> tuple[dict[str, Any], str]:
    cores = max(1, int(cpu_cores))
    ram_gb = round(max(256, int(ram_mb)) / 1024.0, 1)
    if cores <= 2 or ram_mb <= 4096:
        tier = "weak"
        summary = (
            f"Your PC will run smoothly in Weak mode — fast, light, and offline-ready "
            f"({cores} CPU core{'s' if cores != 1 else ''}, {ram_gb} GiB RAM)."
        )
    elif cores >= 8 and ram_mb >= 16384:
        tier = "strong"
        summary = (
            f"Your PC fits Strong mode — plenty of headroom for local AI models and smooth multitasking "
            f"({cores} CPU cores, {ram_gb} GiB RAM)."
        )
    else:
        tier = "standard"
        summary = (
            f"Your PC fits Standard mode — smooth everyday speed with balanced memory and local intelligence "
            f"({cores} CPU cores, {ram_gb} GiB RAM)."
        )
    return (
        {
            "id": "performance_tier",
            "title": "Performance Tier & Mode Fit",
            "status": "ok",
            "summary": summary,
            "detail": f"Detected {cores} logical core(s) and ~{ram_gb} GiB RAM.",
        },
        tier,
    )


def run_hardware_preflight(
    *,
    probes: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run the 7-pillar read-only real-hardware & dual-boot pre-flight check."""
    p = _collect_live_probes(probes)

    arch_check = _check_architecture(p["arch"], p["system"])
    fw_check = _check_firmware(p["efi_exists"], p["secure_boot"])
    dual_check, dual_flags = _check_dual_boot(p["lsblk_devices"])
    bat_check, bat_meta = _check_battery(p["power_supplies"])
    storage_check, free_gib = _check_storage(p["free_bytes"], p["total_disk_bytes"])
    periph_check, periph_meta = _check_peripherals(
        p["net_interfaces"],
        p["pci_vendors"],
        p["drm_cards"],
        p["audio_cards"],
        p["bluetooth_adapters"],
    )
    perf_check, tier = _check_performance_tier(p["cpu_cores"], p["ram_mb"])

    checks = [
        arch_check,
        fw_check,
        dual_check,
        bat_check,
        storage_check,
        periph_check,
        perf_check,
    ]
    notes = [c["summary"] for c in checks if c["status"] in {"note", "unsupported"}]

    if arch_check["status"] == "unsupported":
        verdict = "not_supported"
        recommended_mode = "unsupported"
        plain_summary = arch_check["summary"]
    else:
        verdict = "ready_with_notes" if any(c["status"] == "note" for c in checks) else "ready"
        has_existing_os = dual_flags["has_windows"] or dual_flags["has_bitlocker"] or dual_flags["has_luks"]
        if free_gib < 16.0:
            recommended_mode = "linux_app"
        elif has_existing_os:
            recommended_mode = "alongside" if free_gib >= 32.0 else "linux_app"
        else:
            recommended_mode = "replace"

        mode_labels = {
            "linux_app": "Linux App Mode",
            "alongside": "Alongside Dual-Boot",
            "replace": "Full Install (Replace Mode)",
        }
        mode_text = mode_labels[recommended_mode]
        if verdict == "ready":
            plain_summary = (
                f"Your PC is ready for SiOS ({tier.title()} mode). "
                f"Recommended next step: {mode_text}."
            )
        else:
            plain_summary = (
                f"Your PC can run SiOS ({tier.title()} mode) with {len(notes)} quick note"
                f"{'s' if len(notes) != 1 else ''} to check first. "
                f"Recommended next step: {mode_text}."
            )

    return {
        "ok": True,
        "verdict": verdict,
        "plain_summary": plain_summary,
        "recommended_install_mode": recommended_mode,
        "checks": checks,
        "notes": notes,
        "hardware": {
            "arch": p["arch"],
            "system": p["system"],
            "firmware": "UEFI" if p["efi_exists"] else "Legacy BIOS",
            "secure_boot": p["secure_boot"],
            "cpu_cores": p["cpu_cores"],
            "ram_mb": p["ram_mb"],
            "tier": tier,
            "free_gib": free_gib,
            "total_gib": round(max(0, p["total_disk_bytes"]) / _GIB, 1),
            **dual_flags,
            **bat_meta,
            **periph_meta,
        },
    }
