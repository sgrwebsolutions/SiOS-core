"""Protected-core guard for the SiOS self-improvement loop.

Guarantees that NO self-improvement candidate can ever touch:
- Boot / kernel / GRUB / initramfs / systemd / system binaries
- Chat / CLI / UI / Voice / Recovery / Self-improvement modules
- Rollback snapshots or privacy ledgers
- Any path outside the explicit improvement allowlist (project lab/skills or
  safe runtime directories under $SIOS_HOME: tuning.json, recipes/learned/).
"""

from __future__ import annotations

from pathlib import Path
from typing import Iterable

from sios.paths import project_root, sios_home
from sios.protected import (
    CORE_RELATIVE_PREFIXES,
    SYSTEM_PROTECTED_PREFIXES,
    is_core_path,
    is_improve_allowed,
    is_snapshot_path,
    is_system_protected,
)

# Runtime files under $SIOS_HOME that the self-improvement loop may safely write.
RUNTIME_ALLOWLIST_REL = (
    "tuning.json",
    "recipes/learned/",
)

# Config keys that tuning/config_tweak candidates are allowed to adjust.
SAFE_TUNING_KEYS = frozenset({
    "goal_retry_backoff_ms",
    "goal_step_timeout_s",
    "opener_timeout_s",
    "opener_preferred_strategy",
    "comfort_poll_interval_s",
    "cache_ttl_s",
    "batch_size",
    "parallel_probes",
})


def is_runtime_improve_allowed(path: Path | str, home: Path | None = None) -> bool:
    """Return True iff *path* is inside $SIOS_HOME's safe runtime allowlist."""
    base = (home or sios_home()).resolve()
    target = Path(path).expanduser().resolve()
    if is_system_protected(target) or is_snapshot_path(target):
        return False
    try:
        rel = str(target.relative_to(base)).replace("\\", "/")
    except ValueError:
        return False
    if ".." in Path(rel).parts:
        return False
    for allowed in RUNTIME_ALLOWLIST_REL:
        if allowed.endswith("/"):
            if rel.startswith(allowed) and rel != allowed.rstrip("/"):
                return True
        elif rel == allowed:
            return True
    return False


def check_target_path(
    target: Path | str,
    *,
    root: Path | None = None,
    home: Path | None = None,
) -> tuple[bool, str]:
    """Validate a single target path for self-improvement.

    Returns (allowed, reason). Rejects all boot, chat, voice, UI, recovery,
    installer, snapshot, and non-allowlisted paths.
    """
    raw_str = str(target)
    if ".." in Path(raw_str).parts:
        return False, f"unsafe path traversal in {raw_str}"

    root_p = (root or project_root()).resolve()
    home_p = (home or sios_home()).resolve()
    p = Path(target).expanduser()
    resolved = p.resolve() if p.is_absolute() else (root_p / p).resolve()

    if is_system_protected(resolved):
        return False, f"{raw_str} is a protected boot/system path"
    if is_snapshot_path(resolved):
        return False, f"{raw_str} is inside the rollback snapshot store"
    if is_core_path(resolved, root=root_p):
        return False, f"{raw_str} is part of the protected SiOS core (boot/chat/voice/UI/recovery)"

    if is_improve_allowed(resolved, root=root_p):
        return True, ""
    if is_runtime_improve_allowed(resolved, home=home_p):
        return True, ""
    return False, f"{raw_str} is outside the self-improvement allowlist"


def check_all_targets(
    targets: Iterable[Path | str],
    *,
    root: Path | None = None,
    home: Path | None = None,
) -> tuple[bool, str]:
    items = list(targets)
    if not items:
        return False, "candidate has no target paths"
    for t in items:
        ok, reason = check_target_path(t, root=root, home=home)
        if not ok:
            return False, reason
    return True, ""


def check_tuning_keys(patch: dict[str, object]) -> tuple[bool, str]:
    if not isinstance(patch, dict) or not patch:
        return False, "tuning patch must be a non-empty dict"
    for k in patch:
        if k not in SAFE_TUNING_KEYS:
            return False, f"tuning key {k!r} is not in SAFE_TUNING_KEYS"
    return True, ""


__all__ = [
    "CORE_RELATIVE_PREFIXES",
    "RUNTIME_ALLOWLIST_REL",
    "SAFE_TUNING_KEYS",
    "SYSTEM_PROTECTED_PREFIXES",
    "check_all_targets",
    "check_target_path",
    "check_tuning_keys",
    "is_runtime_improve_allowed",
]
