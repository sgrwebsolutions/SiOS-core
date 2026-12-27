"""Authenticated Local API helpers for Safe Share & Offline Text Helper (ADR 0113)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from sios.core.safe_share import (
    apply_bundle,
    create_clean_copy,
    inspect_share_privacy,
    request_bundle,
    undo_last_share,
)
from sios.core.text_helper import transform_text


def post_share_inspect_api(
    base_dir: Path,
    data: dict[str, Any],
    *,
    home_dir: Path | None = None,
) -> tuple[int, dict[str, Any]]:
    raw_path = str(data.get("path") or "").strip()
    if not raw_path:
        return 400, {"ok": False, "refused": True, "error": "Provide a file path inside your allowed user folders."}
    res = inspect_share_privacy(raw_path, base_dir=base_dir, home_dir=home_dir)
    return (200 if res.get("ok") else 400), res


def post_share_clean_copy_api(
    base_dir: Path,
    data: dict[str, Any],
    *,
    home_dir: Path | None = None,
) -> tuple[int, dict[str, Any]]:
    token = str(data.get("confirm_token") or "").strip()
    if not token:
        return 400, {"ok": False, "refused": True, "error": "Inspect the photo first to get a single-use confirm_token."}
    res = create_clean_copy(token, base_dir=base_dir, home_dir=home_dir)
    return (200 if res.get("ok") else 400), res


def post_share_bundle_api(
    base_dir: Path,
    data: dict[str, Any],
    *,
    home_dir: Path | None = None,
) -> tuple[int, dict[str, Any]]:
    token = str(data.get("confirm_token") or "").strip()
    if token:
        res = apply_bundle(token, base_dir=base_dir, home_dir=home_dir)
        return (200 if res.get("ok") else 400), res

    raw_paths = data.get("paths")
    if isinstance(raw_paths, str):
        paths = [p.strip() for p in raw_paths.replace("\n", ",").split(",") if p.strip()]
    elif isinstance(raw_paths, list):
        paths = [str(p).strip() for p in raw_paths if str(p).strip()]
    else:
        paths = []
    bundle_name = data.get("bundle_name")
    res = request_bundle(
        paths,
        bundle_name=str(bundle_name) if bundle_name is not None else None,
        base_dir=base_dir,
        home_dir=home_dir,
    )
    return (200 if res.get("ok") else 400), res


def post_share_undo_api(
    base_dir: Path,
    data: dict[str, Any],
    *,
    home_dir: Path | None = None,
) -> tuple[int, dict[str, Any]]:
    batch_id = str(data.get("batch_id") or "").strip() or None
    res = undo_last_share(batch_id=batch_id, base_dir=base_dir, home_dir=home_dir)
    return (200 if res.get("ok") else 400), res


def post_text_transform_api(data: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    mode = str(data.get("mode") or "").strip()
    text = data.get("text")
    if not isinstance(text, str):
        return 400, {"ok": False, "error": "Provide a text string to transform."}
    res = transform_text(mode, text)
    return (200 if res.get("ok") else 400), res
