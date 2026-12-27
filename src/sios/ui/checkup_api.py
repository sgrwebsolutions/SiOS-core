"""Authenticated Local API helper for Unified Plain-English OS Checkup (ADR 0114)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from sios.core.os_checkup import run_os_checkup


def get_os_checkup_api(
    base_dir: Path,
    *,
    home_dir: Path | None = None,
    repo_root: Path | None = None,
) -> tuple[int, dict[str, Any]]:
    """Run the read-only 4-pillar OS checkup for the local Breath shell."""
    res = run_os_checkup(base_dir=base_dir, home_dir=home_dir, repo_root=repo_root)
    return 200, res
