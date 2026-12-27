"""Authenticated Local API helpers for Unified Natural-Language Orchestrator (ADR 0121)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from sios.core.human_orchestrator import list_capabilities, run_orchestrated_request


def get_orchestrate_capabilities_api() -> tuple[int, dict[str, Any]]:
    """GET /api/orchestrate/capabilities — list orchestratable SiOS capabilities."""
    return 200, list_capabilities()


def post_orchestrate_api(
    base_dir: Path | str,
    body: dict[str, Any] | None,
    *,
    home_dir: Path | str | None = None,
) -> tuple[int, dict[str, Any]]:
    """POST /api/orchestrate — plan & safely execute read-only steps of a compound request."""
    data = body if isinstance(body, dict) else {}
    text = str(data.get("text") or "").strip()
    if not text:
        return 400, {
            "ok": False,
            "error": "empty_request",
            "message": "Provide a non-empty 'text' request to orchestrate.",
        }
    execute_readonly = bool(data.get("execute_readonly", True))
    res = run_orchestrated_request(
        text,
        execute_readonly=execute_readonly,
        sios_home=base_dir,
        home_dir=home_dir,
    )
    return (200 if res.get("ok") else 400), res
