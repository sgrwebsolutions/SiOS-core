"""Breath Evolved API for Universal Compatibility Resolver & PC Hardware Tuner (ADR 0101).

All endpoints are served strictly under 127.0.0.1 with X-SiOS-Token + Host/Origin
validation in web_shell.py. Check requests are strictly dry-run: they never install
packages or execute files.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from sios.core.compat_runner import detect_local_runtimes, resolve_compat
from sios.core.hardware_tuner import get_tuning_profile, set_tuning_profile


def get_compat_profile(
    base_dir: Path,
    *,
    hardware: Any | None = None,
    runtimes_override: dict[str, bool] | None = None,
) -> tuple[int, dict[str, Any]]:
    """Return current tuning profile, hardware tier, runtime limits, and detected local runtimes."""
    tuning = get_tuning_profile(base_dir, hardware=hardware)
    runtimes = detect_local_runtimes(override=runtimes_override)
    detected_list = sorted(name for name, present in runtimes.items() if present)
    return 200, {
        **tuning,
        "detected_runtimes": runtimes,
        "available_runtimes": detected_list,
        "windows_support": _windows_support(base_dir),
    }


def _windows_support(base_dir: Path) -> dict[str, Any]:
    """Local Windows app support readiness (read on tab open only, ADR 0199)."""
    try:
        from sios.opener.wine_ready import windows_support_status

        return windows_support_status(base_dir)
    except Exception:
        return {"message": "Windows app support status unavailable."}


def update_compat_profile(
    base_dir: Path,
    payload: dict[str, Any],
    *,
    hardware: Any | None = None,
    runtimes_override: dict[str, bool] | None = None,
) -> tuple[int, dict[str, Any]]:
    """Switch the tuning profile (eco / balanced / full) atomically."""
    raw_profile = str(payload.get("profile") or "").strip()
    if not raw_profile:
        return 400, {"ok": False, "error": "Choose eco, balanced, or full."}
    try:
        updated = set_tuning_profile(raw_profile, base_dir, source="web", hardware=hardware)
    except ValueError as exc:
        return 400, {"ok": False, "error": str(exc)}
    runtimes = detect_local_runtimes(override=runtimes_override)
    return 200, {
        **updated,
        "detected_runtimes": runtimes,
        "available_runtimes": sorted(name for name, present in runtimes.items() if present),
    }


def check_compat_target(
    base_dir: Path,
    payload: dict[str, Any],
    *,
    home_dir: Path | None = None,
    hardware: Any | None = None,
    runtimes_override: dict[str, bool] | None = None,
) -> tuple[int, dict[str, Any]]:
    """Dry-run compatibility check for any app name or file path."""
    target = str(payload.get("target") or "").strip()
    if not target:
        return 400, {"ok": False, "error": "Please enter an app name or file (for example: setup.exe or Photoshop)."}
    advice = resolve_compat(
        target,
        base_dir=base_dir,
        home_dir=home_dir,
        hardware=hardware,
        runtimes_override=runtimes_override,
    )
    data = advice.to_dict()
    if advice.blocked:
        return 403, {
            "ok": False,
            "blocked": True,
            "error": advice.block_reason or advice.plain_summary,
            "advice": data,
        }
    return 200, {
        "ok": True,
        "dry_run": True,
        "advice": data,
    }
