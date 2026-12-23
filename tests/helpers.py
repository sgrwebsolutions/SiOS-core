from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path

from sios.paths import project_root


def isolate_home() -> Path:
    home = Path(tempfile.mkdtemp(prefix="sios-home-"))
    os.environ["SIOS_HOME"] = str(home)
    return home


def copy_project() -> Path:
    src = project_root()
    dest = Path(tempfile.mkdtemp(prefix="sios-proj-")) / "tree"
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
