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


_SESSION_TOKENS: dict[tuple[str, int], str] = {}


def fetch_session_token(host: str, port: int) -> str:
    """Fetch and cache the BreathShellServer session token from GET / for test helpers."""
    import http.client
    import re

    key = (host, int(port))
    cached = _SESSION_TOKENS.get(key)
    if cached:
        return cached
    conn = http.client.HTTPConnection(host, port, timeout=15)
    try:
        conn.request("GET", "/", headers={"Host": f"{host}:{port}"})
        resp = conn.getresponse()
        body = resp.read().decode("utf-8", errors="replace")
    finally:
        conn.close()
    m = re.search(r'<meta\s+name="sios-token"\s+content="([^"]+)"', body)
    tok = m.group(1) if m else ""
    if tok:
        _SESSION_TOKENS[key] = tok
    return tok
