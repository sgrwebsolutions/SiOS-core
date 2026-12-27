"""Authenticated Local API helpers for Connected Device Helper & Human Phrasebook (ADR 0112)."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

from sios.core.device_helper import (
    answer_device_question,
    get_connected_devices_summary,
)
from sios.core.phrasebook import (
    get_phrasebook,
    search_phrases,
)


def _normalize_query(query: str | dict[str, list[str]] | None) -> dict[str, list[str]]:
    if query is None:
        return {}
    if isinstance(query, str):
        return parse_qs(query, keep_blank_values=False)
    return query


def get_devices_summary_api(
    query: str | dict[str, list[str]] | None = None,
) -> tuple[int, dict[str, Any]]:
    q = _normalize_query(query)
    question = (q.get("q") or [""])[0].strip()
    if question:
        return 200, answer_device_question(question)
    return 200, get_connected_devices_summary()


def get_phrasebook_api(
    base_dir: Path,
    query: str | dict[str, list[str]] | None = None,
) -> tuple[int, dict[str, Any]]:
    q = _normalize_query(query)
    search_q = (q.get("q") or [""])[0].strip()
    mode = (q.get("mode") or [""])[0].strip() or None
    limit_raw = (q.get("limit") or ["12"])[0].strip()
    try:
        limit = max(1, min(int(limit_raw), 50))
    except ValueError:
        limit = 12

    if search_q:
        res = search_phrases(search_q, limit=limit, mode=mode, base_dir=base_dir)
        return 200, res
    res = get_phrasebook(mode=mode, base_dir=base_dir)
    return 200, res
