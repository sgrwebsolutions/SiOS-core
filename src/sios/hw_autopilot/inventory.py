"""Deep hardware inventory & diagnosis for SiOS Hardware Autopilot (ADR 0038).

Inspects PCI/USB IDs (lspci/lsusb/sysfs modalias), loaded kernel modules,
missing firmware (dmesg + journalctl), rfkill, NetworkManager state,
PipeWire/ALSA sinks & mute state, GPU vendor/driver/Vulkan/OpenGL,
Secure Boot state, and local APT cache availability.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from sios.hw_autopilot.probe import HardwareSnapshot


@dataclass
class PciDevice:
    slot: str
    device_class: str
    description: str
    vendor_id: str = ""
    device_id: str = ""
    kernel_driver: str = ""
    kernel_modules: list[str] = field(default_factory=list)
    modalias: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class UsbDevice:
    bus_dev: str
    vendor_id: str
    product_id: str
    description: str
    modalias: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class AudioSink:
    sink_id: str
    name: str
    kind: str  # speakers | hdmi | bluetooth | dummy | usb | unknown
    is_default: bool = False
    muted: bool = False
    volume_pct: int = 70

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class GpuDeviceStatus:
    vendor: str  # nvidia | amd | intel | vm | unknown
    name: str
    pci_slot: str = ""
    current_driver: str = ""
    vulkan_available: bool = False
    opengl_renderer: str = ""
    is_software_gl: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class DeepHardwareSnapshot:
    """Comprehensive hardware state used by Hardware Autopilot diagnosis & fixtures."""

    lspci_nnk: str = ""
    lsusb: str = ""
    dmesg: str = ""
    journal_kernel: str = ""
    lsmod: str = ""
    sysfs_modaliases: list[str] = field(default_factory=list)
    rfkill_output: str = ""
    nmcli_general: str = ""
    nmcli_connections: str = ""
    iw_reg_output: str = ""
    wpctl_status: str = ""
    pactl_sinks: str = ""
    pipewire_active: bool = True
    vulkaninfo_summary: str = ""
    glxinfo_summary: str = ""
    secure_boot_enabled: bool = False
    lpinfo: str = ""
    scanimage: str = ""
    installed_packages: set[str] = field(default_factory=set)
    cached_packages: set[str] = field(default_factory=set)
    online: bool = True
    usb_tether_available: bool = False
    boot_fallback_ready: bool = True
    snapshot_capable: bool = True
    kernel_cmdline: str = "quiet splash"

    def to_legacy_snapshot(self) -> HardwareSnapshot:
        return HardwareSnapshot(
            lspci_nnk=self.lspci_nnk,
            lsusb=self.lsusb,
            dmesg=(self.dmesg + "\n" + self.journal_kernel).strip(),
            lpinfo=self.lpinfo,
            scanimage=self.scanimage,
            installed_packages=set(self.installed_packages),
            boot_fallback_ready=self.boot_fallback_ready,
            snapshot_capable=self.snapshot_capable,
        )


@dataclass
class HardwareIssue:
    issue_id: str
    subsystem: str  # wifi | sound | gpu | bluetooth | printer | webcam | scanner
    recipe_id: str
    severity: str  # critical | degraded | info
    risk: str  # safe_auto | ask_user
    device: str
    summary_en: str
    summary_fr: str = ""
    summary_ru: str = ""
    recommended_packages: list[str] = field(default_factory=list)
    requires_reboot: bool = False
    touches_boot_critical: bool = False
    requires_nonfree: bool = False
    params: dict[str, Any] = field(default_factory=dict)

    def explain(self, lang: str = "en") -> str:
        code = (lang or "en").strip().lower()[:2]
        if code == "fr" and self.summary_fr:
            return self.summary_fr
        if code == "ru" and self.summary_ru:
            return self.summary_ru
        return self.summary_en

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class HardwareDiagnosis:
    pci_devices: list[PciDevice] = field(default_factory=list)
    usb_devices: list[UsbDevice] = field(default_factory=list)
    loaded_modules: set[str] = field(default_factory=set)
    missing_firmware: list[str] = field(default_factory=list)
    wifi_soft_blocked: bool = False
    wifi_hard_blocked: bool = False
    bt_soft_blocked: bool = False
    wifi_connected: bool = True
    known_wifi_ssids: list[str] = field(default_factory=list)
    regdom: str = "00"
    audio_sinks: list[AudioSink] = field(default_factory=list)
    pipewire_active: bool = True
    gpus: list[GpuDeviceStatus] = field(default_factory=list)
    is_hybrid_gpu: bool = False
    is_vm_no_gpu: bool = False
    secure_boot_enabled: bool = False
    online: bool = True
    issues: list[HardwareIssue] = field(default_factory=list)

    @property
    def healthy(self) -> bool:
        return len([i for i in self.issues if i.severity != "info"]) == 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "pci_devices": [d.to_dict() for d in self.pci_devices],
            "usb_devices": [d.to_dict() for d in self.usb_devices],
            "loaded_modules_count": len(self.loaded_modules),
            "missing_firmware": list(self.missing_firmware),
            "wifi_soft_blocked": self.wifi_soft_blocked,
            "wifi_hard_blocked": self.wifi_hard_blocked,
            "wifi_connected": self.wifi_connected,
            "regdom": self.regdom,
            "audio_sinks": [s.to_dict() for s in self.audio_sinks],
            "pipewire_active": self.pipewire_active,
            "gpus": [g.to_dict() for g in self.gpus],
            "is_hybrid_gpu": self.is_hybrid_gpu,
            "is_vm_no_gpu": self.is_vm_no_gpu,
            "secure_boot_enabled": self.secure_boot_enabled,
            "online": self.online,
            "healthy": self.healthy,
            "issues": [i.to_dict() for i in self.issues],
        }


MODALIAS_PACKAGE_MAP: tuple[tuple[str, str, list[str], bool], ...] = (
    ("pci:v00008086d00002725", "wifi", ["firmware-iwlwifi"], True),
    ("pci:v00008086d000051f0", "wifi", ["firmware-iwlwifi"], True),
    ("pci:v000014e4d000043a0", "wifi", ["broadcom-sta-dkms", "firmware-brcm80211"], True),
    ("pci:v000014e4d00004315", "wifi", ["firmware-b43-installer", "firmware-brcm80211"], True),
    ("pci:v000010ecd0000c821", "wifi", ["firmware-realtek"], True),
    ("pci:v000010ecd0000b852", "wifi", ["firmware-realtek"], True),
    ("usb:v046dp0825", "webcam", ["v4l-utils"], False),
    ("usb:v046dp085c", "webcam", ["v4l-utils"], False),
    ("usb:v0a12p0001", "bluetooth", ["bluez", "bluez-firmware", "libspa-0.2-bluetooth"], True),
    ("usb:v8087p0026", "bluetooth", ["bluez", "firmware-iwlwifi", "libspa-0.2-bluetooth"], True),
    ("usb:v03f0p", "printer", ["cups", "cups-browsed", "printer-driver-all"], False),
    ("usb:v04b8p", "printer", ["cups", "cups-browsed", "printer-driver-all"], False),
)

_FW_MISSING_RE = re.compile(
    r"(?:Direct firmware load for|firmware:\s*failed to load|failed to load firmware)\s+([^\s,;]+)",
    re.I,
)

_FW_PREFIX_TO_PKG: tuple[tuple[str, str, list[str], bool], ...] = (
    ("iwlwifi", "wifi", ["firmware-iwlwifi"], True),
    ("intel/ibt", "bluetooth", ["firmware-iwlwifi", "bluez"], True),
    ("intel/sof", "sound", ["firmware-sof-signed"], True),
    ("brcm/", "wifi", ["firmware-brcm80211"], True),
    ("b43/", "wifi", ["firmware-b43-installer"], True),
    ("rtw88/", "wifi", ["firmware-realtek"], True),
    ("rtw89/", "wifi", ["firmware-realtek"], True),
    ("rtlwifi/", "wifi", ["firmware-realtek"], True),
    ("rtl_bt/", "bluetooth", ["firmware-realtek", "bluez"], True),
    ("ath10k/", "wifi", ["firmware-atheros"], True),
    ("ath11k/", "wifi", ["firmware-atheros"], True),
    ("mediatek/", "wifi", ["firmware-mediatek"], True),
    ("amdgpu/", "gpu", ["firmware-amd-graphics"], True),
    ("i915/", "gpu", ["firmware-intel-graphics"], True),
    ("xe/", "gpu", ["firmware-intel-graphics"], True),
)


def _run_quick(cmd: list[str], timeout: float = 5.0) -> str:
    if not cmd or not shutil.which(cmd[0]):
        return ""
    try:
        p = subprocess.run(cmd, check=False, capture_output=True, text=True, timeout=timeout)
        return p.stdout or ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


def _read_sysfs_modaliases(limit: int = 200) -> list[str]:
    aliases: list[str] = []
    for bus in ("pci", "usb"):
        base = Path(f"/sys/bus/{bus}/devices")
        if not base.is_dir():
            continue
        try:
            for dev in sorted(base.iterdir()):
                ma = dev / "modalias"
                if ma.is_file():
                    txt = ma.read_text(encoding="utf-8", errors="ignore").strip()
                    if txt:
                        aliases.append(txt)
                        if len(aliases) >= limit:
                            return aliases
        except OSError:
            continue
    return aliases


def _scan_apt_cache() -> set[str]:
    cache_dir = Path("/var/cache/apt/archives")
    cached: set[str] = set()
    if not cache_dir.is_dir():
        return cached
    try:
        for deb in cache_dir.glob("*.deb"):
            pkg = deb.name.split("_", 1)[0].strip()
            if pkg:
                cached.add(pkg)
    except OSError:
        pass
    return cached


def collect_deep_snapshot() -> DeepHardwareSnapshot:
    """Collect live deep hardware inventory on the current Linux host."""
    pkgs_out = _run_quick(["dpkg-query", "-W", "-f=${Package}\n"])
    installed = {line.strip() for line in pkgs_out.splitlines() if line.strip()}
    sb_out = _run_quick(["mokutil", "--sb-state"])
    sb_enabled = "secureboot enabled" in sb_out.lower()
    pw_out = _run_quick(["systemctl", "--user", "is-active", "pipewire"])
    pw_active = (pw_out.strip().lower() == "active") if pw_out.strip() else True
    nm_gen = _run_quick(["nmcli", "-t", "-f", "STATE,CONNECTIVITY,WIFI", "general"])
    online = "disconnected" not in nm_gen.lower() if nm_gen else True
    cmdline = ""
    try:
        cmdline = Path("/proc/cmdline").read_text(encoding="utf-8", errors="ignore").strip()
    except OSError:
        pass
    grub_cfg = Path("/boot/grub/grub.cfg")
    return DeepHardwareSnapshot(
        lspci_nnk=_run_quick(["lspci", "-nnk"]),
        lsusb=_run_quick(["lsusb"]),
        dmesg=_run_quick(["dmesg"]),
        journal_kernel=_run_quick(["journalctl", "-k", "-b", "--no-pager", "-n", "200"]),
        lsmod=_run_quick(["lsmod"]),
        sysfs_modaliases=_read_sysfs_modaliases(),
        rfkill_output=_run_quick(["rfkill", "list"]),
        nmcli_general=nm_gen,
        nmcli_connections=_run_quick(["nmcli", "-t", "-f", "NAME,TYPE,DEVICE", "connection", "show"]),
        iw_reg_output=_run_quick(["iw", "reg", "get"]),
        wpctl_status=_run_quick(["wpctl", "status"]),
        pactl_sinks=_run_quick(["pactl", "list", "sinks"]),
        pipewire_active=pw_active,
        vulkaninfo_summary=_run_quick(["vulkaninfo", "--summary"]),
        glxinfo_summary=_run_quick(["glxinfo", "-B"]),
        secure_boot_enabled=sb_enabled,
        lpinfo=_run_quick(["lpinfo", "-v"]),
        scanimage=_run_quick(["scanimage", "-L"]),
        installed_packages=installed,
        cached_packages=_scan_apt_cache(),
        online=online,
        boot_fallback_ready=grub_cfg.is_file() or Path("/boot/efi").is_dir(),
        snapshot_capable=bool(shutil.which("btrfs")) or Path("/boot").is_dir(),
        kernel_cmdline=cmdline or "quiet splash",
    )


def parse_lspci(text: str) -> list[PciDevice]:
    devices: list[PciDevice] = []
    cur: PciDevice | None = None
    for raw in (text or "").splitlines():
        if not raw.strip():
            continue
        if not raw.startswith(("\t", " ")):
            m = re.match(r"^([0-9a-f:.]+)\s+([^:]+):\s+(.+)$", raw.strip(), re.I)
            if m:
                slot, dclass, desc = m.group(1), m.group(2).strip(), m.group(3).strip()
                ids = re.findall(r"\[([0-9a-f]{4}):([0-9a-f]{4})\]", desc, re.I)
                vid, did = (ids[-1][0].lower(), ids[-1][1].lower()) if ids else ("", "")
                modalias = f"pci:v0000{vid}d0000{did}" if vid and did else ""
                cur = PciDevice(slot=slot, device_class=dclass, description=desc, vendor_id=vid, device_id=did, modalias=modalias)
                devices.append(cur)
        elif cur is not None:
            low = raw.strip().lower()
            if low.startswith("kernel driver in use:"):
                cur.kernel_driver = raw.split(":", 1)[1].strip()
            elif low.startswith("kernel modules:"):
                cur.kernel_modules = [x.strip() for x in raw.split(":", 1)[1].split(",") if x.strip()]
    return devices


def parse_lsusb(text: str) -> list[UsbDevice]:
    out: list[UsbDevice] = []
    for line in (text or "").splitlines():
        m = re.match(r"^Bus\s+(\d+)\s+Device\s+(\d+):\s+ID\s+([0-9a-f]{4}):([0-9a-f]{4})\s*(.*)$", line.strip(), re.I)
        if m:
            vid, pid = m.group(3).lower(), m.group(4).lower()
            out.append(
                UsbDevice(
                    bus_dev=f"{m.group(1)}:{m.group(2)}",
                    vendor_id=vid,
                    product_id=pid,
                    description=m.group(5).strip(),
                    modalias=f"usb:v{vid}p{pid}",
                )
            )
    return out


def parse_lsmod(text: str) -> set[str]:
    mods: set[str] = set()
    for line in (text or "").splitlines():
        tok = line.strip().split()
        if tok and tok[0].lower() != "module":
            mods.add(tok[0])
    return mods


def parse_rfkill(text: str) -> tuple[bool, bool, bool]:
    wifi_soft = wifi_hard = bt_soft = False
    kind = ""
    for line in (text or "").splitlines():
        low = line.strip().lower()
        if "wireless lan" in low or "wlan" in low or "wifi" in low:
            kind = "wifi"
        elif "bluetooth" in low:
            kind = "bt"
        elif "soft blocked: yes" in low:
            if kind == "wifi":
                wifi_soft = True
            elif kind == "bt":
                bt_soft = True
        elif "hard blocked: yes" in low:
            if kind == "wifi":
                wifi_hard = True
    return wifi_soft, wifi_hard, bt_soft


def parse_audio_sinks(wpctl_status: str, pactl_sinks: str) -> list[AudioSink]:
    sinks: list[AudioSink] = []
    if pactl_sinks:
        cur_id = ""
        cur_name = ""
        cur_muted = False
        cur_vol = 70
        cur_default = False
        for raw in pactl_sinks.splitlines() + ["Sink #END"]:
            line = raw.strip()
            if line.startswith("Sink #"):
                if cur_id:
                    sinks.append(AudioSink(cur_id, cur_name, _classify_sink(cur_name), cur_default, cur_muted, cur_vol))
                cur_id = line.split("#", 1)[1].strip()
                cur_name = ""
                cur_muted = False
                cur_vol = 70
                cur_default = False
            elif line.startswith("Description:"):
                cur_name = line.split(":", 1)[1].strip()
            elif line.startswith("Name:") and not cur_name:
                cur_name = line.split(":", 1)[1].strip()
            elif line.startswith("Mute:"):
                cur_muted = "yes" in line.lower()
            elif line.startswith("Volume:"):
                m = re.search(r"(\d+)%", line)
                if m:
                    cur_vol = int(m.group(1))
            elif line.startswith("Default:"):
                cur_default = "yes" in line.lower()
    elif wpctl_status:
        in_sinks = False
        for raw in wpctl_status.splitlines():
            if "Sinks:" in raw:
                in_sinks = True
                continue
            if in_sinks and ("Sources:" in raw or "Filters:" in raw or "Streams:" in raw):
                break
            if in_sinks:
                m = re.search(r"(\*?)\s*(\d+)\.\s+([^\[]+)(?:\[vol:\s*([0-9.]+)(\s+MUTED)?\])?", raw)
                if m:
                    is_def = m.group(1) == "*"
                    sid = m.group(2)
                    name = m.group(3).strip()
                    vol = int(round(float(m.group(4)) * 100)) if m.group(4) else 70
                    muted = bool(m.group(5))
                    sinks.append(AudioSink(sid, name, _classify_sink(name), is_def, muted, vol))
    if sinks and not any(s.is_default for s in sinks):
        sinks[0].is_default = True
    return sinks


def _classify_sink(name: str) -> str:
    low = (name or "").lower()
    if "dummy" in low or "auto_null" in low:
        return "dummy"
    if "bluez" in low or "bluetooth" in low or "headphone" in low or "airpod" in low:
        return "bluetooth"
    if "hdmi" in low or "displayport" in low:
        return "hdmi"
    if "usb" in low:
        return "usb"
    if any(k in low for k in ("speaker", "built-in", "analog", "sof", "hda", "alc", "internal")):
        return "speakers"
    return "unknown"


def diagnose_hardware(snapshot: DeepHardwareSnapshot) -> HardwareDiagnosis:
    """Analyze a DeepHardwareSnapshot and produce prioritized HardwareIssues."""
    pci = parse_lspci(snapshot.lspci_nnk)
    usb = parse_lsusb(snapshot.lsusb)
    mods = parse_lsmod(snapshot.lsmod)
    wifi_soft, wifi_hard, bt_soft = parse_rfkill(snapshot.rfkill_output)
    sinks = parse_audio_sinks(snapshot.wpctl_status, snapshot.pactl_sinks)

    fw_blob = f"{snapshot.dmesg}\n{snapshot.journal_kernel}"
    missing_fw: list[str] = []
    for m in _FW_MISSING_RE.finditer(fw_blob):
        fw_file = m.group(1).strip().strip("'\"")
        if fw_file and fw_file not in missing_fw:
            missing_fw.append(fw_file)

    regdom = "00"
    m_reg = re.search(r"country\s+([A-Z0-9]{2}):", snapshot.iw_reg_output or "")
    if m_reg:
        regdom = m_reg.group(1)

    known_ssids: list[str] = []
    wifi_connected = snapshot.online
    for line in (snapshot.nmcli_connections or "").splitlines():
        parts = [p.strip() for p in line.split(":")]
        if len(parts) >= 2 and "wireless" in parts[1].lower():
            known_ssids.append(parts[0])
            if len(parts) >= 3 and parts[2]:
                wifi_connected = True
    if "disconnected" in (snapshot.nmcli_general or "").lower():
        wifi_connected = False

    gpus: list[GpuDeviceStatus] = []
    vulkan_ok = "apiVersion" in (snapshot.vulkaninfo_summary or "") or "deviceName" in (snapshot.vulkaninfo_summary or "")
    sw_gl = "llvmpipe" in (snapshot.glxinfo_summary or "").lower() or "softpipe" in (snapshot.glxinfo_summary or "").lower()
    for d in pci:
        cls_low = d.device_class.lower()
        if any(k in cls_low for k in ("vga", "3d controller", "display controller")):
            desc_low = d.description.lower()
            if any(k in desc_low for k in ("virtio", "qxl", "bochs", "vmware", "virtualbox", "cirrus", "stdvga")):
                vendor = "vm"
            elif d.vendor_id == "10de" or "nvidia" in desc_low:
                vendor = "nvidia"
            elif d.vendor_id == "1002" or bool(re.search(r"\b(?:amd|ati|radeon)\b", desc_low)):
                vendor = "amd"
            elif d.vendor_id == "8086" or "intel" in desc_low:
                vendor = "intel"
            else:
                vendor = "unknown"
            gpus.append(
                GpuDeviceStatus(
                    vendor=vendor,
                    name=d.description,
                    pci_slot=d.slot,
                    current_driver=d.kernel_driver,
                    vulkan_available=vulkan_ok and vendor != "vm",
                    opengl_renderer=(snapshot.glxinfo_summary or "").strip()[:120],
                    is_software_gl=sw_gl,
                )
            )

    phys_vendors = {g.vendor for g in gpus if g.vendor in ("nvidia", "amd", "intel")}
    is_hybrid = len(phys_vendors) >= 2 and "nvidia" in phys_vendors
    is_vm_no_gpu = bool(gpus) and all(g.vendor == "vm" for g in gpus)

    diag = HardwareDiagnosis(
        pci_devices=pci,
        usb_devices=usb,
        loaded_modules=mods,
        missing_firmware=missing_fw,
        wifi_soft_blocked=wifi_soft,
        wifi_hard_blocked=wifi_hard,
        bt_soft_blocked=bt_soft,
        wifi_connected=wifi_connected,
        known_wifi_ssids=known_ssids,
        regdom=regdom,
        audio_sinks=sinks,
        pipewire_active=snapshot.pipewire_active,
        gpus=gpus,
        is_hybrid_gpu=is_hybrid,
        is_vm_no_gpu=is_vm_no_gpu,
        secure_boot_enabled=snapshot.secure_boot_enabled,
        online=snapshot.online,
    )

    issues: list[HardwareIssue] = []
    installed = snapshot.installed_packages

    # --- 1. Wi-Fi diagnosis ---
    if wifi_soft:
        issues.append(
            HardwareIssue(
                issue_id="wifi.rfkill_soft",
                subsystem="wifi",
                recipe_id="wifi.rfkill_unblock",
                severity="critical",
                risk="safe_auto",
                device="Wi-Fi radio",
                summary_en="Wi-Fi is soft-blocked by rfkill — SiOS can unblock it right away.",
                summary_fr="Le Wi-Fi est bloqué logiciellement (rfkill) — SiOS peut le débloquer immédiatement.",
                summary_ru="Wi-Fi программно заблокирован (rfkill) — SiOS может сразу его разблокировать.",
                params={"target": "wifi"},
            )
        )
    elif wifi_hard:
        issues.append(
            HardwareIssue(
                issue_id="wifi.rfkill_hard",
                subsystem="wifi",
                recipe_id="wifi.rfkill_hard_advisory",
                severity="critical",
                risk="ask_user",
                device="Wi-Fi hardware switch",
                summary_en="Wi-Fi is turned off by a physical switch or airplane-mode key on your laptop.",
                summary_fr="Le Wi-Fi est coupé par un interrupteur physique ou la touche mode avion.",
                summary_ru="Wi-Fi выключен физическим переключателем или клавишей режима полёта.",
            )
        )

    seen_fw_pkgs: set[str] = set()
    for fw in missing_fw:
        fw_low = fw.lower()
        for prefix, sub, pkgs, nonfree in _FW_PREFIX_TO_PKG:
            if fw_low.startswith(prefix):
                missing_pkgs = [p for p in pkgs if p not in installed]
                if missing_pkgs and not set(missing_pkgs).issubset(seen_fw_pkgs):
                    seen_fw_pkgs.update(missing_pkgs)
                    needs_rb = sub in ("sound", "gpu")
                    issues.append(
                        HardwareIssue(
                            issue_id=f"{sub}.fw.{missing_pkgs[0]}",
                            subsystem=sub,
                            recipe_id="sound.install_sof_firmware" if sub == "sound" else (
                                "wifi.install_firmware" if sub == "wifi" else "peripheral.modalias_install"
                            ),
                            severity="critical",
                            risk="ask_user",
                            device=fw,
                            summary_en=f"Missing {sub} firmware ({fw}) — install {', '.join(missing_pkgs)}.",
                            summary_fr=f"Firmware {sub} manquant ({fw}) — installer {', '.join(missing_pkgs)}.",
                            summary_ru=f"Не хватает прошивки {sub} ({fw}) — нужно установить {', '.join(missing_pkgs)}.",
                            recommended_packages=missing_pkgs,
                            requires_reboot=needs_rb,
                            requires_nonfree=nonfree,
                            params={"firmware_file": fw, "packages": missing_pkgs},
                        )
                    )
                break

    for d in pci:
        if "network controller" in d.device_class.lower() or "wireless" in d.description.lower():
            desc_low = d.description.lower()
            if "intel" in desc_low and "firmware-iwlwifi" not in installed and "firmware-iwlwifi" not in seen_fw_pkgs:
                if not d.kernel_driver or not wifi_connected:
                    seen_fw_pkgs.add("firmware-iwlwifi")
                    issues.append(
                        HardwareIssue(
                            issue_id="wifi.intel_fw",
                            subsystem="wifi",
                            recipe_id="wifi.install_firmware",
                            severity="critical",
                            risk="ask_user",
                            device=d.description,
                            summary_en=f"Intel Wi-Fi ({d.description}) needs firmware-iwlwifi.",
                            summary_fr=f"Le Wi-Fi Intel ({d.description}) nécessite firmware-iwlwifi.",
                            summary_ru=f"Для Intel Wi-Fi ({d.description}) нужен пакет firmware-iwlwifi.",
                            recommended_packages=["firmware-iwlwifi"],
                            requires_nonfree=True,
                            params={"packages": ["firmware-iwlwifi"], "module": "iwlwifi"},
                        )
                    )
            elif "broadcom" in desc_low:
                want = ["broadcom-sta-dkms", "firmware-brcm80211"] if "4360" in desc_low or "43a0" in d.device_id else ["firmware-brcm80211"]
                missing_b = [p for p in want if p not in installed and p not in seen_fw_pkgs]
                if missing_b and (not d.kernel_driver or "bcma" in d.kernel_driver or not wifi_connected):
                    seen_fw_pkgs.update(missing_b)
                    issues.append(
                        HardwareIssue(
                            issue_id="wifi.broadcom_fw",
                            subsystem="wifi",
                            recipe_id="wifi.install_firmware",
                            severity="critical",
                            risk="ask_user",
                            device=d.description,
                            summary_en=f"Broadcom Wi-Fi ({d.description}) needs {', '.join(missing_b)}.",
                            summary_fr=f"Le Wi-Fi Broadcom ({d.description}) nécessite {', '.join(missing_b)}.",
                            summary_ru=f"Для Broadcom Wi-Fi ({d.description}) требуется {', '.join(missing_b)}.",
                            recommended_packages=missing_b,
                            requires_nonfree=True,
                            requires_reboot="broadcom-sta-dkms" in missing_b,
                            touches_boot_critical="broadcom-sta-dkms" in missing_b,
                            params={"packages": missing_b, "module": "wl" if "broadcom-sta-dkms" in missing_b else "brcmfmac"},
                        )
                    )
            elif "realtek" in desc_low and "firmware-realtek" not in installed and "firmware-realtek" not in seen_fw_pkgs:
                if not d.kernel_driver or not wifi_connected:
                    seen_fw_pkgs.add("firmware-realtek")
                    issues.append(
                        HardwareIssue(
                            issue_id="wifi.realtek_fw",
                            subsystem="wifi",
                            recipe_id="wifi.install_firmware",
                            severity="critical",
                            risk="ask_user",
                            device=d.description,
                            summary_en=f"Realtek Wi-Fi ({d.description}) needs firmware-realtek.",
                            summary_fr=f"Le Wi-Fi Realtek ({d.description}) nécessite firmware-realtek.",
                            summary_ru=f"Для Realtek Wi-Fi ({d.description}) нужен пакет firmware-realtek.",
                            recommended_packages=["firmware-realtek"],
                            requires_nonfree=True,
                            params={"packages": ["firmware-realtek"], "module": "rtw88_pci"},
                        )
                    )

    if not wifi_connected and known_ssids and not wifi_hard:
        issues.append(
            HardwareIssue(
                issue_id="wifi.reconnect_known",
                subsystem="wifi",
                recipe_id="wifi.reconnect_known",
                severity="degraded",
                risk="safe_auto",
                device=known_ssids[0],
                summary_en=f"Wi-Fi is disconnected — SiOS can reconnect to saved network '{known_ssids[0]}'.",
                summary_fr=f"Le Wi-Fi est déconnecté — SiOS peut reconnecter le réseau enregistré '{known_ssids[0]}'.",
                summary_ru=f"Wi-Fi отключён — SiOS может переподключиться к сохранённой сети «{known_ssids[0]}».",
                params={"ssid": known_ssids[0]},
            )
        )

    if regdom == "00" and any("network controller" in d.device_class.lower() or "wireless" in d.description.lower() for d in pci) and not wifi_connected:
        issues.append(
            HardwareIssue(
                issue_id="wifi.regdom_unset",
                subsystem="wifi",
                recipe_id="wifi.set_regdom",
                severity="degraded",
                risk="safe_auto",
                device="Wi-Fi regulatory domain",
                summary_en="Wi-Fi regulatory domain is unset (00) — setting it unlocks 5 GHz channels.",
                summary_fr="Le domaine réglementaire Wi-Fi n'est pas défini (00) — le configurer débloque les canaux 5 GHz.",
                summary_ru="Регион Wi-Fi не задан (00) — настройка откроет каналы 5 ГГц.",
                params={"regdom": "BE"},
            )
        )

    # --- 2. Sound diagnosis ---
    if not snapshot.pipewire_active:
        issues.append(
            HardwareIssue(
                issue_id="sound.pipewire_down",
                subsystem="sound",
                recipe_id="sound.restart_pipewire",
                severity="critical",
                risk="safe_auto",
                device="PipeWire audio service",
                summary_en="PipeWire sound service is stopped — SiOS can restart it automatically.",
                summary_fr="Le service audio PipeWire est arrêté — SiOS peut le redémarrer automatiquement.",
                summary_ru="Звуковая служба PipeWire остановлена — SiOS может перезапустить её автоматически.",
            )
        )

    default_sink = next((s for s in sinks if s.is_default), None)
    if default_sink is not None:
        if default_sink.muted:
            issues.append(
                HardwareIssue(
                    issue_id="sound.muted",
                    subsystem="sound",
                    recipe_id="sound.unmute",
                    severity="degraded",
                    risk="safe_auto",
                    device=default_sink.name,
                    summary_en=f"Sound is muted on {default_sink.name} — SiOS can unmute it.",
                    summary_fr=f"Le son est coupé sur {default_sink.name} — SiOS peut le réactiver.",
                    summary_ru=f"Звук выключен на {default_sink.name} — SiOS может включить его.",
                    params={"sink_id": default_sink.sink_id, "sink_name": default_sink.name},
                )
            )
        better = next((s for s in sinks if s.kind == "bluetooth"), None) or next((s for s in sinks if s.kind == "speakers"), None)
        if better is not None and default_sink.kind in ("dummy", "hdmi") and better.sink_id != default_sink.sink_id:
            issues.append(
                HardwareIssue(
                    issue_id="sound.wrong_default_sink",
                    subsystem="sound",
                    recipe_id="sound.select_default_sink",
                    severity="degraded",
                    risk="safe_auto",
                    device=f"{default_sink.name} -> {better.name}",
                    summary_en=f"Audio is going to {default_sink.name} instead of {better.name} — SiOS can switch it.",
                    summary_fr=f"Le son sort sur {default_sink.name} au lieu de {better.name} — SiOS peut basculer automatiquement.",
                    summary_ru=f"Звук идёт на {default_sink.name} вместо {better.name} — SiOS может переключить выход.",
                    params={"from_sink": default_sink.sink_id, "to_sink": better.sink_id, "to_name": better.name},
                )
            )

    has_sof_hw = any(
        "audio" in d.device_class.lower() and ("intel" in d.description.lower() or "sof" in " ".join(d.kernel_modules).lower())
        for d in pci
    )
    if has_sof_hw and "firmware-sof-signed" not in installed and "firmware-sof-signed" not in seen_fw_pkgs:
        if (default_sink and default_sink.kind == "dummy") or any("sof" in f.lower() for f in missing_fw):
            seen_fw_pkgs.add("firmware-sof-signed")
            issues.append(
                HardwareIssue(
                    issue_id="sound.intel_sof",
                    subsystem="sound",
                    recipe_id="sound.install_sof_firmware",
                    severity="critical",
                    risk="ask_user",
                    device="Intel Smart Sound (SOF)",
                    summary_en="Your laptop uses Intel Smart Sound (SOF) and needs firmware-sof-signed for speakers/mic.",
                    summary_fr="Ce PC utilise Intel Smart Sound (SOF) et nécessite firmware-sof-signed pour le son.",
                    summary_ru="Ноутбук использует Intel Smart Sound (SOF) — для звука нужен пакет firmware-sof-signed.",
                    recommended_packages=["firmware-sof-signed"],
                    requires_nonfree=True,
                    requires_reboot=True,
                    params={"packages": ["firmware-sof-signed"]},
                )
            )

    # --- 3. GPU diagnosis ---
    if is_vm_no_gpu:
        issues.append(
            HardwareIssue(
                issue_id="gpu.vm_no_physical",
                subsystem="gpu",
                recipe_id="gpu.vm_honest_note",
                severity="info",
                risk="safe_auto",
                device=gpus[0].name,
                summary_en=f"Running in a virtual machine ({gpus[0].name}) with no physical GPU — no proprietary driver needed.",
                summary_fr=f"Machine virtuelle ({gpus[0].name}) sans GPU physique — aucun pilote propriétaire nécessaire.",
                summary_ru=f"Виртуальная машина ({gpus[0].name}) без физического GPU — проприетарный драйвер не требуется.",
            )
        )
    else:
        for g in gpus:
            if g.vendor == "nvidia":
                if g.current_driver != "nvidia" or "nvidia-driver" not in installed:
                    sb_note_en = (
                        " Secure Boot is ON: after install, enroll the SiOS MOK key on the blue screen at reboot."
                        if snapshot.secure_boot_enabled
                        else ""
                    )
                    sb_note_fr = (
                        " Secure Boot activé : enregistre la clé MOK sur l'écran bleu au redémarrage."
                        if snapshot.secure_boot_enabled
                        else ""
                    )
                    sb_note_ru = (
                        " Secure Boot включён: после перезагрузки подтверди ключ MOK на синем экране."
                        if snapshot.secure_boot_enabled
                        else ""
                    )
                    issues.append(
                        HardwareIssue(
                            issue_id="gpu.nvidia_driver",
                            subsystem="gpu",
                            recipe_id="gpu.install_nvidia",
                            severity="critical" if g.current_driver in ("", "nouveau") else "degraded",
                            risk="ask_user",
                            device=g.name,
                            summary_en=f"NVIDIA GPU ({g.name}) is using '{g.current_driver or 'none'}' instead of the NVIDIA driver.{sb_note_en}",
                            summary_fr=f"Le GPU NVIDIA ({g.name}) utilise '{g.current_driver or 'aucun'}' au lieu du pilote NVIDIA.{sb_note_fr}",
                            summary_ru=f"Видеокарта NVIDIA ({g.name}) работает на «{g.current_driver or 'нет'}» вместо драйвера NVIDIA.{sb_note_ru}",
                            recommended_packages=["nvidia-driver", "nvidia-vulkan-icd"],
                            requires_nonfree=True,
                            requires_reboot=True,
                            touches_boot_critical=True,
                            params={"secure_boot": snapshot.secure_boot_enabled, "gpu_name": g.name},
                        )
                    )
            elif g.vendor == "amd":
                missing_amd = [p for p in ("firmware-amd-graphics", "mesa-vulkan-drivers") if p not in installed]
                if missing_amd or (not g.vulkan_available and g.is_software_gl):
                    pkgs = missing_amd or ["mesa-vulkan-drivers"]
                    issues.append(
                        HardwareIssue(
                            issue_id="gpu.amd_mesa",
                            subsystem="gpu",
                            recipe_id="gpu.install_mesa_vulkan",
                            severity="degraded",
                            risk="ask_user",
                            device=g.name,
                            summary_en=f"AMD GPU ({g.name}) needs {', '.join(pkgs)} for full Vulkan/3D acceleration.",
                            summary_fr=f"Le GPU AMD ({g.name}) nécessite {', '.join(pkgs)} pour Vulkan/3D.",
                            summary_ru=f"Для AMD GPU ({g.name}) нужны пакеты {', '.join(pkgs)} для Vulkan/3D.",
                            recommended_packages=pkgs,
                            requires_nonfree="firmware-amd-graphics" in pkgs,
                            requires_reboot="firmware-amd-graphics" in pkgs,
                            touches_boot_critical="firmware-amd-graphics" in pkgs,
                            params={"vendor": "amd", "packages": pkgs},
                        )
                    )
            elif g.vendor == "intel":
                missing_intel = [p for p in ("firmware-intel-graphics", "mesa-vulkan-drivers") if p not in installed]
                if missing_intel or (not g.vulkan_available and g.is_software_gl):
                    pkgs = missing_intel or ["mesa-vulkan-drivers"]
                    issues.append(
                        HardwareIssue(
                            issue_id="gpu.intel_mesa",
                            subsystem="gpu",
                            recipe_id="gpu.install_mesa_vulkan",
                            severity="degraded",
                            risk="ask_user",
                            device=g.name,
                            summary_en=f"Intel GPU ({g.name}) needs {', '.join(pkgs)} for hardware video & Vulkan.",
                            summary_fr=f"Le GPU Intel ({g.name}) nécessite {', '.join(pkgs)} pour l'accélération vidéo et Vulkan.",
                            summary_ru=f"Для Intel GPU ({g.name}) нужны пакеты {', '.join(pkgs)} для видео и Vulkan.",
                            recommended_packages=pkgs,
                            requires_nonfree="firmware-intel-graphics" in pkgs,
                            params={"vendor": "intel", "packages": pkgs},
                        )
                    )

        if is_hybrid and "nvidia-driver" in installed:
            issues.append(
                HardwareIssue(
                    issue_id="gpu.hybrid_offload",
                    subsystem="gpu",
                    recipe_id="gpu.configure_hybrid_offload",
                    severity="degraded",
                    risk="safe_auto",
                    device="Hybrid iGPU + NVIDIA dGPU",
                    summary_en="Hybrid laptop detected — SiOS can enable automatic PRIME GPU offload for games.",
                    summary_fr="PC hybride détecté — SiOS peut activer le déchargement GPU PRIME pour les jeux.",
                    summary_ru="Обнаружен гибридный ноутбук — SiOS может включить PRIME offload для игр.",
                    params={"offload_env": {"__NV_PRIME_RENDER_OFFLOAD": "1", "__GLX_VENDOR_LIBRARY_NAME": "nvidia"}},
                )
            )

    # --- 4. Generic modalias -> package mapping (Bluetooth, printers, webcams) ---
    all_aliases = list(snapshot.sysfs_modaliases) + [d.modalias for d in pci if d.modalias] + [u.modalias for u in usb if u.modalias]
    for alias in all_aliases:
        al_low = alias.lower()
        for pat, sub, pkgs, nonfree in MODALIAS_PACKAGE_MAP:
            if al_low.startswith(pat):
                missing_m = [p for p in pkgs if p not in installed and p not in seen_fw_pkgs]
                if missing_m and sub in ("bluetooth", "printer", "webcam"):
                    seen_fw_pkgs.update(missing_m)
                    issues.append(
                        HardwareIssue(
                            issue_id=f"{sub}.modalias.{missing_m[0]}",
                            subsystem=sub,
                            recipe_id="peripheral.modalias_install",
                            severity="degraded",
                            risk="ask_user",
                            device=alias,
                            summary_en=f"Detected {sub} hardware ({alias}) — install {', '.join(missing_m)}.",
                            summary_fr=f"Matériel {sub} détecté ({alias}) — installer {', '.join(missing_m)}.",
                            summary_ru=f"Обнаружено устройство {sub} ({alias}) — нужно установить {', '.join(missing_m)}.",
                            recommended_packages=missing_m,
                            requires_nonfree=nonfree,
                            params={"modalias": alias, "packages": missing_m, "subsystem": sub},
                        )
                    )

    diag.issues = issues
    return diag
