"""Read-only partition detection and mounting for Old-OS File Import (ADR 0027)."""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any


@dataclass
class OldOSPartition:
    device: str
    fstype: str  # ntfs | ext4 | apfs
    os_label: str  # e.g. "Windows", "macOS", "Ubuntu"
    size_bytes: int = 0
    mountpoint: str = ""
    supported_readonly: bool = True
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def detect_old_os_partitions(lsblk_json: str | None = None) -> list[OldOSPartition]:
    """Identify candidate NTFS, ext4, or APFS partitions from lsblk JSON."""
    if lsblk_json is None:
        if not shutil.which("lsblk"):
            return []
        p = subprocess.run(
            ["lsblk", "-J", "-b", "-o", "NAME,PATH,FSTYPE,LABEL,SIZE,MOUNTPOINT"],
            check=False,
            capture_output=True,
            text=True,
            timeout=10.0,
        )
        if p.returncode != 0:
            return []
        lsblk_json = p.stdout

    try:
        data = json.loads(lsblk_json)
    except json.JSONDecodeError:
        return []

    found: list[OldOSPartition] = []

    def walk(node: dict[str, Any]) -> None:
        fstype = str(node.get("fstype") or "").lower()
        mp = str(node.get("mountpoint") or "")
        path = str(node.get("path") or f"/dev/{node.get('name', '')}")
        label = str(node.get("label") or "")
        size = int(node.get("size") or 0)
        # Skip current SiOS root/home/boot mounts
        if mp not in ("/", "/home", "/boot", "/boot/efi"):
            if fstype in ("ntfs", "ntfs3"):
                found.append(OldOSPartition(path, "ntfs", label or "Windows", size, mp, True, "Read-only NTFS mount"))
            elif fstype == "ext4":
                found.append(OldOSPartition(path, "ext4", label or "Linux", size, mp, True, "Read-only ext4 mount"))
            elif fstype == "apfs":
                has_apfs = bool(shutil.which("apfs-fuse"))
                found.append(
                    OldOSPartition(
                        path,
                        "apfs",
                        label or "macOS",
                        size,
                        mp,
                        has_apfs,
                        "Read-only via apfs-fuse" if has_apfs else "APFS read-only mount requires apfs-fuse (not installed).",
                    )
                )
        for child in node.get("children") or []:
            walk(child)

    for dev in data.get("blockdevices") or []:
        walk(dev)
    return found


def mount_readonly(part: OldOSPartition) -> tuple[bool, Path | None, str]:
    """Mount an old OS partition strictly read-only (-o ro). Never writes to the source."""
    if part.mountpoint and Path(part.mountpoint).is_dir():
        return True, Path(part.mountpoint), f"Using existing mount at {part.mountpoint}"
    if not part.supported_readonly:
        return False, None, part.note or f"Filesystem {part.fstype} cannot be mounted read-only here."
    mnt = Path(tempfile.mkdtemp(prefix="sios-old-os-ro-"))
    if part.fstype == "apfs":
        cmd = ["apfs-fuse", "-o", "ro", part.device, str(mnt)]
    elif part.fstype == "ntfs":
        cmd = ["mount", "-o", "ro,noload" if shutil.which("mount") else "ro", part.device, str(mnt)]
    else:
        cmd = ["mount", "-o", "ro", part.device, str(mnt)]
    p = subprocess.run(cmd, check=False, capture_output=True, text=True, timeout=20.0)
    if p.returncode != 0:
        mnt.rmdir()
        return False, None, f"Could not mount {part.device} read-only: {(p.stderr or p.stdout).strip()[:200]}"
    return True, mnt, f"Mounted {part.device} read-only at {mnt}"


def unmount_readonly(mnt: Path) -> None:
    subprocess.run(["umount", str(mnt)], check=False, capture_output=True, timeout=15.0)
    try:
        mnt.rmdir()
    except OSError:
        pass


def find_user_homes(os_root: Path) -> list[Path]:
    """Find user home directories under a mounted Windows (Users/), macOS (Users/), or Linux (home/) root."""
    skip = {"public", "default", "default user", "all users", "shared", "guest"}
    homes: list[Path] = []
    for base_name in ("Users", "home"):
        base = os_root / base_name
        if base.is_dir():
            for child in sorted(base.iterdir()):
                if child.is_dir() and child.name.lower() not in skip and not child.name.startswith("."):
                    homes.append(child)
    return homes
