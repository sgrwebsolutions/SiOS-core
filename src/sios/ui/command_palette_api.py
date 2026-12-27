"""Authenticated HTTP API helpers for the Unified Command Palette (ADR 0126)."""

from __future__ import annotations

from pathlib import Path
from typing import Any


def get_palette_search_api(
    base_dir: Path | str | None,
    *,
    query: str = "",
    limit: int = 12,
) -> tuple[int, dict[str, Any]]:
    from sios.core.command_palette import search_palette

    return 200, search_palette(query=query, limit=limit, sios_home=base_dir)


def post_palette_pick_api(
    base_dir: Path | str | None,
    body: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    from sios.core.command_palette import record_palette_pick

    item_id = str(body.get("item_id") or body.get("id") or "").strip()
    title = str(body.get("title") or "")
    prompt = str(body.get("prompt") or "")
    res = record_palette_pick(
        item_id=item_id,
        title=title,
        prompt=prompt,
        sios_home=base_dir,
    )
    return (200 if res.get("ok") else 400), res
