"""Placement: pick model size, context, threads and accelerators per machine.

Strong hardware gets bigger models and parallel background jobs; weak
hardware gets the small model and one job at a time. When RAM is short the
model is memory-mapped so weights stream from the SSD instead of filling RAM.
"""

from __future__ import annotations

import glob
import os
import shutil
import subprocess
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from sios.comfort.budget import Budget
from sios.comfort.sensors import Reading

# Rough resident memory needed per model (4-bit weights + context), in MB.
MODEL_RAM_MB = {"qwen2.5:0.5b": 700, "qwen2.5:1.5b": 1500, "qwen2.5:3b": 2600, "qwen2.5:7b": 5600}
MODEL_ORDER = ["qwen2.5:0.5b", "qwen2.5:1.5b", "qwen2.5:3b", "qwen2.5:7b"]


@dataclass
class Accelerators:
    gpu: str | None = None  # discrete or integrated GPU name
    gpu_kind: str | None = None  # "discrete", "integrated"
    vram_mb: int | None = None
    npu: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def detect_accelerators(sysfs: str = "/sys") -> Accelerators:
    fake = os.environ.get("SIOS_ACCEL_FAKE")
    if fake:
        import json

        try:
            data = json.loads(Path(fake).read_text(encoding="utf-8")) if Path(fake).is_file() else json.loads(fake)
            return Accelerators(**{k: v for k, v in data.items() if k in Accelerators.__dataclass_fields__})
        except (OSError, ValueError, TypeError):
            pass
    acc = Accelerators()
    if shutil.which("nvidia-smi"):
        try:
            out = subprocess.run(
                ["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"],
                capture_output=True, text=True, timeout=5, check=False,
            ).stdout.strip().splitlines()
            if out:
                name, _, mem = out[0].partition(",")
                acc.gpu, acc.gpu_kind = name.strip(), "discrete"
                acc.vram_mb = int(float(mem.strip())) if mem.strip() else None
        except (OSError, ValueError, subprocess.TimeoutExpired):
            pass
    if acc.gpu is None:
        for card in sorted(glob.glob(f"{sysfs}/class/drm/card[0-9]")):
            try:
                vendor = Path(card, "device", "vendor").read_text().strip().lower()
            except OSError:
                continue
            names = {"0x1002": "AMD", "0x8086": "Intel", "0x10de": "NVIDIA"}
            if vendor in names:
                acc.gpu = f"{names[vendor]} graphics"
                acc.gpu_kind = "discrete" if vendor == "0x10de" else "integrated"
                break
    for pattern in (f"{sysfs}/class/accel/accel*", "/dev/accel/accel*"):
        if glob.glob(pattern):
            acc.npu = "NPU"
            break
    return acc


@dataclass
class Placement:
    model: str | None
    num_ctx: int
    num_thread: int
    num_gpu: int  # layers on GPU; 0 = CPU only
    use_mmap: bool
    keep_alive: str
    background_slots: int
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def ollama_options(self) -> dict[str, Any]:
        opts: dict[str, Any] = {
            "num_thread": self.num_thread,
            "num_ctx": self.num_ctx,
            "num_gpu": self.num_gpu,
            "use_mmap": self.use_mmap,
        }
        return opts


def _model_need(name: str) -> int:
    for key, need in MODEL_RAM_MB.items():
        if key in name:
            return need
    return 2000


def choose(
    reading: Reading,
    budget: Budget,
    installed: list[str] | None,
    preferred: str | None = None,
    tier: str | None = None,
    accel: Accelerators | None = None,
    interactive: bool = True,
) -> Placement:
    accel = accel or detect_accelerators()
    have = list(installed or [])
    notes: list[str] = []
    model = preferred if preferred in have or not have else (preferred if preferred else None)
    if preferred and preferred in have:
        model = preferred
    elif have:
        model = preferred if preferred in have else have[0]

    avail = reading.mem_available_mb or 0.0
    total = reading.mem_total_mb or 0.0

    # Downgrade when the model would not fit comfortably in free RAM.
    if model and have and avail:
        need = _model_need(model)
        reserve = max(1024.0, total * 0.15)
        if need + reserve > avail and not accel.gpu:
            smaller = [m for m in MODEL_ORDER if m in have and MODEL_ORDER.index(m) < MODEL_ORDER.index(model)] if model in MODEL_ORDER else []
            for cand in reversed(smaller):
                if _model_need(cand) + reserve <= avail:
                    notes.append(f"using {cand} instead of {model} because memory is short")
                    model = cand
                    break
            else:
                if smaller:
                    notes.append(f"using {smaller[0]} instead of {model}: memory is short, weights stream from the SSD")
                    model = smaller[0]
    # Upgrade on strong, idle, comfortable machines (only to installed models).
    if (
        model in MODEL_ORDER
        and budget.mode == "turbo"
        and not budget.reasons
        and reading.cores >= 8
        and total >= 15000
    ):
        bigger = [m for m in MODEL_ORDER if m in have and MODEL_ORDER.index(m) > MODEL_ORDER.index(model)]
        for cand in bigger:
            if _model_need(cand) + max(2048.0, total * 0.2) <= avail:
                notes.append(f"turbo on a strong machine: {cand} instead of {model}")
                model = cand

    # Context size by tier and budget.
    if total and total < 4500 or tier == "nano":
        ctx = 2048
    elif total and total < 9000 or tier == "lite":
        ctx = 4096
    else:
        ctx = 8192
    if budget.memory_tight:
        ctx = min(ctx, 2048)
        notes.append("smaller context because memory is tight")

    threads = budget.ai_cores if interactive else max(1, budget.background_cores or 1)
    num_gpu = 0
    if accel.gpu:
        need = _model_need(model or "")
        if accel.vram_mb is None or accel.vram_mb >= need * 0.8:
            num_gpu = 99
            notes.append(f"using the {accel.gpu}")
        else:
            num_gpu = max(1, int(99 * accel.vram_mb / max(1, need)))
            notes.append(f"partly using the {accel.gpu}")

    use_mmap = True  # default; lets the kernel stream weights from the SSD and drop them under pressure
    if budget.memory_tight:
        notes.append("streaming model weights from the SSD (memory-mapped)")
    keep_alive = "30m"
    if budget.memory_tight:
        keep_alive = "1m"
    elif budget.mode == "quiet" or reading.on_battery:
        keep_alive = "5m"
    return Placement(
        model=model,
        num_ctx=ctx,
        num_thread=max(1, threads),
        num_gpu=num_gpu,
        use_mmap=use_mmap,
        keep_alive=keep_alive,
        background_slots=budget.background_slots,
        notes=notes,
    )
