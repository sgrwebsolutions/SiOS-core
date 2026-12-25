"""Unified hardware tier mapping for Chat/LLM, STT (Whisper), and TTS (ADR 0064).

Maps detected CPU, RAM, GPU/VRAM, free disk, and battery state to a balanced local
model stack that flies on strong hardware and never makes a weak or unplugged PC suffer.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

from sios.brain.fit import hardware_class_and_bucket
from sios.hardware import HardwareProfile, detect_hardware

# Offline pinned STT (faster-whisper) catalog
STT_TIERS: dict[str, dict[str, Any]] = {
    "tiny": {
        "id": "faster-whisper-tiny",
        "size": "tiny",
        "disk_mb": 75,
        "ram_mb": 220,
        "quality_score": 72.0,
        "hf_cache_dir": "models--Systran--faster-whisper-tiny",
    },
    "base": {
        "id": "faster-whisper-base",
        "size": "base",
        "disk_mb": 145,
        "ram_mb": 340,
        "quality_score": 81.0,
        "hf_cache_dir": "models--Systran--faster-whisper-base",
    },
    "small": {
        "id": "faster-whisper-small",
        "size": "small",
        "disk_mb": 485,
        "ram_mb": 720,
        "quality_score": 89.0,
        "hf_cache_dir": "models--Systran--faster-whisper-small",
    },
    "medium": {
        "id": "faster-whisper-medium",
        "size": "medium",
        "disk_mb": 1500,
        "ram_mb": 1900,
        "quality_score": 93.0,
        "hf_cache_dir": "models--Systran--faster-whisper-medium",
    },
    "large-v3-turbo": {
        "id": "faster-whisper-large-v3-turbo",
        "size": "large-v3-turbo",
        "disk_mb": 1620,
        "ram_mb": 2400,
        "quality_score": 96.0,
        "hf_cache_dir": "models--Systran--faster-whisper-large-v3-turbo",
    },
}

# Offline pinned TTS catalog
TTS_TIERS: dict[str, dict[str, Any]] = {
    "espeak-ng": {"id": "espeak-ng", "backend": "espeak-ng", "disk_mb": 12, "ram_mb": 20, "quality_score": 60.0},
    "piper-low": {"id": "piper-low", "backend": "piper", "disk_mb": 28, "ram_mb": 80, "quality_score": 78.0},
    "piper-medium": {"id": "piper-medium", "backend": "piper", "disk_mb": 65, "ram_mb": 140, "quality_score": 88.0},
    "piper-high": {"id": "piper-high", "backend": "piper", "disk_mb": 115, "ram_mb": 220, "quality_score": 94.0},
}

_STT_STEP_DOWN = {
    "large-v3-turbo": "medium",
    "medium": "small",
    "small": "base",
    "base": "tiny",
    "tiny": "tiny",
}


@dataclass
class ModelStackRecommendation:
    tier: str  # nano | lite | standard | performance | workstation
    hardware_class: str  # weak | mid | strong
    hardware_bucket: str
    llm_model: str
    llm_quant: str
    stt_model: str  # tiny | base | small | medium | large-v3-turbo
    stt_backend: str
    tts_model: str
    tts_backend: str
    gpu_offload: str  # full | partial | cpu_only
    battery_throttled: bool
    disk_budget_gb: float
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def recommend_model_stack(
    hw: HardwareProfile | None = None,
    *,
    on_ac: bool = True,
    battery_pct: int = 100,
    free_disk_gb: float | None = None,
) -> ModelStackRecommendation:
    """Map CPU, RAM, GPU/VRAM, disk, and battery to tiered LLM + STT + TTS choices."""
    hw = hw or detect_hardware()
    hw_class, bucket = hardware_class_and_bucket(hw)
    ram_gb = hw.ram_mb / 1024.0
    vram_gb = max(((g.memory_mb or 0) / 1024.0 for g in hw.gpus), default=0.0)
    disk_gb = float(free_disk_gb if free_disk_gb is not None else (hw.storage_free_gb or 0.0))
    cores = int(hw.cpu_cores or 1)

    if vram_gb >= 12.0:
        tier = "workstation"
        llm, quant, stt, tts, offload = "qwen2.5:14b", "Q4_K_M", "large-v3-turbo", "piper-high", "full"
        disk_budget = min(24.0, max(4.0, disk_gb * 0.35))
        reason = f"GPU with {vram_gb:.1f} GB VRAM -> workstation stack (full GPU offload)"
    elif vram_gb >= 8.0 or (ram_gb >= 30.0 and cores >= 12):
        tier = "workstation"
        llm, quant, stt, tts = "qwen2.5:7b", "Q4_K_M", "medium", "piper-high"
        offload = "full" if vram_gb >= 8.0 else "cpu_only"
        disk_budget = min(16.0, max(3.0, disk_gb * 0.30))
        reason = (
            f"GPU with {vram_gb:.1f} GB VRAM -> 7B LLM + medium Whisper"
            if vram_gb >= 8.0
            else f"{ram_gb:.0f} GB RAM / {cores} cores -> workstation CPU stack"
        )
    elif vram_gb >= 4.0 or (ram_gb >= 14.0 and cores >= 8):
        tier = "performance"
        llm = "qwen2.5:7b" if vram_gb >= 6.0 else "qwen2.5:3b"
        quant, stt, tts = "Q4_K_M", "small", "piper-medium"
        offload = "partial" if vram_gb >= 4.0 else "cpu_only"
        disk_budget = min(10.0, max(2.5, disk_gb * 0.25))
        reason = f"{ram_gb:.1f} GB RAM / {cores} cores (VRAM {vram_gb:.1f} GB) -> performance stack"
    elif ram_gb >= 7.5 and cores >= 4 and disk_gb >= 6.0:
        tier = "standard"
        llm, quant, stt, tts, offload = "qwen2.5:3b", "Q4_K_M", "base", "piper-medium", "cpu_only"
        disk_budget = min(6.0, max(2.0, disk_gb * 0.25))
        reason = f"{ram_gb:.1f} GB RAM / {cores} cores -> standard balanced stack"
    elif ram_gb >= 3.8 and disk_gb >= 3.0:
        tier = "lite"
        llm, quant, stt, tts, offload = "qwen2.5:1.5b", "Q4_K_M", "tiny", "piper-low", "cpu_only"
        disk_budget = min(3.5, max(1.5, disk_gb * 0.25))
        reason = f"Modest PC ({ram_gb:.1f} GB RAM) -> lite stack to keep apps snappy"
    else:
        tier = "nano"
        llm, quant, stt, tts, offload = "qwen2.5:0.5b", "Q4_K_M", "tiny", "espeak-ng", "cpu_only"
        disk_budget = min(2.0, max(0.8, disk_gb * 0.20))
        reason = f"Constrained PC ({ram_gb:.1f} GB RAM, {disk_gb:.1f} GB free) -> nano stack"

    # Tight disk safety clamp: never recommend a heavy model when disk is tight
    if disk_gb > 0 and disk_gb < 4.0 and llm in ("qwen2.5:7b", "qwen2.5:14b", "qwen2.5:3b"):
        llm = "qwen2.5:1.5b" if disk_gb >= 2.5 else "qwen2.5:0.5b"
        stt = "tiny"
        reason += "; clamped for low free disk"

    # Battery awareness: step down heavy STT and avoid heavy GPU/CPU drain when unplugged & low
    battery_throttled = False
    if (not on_ac) and battery_pct < 25:
        battery_throttled = True
        stt = _STT_STEP_DOWN.get(stt, "tiny")
        if llm in ("qwen2.5:14b", "qwen2.5:7b"):
            llm = "qwen2.5:3b"
        reason += f"; battery saver ({battery_pct}% on battery)"

    return ModelStackRecommendation(
        tier=tier,
        hardware_class=hw_class,
        hardware_bucket=bucket,
        llm_model=llm,
        llm_quant=quant,
        stt_model=stt,
        stt_backend="faster-whisper",
        tts_model=tts,
        tts_backend=TTS_TIERS[tts]["backend"],
        gpu_offload=offload,
        battery_throttled=battery_throttled,
        disk_budget_gb=round(disk_budget, 2),
        reason=reason,
    )
