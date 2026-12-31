"""Paths the agent and the improvement loop must not break."""

from __future__ import annotations

import os

from pathlib import Path

from sios.paths import package_root, project_root, sios_home

# System locations that keep a machine bootable and accounts intact.
SYSTEM_PROTECTED_PREFIXES = (
    "/boot",
    "/efi",
    "/etc/fstab",
    "/etc/default/grub",
    "/etc/grub.d",
    "/etc/initramfs-tools",
    "/etc/systemd/system",
    "/etc/passwd",
    "/etc/shadow",
    "/etc/group",
    "/etc/sudoers",
    "/usr",
    "/bin",
    "/sbin",
    "/lib",
    "/lib64",
    "/proc",
    "/sys",
    "/dev",
)

# Relative to the project root. Improvement patches may not touch these
# (recovery core, chat path, voice path, UI shell, and the improvement loop itself).
CORE_RELATIVE_PREFIXES = (
    "src/sios/core/",
    "src/sios/protected.py",
    "src/sios/paths.py",
    "src/sios/cli.py",
    "src/sios/__main__.py",
    "src/sios/agent.py",
    "src/sios/improve.py",
    "src/sios/self_improve/",
    "src/sios/voice/",
    "src/sios/ui/",
    "src/sios/install/",
)

# Improvement is allowed only under these prefixes (relative to project root).
IMPROVE_ALLOWLIST = (
    "src/sios/lab/",
    "src/sios/skills/",
)


_ROOT_CACHE: dict[tuple[str, str], Path] = {}


def _resolved_project_root() -> Path:
    """project_root().resolve(), cached per SIOS_ROOT and package location (ADR 0200)."""
    key = (os.environ.get("SIOS_ROOT", ""), str(package_root()))
    cached = _ROOT_CACHE.get(key)
    if cached is None:
        cached = project_root().resolve()
        _ROOT_CACHE[key] = cached
    return cached


def _norm(path: Path | str) -> Path:
    return Path(path).expanduser().resolve()


def is_system_protected(path: Path | str) -> bool:
    resolved = str(_norm(path))
    for prefix in SYSTEM_PROTECTED_PREFIXES:
        if resolved == prefix or resolved.startswith(prefix.rstrip("/") + "/"):
            return True
    return False


def is_core_path(path: Path | str, root: Path | None = None) -> bool:
    root = root.resolve() if root is not None else _resolved_project_root()
    try:
        relative = str(_norm(path).relative_to(root)).replace("\\", "/")
    except ValueError:
        relative = str(_norm(path)).replace("\\", "/")
    if relative in {p.rstrip("/") for p in CORE_RELATIVE_PREFIXES}:
        return True
    for prefix in CORE_RELATIVE_PREFIXES:
        if relative == prefix.rstrip("/") or relative.startswith(prefix):
            return True
    # The live package core directory is always protected.
    core_dir = package_root() / "core"
    try:
        _norm(path).relative_to(core_dir)
        return True
    except ValueError:
        return False


def is_improve_allowed(path: Path | str, root: Path | None = None) -> bool:
    root = (root or project_root()).resolve()
    try:
        relative = str(_norm(path).relative_to(root)).replace("\\", "/")
    except ValueError:
        return False
    if is_core_path(path, root=root):
        return False
    return any(relative == p.rstrip("/") or relative.startswith(p) for p in IMPROVE_ALLOWLIST)


def is_snapshot_path(path: Path | str) -> bool:
    try:
        _norm(path).relative_to(sios_home() / "snapshots")
        return True
    except ValueError:
        return False


def agent_may_write(path: Path | str) -> tuple[bool, str]:
    """Return (allowed, reason) for an agent write."""
    target = _norm(path)
    if is_system_protected(target):
        return False, f"{target} is a protected system path"
    if is_core_path(target):
        return False, f"{target} is part of the SiOS recovery core"
    if is_snapshot_path(target):
        return False, f"{target} is a rollback snapshot"
    return True, ""
