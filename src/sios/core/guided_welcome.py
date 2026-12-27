"""15-Second 'Meet SiOS' Guided Welcome (ADR 0110).

Makes SiOS effortlessly understandable on day one for both non-technical users
and power users through 3 plain-English choices:
  1. Interface Style: talk | hybrid | manual
  2. Hardware Feel:   eco  | balanced | full
  3. Comfort & Privacy: normal | easy_read (large text + warm screen) and local_only (default True)

Security invariants:
- Persists state atomically in SIOS_HOME/welcome_state.json with 0o600 permissions.
- get_welcome_status is strictly read-only (zero disk writes).
- apply_welcome_choices writes only through workspace_mode, hardware_tuner, and human_settings.
- skip_welcome marks welcome dismissed cleanly without altering existing settings.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sios.core.atomic import write_atomic_bytes
from sios.core.hardware_tuner import (
    VALID_TUNING_PROFILES,
    get_tuning_profile,
    normalize_tuning_profile,
    set_tuning_profile,
)
from sios.core.human_settings import apply_human_setting, get_human_settings
from sios.core.workspace_mode import (
    VALID_INTERFACE_MODES,
    get_interface_mode,
    normalize_interface_mode,
    set_interface_mode,
)
from sios.paths import sios_home

WELCOME_STATE_FILENAME = "welcome_state.json"
VALID_COMFORT_PRESETS: tuple[str, ...] = ("normal", "easy_read")

INTERFACE_STYLE_CHOICES: list[dict[str, str]] = [
    {
        "id": "talk",
        "title": "Talk",
        "label": "Just talk to my PC",
        "description": "Type or speak in plain English and let SiOS handle the steps.",
    },
    {
        "id": "hybrid",
        "title": "Hybrid",
        "label": "Talk + classic controls together",
        "description": "Keep the glass helper bar alongside familiar desktop controls.",
    },
    {
        "id": "manual",
        "title": "Manual",
        "label": "Classic desktop, helper only when I ask",
        "description": "Traditional desktop workflow with SiOS staying quietly out of the way.",
    },
]

HARDWARE_FEEL_CHOICES: list[dict[str, str]] = [
    {
        "id": "eco",
        "title": "Eco",
        "label": "Cool & quiet — best for older laptops",
        "description": "Light background footprint, longer battery life, whisper-quiet fans.",
    },
    {
        "id": "balanced",
        "title": "Balanced",
        "label": "Smart everyday balance",
        "description": "Responsive everyday speed without wasting battery or heat.",
    },
    {
        "id": "full",
        "title": "Full Power",
        "label": "Maximum speed",
        "description": "Full CPU and GPU headroom for heavy apps, creative work, and games.",
    },
]

COMFORT_PRESET_CHOICES: list[dict[str, str]] = [
    {
        "id": "normal",
        "title": "Standard",
        "label": "Standard text & natural colors",
        "description": "Default comfortable text size and neutral display tone.",
    },
    {
        "id": "easy_read",
        "title": "Easy Read",
        "label": "Larger text & warm screen",
        "description": "Turns on Large text and a gentle warm screen tint for tired eyes.",
    },
]


def _resolve_base(base_dir: Path | str | None = None) -> Path:
    return Path(base_dir).resolve() if base_dir is not None else sios_home().resolve()


def _state_path(base_dir: Path | str | None = None) -> Path:
    return _resolve_base(base_dir) / WELCOME_STATE_FILENAME


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _read_welcome_state(base_dir: Path | str | None = None) -> dict[str, Any]:
    path = _state_path(base_dir)
    if not path.is_file() or path.is_symlink():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _write_welcome_state(base_dir: Path | str | None, payload: dict[str, Any]) -> None:
    path = _state_path(base_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    write_atomic_bytes(path, (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8"), keep_backup=False, mode=0o600)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def build_starter_prompts(mode: str, hardware_tier: str) -> list[str]:
    """Return 3 personalized plain-English starter prompts for the chosen mode and hardware tier."""
    norm_mode = normalize_interface_mode(mode)
    tier = str(hardware_tier or "mid").strip().lower()

    if norm_mode == "manual":
        p1 = "Switch to hybrid mode anytime if I want the helper bar"
    elif norm_mode == "hybrid":
        p1 = "Organize my Downloads folder cleanly with a preview first"
    else:
        p1 = "What is my PC doing right now?"

    if tier == "light":
        p2 = "Keep my laptop cool and quiet in eco mode"
    elif tier == "high":
        p2 = "Check if my PC is ready to run Blender or Steam smoothly"
    else:
        p2 = "Save a workspace called Focus so I can pick up where I left off"

    p3 = "Prove my privacy and show my rewind timeline"
    return [p1, p2, p3]


def _detect_comfort_from_settings(settings_dict: dict[str, Any]) -> str:
    text_size = str(settings_dict.get("text_size") or "normal").lower()
    warm = bool(settings_dict.get("warm_screen", False))
    if text_size == "large" and warm:
        return "easy_read"
    return "normal"


def get_welcome_status(
    *,
    base_dir: Path | str | None = None,
    hardware: Any | None = None,
) -> dict[str, Any]:
    """Read-only status for the 15-second 'Meet SiOS' guided welcome."""
    base = _resolve_base(base_dir)
    saved = _read_welcome_state(base)
    ui_mode = get_interface_mode(base)
    tuning = get_tuning_profile(base, hardware=hardware)
    human = get_human_settings(base)
    settings_map = human.get("settings") if isinstance(human.get("settings"), dict) else {}

    active_mode = str(ui_mode.get("mode") or "talk")
    active_power = str(tuning.get("profile") or "balanced")
    active_comfort = str(saved.get("comfort") or _detect_comfort_from_settings(settings_map))
    if active_comfort not in VALID_COMFORT_PRESETS:
        active_comfort = "normal"
    local_only = bool(saved.get("local_only", True))

    hw_raw = tuning.get("hardware") if isinstance(tuning.get("hardware"), dict) else {}
    tier = str(hw_raw.get("tier") or "mid")
    cores = int(hw_raw.get("cpu_cores") or hw_raw.get("cores") or 0)
    ram_gb = float(hw_raw.get("ram_gb") or 0.0)
    hw_summary = {
        "tier": tier,
        "tier_label": str(hw_raw.get("tier_label") or tuning.get("label") or tier),
        "cpu_cores": cores,
        "ram_gb": round(ram_gb, 1),
        "recommended_profile": str(hw_raw.get("recommended_profile") or active_power),
        "summary": str(tuning.get("plain_summary") or tuning.get("what_this_pc_can_run") or "Local hardware detected."),
    }

    completed = bool(saved.get("completed", False))
    skipped = bool(saved.get("skipped", False))
    prompts = build_starter_prompts(active_mode, tier)

    return {
        "ok": True,
        "completed": completed,
        "skipped": skipped,
        "needs_welcome": not completed and not skipped,
        "updated_at": str(saved.get("updated_at") or ""),
        "active": {
            "mode": active_mode,
            "mode_label": str(ui_mode.get("label") or active_mode.title()),
            "power_profile": active_power,
            "power_label": str(tuning.get("label") or active_power.title()),
            "comfort": active_comfort,
            "local_only": local_only,
            "human_settings": settings_map,
        },
        "hardware_summary": hw_summary,
        "choices": {
            "interface_styles": list(INTERFACE_STYLE_CHOICES),
            "hardware_feels": list(HARDWARE_FEEL_CHOICES),
            "comfort_presets": list(COMFORT_PRESET_CHOICES),
        },
        "starter_prompts": prompts,
        "message": (
            "Meet SiOS: choose how you like to work, how your PC should feel, and your reading comfort — "
            "everything stays 100% on this PC by default and can be changed or undone anytime."
        ),
    }


def apply_welcome_choices(
    mode: str,
    power_profile: str,
    comfort: str = "normal",
    local_only: bool = True,
    *,
    base_dir: Path | str | None = None,
    hardware: Any | None = None,
) -> dict[str, Any]:
    """Atomically apply the 3 guided welcome choices to real SiOS subsystems."""
    raw_mode = str(mode or "").strip().lower()
    if raw_mode not in VALID_INTERFACE_MODES:
        return {
            "ok": False,
            "error": "invalid_mode",
            "message": f"Choose one of: {', '.join(VALID_INTERFACE_MODES)}.",
        }

    raw_power = str(power_profile or "").strip().lower()
    if raw_power not in VALID_TUNING_PROFILES:
        return {
            "ok": False,
            "error": "invalid_power_profile",
            "message": f"Choose one of: {', '.join(VALID_TUNING_PROFILES)}.",
        }

    raw_comfort = str(comfort or "normal").strip().lower()
    if raw_comfort not in VALID_COMFORT_PRESETS:
        return {
            "ok": False,
            "error": "invalid_comfort",
            "message": f"Choose one of: {', '.join(VALID_COMFORT_PRESETS)}.",
        }

    base = _resolve_base(base_dir)
    norm_mode = normalize_interface_mode(raw_mode)
    norm_power = normalize_tuning_profile(raw_power)
    keep_local = bool(local_only)

    mode_state = set_interface_mode(norm_mode, base_dir=base, source="guided_welcome")
    power_state = set_tuning_profile(
        norm_power,
        base_dir=base,
        source="guided_welcome",
        hardware=hardware,
    )

    if raw_comfort == "easy_read":
        apply_human_setting("text_size", "large", base_dir=base, source="guided_welcome")
        hs_final = apply_human_setting("warm_screen", True, base_dir=base, source="guided_welcome")
    else:
        apply_human_setting("text_size", "normal", base_dir=base, source="guided_welcome")
        hs_final = apply_human_setting("warm_screen", False, base_dir=base, source="guided_welcome")

    now = _now_iso()
    record = {
        "version": 1,
        "completed": True,
        "skipped": False,
        "mode": norm_mode,
        "power_profile": norm_power,
        "comfort": raw_comfort,
        "local_only": keep_local,
        "updated_at": now,
    }
    _write_welcome_state(base, record)

    hw_raw = power_state.get("hardware") if isinstance(power_state.get("hardware"), dict) else {}
    tier = str(hw_raw.get("tier") or "mid")
    prompts = build_starter_prompts(norm_mode, tier)

    comfort_desc = "larger text and a warm screen" if raw_comfort == "easy_read" else "standard text and colors"
    privacy_desc = "100% local on this PC" if keep_local else "optional network features enabled when you choose"
    msg = (
        f"All set! SiOS is now in {mode_state['label']} mode with {power_state['label']} performance, "
        f"{comfort_desc}, and {privacy_desc}. You can change or rewind any setting anytime."
    )

    return {
        "ok": True,
        "completed": True,
        "skipped": False,
        "mode": norm_mode,
        "power_profile": norm_power,
        "comfort": raw_comfort,
        "local_only": keep_local,
        "updated_at": now,
        "workspace_mode": mode_state,
        "hardware_tuning": power_state,
        "human_settings": hs_final.get("settings") or {},
        "starter_prompts": prompts,
        "message": msg,
    }


def skip_welcome(*, base_dir: Path | str | None = None) -> dict[str, Any]:
    """Dismiss the guided welcome cleanly without changing any existing settings."""
    base = _resolve_base(base_dir)
    existing = _read_welcome_state(base)
    now = _now_iso()
    record = {
        "version": 1,
        "completed": bool(existing.get("completed", False)),
        "skipped": True,
        "local_only": bool(existing.get("local_only", True)),
        "updated_at": now,
    }
    _write_welcome_state(base, record)
    return {
        "ok": True,
        "completed": record["completed"],
        "skipped": True,
        "updated_at": now,
        "message": "Guided welcome dismissed without changing any of your settings. You can open Meet SiOS anytime.",
    }
