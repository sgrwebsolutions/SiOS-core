"""Filesystem locations for the SiOS project and runtime state."""

from __future__ import annotations

import os
from pathlib import Path


def project_root() -> Path:
    """Return the SiOS source tree root.

    Honors SIOS_ROOT when set (used by the sandbox). Otherwise walks up
    from this file looking for pyproject.toml.
    """
    env = os.environ.get("SIOS_ROOT")
    if env:
        return Path(env).resolve()

    here = Path(__file__).resolve()
    for candidate in (here.parent, *here.parents):
        if (candidate / "pyproject.toml").is_file() and (candidate / "src" / "sios").is_dir():
            return candidate
    # Installed layout: fall back to the package directory's parent tree.
    return here.parents[2]


def package_root() -> Path:
    return Path(__file__).resolve().parent


def sios_home() -> Path:
    """Runtime state directory. Override with SIOS_HOME."""
    env = os.environ.get("SIOS_HOME")
    if env:
        return Path(env).expanduser().resolve()
    return (Path.home() / ".sios").resolve()


def ensure_home() -> Path:
    home = sios_home()
    home.mkdir(parents=True, exist_ok=True)
    (home / "snapshots").mkdir(exist_ok=True)
    (home / "logs").mkdir(exist_ok=True)
    (home / "sandbox").mkdir(exist_ok=True)
    return home
