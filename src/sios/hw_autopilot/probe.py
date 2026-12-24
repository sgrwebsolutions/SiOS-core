"""Hardware driver & firmware detector for Debian 13 (lspci, lsusb, dmesg, printers, scanners)."""

from __future__ import annotations

import re
import shutil
import subprocess
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any


@dataclass
class HardwareSnapshot:
    lspci_nnk: str = ""
    lsusb: str = ""
    dmesg: str = ""
    lpinfo: str = ""
    scanimage: str = ""
    installed_packages: set[str] = field(default_factory=set)
    boot_fallback_ready: bool = True
    snapshot_capable: bool = True


@dataclass
class DriverFinding:
    category: str  # gpu | wifi | bluetooth | audio | printer | scanner | firmware
    device: str
    severity: str  # missing | suboptimal
    current_driver: str
    recommended_packages: list[str]
    requires_nonfree: bool = False
    touches_boot_critical: bool = False
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


_DMESG_FW_RE = re.compile(r"Direct firmware load for ([^\s]+) failed", re.I)

_FW_PREFIX_TO_PKG: tuple[tuple[str, str, str], ...] = (
    ("iwlwifi", "firmware-iwlwifi", "wifi"),
    ("intel/ibt", "firmware-iwlwifi", "bluetooth"),
    ("intel/sof", "firmware-sof-signed", "audio"),
    ("rtl_nic/", "firmware-realtek", "wifi"),
    ("rtlwifi/", "firmware-realtek", "wifi"),
    ("rtw88/", "firmware-realtek", "wifi"),
    ("rtw89/", "firmware-realtek", "wifi"),
    ("rtl_bt/", "firmware-realtek", "bluetooth"),
    ("amdgpu/", "firmware-amd-graphics", "gpu"),
    ("radeon/", "firmware-amd-graphics", "gpu"),
    ("i915/", "firmware-intel-graphics", "gpu"),
    ("xe/", "firmware-intel-graphics", "gpu"),
    ("ath10k/", "firmware-atheros", "wifi"),
    ("ath11k/", "firmware-atheros", "wifi"),
    ("ath12k/", "firmware-atheros", "wifi"),
    ("brcm/", "firmware-brcm80211", "wifi"),
    ("mediatek/", "firmware-mediatek", "wifi"),
)


def _run_text(cmd: list[str], timeout: float = 8.0) -> str:
    if not shutil.which(cmd[0]):
        return ""
    try:
        p = subprocess.run(cmd, check=False, capture_output=True, text=True, timeout=timeout)
        return p.stdout or ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


def collect_live_snapshot() -> HardwareSnapshot:
    """Collect real hardware probe output on the current Linux machine."""
    pkgs_out = _run_text(["dpkg-query", "-W", "-f=${Package}\n"])
    installed = {line.strip() for line in pkgs_out.splitlines() if line.strip()}
    grub_cfg = Path("/boot/grub/grub.cfg")
    boot_fallback = grub_cfg.is_file() or Path("/boot/efi").is_dir()
    snapshot_ok = bool(shutil.which("btrfs")) or Path("/boot").is_dir()
    return HardwareSnapshot(
        lspci_nnk=_run_text(["lspci", "-nnk"]),
        lsusb=_run_text(["lsusb"]),
        dmesg=_run_text(["dmesg"]),
        lpinfo=_run_text(["lpinfo", "-v"]),
        scanimage=_run_text(["scanimage", "-L"]),
        installed_packages=installed,
        boot_fallback_ready=boot_fallback,
        snapshot_capable=snapshot_ok,
    )


def _parse_lspci_blocks(text: str) -> list[dict[str, str]]:
    blocks: list[dict[str, str]] = []
    cur: dict[str, str] | None = None
    for line in text.splitlines():
        if not line.strip():
            continue
        if not line[0].isspace():
            if cur:
                blocks.append(cur)
            cur = {"header": line.strip(), "driver": "", "modules": ""}
        elif cur is not None:
            low = line.strip().lower()
            if low.startswith("kernel driver in use:"):
                cur["driver"] = line.split(":", 1)[1].strip()
            elif low.startswith("kernel modules:"):
                cur["modules"] = line.split(":", 1)[1].strip()
    if cur:
        blocks.append(cur)
    return blocks


def detect_driver_gaps(snapshot: HardwareSnapshot) -> list[DriverFinding]:
    """Analyze lspci, lsusb, dmesg, printers, and scanners to find missing or suboptimal drivers."""
    findings: list[DriverFinding] = []
    seen_keys: set[tuple[str, tuple[str, ...]]] = set()
    installed = snapshot.installed_packages

    def add(f: DriverFinding) -> None:
        missing_pkgs = [p for p in f.recommended_packages if p not in installed]
        if not missing_pkgs:
            return
        f.recommended_packages = missing_pkgs
        key = (f.category, tuple(sorted(missing_pkgs)))
        if key not in seen_keys:
            seen_keys.add(key)
            findings.append(f)

    # 1. PCI devices (GPUs, Wi-Fi, Audio DSP)
    for blk in _parse_lspci_blocks(snapshot.lspci_nnk):
        hdr = blk["header"]
        low = hdr.lower()
        drv = blk["driver"].lower()

        # NVIDIA GPU (10de:)
        if ("[10de:" in low or "nvidia" in low) and any(k in low for k in ("vga", "3d controller", "display")):
            if drv != "nvidia" or "nvidia-driver" not in installed:
                add(
                    DriverFinding(
                        category="gpu",
                        device=hdr,
                        severity="suboptimal" if drv == "nouveau" else "missing",
                        current_driver=drv or "none",
                        recommended_packages=["nvidia-driver", "nvidia-vulkan-icd"],
                        requires_nonfree=True,
                        touches_boot_critical=True,
                        reason=(
                            "NVIDIA GPU is using open-source nouveau driver; proprietary NVIDIA driver unlocks full performance and Vulkan."
                            if drv == "nouveau"
                            else "NVIDIA GPU has no active graphics driver."
                        ),
                    )
                )

        # AMD GPU (1002:)
        elif ("[1002:" in low or "amd/ati" in low) and any(k in low for k in ("vga", "display")):
            add(
                DriverFinding(
                    category="gpu",
                    device=hdr,
                    severity="suboptimal" if drv == "amdgpu" else "missing",
                    current_driver=drv or "none",
                    recommended_packages=["firmware-amd-graphics", "mesa-vulkan-drivers"],
                    requires_nonfree=True,
                    touches_boot_critical=True,
                    reason="AMD GPU needs AMD firmware and Mesa Vulkan drivers for full acceleration.",
                )
            )

        # Intel GPU (8086:)
        elif "[8086:" in low and any(k in low for k in ("vga", "display")):
            add(
                DriverFinding(
                    category="gpu",
                    device=hdr,
                    severity="suboptimal",
                    current_driver=drv or "none",
                    recommended_packages=["mesa-vulkan-drivers", "firmware-intel-graphics"],
                    requires_nonfree=True,
                    touches_boot_critical=False,
                    reason="Intel graphics benefits from Mesa Vulkan drivers and GuC/HuC firmware.",
                )
            )

        # Wi-Fi / Network controllers
        elif "network controller" in low or "wi-fi" in low or "wireless" in low:
            if "[8086:" in low or "intel" in low:
                add(DriverFinding("wifi", hdr, "missing" if not drv else "suboptimal", drv or "none", ["firmware-iwlwifi"], True, False, "Intel Wi-Fi requires firmware-iwlwifi."))
            elif "[10ec:" in low or "realtek" in low:
                add(DriverFinding("wifi", hdr, "missing" if not drv else "suboptimal", drv or "none", ["firmware-realtek"], True, False, "Realtek Wi-Fi/Ethernet requires firmware-realtek."))
            elif "[168c:" in low or "[17cb:" in low or "atheros" in low or "qualcomm" in low:
                add(DriverFinding("wifi", hdr, "missing" if not drv else "suboptimal", drv or "none", ["firmware-atheros"], True, False, "Qualcomm/Atheros Wi-Fi requires firmware-atheros."))
            elif "[14e4:" in low or "broadcom" in low:
                add(DriverFinding("wifi", hdr, "missing" if not drv else "suboptimal", drv or "none", ["firmware-brcm80211"], True, False, "Broadcom Wi-Fi requires firmware-brcm80211."))
            elif "[14c3:" in low or "mediatek" in low:
                add(DriverFinding("wifi", hdr, "missing" if not drv else "suboptimal", drv or "none", ["firmware-mediatek"], True, False, "MediaTek Wi-Fi requires firmware-mediatek."))

        # Intel SOF Audio DSP
        elif ("multimedia audio" in low or "audio device" in low) and ("[8086:" in low or "sof" in blk["modules"].lower()):
            if not drv or "sof" in blk["modules"].lower():
                add(
                    DriverFinding(
                        category="audio",
                        device=hdr,
                        severity="missing" if not drv else "suboptimal",
                        current_driver=drv or "none",
                        recommended_packages=["firmware-sof-signed"],
                        requires_nonfree=True,
                        touches_boot_critical=False,
                        reason="Intel Sound Open Firmware (SOF) DSP requires firmware-sof-signed for speakers and internal mic.",
                    )
                )

    # 2. dmesg missing firmware messages (catches exact kernel firmware load failures!)
    for match in _DMESG_FW_RE.finditer(snapshot.dmesg):
        fw_file = match.group(1)
        fw_low = fw_file.lower()
        for prefix, pkg, cat in _FW_PREFIX_TO_PKG:
            if fw_low.startswith(prefix):
                add(
                    DriverFinding(
                        category=cat,
                        device=f"Kernel firmware request: {fw_file}",
                        severity="missing",
                        current_driver="none",
                        recommended_packages=[pkg],
                        requires_nonfree=True,
                        touches_boot_critical=(cat == "gpu"),
                        reason=f"Kernel logged missing firmware '{fw_file}'; provided by {pkg}.",
                    )
                )
                break

    # 3. USB peripherals (Bluetooth, Printers, Scanners)
    for line in snapshot.lsusb.splitlines():
        low = line.lower()
        if "bluetooth" in low and "bluez" not in installed:
            add(DriverFinding("bluetooth", line.strip(), "missing", "none", ["bluez", "firmware-realtek" if "realtek" in low else "firmware-iwlwifi"], True, False, "USB Bluetooth adapter needs BlueZ and firmware."))
        if any(k in low for k in ("printer", "laserjet", "deskjet", "officejet", "pixma")):
            add(DriverFinding("printer", line.strip(), "missing", "none", ["cups", "cups-browsed", "printer-driver-all", "foomatic-db"], False, False, "Printer detected; install CUPS driverless IPP Everywhere + Foomatic support."))
        if "scanner" in low or "perfection" in low or "lide" in low:
            add(DriverFinding("scanner", line.strip(), "missing", "none", ["sane-airscan", "sane-utils"], False, False, "Scanner detected; install SANE AirScan driverless support."))

    # 4. Network IPP printers & AirScan scanners
    if any(k in snapshot.lpinfo.lower() for k in ("ipp", "dnssd", "usb://")):
        add(DriverFinding("printer", "Detected IPP/USB printer", "missing", "none", ["cups", "cups-browsed", "foomatic-db"], False, False, "Enable IPP Everywhere driverless printing + Foomatic."))
    if any(k in snapshot.scanimage.lower() for k in ("airscan", "escl", "wsd", "usb")):
        add(DriverFinding("scanner", "Detected eSCL/WSD/USB scanner", "missing", "none", ["sane-airscan", "sane-utils"], False, False, "Enable driverless SANE AirScan support."))

    return findings
