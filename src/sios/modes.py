"""User-controlled self-improvement modes: local vs connected."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

from sios.config import load_config, update_config
from sios.paths import project_root

VALID_MODES = ("local", "connected")


def current_mode() -> str:
    mode = str(load_config().get("mode") or "local")
    return mode if mode in VALID_MODES else "local"


def set_mode(mode: str) -> str:
    mode = mode.strip().lower()
    if mode not in VALID_MODES:
        raise ValueError("Mode must be 'local' or 'connected'.")
    update_config(mode=mode)
    if mode == "local":
        return (
            "Local mode is on. I will improve myself only when a task needs it "
            "or when you ask. I will not pull automatic updates."
        )
    remote = load_config().get("mother_remote") or "(not set yet)"
    return (
        "Connected mode is on. I can look for improvements from the mother "
        f"repository ({remote}). I will contribute back only if you allow it."
    )


def set_mother_remote(url: str) -> str:
    url = url.strip()
    update_config(mother_remote=url)
    if not url:
        return "Mother repository remote cleared."
    return f"Mother repository remote set to {url}."


def set_contribute(allowed: bool) -> str:
    update_config(allow_contribute=bool(allowed))
    if allowed:
        return "You allowed SiOS to contribute improvements back to the mother repository."
    return "SiOS will not contribute improvements back."


def _git(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        check=False,
        capture_output=True,
        text=True,
    )


def pull_improvements(root: Path | None = None) -> dict[str, Any]:
    """Look for upstream improvements. Never auto-applies them."""
    cfg = load_config()
    root = root or project_root()
    if cfg.get("mode") != "connected":
        return {
            "ok": False,
            "applied": False,
            "message": "Local mode is on, so I will not pull external updates.",
        }
    remote = (cfg.get("mother_remote") or "").strip()
    if not remote:
        return {
            "ok": False,
            "applied": False,
            "message": (
                "Connected mode is on, but no mother repository is configured. "
                "Set mother_remote to the Git URL you want to use."
            ),
        }
    if not (root / ".git").exists():
        return {
            "ok": False,
            "applied": False,
            "message": "This copy of SiOS is not a git checkout, so I cannot fetch updates.",
        }

    fetch = _git(["fetch", remote, cfg.get("mother_branch") or "main"], root)
    if fetch.returncode != 0:
        err = (fetch.stderr or fetch.stdout or "git fetch failed").strip()
        return {"ok": False, "applied": False, "message": f"Could not fetch updates: {err}"}

    return {
        "ok": True,
        "applied": False,
        "message": (
            "Fetched updates from the mother repository. "
            "Nothing was applied automatically. Ask me to review and test a change first."
        ),
        "remote": remote,
    }


def contribute_improvements(root: Path | None = None) -> dict[str, Any]:
    cfg = load_config()
    root = root or project_root()
    if not cfg.get("allow_contribute"):
        return {
            "ok": False,
            "message": "Contributing is off. Turn it on only if you want to share improvements.",
        }
    if cfg.get("mode") != "connected":
        return {
            "ok": False,
            "message": "Switch to connected mode before contributing.",
        }
    remote = (cfg.get("mother_remote") or "").strip()
    if not remote:
        return {"ok": False, "message": "No mother repository is configured."}
    if not (root / ".git").exists():
        return {"ok": False, "message": "This copy of SiOS is not a git checkout."}
    return {
        "ok": True,
        "message": (
            "Contribute is allowed, but this skeleton never pushes on its own. "
            "A later version will open a reviewable change after you confirm."
        ),
        "remote": remote,
    }


def mode_status() -> str:
    cfg = load_config()
    contribute = "allowed" if cfg.get("allow_contribute") else "off"
    remote = cfg.get("mother_remote") or "not set"
    return (
        f"Mode: {cfg.get('mode', 'local')}\n"
        f"Mother repository: {remote}\n"
        f"Contribute back: {contribute}"
    )
