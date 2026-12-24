"""Hardware fit estimation for local LLM candidates.

Estimates RAM, VRAM, and disk requirements per quantization (Q4_K_M, Q5_K_M, Q8_0, ...)
and context length from detected CPU/RAM/GPU/VRAM and free disk. Leaves headroom for
user apps, prefers GPU offload when VRAM allows, and integrates Ants peer scores to
skip models known to run poorly on this hardware class.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

from sios.brain.catalog import ModelCandidate
from sios.hardware import HardwareProfile, detect_hardware

# Approximate GB of weight memory per 1B parameters by quantization
QUANT_GB_PER_B: dict[str, float] = {
    "Q4_K_S": 0.56,
    "Q4_K_M": 0.62,
    "Q5_K_S": 0.68,
    "Q5_K_M": 0.74,
    "Q6_K": 0.84,
    "Q8_0": 1.08,
}

RUNTIME_OVERHEAD_GB = 0.45


@dataclass
class HardwareFitEstimate:
    candidate_id: str
    fits: bool
    ram_needed_gb: float
    vram_needed_gb: float
    disk_needed_gb: float
    gpu_offload: str  # "full" | "partial" | "cpu_only"
    recommended_ctx: int
    estimated_tps: float
    fit_score: float  # 0..100
    hardware_class: str  # "weak" | "mid" | "strong"
    hardware_bucket: str
    reason: str
    skipped_by_ants: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def hardware_class_and_bucket(hw: HardwareProfile) -> tuple[str, str]:
    """Coarse privacy-safe hardware class ('weak'|'mid'|'strong') and bucket string."""
    ram_gb = hw.ram_mb / 1024.0
    vram_gb = max(((g.memory_mb or 0) / 1024.0 for g in hw.gpus), default=0.0)
    if vram_gb >= 8.0 or (ram_gb >= 16.0 and hw.cpu_cores >= 8):
        hw_class = "strong"
    elif ram_gb >= 8.0 and hw.cpu_cores >= 4:
        hw_class = "mid"
    else:
        hw_class = "weak"

    # Bucket RAM and VRAM to coarse powers/ranges so no machine is fingerprinted
    ram_b = 4 if ram_gb < 6 else (8 if ram_gb < 12 else (16 if ram_gb < 24 else 32))
    if vram_gb >= 12:
        vram_b = 12
    elif vram_gb >= 8:
        vram_b = 8
    elif vram_gb >= 4:
        vram_b = 4
    else:
        vram_b = 0
    bucket = f"gpu_{vram_b}gb_ram_{ram_b}gb" if vram_b > 0 else f"cpu_ram_{ram_b}gb"
    return hw_class, bucket


def _kv_cache_gb(params_b: float, ctx_len: int) -> float:
    # Conservative KV cache estimate: scales with context length and model width (~sqrt(params_b))
    scale = max(0.5, params_b ** 0.5)
    return round((ctx_len / 4096.0) * 0.25 * scale, 2)


def estimate_hardware_fit(
    candidate: ModelCandidate,
    hw: HardwareProfile | None = None,
    *,
    target_ctx: int | None = None,
) -> HardwareFitEstimate:
    hw = hw or detect_hardware()
    hw_class, bucket = hardware_class_and_bucket(hw)

    total_ram_gb = hw.ram_mb / 1024.0
    free_disk_gb = float(hw.storage_free_gb or 0.0)
    vram_gb = max(((g.memory_mb or 0) / 1024.0 for g in hw.gpus), default=0.0)

    # Reserve headroom for the user's apps and OS
    ram_headroom_gb = max(1.5, total_ram_gb * (0.30 if total_ram_gb <= 8.0 else 0.25))
    usable_ram_gb = max(0.5, total_ram_gb - ram_headroom_gb)

    ctx = min(int(target_ctx or candidate.context_length or 4096), int(candidate.context_length or 8192))
    if total_ram_gb < 6.0:
        ctx = min(ctx, 2048)
    elif total_ram_gb < 12.0:
        ctx = min(ctx, 4096)
    else:
        ctx = min(ctx, 8192)

    gb_per_b = QUANT_GB_PER_B.get(candidate.quant.upper(), 0.65)
    file_gb = candidate.size_bytes / (1024 ** 3) if candidate.size_bytes > 0 else candidate.params_b * gb_per_b
    weights_gb = max(file_gb, candidate.params_b * gb_per_b * 0.9)
    kv_gb = _kv_cache_gb(candidate.params_b, ctx)
    mem_needed_gb = round(weights_gb + kv_gb + RUNTIME_OVERHEAD_GB, 2)
    # Disk need: file + 1.5 GB headroom so previous model stays for rollback
    disk_needed_gb = round(file_gb + 1.5, 2)

    # Decide GPU offload strategy
    if vram_gb >= mem_needed_gb + 0.5:
        gpu_offload = "full"
        ram_needed_gb = round(RUNTIME_OVERHEAD_GB + 0.4, 2)
        vram_needed_gb = mem_needed_gb
    elif vram_gb >= max(2.0, mem_needed_gb * 0.45):
        gpu_offload = "partial"
        vram_needed_gb = round(vram_gb * 0.80, 2)
        ram_needed_gb = round(max(0.6, mem_needed_gb - vram_needed_gb + 0.3), 2)
    else:
        gpu_offload = "cpu_only"
        vram_needed_gb = 0.0
        ram_needed_gb = mem_needed_gb

    # Estimate tokens/sec
    base_cpu_tps = max(3.0, min(40.0, (hw.cpu_cores * 3.8) / max(0.5, candidate.params_b)))
    if gpu_offload == "full":
        est_tps = round(min(120.0, base_cpu_tps * 4.5), 1)
    elif gpu_offload == "partial":
        est_tps = round(min(65.0, base_cpu_tps * 2.0), 1)
    else:
        est_tps = round(base_cpu_tps, 1)

    # Check hard constraints
    if free_disk_gb > 0 and free_disk_gb < disk_needed_gb:
        return HardwareFitEstimate(
            candidate_id=candidate.id,
            fits=False,
            ram_needed_gb=ram_needed_gb,
            vram_needed_gb=vram_needed_gb,
            disk_needed_gb=disk_needed_gb,
            gpu_offload=gpu_offload,
            recommended_ctx=ctx,
            estimated_tps=est_tps,
            fit_score=0.0,
            hardware_class=hw_class,
            hardware_bucket=bucket,
            reason=f"Needs {disk_needed_gb:.1f} GB free disk (only {free_disk_gb:.1f} GB available).",
        )

    if ram_needed_gb > usable_ram_gb:
        return HardwareFitEstimate(
            candidate_id=candidate.id,
            fits=False,
            ram_needed_gb=ram_needed_gb,
            vram_needed_gb=vram_needed_gb,
            disk_needed_gb=disk_needed_gb,
            gpu_offload=gpu_offload,
            recommended_ctx=ctx,
            estimated_tps=est_tps,
            fit_score=0.0,
            hardware_class=hw_class,
            hardware_bucket=bucket,
            reason=(
                f"Needs {ram_needed_gb:.1f} GB RAM, exceeding usable budget {usable_ram_gb:.1f} GB "
                f"(keeping {ram_headroom_gb:.1f} GB headroom for apps)."
            ),
        )

    # Score fitting candidate: balance capability (params_b), speed (est_tps), GPU offload, and quant quality
    cap_score = min(45.0, candidate.params_b * 6.5)
    speed_score = min(30.0, est_tps * 1.2)
    offload_bonus = 15.0 if gpu_offload == "full" else (7.0 if gpu_offload == "partial" else 0.0)
    quant_bonus = 10.0 if candidate.quant in {"Q5_K_M", "Q6_K", "Q8_0"} else 6.0
    fit_score = round(min(100.0, cap_score + speed_score + offload_bonus + quant_bonus), 2)

    return HardwareFitEstimate(
        candidate_id=candidate.id,
        fits=True,
        ram_needed_gb=ram_needed_gb,
        vram_needed_gb=vram_needed_gb,
        disk_needed_gb=disk_needed_gb,
        gpu_offload=gpu_offload,
        recommended_ctx=ctx,
        estimated_tps=est_tps,
        fit_score=fit_score,
        hardware_class=hw_class,
        hardware_bucket=bucket,
        reason=(
            f"Fits cleanly ({gpu_offload}, ~{ram_needed_gb:.1f} GB RAM, "
            f"~{vram_needed_gb:.1f} GB VRAM, ~{est_tps:.0f} tok/s)."
        ),
    )


def rank_candidates_for_hardware(
    candidates: list[ModelCandidate],
    hw: HardwareProfile | None = None,
    *,
    ants_scores: dict[str, dict[str, Any]] | None = None,
    min_ants_eval: float = 45.0,
) -> list[tuple[ModelCandidate, HardwareFitEstimate]]:
    """Estimate fit for each candidate, skip models flagged bad by Ants peers, and rank best-first."""
    hw = hw or detect_hardware()
    peer_map = ants_scores or {}
    ranked: list[tuple[ModelCandidate, HardwareFitEstimate]] = []

    for cand in candidates:
        if cand.license_status == "rejected":
            continue
        est = estimate_hardware_fit(cand, hw)
        if not est.fits:
            continue
        peer = peer_map.get(cand.id) or peer_map.get(f"{cand.id}:{cand.quant}")
        if peer and int(peer.get("samples", 0)) >= 2:
            avg_eval = float(peer.get("avg_eval_score", 100.0))
            pass_rate = float(peer.get("fit_rate", 1.0))
            if avg_eval < min_ants_eval or pass_rate < 0.5:
                est.skipped_by_ants = True
                est.fits = False
                est.fit_score = 0.0
                est.reason = (
                    f"Skipped: Ants peers on {est.hardware_bucket} reported poor fit "
                    f"(avg eval {avg_eval:.1f}, fit rate {pass_rate:.0%})."
                )
                continue
            # Boost/adjust score slightly using peer verified performance
            est.fit_score = round(min(100.0, est.fit_score * 0.8 + avg_eval * 0.2), 2)
        ranked.append((cand, est))

    ranked.sort(
        key=lambda pair: (
            pair[0].license_status == "permissive",
            pair[1].fit_score,
            pair[0].downloads,
        ),
        reverse=True,
    )
    return ranked
