"""Pre-install safety checks: SMART health, power, BitLocker, NTFS Fast Startup/hibernation, OS detection."""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

BITLOCKER_SIGNATURE = b"-FVE-FS-"


@dataclass
class CheckItem:
    name: str
    status: str  # "ok" | "warn" | "block" | "unavailable"
    message: str
    fix: str | None = None
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class PrecheckReport:
    items: list[CheckItem] = field(default_factory=list)

    @property
    def blocked(self) -> bool:
        return any(i.status == "block" for i in self.items)

    @property
    def blockers(self) -> list[CheckItem]:
        return [i for i in self.items if i.status == "block"]

    @property
    def warnings(self) -> list[CheckItem]:
        return [i for i in self.items if i.status == "warn"]

    def to_dict(self) -> dict[str, Any]:
        return {
            "blocked": self.blocked,
            "items": [i.to_dict() for i in self.items],
        }


def _run(cmd: list[str], timeout: int = 15) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(cmd, check=False, capture_output=True, text=True, timeout=timeout)
        return proc.returncode, proc.stdout, proc.stderr
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 127, "", str(exc)


def check_disk_health(disk_path: str) -> CheckItem:
    """Check SMART disk health if smartctl is available and supported."""
    rc, out, err = _run(["smartctl", "-H", disk_path])
    combined = (out + "\n" + err).strip()
    if rc == 127:
        return CheckItem(
            name="disk_health",
            status="unavailable",
            message="SMART health check tool (smartctl) not installed.",
        )
    if re.search(r"PASSED|OK", out, re.I):
        return CheckItem(
            name="disk_health",
            status="ok",
            message=f"Disk {disk_path} passed SMART health check.",
        )
    if re.search(r"FAILED", out, re.I):
        return CheckItem(
            name="disk_health",
            status="block",
            message=f"Disk {disk_path} reported SMART health FAILURE. Refusing to resize or install.",
            fix="Back up your files immediately and replace this drive before installing SiOS.",
        )
    return CheckItem(
        name="disk_health",
        status="unavailable",
        message=f"SMART health not supported on {disk_path} (common on virtual disks and some USB bridges).",
        details={"output": combined[:300]},
    )


def check_power(power_supply_dir: Path | None = None, *, min_battery_pct: int = 50) -> CheckItem:
    """Ensure laptop is on AC power or battery > 50%. Desktops/VMs with no battery pass."""
    base = power_supply_dir or Path("/sys/class/power_supply")
    if not base.is_dir():
        return CheckItem(name="power", status="ok", message="Desktop/VM power supply (no battery detected).")

    ac_online = False
    batteries: list[tuple[str, int, str]] = []
    for entry in sorted(base.iterdir()):
        type_file = entry / "type"
        if not type_file.is_file():
            continue
        ptype = type_file.read_text(encoding="utf-8", errors="replace").strip().lower()
        if ptype == "mains":
            online_file = entry / "online"
            if online_file.is_file() and online_file.read_text(encoding="utf-8", errors="replace").strip() == "1":
                ac_online = True
        elif ptype == "battery":
            cap_file = entry / "capacity"
            status_file = entry / "status"
            cap = -1
            if cap_file.is_file():
                try:
                    cap = int(cap_file.read_text(encoding="utf-8", errors="replace").strip())
                except ValueError:
                    cap = -1
            st = status_file.read_text(encoding="utf-8", errors="replace").strip() if status_file.is_file() else ""
            batteries.append((entry.name, cap, st))

    if not batteries:
        return CheckItem(name="power", status="ok", message="AC/desktop power (no battery present).")
    if ac_online or any(st.lower() in {"charging", "full"} for _, _, st in batteries):
        return CheckItem(name="power", status="ok", message="Plugged into AC power.")
    max_cap = max(cap for _, cap, _ in batteries)
    if max_cap >= min_battery_pct:
        return CheckItem(
            name="power",
            status="warn",
            message=f"Running on battery ({max_cap}%). Plugging in power is recommended.",
        )
    return CheckItem(
        name="power",
        status="block",
        message=f"Battery is too low ({max_cap}%) and not plugged in. Need AC power or >{min_battery_pct}% battery.",
        fix="Plug in your charger before installing SiOS so a power loss cannot interrupt partitioning.",
        details={"battery_pct": max_cap},
    )


def has_bitlocker_signature(header: bytes) -> bool:
    """Return True if the partition VBR starts with the BitLocker '-FVE-FS-' OEM ID."""
    return len(header) >= 11 and header[3:11] == BITLOCKER_SIGNATURE


def check_bitlocker_header(
    partition_path: str,
    *,
    header_bytes: bytes | None = None,
    blkid_type: str | None = None,
    confirm_recovery_key: bool = False,
) -> CheckItem:
    """Detect BitLocker on a Windows partition and block unless user confirms recovery key."""
    is_bitlocker = False
    if blkid_type and "bitlocker" in blkid_type.lower():
        is_bitlocker = True

    if not is_bitlocker:
        data = header_bytes
        if data is None:
            try:
                with open(partition_path, "rb") as fh:
                    data = fh.read(512)
            except OSError:
                data = b""
        if has_bitlocker_signature(data):
            is_bitlocker = True

    if not is_bitlocker and blkid_type is None:
        rc, out, _ = _run(["blkid", "-o", "value", "-s", "TYPE", partition_path])
        if rc == 0 and "bitlocker" in out.strip().lower():
            is_bitlocker = True

    if not is_bitlocker:
        return CheckItem(name="bitlocker", status="ok", message=f"No BitLocker encryption detected on {partition_path}.")

    if confirm_recovery_key:
        return CheckItem(
            name="bitlocker",
            status="warn",
            message=f"BitLocker detected on {partition_path}; user confirmed they have the recovery key.",
            fix="Note: Windows may ask for your 48-digit BitLocker recovery key on next boot if BitLocker was not suspended.",
        )

    return CheckItem(
        name="bitlocker",
        status="block",
        message=f"BitLocker encryption detected on {partition_path}. Refusing to resize without your recovery key.",
        fix=(
            "1. Boot into Windows and open Settings -> Privacy & security -> Device encryption (or BitLocker) "
            "to back up your 48-digit recovery key and temporarily suspend BitLocker.\n"
            "2. Or pass --confirm-bitlocker-key once you have your recovery key safely written down."
        ),
    )


def parse_ntfsresize_info(output: str) -> dict[str, Any]:
    """Parse output of 'ntfsresize --info' for size, min size, and dirty/hibernation."""
    info: dict[str, Any] = {
        "dirty": False,
        "hibernated": False,
        "volume_bytes": None,
        "min_bytes": None,
        "reason": None,
    }
    low = output.lower()
    if "hibernat" in low or "hiberfil.sys" in low or "fast restart" in low:
        info["hibernated"] = True
        info["reason"] = "Windows Fast Startup or hibernation is active (hiberfil.sys)."
    if (
        "volume is scheduled for check" in low
        or "volume is dirty" in low
        or "chkdsk /f" in low
        or "run chkdsk" in low
        or "unclean" in low
    ):
        info["dirty"] = True
        info["reason"] = info["reason"] or "NTFS volume is marked dirty."

    m_vol = re.search(r"Current volume size:\s*(\d+)\s*bytes", output, re.I)
    if m_vol:
        info["volume_bytes"] = int(m_vol.group(1))
    m_min = re.search(r"You might resize at\s*(\d+)\s*bytes", output, re.I)
    if m_min:
        info["min_bytes"] = int(m_min.group(1))
    return info


def check_ntfs_state(
    partition_path: str,
    *,
    ntfsresize_output: str | None = None,
    hiberfil_present: bool | None = None,
) -> CheckItem:
    """Detect Windows Fast Startup / hibernation (hiberfil.sys) or dirty NTFS volume. Never forces."""
    if hiberfil_present:
        return CheckItem(
            name="ntfs_state",
            status="block",
            message=f"Windows hibernation / Fast Startup detected on {partition_path} (hiberfil.sys present). Refusing to resize.",
            fix=(
                "Boot into Windows, hold the Shift key while clicking Shut down (this does a full clean shutdown), "
                "then boot from the SiOS USB again."
            ),
        )

    if ntfsresize_output is None:
        rc, out, err = _run(["ntfsresize", "--info", partition_path], timeout=30)
        combined = (out + "\n" + err).strip()
        parsed = parse_ntfsresize_info(combined)
        if not parsed["hibernated"]:
            rc_ls, out_ls, _ = _run(["ntfsls", "-a", partition_path], timeout=15)
            if rc_ls == 0 and any(line.strip().lower() == "hiberfil.sys" for line in out_ls.splitlines()):
                parsed["hibernated"] = True
                parsed["reason"] = "Windows Fast Startup or hibernation file (hiberfil.sys) found."
        if rc != 0 and not parsed["hibernated"] and not parsed["dirty"]:
            parsed["dirty"] = True
            parsed["reason"] = combined[:300] or f"ntfsresize --info exited with {rc}"
    else:
        parsed = parse_ntfsresize_info(ntfsresize_output)

    if parsed["hibernated"]:
        return CheckItem(
            name="ntfs_state",
            status="block",
            message=f"Windows Fast Startup or hibernation detected on {partition_path}. Refusing to force resize.",
            fix=(
                "Boot into Windows, hold the Shift key while clicking Shut down, "
                "then start again from the SiOS USB."
            ),
            details=parsed,
        )
    if parsed["dirty"]:
        return CheckItem(
            name="ntfs_state",
            status="block",
            message=f"Windows partition {partition_path} is not cleanly shut down ({parsed['reason']}). Refusing to force resize.",
            fix="Boot into Windows, let it finish any disk check (chkdsk), then do a full Shift+Shut down.",
            details=parsed,
        )

    return CheckItem(
        name="ntfs_state",
        status="ok",
        message=f"NTFS partition {partition_path} is clean and safe to resize.",
        details=parsed,
    )


def detect_esp_bootloaders(esp_mount: Path) -> list[dict[str, str]]:
    """Inspect a mounted EFI System Partition for existing OS bootloaders."""
    found: list[dict[str, str]] = []
    candidates = [
        ("EFI/Microsoft/Boot/bootmgfw.efi", "Windows", "windows"),
        ("EFI/ubuntu/shimx64.efi", "Ubuntu", "linux"),
        ("EFI/ubuntu/grubx64.efi", "Ubuntu", "linux"),
        ("EFI/fedora/shimx64.efi", "Fedora", "linux"),
        ("EFI/debian/shimx64.efi", "Debian", "linux"),
        ("EFI/arch/grubx64.efi", "Arch Linux", "linux"),
    ]
    seen_names: set[str] = set()
    for rel, label, kind in candidates:
        p = _find_case_insensitive(esp_mount, rel)
        if p is not None and label not in seen_names:
            seen_names.add(label)
            found.append({"name": label, "kind": kind, "efi_path": "/" + rel})
    return found


def _find_case_insensitive(root: Path, rel: str) -> Path | None:
    cur = root
    for part in rel.split("/"):
        if not cur.is_dir():
            return None
        match = None
        for child in cur.iterdir():
            if child.name.lower() == part.lower():
                match = child
                break
        if match is None:
            return None
        cur = match
    return cur if cur.is_file() else None


def run_prechecks(
    disk_path: str,
    *,
    ntfs_partition: str | None = None,
    confirm_bitlocker_key: bool = False,
    power_supply_dir: Path | None = None,
) -> PrecheckReport:
    items = [
        check_disk_health(disk_path),
        check_power(power_supply_dir),
    ]
    if ntfs_partition:
        bl = check_bitlocker_header(ntfs_partition, confirm_recovery_key=confirm_bitlocker_key)
        items.append(bl)
        if bl.status != "block":
            items.append(check_ntfs_state(ntfs_partition))
    return PrecheckReport(items=items)

def parse_dumpe2fs_block_size(output: str) -> dict[str, int | None]:
    """Parse block size, block count, and free blocks from 'dumpe2fs -h'."""
    info: dict[str, int | None] = {
        "block_size": None,
        "block_count": None,
        "free_blocks": None,
    }
    m_bs = re.search(r"Block size:\s*(\d+)", output, re.I)
    if m_bs:
        info["block_size"] = int(m_bs.group(1))
    m_bc = re.search(r"Block count:\s*(\d+)", output, re.I)
    if m_bc:
        info["block_count"] = int(m_bc.group(1))
    m_fb = re.search(r"Free blocks:\s*(\d+)", output, re.I)
    if m_fb:
        info["free_blocks"] = int(m_fb.group(1))
    return info


def parse_resize2fs_min_blocks(output: str) -> int | None:
    """Parse minimum filesystem size in blocks from 'resize2fs -P'."""
    m = re.search(r"Estimated minimum size of the filesystem:\s*(\d+)", output, re.I)
    return int(m.group(1)) if m else None


def check_ext4_state(
    partition_path: str,
    *,
    dumpe2fs_output: str | None = None,
    resize2fs_output: str | None = None,
) -> CheckItem:
    """Inspect an ext4 partition safely (read-only) for health and minimum shrink size."""
    if dumpe2fs_output is None:
        rc_d, out_d, err_d = _run(["dumpe2fs", "-h", partition_path], timeout=20)
        if rc_d != 0:
            return CheckItem(
                name="ext4_state",
                status="block",
                message=f"Could not inspect ext4 partition {partition_path}: {(err_d or out_d).strip()[:200]}",
                fix="Run a filesystem check (fsck) from your current Linux system before installing alongside.",
            )
        dumpe2fs_output = out_d

    meta = parse_dumpe2fs_block_size(dumpe2fs_output)
    bs = meta["block_size"] or 4096
    bc = meta["block_count"]
    fb = meta["free_blocks"]

    dirty = bool(re.search(r"Filesystem state:\s*.*(error|not clean)", dumpe2fs_output, re.I))
    if dirty:
        return CheckItem(
            name="ext4_state",
            status="block",
            message=f"Linux ext4 partition {partition_path} is marked dirty or has errors. Refusing to resize.",
            fix="Boot your current Linux OS and let it finish fsck cleanly, then restart from the SiOS USB.",
            details=meta,
        )

    if resize2fs_output is None:
        rc_r, out_r, err_r = _run(["resize2fs", "-P", partition_path], timeout=30)
        resize2fs_output = (out_r + "\n" + err_r) if rc_r == 0 else ""

    min_blocks = parse_resize2fs_min_blocks(resize2fs_output)
    safety_bytes = 64 * 1024 * 1024
    min_bytes: int | None = None
    if min_blocks is not None:
        min_bytes = min_blocks * bs + safety_bytes
    elif bc is not None and fb is not None:
        min_bytes = max(0, (bc - fb) * bs) + safety_bytes

    vol_bytes = (bc * bs) if bc is not None else None
    details: dict[str, Any] = {
        "block_size": bs,
        "volume_bytes": vol_bytes,
        "min_bytes": min_bytes,
        "dirty": False,
    }
    return CheckItem(
        name="ext4_state",
        status="ok",
        message=f"Linux ext4 partition {partition_path} is clean and safe to resize.",
        details=details,
    )


def parse_os_prober(output: str) -> list[dict[str, str]]:
    """Parse standard os-prober lines ('/dev/sda1:Windows 11:Windows:efi')."""
    entries: list[dict[str, str]] = []
    for raw in output.splitlines():
        line = raw.strip()
        if not line or ":" not in line:
            continue
        parts = line.split(":")
        if len(parts) < 4:
            continue
        dev, long_name, short_name, loader = parts[0].strip(), parts[1].strip(), parts[2].strip(), parts[3].strip().lower()
        kind = "windows" if "windows" in (long_name + short_name).lower() else "linux"
        entries.append({
            "device": dev,
            "name": long_name or short_name or "Your old OS",
            "short_name": short_name,
            "kind": kind,
            "loader": loader,
        })
    return entries


def detect_old_os_boot(
    esp_mount: Path | None = None,
    *,
    os_prober_output: str | None = None,
    partitions: list[Any] | None = None,
) -> dict[str, Any]:
    """Detect the existing OS for the 'Your old OS' GRUB entry (ESP + os-prober + ext4 fallback)."""
    if esp_mount is not None and esp_mount.is_dir():
        efi_found = detect_esp_bootloaders(esp_mount)
        if efi_found:
            first = efi_found[0]
            return {
                "name": first["name"],
                "kind": first["kind"],
                "efi_path": first["efi_path"],
                "source": "esp",
            }

    if os_prober_output is None:
        rc, out, _ = _run(["os-prober"], timeout=20)
        os_prober_output = out if rc == 0 else ""
    probed = parse_os_prober(os_prober_output)
    if probed:
        first = probed[0]
        return {
            "name": first["name"],
            "kind": first["kind"],
            "device": first["device"],
            "loader": first["loader"],
            "efi_path": "/EFI/Microsoft/Boot/bootmgfw.efi" if first["kind"] == "windows" else None,
            "source": "os-prober",
        }

    if partitions:
        for p in partitions:
            fs = (getattr(p, "fstype", None) or "").lower()
            if fs == "ntfs":
                return {
                    "name": getattr(p, "label", None) or "Windows",
                    "kind": "windows",
                    "device": getattr(p, "device", ""),
                    "efi_path": "/EFI/Microsoft/Boot/bootmgfw.efi",
                    "source": "partition",
                }
        for p in partitions:
            fs = (getattr(p, "fstype", None) or "").lower()
            if fs in {"ext4", "ext3", "xfs", "btrfs"}:
                return {
                    "name": getattr(p, "label", None) or "Linux",
                    "kind": "linux",
                    "device": getattr(p, "device", ""),
                    "efi_path": None,
                    "source": "partition",
                }

    return {
        "name": "Your old OS",
        "kind": "unknown",
        "efi_path": "/EFI/Microsoft/Boot/bootmgfw.efi",
        "source": "default",
    }
