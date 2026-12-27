"""Authenticated Local API handlers for Power/Startup Advisor & PDF Toolkit (ADR 0120)."""

from __future__ import annotations

from pathlib import Path
from typing import Any


def get_power_startup_api(base_dir: Path) -> tuple[int, dict[str, Any]]:
    from sios.core.power_startup import get_power_startup_report

    _ = base_dir
    res = get_power_startup_report()
    return (200 if res.get("ok") else 500), res


def post_pdf_inspect_api(base_dir: Path, data: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    from sios.core.pdf_toolkit import inspect_pdf

    pdf_path = str(data.get("pdf_path") or data.get("path") or "").strip()
    res = inspect_pdf(pdf_path, sios_home=base_dir)
    return (200 if res.get("ok") else 400), res


def post_pdf_merge_preview_api(base_dir: Path, data: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    from sios.core.pdf_toolkit import preview_merge_pdfs

    raw_sources = data.get("source_paths") or data.get("paths") or []
    if isinstance(raw_sources, str):
        sources = [s.strip() for s in raw_sources.splitlines() if s.strip()]
    elif isinstance(raw_sources, list):
        sources = [str(s).strip() for s in raw_sources if str(s).strip()]
    else:
        sources = []
    output_name = str(data.get("output_name") or "").strip() or None
    output_dir = str(data.get("output_dir") or "").strip() or None
    res = preview_merge_pdfs(
        sources,
        output_name=output_name,
        output_dir=output_dir,
        sios_home=base_dir,
    )
    return (200 if res.get("ok") else 400), res


def post_pdf_merge_run_api(base_dir: Path, data: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    from sios.core.pdf_toolkit import execute_merge_pdfs

    confirm_token = str(data.get("confirm_token") or "").strip()
    res = execute_merge_pdfs(confirm_token, sios_home=base_dir)
    return (200 if res.get("ok") else 400), res


def post_pdf_split_preview_api(base_dir: Path, data: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    from sios.core.pdf_toolkit import preview_split_pdf

    source_path = str(data.get("source_path") or data.get("path") or "").strip()
    page_range = str(data.get("page_range") or data.get("pages") or "").strip()
    output_name = str(data.get("output_name") or "").strip() or None
    output_dir = str(data.get("output_dir") or "").strip() or None
    res = preview_split_pdf(
        source_path,
        page_range,
        output_name=output_name,
        output_dir=output_dir,
        sios_home=base_dir,
    )
    return (200 if res.get("ok") else 400), res


def post_pdf_split_run_api(base_dir: Path, data: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    from sios.core.pdf_toolkit import execute_split_pdf

    confirm_token = str(data.get("confirm_token") or "").strip()
    res = execute_split_pdf(confirm_token, sios_home=base_dir)
    return (200 if res.get("ok") else 400), res


def post_pdf_undo_api(base_dir: Path, data: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    from sios.core.pdf_toolkit import undo_pdf_action

    undo_id = str(data.get("undo_id") or "").strip() or None
    res = undo_pdf_action(undo_id=undo_id, sios_home=base_dir)
    return (200 if res.get("ok") else 400), res
