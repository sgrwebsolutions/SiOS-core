"""Authenticated HTTP API helpers for Local AI Model Readiness & Advisor (ADR 0129)."""

from __future__ import annotations

from pathlib import Path
from typing import Any


def get_ai_readiness_api(base_dir: Path) -> tuple[int, dict[str, Any]]:
    from sios.core.local_ai_advisor import assess_local_ai_readiness

    return 200, assess_local_ai_readiness(sios_home=base_dir)


def post_ai_profile_preview_api(
    base_dir: Path,
    data: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    from sios.core.local_ai_advisor import preview_model_profile

    profile = str(data.get("profile") or "").strip()
    res = preview_model_profile(profile_name=profile, sios_home=base_dir)
    return (200 if res.get("ok") else 400), res


def post_ai_profile_apply_api(
    base_dir: Path,
    data: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    from sios.core.local_ai_advisor import apply_model_profile

    profile = str(data.get("profile") or "").strip()
    confirm_token = data.get("confirm_token")
    res = apply_model_profile(
        profile_name=profile,
        confirm_token=str(confirm_token) if confirm_token is not None else None,
        sios_home=base_dir,
    )
    return (200 if res.get("ok") else 400), res


def post_ai_profile_undo_api(
    base_dir: Path,
    data: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    from sios.core.local_ai_advisor import undo_model_profile

    undo_id = data.get("undo_id")
    res = undo_model_profile(
        undo_id=str(undo_id) if undo_id else None,
        sios_home=base_dir,
    )
    return (200 if res.get("ok") else 400), res
