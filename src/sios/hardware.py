"""Detect machine hardware and choose an adaptive runtime profile."""

from __future__ import annotations

import json
import os
import platform
import re
import shutil
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any


TIERS = ("nano", "lite", "standard", "performance")


@dataclass
class GpuInfo:
    name: str
    vendor: str = "unknown"
    memory_mb: int | None = None


@dataclass
class HardwareProfile:
    hostname: str
    os_name: str
    os_version: str
    kernel: str
    arch: str
    cpu_model: str
    cpu_cores: int
    cpu_threads: int
    ram_mb: int
    ram_available_mb: int
    gpus: list[GpuInfo] = field(default_factory=list)
    storage_total_gb: float = 0.0
    storage_free_gb: float = 0.0
    storage_path: str = "/"
    has_battery: bool = False

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        return data


@dataclass
class AdaptiveConfig:
    tier: str
    concurrency: int
    llm_preference: str
    local_model_size: str | None
    enable_local_llm: bool
    enable_gpu: bool
    enable_voice: bool
    enable_desktop: bool
    features: list[str]
    notes: list[str]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _read_text(path: str | Path) -> str:
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _run(cmd: list[str], timeout: float = 3.0) -> str:
    import subprocess

    try:
        proc = subprocess.run(
            cmd,
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if proc.returncode != 0:
        return ""
    return proc.stdout


def _cpu_info() -> tuple[str, int, int]:
    model = platform.processor() or "unknown"
    cores = os.cpu_count() or 1
    threads = cores
    text = _read_text("/proc/cpuinfo")
    if text:
        models = re.findall(r"^model name\s*:\s*(.+)$", text, re.M)
        if models:
            model = models[0].strip()
        processors = re.findall(r"^processor\s*:", text, re.M)
        if processors:
            threads = len(processors)
        core_ids = set(re.findall(r"^core id\s*:\s*(\d+)", text, re.M))
        phys = re.findall(r"^cpu cores\s*:\s*(\d+)", text, re.M)
        if core_ids:
            cores = max(len(core_ids), 1)
        elif phys:
            cores = int(phys[0])
        else:
            cores = threads
    lscpu = _run(["lscpu"])
    if lscpu:
        m = re.search(r"^Model name:\s*(.+)$", lscpu, re.M)
        if m:
            model = m.group(1).strip()
        m = re.search(r"^CPU\(s\):\s*(\d+)", lscpu, re.M)
        if m:
            threads = int(m.group(1))
        m = re.search(r"^Core\(s\) per socket:\s*(\d+)", lscpu, re.M)
        sockets = re.search(r"^Socket\(s\):\s*(\d+)", lscpu, re.M)
        if m:
            cores = int(m.group(1)) * (int(sockets.group(1)) if sockets else 1)
    return model, max(cores, 1), max(threads, 1)


def _mem_info() -> tuple[int, int]:
    text = _read_text("/proc/meminfo")
    total_kb = 0
    avail_kb = 0
    if text:
        m = re.search(r"^MemTotal:\s*(\d+)", text, re.M)
        if m:
            total_kb = int(m.group(1))
        m = re.search(r"^MemAvailable:\s*(\d+)", text, re.M)
        if m:
            avail_kb = int(m.group(1))
    if total_kb == 0:
        # Portable fallback: assume a modest machine rather than crashing.
        total_kb = 2 * 1024 * 1024
        avail_kb = total_kb // 2
    return total_kb // 1024, (avail_kb or total_kb) // 1024


def _gpus() -> list[GpuInfo]:
    found: list[GpuInfo] = []
    nvidia = _run(["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"])
    if nvidia:
        for line in nvidia.splitlines():
            parts = [p.strip() for p in line.split(",")]
            if not parts or not parts[0]:
                continue
            mem = None
            if len(parts) > 1:
                try:
                    mem = int(float(parts[1]))
                except ValueError:
                    mem = None
            found.append(GpuInfo(name=parts[0], vendor="nvidia", memory_mb=mem))
        if found:
            return found

    lspci = _run(["lspci"])
    if lspci:
        for line in lspci.splitlines():
            if re.search(r"VGA|3D|Display", line, re.I):
                name = line.split(":", 2)[-1].strip()
                vendor = "unknown"
                lower = name.lower()
                if "nvidia" in lower:
                    vendor = "nvidia"
                elif "amd" in lower or "ati" in lower:
                    vendor = "amd"
                elif "intel" in lower:
                    vendor = "intel"
                found.append(GpuInfo(name=name, vendor=vendor))
    if found:
        return found

    drm = Path("/sys/class/drm")
    if drm.is_dir():
        cards = sorted(p.name for p in drm.iterdir() if re.fullmatch(r"card\d+", p.name))
        for card in cards:
            found.append(GpuInfo(name=card, vendor="drm"))
    return found


def _storage(path: str = "/") -> tuple[float, float]:
    try:
        usage = shutil.disk_usage(path)
    except OSError:
        return 0.0, 0.0
    gb = 1024 ** 3
    return round(usage.total / gb, 2), round(usage.free / gb, 2)


def _os_release() -> tuple[str, str]:
    text = _read_text("/etc/os-release")
    name = platform.system()
    version = platform.release()
    if text:
        m = re.search(r'^PRETTY_NAME="?([^"\n]+)"?', text, re.M)
        if m:
            name = m.group(1)
        m = re.search(r'^VERSION_ID="?([^"\n]+)"?', text, re.M)
        if m:
            version = m.group(1)
    return name, version


def _has_battery() -> bool:
    power = Path("/sys/class/power_supply")
    if not power.is_dir():
        return False
    for entry in power.iterdir():
        typ = _read_text(entry / "type").strip().lower()
        if typ == "battery":
            return True
    return False


def detect_hardware(storage_path: str = "/") -> HardwareProfile:
    cpu_model, cores, threads = _cpu_info()
    ram_mb, ram_avail = _mem_info()
    total_gb, free_gb = _storage(storage_path)
    os_name, os_version = _os_release()
    return HardwareProfile(
        hostname=platform.node() or "unknown",
        os_name=os_name,
        os_version=os_version,
        kernel=platform.release(),
        arch=platform.machine() or "unknown",
        cpu_model=cpu_model,
        cpu_cores=cores,
        cpu_threads=threads,
        ram_mb=ram_mb,
        ram_available_mb=ram_avail,
        gpus=_gpus(),
        storage_total_gb=total_gb,
        storage_free_gb=free_gb,
        storage_path=storage_path,
        has_battery=_has_battery(),
    )


def classify_tier(profile: HardwareProfile) -> str:
    ram = profile.ram_mb
    cores = profile.cpu_cores
    if ram < 2048 or (cores <= 1 and ram < 4096):
        return "nano"
    if ram < 8192:
        return "lite"
    if ram < 16384:
        return "standard"
    return "performance"


def adapt(profile: HardwareProfile) -> AdaptiveConfig:
    tier = classify_tier(profile)
    has_discrete_gpu = any(g.vendor in {"nvidia", "amd"} for g in profile.gpus)
    notes: list[str] = []

    if tier == "nano":
        cfg = AdaptiveConfig(
            tier=tier,
            concurrency=1,
            llm_preference="remote_or_mock",
            local_model_size=None,
            enable_local_llm=False,
            enable_gpu=False,
            enable_voice=False,
            enable_desktop=False,
            features=["chat", "files", "settings"],
            notes=notes,
        )
        notes.append("Very small machine: chat stays light and local models stay off.")
    elif tier == "lite":
        cfg = AdaptiveConfig(
            tier=tier,
            concurrency=2,
            llm_preference="remote_or_tiny_local",
            local_model_size="tiny",
            enable_local_llm=profile.ram_mb >= 4096,
            enable_gpu=False,
            enable_voice=False,
            enable_desktop=False,
            features=["chat", "files", "settings", "browse"],
            notes=notes,
        )
        notes.append("Modest machine: keep concurrency low and prefer a tiny model or a remote API.")
    elif tier == "standard":
        cfg = AdaptiveConfig(
            tier=tier,
            concurrency=4,
            llm_preference="local_small_or_remote",
            local_model_size="small",
            enable_local_llm=True,
            enable_gpu=has_discrete_gpu,
            enable_voice=True,
            enable_desktop=False,
            features=["chat", "files", "settings", "browse", "install", "voice"],
            notes=notes,
        )
        notes.append("Typical PC: a small local model is allowed when one is installed.")
    else:
        cfg = AdaptiveConfig(
            tier=tier,
            concurrency=8,
            llm_preference="local_medium",
            local_model_size="medium",
            enable_local_llm=True,
            enable_gpu=True,
            enable_voice=True,
            enable_desktop=True,
            features=["chat", "files", "settings", "browse", "install", "voice", "desktop"],
            notes=notes,
        )
        notes.append("Strong machine: more concurrency and optional desktop/voice features.")

    if profile.storage_free_gb < 5:
        notes.append("Free storage is low; SiOS will avoid large downloads.")
        cfg.features = [f for f in cfg.features if f != "install"]
    if profile.has_battery:
        notes.append("Battery detected; background improvement stays conservative.")
    if not profile.gpus:
        notes.append("No GPU detected; graphics-heavy features stay off.")
        cfg.enable_gpu = False
    return cfg


def first_boot_profile(storage_path: str = "/") -> dict[str, Any]:
    hardware = detect_hardware(storage_path=storage_path)
    adaptive = adapt(hardware)
    return {
        "hardware": hardware.to_dict(),
        "adaptive": adaptive.to_dict(),
    }


def format_hardware_report(profile: HardwareProfile, adaptive: AdaptiveConfig) -> str:
    gpu = ", ".join(g.name for g in profile.gpus) if profile.gpus else "none detected"
    ram_gb = profile.ram_mb / 1024
    lines = [
        f"Machine: {profile.hostname} ({profile.os_name})",
        f"CPU: {profile.cpu_model} — {profile.cpu_cores} cores / {profile.cpu_threads} threads",
        f"Memory: {ram_gb:.1f} GB ({profile.ram_available_mb / 1024:.1f} GB available)",
        f"GPU: {gpu}",
        f"Storage: {profile.storage_free_gb:.1f} GB free of {profile.storage_total_gb:.1f} GB on {profile.storage_path}",
        f"Profile: {adaptive.tier} — concurrency {adaptive.concurrency}, local model {adaptive.local_model_size or 'off'}",
        f"Features: {', '.join(adaptive.features)}",
    ]
    if adaptive.notes:
        lines.append("Notes: " + " ".join(adaptive.notes))
    return "\n".join(lines)


def dump_profile(data: dict[str, Any]) -> str:
    return json.dumps(data, indent=2, sort_keys=True)
