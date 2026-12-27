"""Adaptive Hardware & Live Performance Tuner (ADR 0101).

Persists the user's plain-English tuning profile (eco / balanced / full)
atomically in SIOS_HOME/perf_tune.json. When no profile has been saved yet,
it auto-picks the best default from the machine's real hardware tier:
- Weak   -> eco
- Mid    -> balanced
- Strong -> full
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sios.core.atomic import write_atomic_json
from sios.paths import sios_home
from sios.ui.home_scope import HOME_LOCK

VALID_TUNING_PROFILES: tuple[str, ...] = ("eco", "balanced", "full")
PERF_TUNE_FILENAME = "perf_tune.json"

_PROFILE_ALIASES: dict[str, str] = {
    "eco": "eco",
    "battery": "eco",
    "save_battery": "eco",
    "save-battery": "eco",
    "light": "eco",
    "low": "eco",
    "quiet": "eco",
    "balanced": "balanced",
    "balance": "balanced",
    "normal": "balanced",
    "auto": "balanced",
    "default": "balanced",
    "full": "full",
    "full_power": "full",
    "full-power": "full",
    "full power": "full",
    "performance": "full",
    "max": "full",
    "fast": "full",
}

TIER_DEFAULT_PROFILE: dict[str, str] = {
    "weak": "eco",
    "mid": "balanced",
    "strong": "full",
}

TIER_DISPLAY: dict[str, str] = {
    "weak": "Weak",
    "mid": "Mid",
    "strong": "Strong",
}


def normalize_tuning_profile(value: str | None) -> str:
    """Validate and normalize a tuning profile name."""
    raw = str(value or "").strip().lower()
    resolved = _PROFILE_ALIASES.get(raw)
    if resolved not in VALID_TUNING_PROFILES:
        valid = ", ".join(VALID_TUNING_PROFILES)
        raise ValueError(f"Unknown tuning profile '{value}'. Choose one of: {valid}.")
    return resolved


def _perf_tune_path(base_dir: Path | str | None = None) -> Path:
    root = Path(base_dir).resolve() if base_dir is not None else sios_home()
    return root / PERF_TUNE_FILENAME


def _extract_hardware_facts(hardware: Any | None = None) -> dict[str, Any]:
    """Return lightweight hardware facts from sios.hardware or an explicit override."""
    if hardware is None:
        from sios.hardware import detect_hardware

        prof = detect_hardware()
        ram_gb = round(max(0.5, prof.ram_mb / 1024.0), 1)
        cores = max(1, int(prof.cpu_cores or 1))
        has_gpu = any(g.vendor in {"nvidia", "amd", "intel", "drm"} for g in (prof.gpus or []))
        has_discrete_gpu = any(g.vendor in {"nvidia", "amd"} for g in (prof.gpus or []))
        has_battery = bool(prof.has_battery)
        storage_free_gb = float(prof.storage_free_gb or 0.0)
        return {
            "ram_gb": ram_gb,
            "cores": cores,
            "has_gpu": has_gpu,
            "has_discrete_gpu": has_discrete_gpu,
            "has_battery": has_battery,
            "storage_free_gb": storage_free_gb,
        }

    if isinstance(hardware, dict):
        if "ram_gb" in hardware and hardware["ram_gb"] is not None:
            ram_gb = round(max(0.5, float(hardware["ram_gb"])), 1)
        else:
            ram_mb = float(hardware.get("ram_mb", 4096))
            ram_gb = round(max(0.5, ram_mb / 1024.0), 1)
        cores = max(1, int(hardware.get("cores", hardware.get("cpu_cores", 2))))
        has_gpu = bool(hardware.get("has_gpu", False))
        has_discrete_gpu = bool(hardware.get("has_discrete_gpu", has_gpu))
        has_battery = bool(hardware.get("has_battery", False))
        storage_free_gb = float(hardware.get("storage_free_gb", 20.0))
        return {
            "ram_gb": ram_gb,
            "cores": cores,
            "has_gpu": has_gpu,
            "has_discrete_gpu": has_discrete_gpu,
            "has_battery": has_battery,
            "storage_free_gb": storage_free_gb,
        }

    ram_mb = float(getattr(hardware, "ram_mb", 4096))
    ram_gb = round(max(0.5, ram_mb / 1024.0), 1)
    cores = max(1, int(getattr(hardware, "cpu_cores", 2) or 1))
    gpus = getattr(hardware, "gpus", None) or []
    has_gpu = bool(gpus)
    has_discrete_gpu = any(getattr(g, "vendor", "") in {"nvidia", "amd"} for g in gpus)
    has_battery = bool(getattr(hardware, "has_battery", False))
    storage_free_gb = float(getattr(hardware, "storage_free_gb", 20.0) or 0.0)
    return {
        "ram_gb": ram_gb,
        "cores": cores,
        "has_gpu": has_gpu,
        "has_discrete_gpu": has_discrete_gpu,
        "has_battery": has_battery,
        "storage_free_gb": storage_free_gb,
    }


def detect_hardware_tier(hardware: Any | None = None) -> dict[str, Any]:
    """Classify the PC into Weak, Mid, or Strong with plain-English capability guidance."""
    facts = _extract_hardware_facts(hardware)
    ram_gb = float(facts["ram_gb"])
    cores = int(facts["cores"])
    has_gpu = bool(facts["has_gpu"])
    has_discrete_gpu = bool(facts["has_discrete_gpu"])
    has_battery = bool(facts["has_battery"])

    if ram_gb <= 2.5 or (ram_gb < 4.0 and cores <= 2):
        tier_key = "weak"
    elif (ram_gb >= 8.0 and cores >= 4) or (ram_gb >= 8.0 and has_discrete_gpu):
        tier_key = "strong"
    else:
        tier_key = "mid"

    tier_label = TIER_DISPLAY[tier_key]
    recommended = TIER_DEFAULT_PROFILE[tier_key]

    if tier_key == "weak":
        can_run = (
            f"This PC is in Weak mode ({cores} core(s), {ram_gb:g} GB RAM): everyday web browsing, "
            "documents, PDFs, music, HD video, and light apps run smoothly. "
            "Heavy 3D editors and modern AAA games will stutter, so SiOS recommends lighter alternatives."
        )
    elif tier_key == "mid":
        can_run = (
            f"This PC is in Mid mode ({cores} core(s), {ram_gb:g} GB RAM): everyday apps, office tools, "
            "coding editors, photo editing, and indie or older 3D games run comfortably. "
            "Very heavy AAA games or complex 3D renders work best with medium settings."
        )
    else:
        can_run = (
            f"This PC is in Strong mode ({cores} core(s), {ram_gb:g} GB RAM): multitasking, "
            "creative suites, Blender, coding workspaces, local AI models, and modern games "
            "run smoothly without holding back."
        )

    return {
        "tier": tier_label,
        "tier_key": tier_key,
        "ram_gb": ram_gb,
        "cores": cores,
        "has_gpu": has_gpu,
        "has_discrete_gpu": has_discrete_gpu,
        "has_battery": has_battery,
        "storage_free_gb": round(float(facts["storage_free_gb"]), 1),
        "recommended_profile": recommended,
        "what_this_pc_can_run": can_run,
    }


def profile_settings(profile: str, *, cores: int = 2, has_battery: bool = False) -> dict[str, Any]:
    """Map a tuning profile name to concrete runtime limits and a plain-English note."""
    norm = normalize_tuning_profile(profile)
    safe_cores = max(1, int(cores or 1))
    if norm == "eco":
        note = (
            "Eco mode keeps background work minimal and turns off extra animations to save battery "
            "and keep older hardware fast and cool."
            if has_battery
            else "Eco mode keeps background work minimal and turns off extra animations so older or busy PCs stay fast and responsive."
        )
        return {
            "profile": "eco",
            "label": "Eco",
            "max_background_workers": 1,
            "index_interval_sec": 300,
            "animations_enabled": False,
            "preferred_model_tier": "tiny_or_template",
            "power_note": note,
        }
    if norm == "balanced":
        return {
            "profile": "balanced",
            "label": "Balanced",
            "max_background_workers": min(2, safe_cores),
            "index_interval_sec": 120,
            "animations_enabled": True,
            "preferred_model_tier": "small_local",
            "power_note": "Balanced mode keeps smooth Breath visuals and steady background indexing without wasting power.",
        }
    return {
        "profile": "full",
        "label": "Full Power",
        "max_background_workers": min(8, max(4, safe_cores)),
        "index_interval_sec": 45,
        "animations_enabled": True,
        "preferred_model_tier": "medium_local_or_gpu",
        "power_note": "Full Power mode uses extra background workers, fast file indexing, full animations, and larger local models.",
    }


def _build_state_payload(
    profile: str,
    hw: dict[str, Any],
    *,
    source: str,
    updated_at: str | None,
    is_auto_default: bool,
) -> dict[str, Any]:
    settings = profile_settings(profile, cores=int(hw["cores"]), has_battery=bool(hw["has_battery"]))
    label = settings["label"]
    plain_summary = (
        f"PC tuning is set to {label} ({hw['tier']} hardware: {hw['cores']} core(s), {hw['ram_gb']:g} GB RAM). "
        f"{settings['power_note']}"
    )
    return {
        "ok": True,
        "profile": settings["profile"],
        "label": label,
        "is_auto_default": is_auto_default,
        "source": source,
        "updated_at": updated_at,
        "hardware_tier": hw["tier"],
        "hardware_tier_key": hw["tier_key"],
        "hardware": hw,
        "settings": {
            "max_background_workers": settings["max_background_workers"],
            "index_interval_sec": settings["index_interval_sec"],
            "animations_enabled": settings["animations_enabled"],
            "preferred_model_tier": settings["preferred_model_tier"],
            "power_note": settings["power_note"],
        },
        "max_background_workers": settings["max_background_workers"],
        "index_interval_sec": settings["index_interval_sec"],
        "animations_enabled": settings["animations_enabled"],
        "preferred_model_tier": settings["preferred_model_tier"],
        "power_note": settings["power_note"],
        "what_this_pc_can_run": hw["what_this_pc_can_run"],
        "plain_summary": plain_summary,
        "valid_profiles": list(VALID_TUNING_PROFILES),
    }


def get_tuning_profile(
    base_dir: Path | str | None = None,
    *,
    hardware: Any | None = None,
) -> dict[str, Any]:
    """Read the persisted tuning profile, or auto-pick from hardware tier if unset."""
    hw = detect_hardware_tier(hardware)
    path = _perf_tune_path(base_dir)
    saved_profile: str | None = None
    source = "auto"
    updated_at: str | None = None

    with HOME_LOCK:
        if path.is_file():
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    cand = raw.get("profile")
                    if isinstance(cand, str) and cand.strip().lower() in VALID_TUNING_PROFILES:
                        saved_profile = cand.strip().lower()
                        source = str(raw.get("source") or "saved")
                        updated_at = raw.get("updated_at")
            except (OSError, ValueError, TypeError):
                saved_profile = None

    if saved_profile is None:
        return _build_state_payload(
            hw["recommended_profile"],
            hw,
            source="auto",
            updated_at=None,
            is_auto_default=True,
        )
    return _build_state_payload(
        saved_profile,
        hw,
        source=source,
        updated_at=updated_at,
        is_auto_default=False,
    )


def set_tuning_profile(
    profile: str,
    base_dir: Path | str | None = None,
    *,
    source: str = "cli",
    hardware: Any | None = None,
) -> dict[str, Any]:
    """Persist a new tuning profile (eco / balanced / full) atomically in perf_tune.json."""
    norm = normalize_tuning_profile(profile)
    hw = detect_hardware_tier(hardware)
    path = _perf_tune_path(base_dir)
    now = datetime.now(timezone.utc).isoformat()
    settings = profile_settings(norm, cores=int(hw["cores"]), has_battery=bool(hw["has_battery"]))

    record = {
        "schema_version": 1,
        "profile": norm,
        "source": str(source or "cli"),
        "updated_at": now,
        "hardware_tier": hw["tier"],
        "max_background_workers": settings["max_background_workers"],
        "index_interval_sec": settings["index_interval_sec"],
        "animations_enabled": settings["animations_enabled"],
        "preferred_model_tier": settings["preferred_model_tier"],
    }
    with HOME_LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        write_atomic_json(path, record)

    return _build_state_payload(
        norm,
        hw,
        source=str(source or "cli"),
        updated_at=now,
        is_auto_default=False,
    )
