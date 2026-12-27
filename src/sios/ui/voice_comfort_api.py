"""Authenticated HTTP API helpers for Voice, Comfort & Accessibility Studio (ADR 0132)."""

from __future__ import annotations

from pathlib import Path
from typing import Any


def get_comfort_profile_api(base_dir: Path) -> tuple[int, dict[str, Any]]:
    from sios.core.voice_comfort import get_voice_comfort_profile

    return 200, get_voice_comfort_profile(sios_home=base_dir)


def get_comfort_brief_api(base_dir: Path) -> tuple[int, dict[str, Any]]:
    from sios.core.voice_comfort import build_spoken_brief

    return 200, build_spoken_brief(sios_home=base_dir)


def post_comfort_preview_api(
    base_dir: Path,
    data: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    from sios.core.voice_comfort import preview_comfort_update

    preset = data.get("preset")
    changes = data.get("changes")
    res = preview_comfort_update(
        changes=changes if changes is not None else None,
        preset=str(preset) if preset is not None else None,
        sios_home=base_dir,
    )
    return (200 if res.get("ok") else 400), res


def post_comfort_apply_api(
    base_dir: Path,
    data: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    from sios.core.voice_comfort import apply_comfort_update

    preset = data.get("preset")
    changes = data.get("changes")
    token = data.get("confirm_token")
    res = apply_comfort_update(
        changes=changes if changes is not None else None,
        preset=str(preset) if preset is not None else None,
        confirm_token=str(token) if token is not None else "",
        sios_home=base_dir,
    )
    return (200 if res.get("ok") else 400), res


def post_comfort_undo_api(
    base_dir: Path,
    data: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    from sios.core.voice_comfort import undo_comfort_update

    undo_id = data.get("undo_id")
    res = undo_comfort_update(
        undo_id=str(undo_id) if undo_id else None,
        sios_home=base_dir,
    )
    return (200 if res.get("ok") else 400), res
