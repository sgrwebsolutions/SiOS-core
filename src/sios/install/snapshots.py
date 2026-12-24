"""Btrfs subvolume snapshots (@, @home, @snapshots) for instant SiOS rollback."""

from __future__ import annotations

import json
import subprocess
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


@dataclass
class Snapshot:
    name: str
    path: str
    created_at: str
    label: str
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _run(cmd: list[str]) -> tuple[int, str, str]:
    proc = subprocess.run(cmd, check=False, capture_output=True, text=True)
    return proc.returncode, proc.stdout, proc.stderr


def _index_path(btrfs_top: Path) -> Path:
    return btrfs_top / "@snapshots" / "index.json"


def _load_index(btrfs_top: Path) -> list[dict[str, Any]]:
    idx = _index_path(btrfs_top)
    if not idx.is_file():
        return []
    try:
        return json.loads(idx.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return []


def _save_index(btrfs_top: Path, entries: list[dict[str, Any]]) -> None:
    idx = _index_path(btrfs_top)
    idx.parent.mkdir(parents=True, exist_ok=True)
    idx.write_text(json.dumps(entries, indent=2) + "\n", encoding="utf-8")


def _log_journal(action: str, summary: str, details: dict[str, Any]) -> None:
    try:
        from sios.journal import record

        record(action=action, summary=summary, undo=None, details=details)
    except Exception:
        pass


def create_snapshot(
    btrfs_top: Path,
    label: str = "manual",
    *,
    reason: str = "",
    readonly: bool = True,
) -> Snapshot:
    """Create a Btrfs snapshot of '@' under '@snapshots/<timestamp>-<label>'."""
    safe_label = "".join(c if c.isalnum() or c in "-_" else "-" for c in label).strip("-") or "snap"
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    name = f"{ts}-{safe_label}"
    src = btrfs_top / "@"
    dest = btrfs_top / "@snapshots" / name
    dest.parent.mkdir(parents=True, exist_ok=True)

    cmd = ["btrfs", "subvolume", "snapshot"]
    if readonly:
        cmd.append("-r")
    cmd.extend([str(src), str(dest)])
    rc, out, err = _run(cmd)
    if rc != 0:
        raise RuntimeError(f"btrfs snapshot failed: {(err or out).strip()}")

    snap = Snapshot(
        name=name,
        path=str(dest),
        created_at=ts,
        label=safe_label,
        reason=reason,
    )
    entries = _load_index(btrfs_top)
    entries.append(snap.to_dict())
    _save_index(btrfs_top, entries)
    _log_journal("btrfs_snapshot", f"Created system snapshot {name}", snap.to_dict())
    return snap


def list_snapshots(btrfs_top: Path) -> list[Snapshot]:
    """List recorded snapshots under @snapshots."""
    snap_dir = btrfs_top / "@snapshots"
    if not snap_dir.is_dir():
        return []
    indexed = {e["name"]: e for e in _load_index(btrfs_top) if isinstance(e, dict) and e.get("name")}
    out: list[Snapshot] = []
    for child in sorted(snap_dir.iterdir()):
        if not child.is_dir() or child.name.startswith("."):
            continue
        meta = indexed.get(child.name, {})
        out.append(
            Snapshot(
                name=child.name,
                path=str(child),
                created_at=str(meta.get("created_at") or ""),
                label=str(meta.get("label") or child.name),
                reason=str(meta.get("reason") or ""),
            )
        )
    return out


def rollback_snapshot(btrfs_top: Path, snapshot_name: str) -> dict[str, Any]:
    """Roll back '@' to the named snapshot safely, keeping a pre-rollback backup of '@'."""
    target = btrfs_top / "@snapshots" / snapshot_name
    if not target.is_dir():
        raise FileNotFoundError(f"Snapshot not found: {snapshot_name}")

    current = btrfs_top / "@"
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup_name = f"{ts}-pre-rollback"
    backup_path = btrfs_top / "@snapshots" / backup_name

    if current.exists():
        current.rename(backup_path)

    rc, out, err = _run(["btrfs", "subvolume", "snapshot", str(target), str(current)])
    if rc != 0:
        if backup_path.exists() and not current.exists():
            backup_path.rename(current)
        raise RuntimeError(f"btrfs rollback failed (restored previous @): {(err or out).strip()}")

    entries = _load_index(btrfs_top)
    entries.append(
        Snapshot(
            name=backup_name,
            path=str(backup_path),
            created_at=ts,
            label="pre-rollback",
            reason=f"Backup before rolling back to {snapshot_name}",
        ).to_dict()
    )
    _save_index(btrfs_top, entries)
    result = {
        "rolled_back_to": snapshot_name,
        "previous_saved_as": backup_name,
        "root_subvolume": str(current),
    }
    _log_journal("btrfs_rollback", f"Rolled back system to snapshot {snapshot_name}", result)
    return result
