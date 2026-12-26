from __future__ import annotations

import atexit
import os
import shutil
import tempfile
from pathlib import Path

from sios.paths import project_root

# Temp roots created by this process, removed automatically at interpreter exit so
# repeated test runs never exhaust /tmp inodes (ADR 0098).
_TEMP_ROOTS: list[Path] = []
_CLEANUP_REGISTERED = False


def _cleanup_temp_roots() -> None:
    while _TEMP_ROOTS:
        shutil.rmtree(_TEMP_ROOTS.pop(), ignore_errors=True)


def _track_temp_root(root: Path) -> None:
    global _CLEANUP_REGISTERED
    _TEMP_ROOTS.append(Path(root))
    if not _CLEANUP_REGISTERED:
        atexit.register(_cleanup_temp_roots)
        _CLEANUP_REGISTERED = True


def isolate_home() -> Path:
    home = Path(tempfile.mkdtemp(prefix="sios-home-"))
    _track_temp_root(home)
    os.environ["SIOS_HOME"] = str(home)
    return home


def copy_project() -> Path:
    src = project_root()
    root = Path(tempfile.mkdtemp(prefix="sios-proj-"))
    _track_temp_root(root)
    dest = root / "tree"
    shutil.copytree(
        src,
        dest,
        ignore=shutil.ignore_patterns(
            ".git",
            ".sios",
            ".sios-demo",
            "__pycache__",
            "*.pyc",
            ".venv",
            "*.egg-info",
        ),
    )
    os.environ["SIOS_ROOT"] = str(dest)
    return dest
