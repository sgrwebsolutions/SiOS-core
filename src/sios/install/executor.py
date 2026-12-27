"""Real disk execution engine for SiOS installer.

Safety invariants:
- Dry-run by default; never writes disks without real=True, understand=True, and root.
- Runs pre-checks (SMART, power, BitLocker, NTFS Fast Startup/hibernation) BEFORE touching disk.
- Runs ntfsresize --no-action dry run BEFORE real shrink.
- In 'alongside' mode, NEVER deletes any existing partition and reuses the existing ESP.
- Installs Debian signed shimx64.efi + grubx64.efi for Secure Boot compatibility.
- Uses Btrfs root with @, @home, @snapshots and creates an 'install-clean' snapshot.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from sios.install.checks import (
    PrecheckReport,
    check_bitlocker_header,
    check_disk_health,
    check_ext4_state,
    check_ntfs_state,
    check_power,
    detect_old_os_boot,
)
from sios.install.grub import generate_grub_cfg, generate_grub_theme_txt, parse_menu_entries
from sios.install.planner import (
    DEFAULT_MAX_SIOS_BYTES,
    DEFAULT_MIN_OLD_OS_FREE_BYTES,
    DEFAULT_MIN_SIOS_BYTES,
    MIB,
    PartitionInfo,
    build_smart_plan,
)
from sios.install.snapshots import create_snapshot

SIGNED_SHIM = Path("/usr/lib/shim/shimx64.efi.signed")
SIGNED_MM = Path("/usr/lib/shim/mmx64.efi.signed")
SIGNED_GRUB = Path("/usr/lib/grub/x86_64-efi-signed/grubx64.efi.signed")


@dataclass
class ExecutionResult:
    ok: bool
    dry_run: bool
    mode: str
    target_disk: str
    message: str
    prechecks: dict[str, Any] = field(default_factory=dict)
    plan: dict[str, Any] = field(default_factory=dict)
    boot_menu_entries: list[str] = field(default_factory=list)
    root_uuid: str | None = None
    esp_uuid: str | None = None
    initial_snapshot: str | None = None
    steps_completed: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _run(
    cmd: list[str],
    *,
    check: bool = False,
    timeout: int = 300,
    input_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        cmd,
        input=input_text,
        check=False,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if check and proc.returncode != 0:
        raise RuntimeError(f"Command failed ({proc.returncode}): {' '.join(cmd)}\n{proc.stderr or proc.stdout}")
    return proc


def _sector_size(disk_path: str) -> int:
    if shutil.which("blockdev"):
        proc = _run(["blockdev", "--getss", disk_path], timeout=10)
        if proc.returncode == 0:
            try:
                val = int(proc.stdout.strip())
                if val > 0:
                    return val
            except ValueError:
                pass
    return 512


def _shrink_partition_in_place(
    target_disk: str,
    part_num: int,
    start_bytes: int,
    old_size_bytes: int,
    new_fs_size_bytes: int,
) -> tuple[int, int]:
    """Shrink an existing GPT partition in place (NEVER deleting it).

    Returns (new_end_bytes, next_sios_start_bytes).
    Leaves at least +4 MiB safety margin above the shrunk filesystem size, MiB-aligned.
    Uses sfdisk (--no-act dry-run first, then -N) when available, otherwise parted
    with ---pretend-input-tty (without -s) and explicit Yes confirmation on stdin.
    """
    new_part_bytes = ((new_fs_size_bytes + 4 * MIB + MIB - 1) // MIB) * MIB
    if new_part_bytes < new_fs_size_bytes:
        raise RuntimeError("Refusing partition shrink smaller than filesystem size")
    if old_size_bytes > 0 and new_part_bytes >= old_size_bytes:
        raise RuntimeError(
            f"Refusing non-shrinking resize ({new_part_bytes} >= {old_size_bytes})"
        )
    new_end = start_bytes + new_part_bytes - 1

    if shutil.which("sfdisk"):
        sec_size = _sector_size(target_disk)
        new_sectors = new_part_bytes // sec_size
        # Dry-run first
        _run(
            ["sfdisk", "--no-act", "--no-reread", "-N", str(part_num), target_disk],
            input_text=f",{new_sectors}\n",
            check=True,
            timeout=30,
        )
        # Real in-place resize (preserves start, GUID, type, name; never deletes)
        _run(
            ["sfdisk", "--no-reread", "-N", str(part_num), target_disk],
            input_text=f",{new_sectors}\n",
            check=True,
            timeout=60,
        )
    else:
        # parted without -s accepts Yes on stdin under ---pretend-input-tty
        _run(
            [
                "parted",
                "---pretend-input-tty",
                target_disk,
                "unit",
                "B",
                "resizepart",
                str(part_num),
                f"{new_end}B",
            ],
            input_text="Yes\n",
            check=True,
            timeout=60,
        )

    _refresh_partitions(target_disk)
    sios_start = ((new_end + 1 + MIB - 1) // MIB) * MIB
    return new_end, sios_start


def _ensure_partition_nodes(disk_path: str) -> None:
    """Recreate /dev nodes for partitions the kernel knows about but that are missing.

    Without a running udev (e.g. minimal containers, or loop devices with
    loop max_part=0), re-reading the partition table with ``parted`` or
    ``partprobe`` can drop the kernel's partitions and their /dev nodes, and
    nothing recreates them. ``partx -a`` re-adds them from the table on disk
    (creating the nodes itself when possible); if nodes are still missing they
    are recreated from /sys/block/<disk>/<part>/dev. No-op when everything
    already exists or when not running as root.
    """
    if os.geteuid() != 0:
        return
    base = os.path.basename(os.path.realpath(disk_path))
    sysdir = Path("/sys/block") / base
    if not sysdir.is_dir():
        sysdir = Path("/sys/class/block") / base
        if not sysdir.is_dir():
            return
    def _parts() -> list[Path]:
        try:
            return sorted(c for c in sysdir.iterdir() if (c / "partition").is_file())
        except OSError:
            return []

    def _table_has_parts() -> bool:
        proc = _run(["sfdisk", "-d", disk_path], timeout=15)
        return proc.returncode == 0 and any(
            " : " in line and line.strip().startswith("/dev/")
            for line in proc.stdout.splitlines()
        )

    parts = _parts()
    if (not parts or any(not (Path("/dev") / c.name).exists() for c in parts)) and shutil.which("partx"):
        if not parts and not _table_has_parts():
            return
        _run(["partx", "-a", disk_path], timeout=15)
        parts = _parts()
    for child in parts:
        node = Path("/dev") / child.name
        if node.exists():
            continue
        try:
            major_s, minor_s = (child / "dev").read_text().strip().split(":")
            os.mknod(str(node), 0o660 | stat.S_IFBLK, os.makedev(int(major_s), int(minor_s)))
        except (OSError, ValueError):
            continue


def _part_path(disk_path: str, part_num: int) -> str:
    if disk_path[-1].isdigit():
        return f"{disk_path}p{part_num}"
    return f"{disk_path}{part_num}"


def _refresh_partitions(disk_path: str) -> None:
    _run(["partprobe", disk_path], timeout=30)
    if shutil.which("udevadm"):
        _run(["udevadm", "settle", "--timeout=10"], timeout=15)
    time.sleep(0.5)


def _blkid_uuid(device: str) -> str:
    proc = _run(["blkid", "-o", "value", "-s", "UUID", device], timeout=15)
    return proc.stdout.strip()


def inspect_disk(disk_path: str) -> tuple[int, list[PartitionInfo], int]:
    """Inspect a block device and return (disk_size_bytes, partitions, largest_unallocated_bytes)."""
    lsblk_proc = _run(
        ["lsblk", "-b", "-J", "-o", "NAME,PATH,SIZE,FSTYPE,LABEL,PARTTYPE,TYPE", disk_path],
        timeout=15,
    )
    if lsblk_proc.returncode != 0:
        raise RuntimeError(f"lsblk failed on {disk_path}: {lsblk_proc.stderr}")
    data = json.loads(lsblk_proc.stdout)
    devs = data.get("blockdevices") or []
    if not devs:
        raise RuntimeError(f"No block device found for {disk_path}")
    disk_node = devs[0]
    disk_size = int(disk_node.get("size") or 0)

    # Map path -> lsblk metadata
    meta_by_path: dict[str, dict[str, Any]] = {}
    for child in disk_node.get("children") or []:
        p = child.get("path") or f"/dev/{child.get('name')}"
        meta_by_path[p] = child

    # Parse parted machine-readable byte layout for exact start/size and free gaps
    parted_proc = _run(["parted", "-m", "-s", disk_path, "unit", "B", "print", "free"], timeout=15)
    # parted may re-read the table and drop partition nodes when udev is absent.
    _ensure_partition_nodes(disk_path)
    partitions: list[PartitionInfo] = []
    max_free = 0
    for line in parted_proc.stdout.splitlines():
        if not line or line.startswith("BYT") or line.startswith(disk_path):
            continue
        parts = line.rstrip(";").split(":")
        if len(parts) < 5:
            continue
        num_str, start_s, end_s, size_s, fs_s = parts[0], parts[1], parts[2], parts[3], parts[4]
        flags_s = parts[6] if len(parts) > 6 else ""
        try:
            start_b = int(start_s.rstrip("B"))
            size_b = int(size_s.rstrip("B"))
        except ValueError:
            continue
        if fs_s == "free":
            if size_b > max_free:
                max_free = size_b
            continue
        try:
            pnum = int(num_str)
        except ValueError:
            continue
        dev_path = _part_path(disk_path, pnum)
        meta = meta_by_path.get(dev_path, {})
        fstype = (meta.get("fstype") or fs_s or "").lower() or None
        parttype = (meta.get("parttype") or "").lower()
        is_esp = (
            "esp" in flags_s.lower()
            or "boot" in flags_s.lower() and fstype in {"vfat", "fat32", "fat16"}
            or parttype == "c12a7328-f81f-11d2-ba4b-00a0c93ec93b"
        )
        used_bytes: int | None = None
        if fstype == "ntfs":
            st = check_ntfs_state(dev_path)
            min_b = st.details.get("min_bytes")
            if isinstance(min_b, int):
                used_bytes = min_b
        elif fstype == "ext4":
            st = check_ext4_state(dev_path)
            min_b = st.details.get("min_bytes")
            if isinstance(min_b, int):
                used_bytes = min_b
        partitions.append(
            PartitionInfo(
                device=dev_path,
                number=pnum,
                start_bytes=start_b,
                size_bytes=size_b,
                fstype=fstype,
                label=meta.get("label"),
                is_esp=is_esp,
                used_bytes=used_bytes,
            )
        )

    return disk_size, partitions, max_free


def _find_kernel_and_initrd(root_subvol: Path) -> tuple[str, str]:
    boot = root_subvol / "boot"
    vmlinuz = None
    initrd = None
    if boot.is_dir():
        for name in ("vmlinuz",):
            if (boot / name).exists():
                vmlinuz = f"/@/boot/{name}"
        if not vmlinuz:
            cands = sorted(boot.glob("vmlinuz-*"))
            if cands:
                vmlinuz = f"/@/boot/{cands[-1].name}"
        for name in ("initrd.img",):
            if (boot / name).exists():
                initrd = f"/@/boot/{name}"
        if not initrd:
            cands = sorted(boot.glob("initrd.img-*"))
            if cands:
                initrd = f"/@/boot/{cands[-1].name}"
    return vmlinuz or "/@/boot/vmlinuz", initrd or "/@/boot/initrd.img"


def _copy_rootfs(rootfs_source: Path, target_root: Path) -> None:
    """Copy SiOS root filesystem into target '@' subvolume (from directory or squashfs)."""
    if rootfs_source.is_file() and rootfs_source.suffix == ".squashfs":
        _run(["unsquashfs", "-f", "-d", str(target_root), str(rootfs_source)], check=True, timeout=600)
        return
    if rootfs_source.is_dir():
        # Copy preserving permissions, symlinks, xattrs, skipping virtual mounts
        _run(
            [
                "cp",
                "-a",
                "--one-file-system",
                str(rootfs_source) + "/.",
                str(target_root) + "/",
            ],
            check=True,
            timeout=600,
        )
        return
    raise FileNotFoundError(f"Rootfs source not found: {rootfs_source}")


def _populate_home_subvolume(target_root: Path, at_home: Path) -> None:
    """Move /home contents from @ into the @home Btrfs subvolume preserving uid, gid, mode, and symlinks."""
    src_home = target_root / "home"
    at_home.mkdir(parents=True, exist_ok=True)
    if not src_home.is_dir():
        src_home.mkdir(parents=True, exist_ok=True)
        return
    use_rsync = shutil.which("rsync") is not None
    for entry in list(src_home.iterdir()):
        dst = at_home / entry.name
        if dst.exists() or dst.is_symlink():
            if dst.is_dir() and not dst.is_symlink():
                shutil.rmtree(dst)
            else:
                dst.unlink()
        if use_rsync:
            subprocess.run(
                ["rsync", "-aHAX", str(entry), str(at_home) + "/"],
                check=True,
                timeout=300,
            )
        else:
            subprocess.run(
                ["cp", "-a", "--reflink=auto", str(entry), str(dst)],
                check=True,
                timeout=300,
            )
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry)
        else:
            entry.unlink()


def _write_fstab(target_root: Path, *, root_uuid: str, esp_uuid: str | None) -> None:
    lines = [
        "# /etc/fstab — generated by SiOS installer",
        f"UUID={root_uuid} / btrfs defaults,subvol=@,compress=zstd:1 0 0",
        f"UUID={root_uuid} /home btrfs defaults,subvol=@home,compress=zstd:1 0 0",
        f"UUID={root_uuid} /.snapshots btrfs defaults,subvol=@snapshots,compress=zstd:1 0 0",
    ]
    if esp_uuid:
        lines.append(f"UUID={esp_uuid} /boot/efi vfat umask=0077 0 2")
    etc = target_root / "etc"
    etc.mkdir(parents=True, exist_ok=True)
    (etc / "fstab").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _install_uefi_bootloader(esp_mount: Path, *, root_uuid: str, grub_cfg_text: str, dual_boot: bool) -> None:
    """Install Debian signed shim + signed GRUB to ESP for Secure Boot compatibility."""
    sios_dir = esp_mount / "EFI" / "sios"
    debian_dir = esp_mount / "EFI" / "debian"
    boot_dir = esp_mount / "EFI" / "BOOT"
    for d in (sios_dir, debian_dir, boot_dir):
        d.mkdir(parents=True, exist_ok=True)

    # Copy signed shim + signed grub into EFI/sios and EFI/BOOT (fallback)
    # Note: NEVER touch EFI/Microsoft/Boot/bootmgfw.efi!
    if SIGNED_SHIM.is_file() and SIGNED_GRUB.is_file():
        shutil.copy2(SIGNED_SHIM, sios_dir / "shimx64.efi")
        shutil.copy2(SIGNED_GRUB, sios_dir / "grubx64.efi")
        if SIGNED_MM.is_file():
            shutil.copy2(SIGNED_MM, sios_dir / "mmx64.efi")
        # Install fallback BOOTX64.EFI so UEFI firmware boots SiOS cleanly without NVRAM entry
        shutil.copy2(SIGNED_SHIM, boot_dir / "BOOTX64.EFI")
        shutil.copy2(SIGNED_GRUB, boot_dir / "grubx64.efi")
        if SIGNED_MM.is_file():
            shutil.copy2(SIGNED_MM, boot_dir / "mmx64.efi")
    else:
        raise RuntimeError("Signed shim/GRUB binaries not found; install shim-signed and grub-efi-amd64-signed.")

    # Debian's signed grubx64.efi.signed reads EFI/debian/grub.cfg by default.
    # Point it directly to our clean SiOS grub.cfg on the Btrfs root!
    stub_cfg = (
        "insmod part_gpt\n"
        "insmod btrfs\n"
        "insmod search_fs_uuid\n"
        f"search --no-floppy --fs-uuid --set=root {root_uuid}\n"
        "set prefix=($root)/@/boot/grub\n"
        "configfile /@/boot/grub/grub.cfg\n"
    )
    (debian_dir / "grub.cfg").write_text(stub_cfg, encoding="utf-8")
    (sios_dir / "grub.cfg").write_text(stub_cfg, encoding="utf-8")
    (boot_dir / "grub.cfg").write_text(stub_cfg, encoding="utf-8")


def _install_bios_bootloader(disk_path: str, target_root: Path) -> bool:
    """Install BIOS GRUB (i386-pc) if grub-install is available and disk has BIOS boot area."""
    if not shutil.which("grub-install"):
        return False
    boot_dir = target_root / "boot"
    proc = _run(
        [
            "grub-install",
            "--target=i386-pc",
            f"--boot-directory={boot_dir}",
            "--force",
            disk_path,
        ],
        timeout=60,
    )
    return proc.returncode == 0


def execute_install(
    *,
    mode: str,
    target_disk: str,
    rootfs_source: Path | None = None,
    real: bool = False,
    understand: bool = False,
    confirm_replace: bool = False,
    confirm_bitlocker_key: bool = False,
    requested_sios_bytes: int | None = None,
    min_sios_bytes: int = DEFAULT_MIN_SIOS_BYTES,
    max_sios_bytes: int = DEFAULT_MAX_SIOS_BYTES,
    min_old_os_free_bytes: int = DEFAULT_MIN_OLD_OS_FREE_BYTES,
    extra_cmdline: str = "quiet",
    serial_console: bool = False,
    power_supply_dir: Path | None = None,
) -> ExecutionResult:
    """Run full pre-checks, planning, dry-run verification, and (if real=True) installation."""
    if mode not in {"alongside", "replace"}:
        raise ValueError("mode must be 'alongside' or 'replace'")

    if real and not understand:
        return ExecutionResult(
            ok=False,
            dry_run=True,
            mode=mode,
            target_disk=target_disk,
            message="Real mode requires --i-understand-this-will-modify-disks. No disks were changed.",
        )
    if real and os.geteuid() != 0:
        return ExecutionResult(
            ok=False,
            dry_run=True,
            mode=mode,
            target_disk=target_disk,
            message="Real mode must run as root. No disks were changed.",
        )
    if real and mode == "replace" and not confirm_replace:
        return ExecutionResult(
            ok=False,
            dry_run=True,
            mode=mode,
            target_disk=target_disk,
            message="Replace mode requires explicit confirmation (--confirm-replace). No disks were changed.",
        )

    # Step 1: Inspect disk
    disk_size, partitions, unallocated = inspect_disk(target_disk)

    # Step 2: Run pre-checks (always before touching anything)
    ntfs_parts = [p for p in partitions if (p.fstype or "").lower() == "ntfs"]
    # Also check any partition that might be BitLocker (fstype could be 'bitlocker' or unknown)
    check_items = [
        check_disk_health(target_disk),
        check_power(power_supply_dir),
    ]
    if mode == "alongside":
        for p in partitions:
            if p.is_esp:
                continue
            bl = check_bitlocker_header(p.device, confirm_recovery_key=confirm_bitlocker_key)
            if bl.status == "block" or (p.fstype or "").lower() in {"ntfs", "bitlocker"}:
                check_items.append(bl)
            if (p.fstype or "").lower() == "ntfs" and bl.status != "block":
                check_items.append(check_ntfs_state(p.device))
            elif (p.fstype or "").lower() == "ext4" and bl.status != "block":
                check_items.append(check_ext4_state(p.device))
    report = PrecheckReport(items=check_items)

    if report.blocked:
        reasons = "; ".join(b.message for b in report.blockers)
        return ExecutionResult(
            ok=False,
            dry_run=not real,
            mode=mode,
            target_disk=target_disk,
            message=f"Aborted safely before modifying disk: {reasons}",
            prechecks=report.to_dict(),
        )

    # Step 3: Build smart plan
    plan = build_smart_plan(
        mode,
        target_disk,
        disk_size,
        partitions,
        unallocated_bytes=unallocated,
        requested_sios_bytes=requested_sios_bytes,
        min_sios_bytes=min_sios_bytes,
        max_sios_bytes=max_sios_bytes,
        min_old_os_free_bytes=min_old_os_free_bytes,
        confirm_replace=confirm_replace,
    )
    if not plan.ok:
        return ExecutionResult(
            ok=False,
            dry_run=not real,
            mode=mode,
            target_disk=target_disk,
            message=f"Aborted safely: {plan.error}",
            prechecks=report.to_dict(),
            plan=plan.to_dict(),
        )

    if not real:
        return ExecutionResult(
            ok=True,
            dry_run=True,
            mode=mode,
            target_disk=target_disk,
            message="Dry run passed all safety checks. No disks were changed.",
            prechecks=report.to_dict(),
            plan=plan.to_dict(),
            boot_menu_entries=plan.boot_menu,
        )

    # Resolve rootfs source for real install
    src = rootfs_source
    if src is None:
        live_sq = Path("/run/live/medium/live/filesystem.squashfs")
        if live_sq.is_file():
            src = live_sq
        else:
            return ExecutionResult(
                ok=False,
                dry_run=False,
                mode=mode,
                target_disk=target_disk,
                message="No rootfs source found (pass --rootfs or boot from SiOS live USB). No disks were changed.",
                prechecks=report.to_dict(),
                plan=plan.to_dict(),
            )

    steps_done: list[str] = []

    if mode == "alongside":
        # Step 4a: Dry-run shrink check FIRST before any write! (NTFS or ext4)
        if plan.shrink_partition and plan.new_old_size_bytes:
            shrink_dev = plan.shrink_partition["device"]
            shrink_fs = (plan.shrink_partition.get("fstype") or "ntfs").lower()
            shrink_num = int(plan.shrink_partition["number"])
            shrink_start = int(plan.shrink_partition["start_bytes"])
            new_size = int(plan.new_old_size_bytes)

            if shrink_fs == "ntfs":
                dry_proc = _run(["ntfsresize", "--no-action", "--size", str(new_size), shrink_dev], timeout=120)
                if dry_proc.returncode != 0:
                    return ExecutionResult(
                        ok=False,
                        dry_run=False,
                        mode=mode,
                        target_disk=target_disk,
                        message=f"ntfsresize dry-run failed; aborted with zero disk changes: {(dry_proc.stderr or dry_proc.stdout).strip()}",
                        prechecks=report.to_dict(),
                        plan=plan.to_dict(),
                    )
                steps_done.append(f"ntfsresize --no-action passed on {shrink_dev}")
                _run(["ntfsresize", "--force", "--size", str(new_size), shrink_dev], check=True, timeout=300)
                steps_done.append(f"Shrunk NTFS filesystem on {shrink_dev} to {new_size} bytes")
            elif shrink_fs == "ext4":
                fsck_proc = _run(["e2fsck", "-f", "-p", shrink_dev], timeout=180)
                if fsck_proc.returncode not in (0, 1):
                    return ExecutionResult(
                        ok=False,
                        dry_run=False,
                        mode=mode,
                        target_disk=target_disk,
                        message=f"e2fsck failed on {shrink_dev}; aborted with zero disk changes: {(fsck_proc.stderr or fsck_proc.stdout).strip()}",
                        prechecks=report.to_dict(),
                        plan=plan.to_dict(),
                    )
                ext4_chk = check_ext4_state(shrink_dev)
                min_b = ext4_chk.details.get("min_bytes")
                if isinstance(min_b, int) and new_size < min_b:
                    return ExecutionResult(
                        ok=False,
                        dry_run=False,
                        mode=mode,
                        target_disk=target_disk,
                        message=f"ext4 minimum safe size ({min_b}B) exceeds target ({new_size}B); aborted with zero disk changes.",
                        prechecks=report.to_dict(),
                        plan=plan.to_dict(),
                    )
                steps_done.append(f"e2fsck + resize2fs -P safety check passed on {shrink_dev}")
                new_size_k = max(1024, new_size // 1024)
                _run(["resize2fs", shrink_dev, f"{new_size_k}K"], check=True, timeout=300)
                steps_done.append(f"Shrunk ext4 filesystem on {shrink_dev} to {new_size_k}K")
            else:
                return ExecutionResult(
                    ok=False,
                    dry_run=False,
                    mode=mode,
                    target_disk=target_disk,
                    message=f"Unsupported filesystem for live shrink: {shrink_fs}. Zero disk changes made.",
                    prechecks=report.to_dict(),
                    plan=plan.to_dict(),
                )

            # Shrink GPT partition entry in place (NEVER deleting it!)
            old_part_size = int(plan.shrink_partition.get("size_bytes", 0))
            new_end, sios_start = _shrink_partition_in_place(
                target_disk,
                shrink_num,
                shrink_start,
                old_part_size,
                new_size,
            )
            steps_done.append(f"Shrunk GPT partition {shrink_num} to end at {new_end}B (preserved partition)")
        else:
            # Using existing unallocated space after last partition
            last_end = max((p.start_bytes + p.size_bytes for p in partitions), default=2 * MIB)
            sios_start = ((last_end + MIB) // MIB) * MIB

        # Create SiOS Btrfs partition in freed space
        existing_nums = {p.number for p in partitions}
        _run(
            ["parted", "-s", "-a", "optimal", target_disk, "unit", "B", "mkpart", "SiOS", "btrfs", f"{sios_start}B", "100%"],
            check=True,
            timeout=60,
        )
        _refresh_partitions(target_disk)
        _, updated_parts, _ = inspect_disk(target_disk)
        new_parts = [p for p in updated_parts if p.number not in existing_nums]
        if not new_parts:
            raise RuntimeError("Failed to locate newly created SiOS partition after parted mkpart")
        sios_dev = new_parts[-1].device
        esp_dev = plan.esp_device
        steps_done.append(f"Created SiOS partition {sios_dev}")
    else:
        # Replace mode: fresh GPT with BIOS boot + 512M ESP + Btrfs root
        _run(["wipefs", "-a", target_disk], check=True, timeout=30)
        _run(["parted", "-s", target_disk, "mklabel", "gpt"], check=True, timeout=30)
        _run(["parted", "-s", target_disk, "mkpart", "bios_boot", "1MiB", "2MiB"], check=True, timeout=30)
        _run(["parted", "-s", target_disk, "set", "1", "bios_grub", "on"], check=True, timeout=30)
        _run(["parted", "-s", target_disk, "mkpart", "SIOS_ESP", "fat32", "2MiB", "514MiB"], check=True, timeout=30)
        _run(["parted", "-s", target_disk, "set", "2", "esp", "on"], check=True, timeout=30)
        _run(["parted", "-s", target_disk, "mkpart", "SiOS", "btrfs", "514MiB", "100%"], check=True, timeout=30)
        _refresh_partitions(target_disk)
        esp_dev = _part_path(target_disk, 2)
        sios_dev = _part_path(target_disk, 3)
        _run(["mkfs.vfat", "-F", "32", "-n", "SIOS_ESP", esp_dev], check=True, timeout=60)
        steps_done.append(f"Created fresh GPT with BIOS boot, ESP ({esp_dev}), and SiOS ({sios_dev})")

    # Format Btrfs and create subvolumes @, @home, @snapshots
    _run(["mkfs.btrfs", "-f", "-L", "SiOS", sios_dev], check=True, timeout=120)
    root_uuid = _blkid_uuid(sios_dev)
    esp_uuid = _blkid_uuid(esp_dev) if esp_dev else None
    steps_done.append(f"Formatted Btrfs {sios_dev} (UUID={root_uuid})")

    with tempfile.TemporaryDirectory(prefix="sios-install-") as tmp:
        btrfs_top = Path(tmp) / "btrfs"
        esp_mount = Path(tmp) / "esp"
        btrfs_top.mkdir()
        esp_mount.mkdir()
        mounted_btrfs = False
        mounted_esp = False
        try:
            _run(["mount", "-t", "btrfs", "-o", "subvolid=5", sios_dev, str(btrfs_top)], check=True)
            mounted_btrfs = True
            for sub in ("@", "@home", "@snapshots"):
                _run(["btrfs", "subvolume", "create", str(btrfs_top / sub)], check=True)
            steps_done.append("Created Btrfs subvolumes @, @home, @snapshots")

            target_root = btrfs_top / "@"
            _copy_rootfs(src, target_root)
            _populate_home_subvolume(target_root, btrfs_top / "@home")
            # Remove live-ISO marker on the installed system so install-disk cannot run post-install
            (target_root / "etc" / "sios-live-iso").unlink(missing_ok=True)
            steps_done.append(f"Copied SiOS rootfs from {src} and populated @home subvolume")

            # Ensure mountpoints exist
            for d in ("boot/efi", "boot/grub", "home", ".snapshots", "proc", "sys", "dev", "run", "tmp"):
                (target_root / d).mkdir(parents=True, exist_ok=True)
            os.chmod(target_root / "tmp", 0o1777)

            _write_fstab(target_root, root_uuid=root_uuid, esp_uuid=esp_uuid)
            steps_done.append("Wrote /etc/fstab with Btrfs subvolumes")

            old_os_efi_path: str | None = "/EFI/Microsoft/Boot/bootmgfw.efi"
            old_os_linux_uuid: str | None = None
            old_os_label = ""
            old_os_device = plan.shrink_partition["device"] if plan.shrink_partition else ""
            old_os_fstype = (plan.shrink_partition.get("fstype") or "") if plan.shrink_partition else ""
            if esp_dev:
                _run(["mount", esp_dev, str(esp_mount)], check=True)
                mounted_esp = True
                if mode == "alongside":
                    old_info = detect_old_os_boot(esp_mount, partitions=partitions)
                    old_os_label = str(old_info.get("name") or "Your old OS")
                    if old_info.get("efi_path"):
                        old_os_efi_path = str(old_info["efi_path"])
                        steps_done.append(f"Detected existing OS bootloader: {old_os_label} ({old_os_efi_path})")
                    elif old_info.get("kind") == "linux":
                        old_os_efi_path = None
                        linux_dev = str(old_info.get("device") or old_os_device)
                        if linux_dev:
                            old_os_linux_uuid = _blkid_uuid(linux_dev) or None
                            steps_done.append(f"Detected existing Linux OS: {old_os_label} (UUID={old_os_linux_uuid})")

            theme_dir = target_root / "boot" / "grub" / "themes" / "sios"
            theme_dir.mkdir(parents=True, exist_ok=True)
            (theme_dir / "theme.txt").write_text(generate_grub_theme_txt(), encoding="utf-8")

            kpath, ipath = _find_kernel_and_initrd(target_root)
            grub_cfg_text = generate_grub_cfg(
                root_uuid=root_uuid,
                dual_boot=(mode == "alongside"),
                esp_uuid=esp_uuid,
                old_os_efi_path=old_os_efi_path,
                old_os_linux_uuid=old_os_linux_uuid,
                kernel_path=kpath,
                initrd_path=ipath,
                extra_cmdline=extra_cmdline,
                theme_path="/@/boot/grub/themes/sios/theme.txt" if not serial_console else None,
                serial_console=serial_console,
            )
            (target_root / "boot" / "grub" / "grub.cfg").write_text(grub_cfg_text, encoding="utf-8")
            menu_entries = parse_menu_entries(grub_cfg_text)

            # Write install receipt so First Boot knows install mode & old OS label
            receipt_dir = target_root / "etc" / "sios"
            receipt_dir.mkdir(parents=True, exist_ok=True)
            receipt = {
                "mode": mode,
                "target_disk": target_disk,
                "root_uuid": root_uuid,
                "esp_uuid": esp_uuid,
                "old_os_label": old_os_label if mode == "alongside" else "",
                "old_os_device": old_os_device if mode == "alongside" else "",
                "old_os_fstype": old_os_fstype if mode == "alongside" else "",
                "boot_menu": menu_entries,
                "installed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            }
            (receipt_dir / "install-receipt.json").write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
            steps_done.append("Wrote /etc/sios/install-receipt.json")

            if mounted_esp:
                _install_uefi_bootloader(
                    esp_mount,
                    root_uuid=root_uuid,
                    grub_cfg_text=grub_cfg_text,
                    dual_boot=(mode == "alongside"),
                )
                steps_done.append("Installed signed UEFI Secure Boot shim + GRUB on ESP")

            if mode == "replace":
                if _install_bios_bootloader(target_disk, target_root):
                    steps_done.append("Installed BIOS GRUB bootloader")

            # Create initial clean snapshot so user can always roll back
            snap = create_snapshot(btrfs_top, "install-clean", reason="Initial clean SiOS installation")
            steps_done.append(f"Created initial Btrfs snapshot {snap.name}")

            _run(["sync"], timeout=30)
        finally:
            if mounted_esp:
                _run(["umount", str(esp_mount)], timeout=30)
            if mounted_btrfs:
                _run(["umount", str(btrfs_top)], timeout=30)

    return ExecutionResult(
        ok=True,
        dry_run=False,
        mode=mode,
        target_disk=target_disk,
        message=f"SiOS installed successfully ({mode}) on {target_disk}.",
        prechecks=report.to_dict(),
        plan=plan.to_dict(),
        boot_menu_entries=menu_entries,
        root_uuid=root_uuid,
        esp_uuid=esp_uuid,
        initial_snapshot=snap.name,
        steps_completed=steps_done,
    )
