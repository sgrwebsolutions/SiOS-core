"""Allowlisted privilege helper client for /usr/local/libexec/sios-priv-helper."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

PRIV_HELPER_PATH = Path("/usr/local/libexec/sios-priv-helper")
ALLOWED_OPS = frozenset(
    {
        "apt-update",
        "apt-install",
        "apt-remove",
        "useradd-family",
        "set-sios-password",
        "timedatectl-set",
        "nmcli-status",
        "install-disk",
    }
)


def has_priv_helper() -> bool:
    return PRIV_HELPER_PATH.is_file() and os.access(PRIV_HELPER_PATH, os.X_OK)


def run_priv_helper(
    op: str,
    *args: str,
    input_text: str | None = None,
    timeout: int = 180,
) -> subprocess.CompletedProcess[str]:
    if op not in ALLOWED_OPS:
        raise ValueError(f"Unallowlisted privileged operation: {op}")
    cmd = ["sudo", "-n", str(PRIV_HELPER_PATH), op, *args]
    return subprocess.run(
        cmd,
        input=input_text,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
