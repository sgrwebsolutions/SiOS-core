"""Smart partitioning planner (pure logic, unit-testable without root)."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

GIB = 1024 ** 3
MIB = 1024 ** 2

DEFAULT_MIN_SIOS_BYTES = 40 * GIB
DEFAULT_MAX_SIOS_BYTES = 256 * GIB
DEFAULT_MIN_OLD_OS_FREE_BYTES = 10 * GIB
DEFAULT_FRACTION_OF_FREE = 0.25


@dataclass
class PartitionInfo:
    device: str
    number: int
    start_bytes: int
    size_bytes: int
    fstype: str | None = None
    label: str | None = None
    is_esp: bool = False
    used_bytes: int | None = None

    @property
    def free_bytes(self) -> int:
        if self.used_bytes is None:
            return 0
        return max(0, self.size_bytes - self.used_bytes)


@dataclass
class SizeRecommendation:
    recommended_bytes: int
    min_bytes: int
    max_bytes: int
    fits: bool
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class SmartPlan:
    mode: str  # "alongside" | "replace"
    target_disk: str
    disk_size_bytes: int
    ok: bool
    error: str | None = None
    esp_device: str | None = None
    reuse_esp: bool = False
    shrink_partition: dict[str, Any] | None = None
    new_old_size_bytes: int | None = None
    sios_size_bytes: int = 0
    size_slider: dict[str, Any] | None = None
    deleted_partitions: list[str] = field(default_factory=list)
    boot_menu: list[str] = field(default_factory=list)
    subvolumes: list[str] = field(default_factory=lambda: ["@", "@home", "@snapshots"])
    steps: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def choose_sios_size(
    available_free_bytes: int,
    *,
    requested_bytes: int | None = None,
    min_sios_bytes: int = DEFAULT_MIN_SIOS_BYTES,
    max_sios_bytes: int = DEFAULT_MAX_SIOS_BYTES,
    min_old_os_free_bytes: int = DEFAULT_MIN_OLD_OS_FREE_BYTES,
    fraction: float = DEFAULT_FRACTION_OF_FREE,
) -> SizeRecommendation:
    """Pick a safe SiOS size (default 25% of free space, min 40 GiB, sane max) with slider bounds."""
    max_takeable = available_free_bytes - min_old_os_free_bytes
    if max_takeable < min_sios_bytes:
        return SizeRecommendation(
            recommended_bytes=0,
            min_bytes=min_sios_bytes,
            max_bytes=max(0, max_takeable),
            fits=False,
            reason=(
                f"Not enough free space to install SiOS safely alongside your current OS. "
                f"Need at least {(min_sios_bytes + min_old_os_free_bytes) / GIB:.1f} GiB free "
                f"({min_sios_bytes / GIB:.1f} GiB for SiOS + {min_old_os_free_bytes / GIB:.1f} GiB kept free for your current OS), "
                f"found {available_free_bytes / GIB:.1f} GiB."
            ),
        )

    upper = min(max_takeable, max_sios_bytes)
    auto = int(available_free_bytes * fraction)
    auto = max(min_sios_bytes, min(auto, upper))
    auto = (auto // MIB) * MIB

    if requested_bytes is not None:
        if requested_bytes < min_sios_bytes or requested_bytes > upper:
            return SizeRecommendation(
                recommended_bytes=auto,
                min_bytes=min_sios_bytes,
                max_bytes=upper,
                fits=False,
                reason=(
                    f"Requested size {requested_bytes / GIB:.1f} GiB is outside the safe range "
                    f"[{min_sios_bytes / GIB:.1f} GiB, {upper / GIB:.1f} GiB]."
                ),
            )
        chosen = (requested_bytes // MIB) * MIB
    else:
        chosen = auto

    return SizeRecommendation(
        recommended_bytes=chosen,
        min_bytes=min_sios_bytes,
        max_bytes=upper,
        fits=True,
        reason="Picked automatically to keep plenty of free space for both systems.",
    )


def build_smart_plan(
    mode: str,
    target_disk: str,
    disk_size_bytes: int,
    partitions: list[PartitionInfo],
    *,
    unallocated_bytes: int = 0,
    requested_sios_bytes: int | None = None,
    min_sios_bytes: int = DEFAULT_MIN_SIOS_BYTES,
    max_sios_bytes: int = DEFAULT_MAX_SIOS_BYTES,
    min_old_os_free_bytes: int = DEFAULT_MIN_OLD_OS_FREE_BYTES,
    confirm_replace: bool = False,
) -> SmartPlan:
    """Build a concrete, safety-checked partitioning plan."""
    if mode not in {"alongside", "replace"}:
        raise ValueError("mode must be 'alongside' or 'replace'")

    if mode == "replace":
        if disk_size_bytes < min_sios_bytes + 512 * MIB:
            return SmartPlan(
                mode=mode,
                target_disk=target_disk,
                disk_size_bytes=disk_size_bytes,
                ok=False,
                error=(
                    f"Disk {target_disk} is too small ({disk_size_bytes / GIB:.1f} GiB). "
                    f"Need at least {(min_sios_bytes + 512 * MIB) / GIB:.1f} GiB."
                ),
            )
        warnings = ["Replace everything will erase all existing data and operating systems on this disk."]
        if not confirm_replace:
            warnings.append("Explicit confirmation (--confirm-replace) is required before writing.")
        return SmartPlan(
            mode=mode,
            target_disk=target_disk,
            disk_size_bytes=disk_size_bytes,
            ok=True,
            reuse_esp=False,
            sios_size_bytes=disk_size_bytes - 513 * MIB,
            deleted_partitions=[p.device for p in partitions],
            boot_menu=["SiOS"],
            steps=[
                f"Create fresh GPT partition table on {target_disk}.",
                "Create 1 MiB BIOS boot partition (ef02) and 512 MiB EFI System Partition (FAT32).",
                "Create Btrfs root partition with subvolumes @, @home, and @snapshots.",
                "Copy SiOS system and create initial 'install-clean' snapshot.",
                "Install signed UEFI (shim + GRUB) and BIOS bootloaders with a 1-entry menu: SiOS.",
            ],
            warnings=warnings,
        )

    esp = next((p for p in partitions if p.is_esp or ((p.fstype or "").lower() in {"vfat", "fat32"} and p.size_bytes <= 2 * GIB)), None)

    if unallocated_bytes >= min_sios_bytes:
        rec = choose_sios_size(
            unallocated_bytes,
            requested_bytes=requested_sios_bytes,
            min_sios_bytes=min_sios_bytes,
            max_sios_bytes=max_sios_bytes,
            min_old_os_free_bytes=0,
            fraction=1.0,
        )
        if not rec.fits:
            return SmartPlan(
                mode=mode,
                target_disk=target_disk,
                disk_size_bytes=disk_size_bytes,
                ok=False,
                error=rec.reason,
                size_slider=rec.to_dict(),
            )
        return SmartPlan(
            mode=mode,
            target_disk=target_disk,
            disk_size_bytes=disk_size_bytes,
            ok=True,
            esp_device=esp.device if esp else None,
            reuse_esp=esp is not None,
            shrink_partition=None,
            sios_size_bytes=rec.recommended_bytes,
            size_slider=rec.to_dict(),
            deleted_partitions=[],
            boot_menu=["SiOS", "Your old OS"],
            steps=[
                "Keep all existing partitions untouched (using existing unallocated space).",
                f"Create {rec.recommended_bytes / GIB:.1f} GiB Btrfs partition for SiOS (@, @home, @snapshots).",
                "Reuse existing EFI System Partition." if esp else "Create 512 MiB EFI System Partition.",
                "Copy SiOS system and create initial 'install-clean' snapshot.",
                "Install boot menu with exactly two entries: 'SiOS' and 'Your old OS'.",
            ],
        )

    shrinkable = [
        p for p in partitions
        if (p.fstype or "").lower() in {"ntfs", "ext4"} and p.used_bytes is not None
    ]
    if not shrinkable:
        has_apfs = any((p.fstype or "").lower() in {"apfs", "hfsplus"} for p in partitions)
        if has_apfs:
            err = (
                "Found a macOS (APFS) partition, which SiOS does not shrink automatically. "
                "Free at least 50 GiB in macOS Disk Utility first, or choose 'Replace everything with SiOS only'."
            )
        else:
            err = "No shrinkable Windows (NTFS) or Linux (ext4) partition or free space found on target disk."
        return SmartPlan(
            mode=mode,
            target_disk=target_disk,
            disk_size_bytes=disk_size_bytes,
            ok=False,
            error=err,
        )

    target_part = max(shrinkable, key=lambda p: p.free_bytes)
    rec = choose_sios_size(
        target_part.free_bytes,
        requested_bytes=requested_sios_bytes,
        min_sios_bytes=min_sios_bytes,
        max_sios_bytes=max_sios_bytes,
        min_old_os_free_bytes=min_old_os_free_bytes,
    )
    if not rec.fits:
        return SmartPlan(
            mode=mode,
            target_disk=target_disk,
            disk_size_bytes=disk_size_bytes,
            ok=False,
            error=rec.reason,
            size_slider=rec.to_dict(),
        )

    new_old_size = ((target_part.size_bytes - rec.recommended_bytes) // MIB) * MIB
    return SmartPlan(
        mode=mode,
        target_disk=target_disk,
        disk_size_bytes=disk_size_bytes,
        ok=True,
        esp_device=esp.device if esp else None,
        reuse_esp=esp is not None,
        shrink_partition=asdict(target_part),
        new_old_size_bytes=new_old_size,
        sios_size_bytes=rec.recommended_bytes,
        size_slider=rec.to_dict(),
        deleted_partitions=[],
        boot_menu=["SiOS", "Your old OS"],
        steps=[
            (
                f"Run dry-run shrink check (ntfsresize --no-action) on {target_part.device}."
                if (target_part.fstype or "").lower() == "ntfs"
                else f"Run dry-run shrink check (e2fsck + resize2fs -P) on {target_part.device}."
            ),
            f"Shrink {target_part.device} from {target_part.size_bytes / GIB:.1f} GiB to {new_old_size / GIB:.1f} GiB (never deleting it).",
            f"Create {rec.recommended_bytes / GIB:.1f} GiB Btrfs partition for SiOS (@, @home, @snapshots).",
            f"Reuse existing EFI System Partition ({esp.device})." if esp else "Create EFI System Partition.",
            "Copy SiOS system and create initial 'install-clean' snapshot.",
            "Install boot menu with exactly two entries: 'SiOS' and 'Your old OS'.",
        ],
    )

def format_plan_plain_words(
    plan: SmartPlan,
    prechecks: dict[str, Any] | None = None,
) -> str:
    """Render an install plan in calm, plain words a non-technical user can verify."""
    lines: list[str] = []
    if prechecks and prechecks.get("blocked"):
        lines.append("SiOS paused before changing anything on your PC:")
        for item in prechecks.get("items", []):
            if item.get("status") == "block":
                lines.append(f"  - {item.get('message')}")
                if item.get("fix"):
                    lines.append(f"    How to fix: {item.get('fix')}")
        lines.append("Nothing on your disk was touched.")
        return "\n".join(lines)

    if not plan.ok:
        lines.append(f"SiOS cannot proceed safely yet: {plan.error}")
        lines.append("Nothing on your disk was touched.")
        return "\n".join(lines)

    if plan.mode == "replace":
        lines.append("Plan: Replace everything with SiOS only")
        lines.append(
            f"  - Your whole drive ({plan.disk_size_bytes / GIB:.1f} GiB) will be cleared and set up for SiOS."
        )
        lines.append("  - Every existing file and operating system on this drive will be erased.")
        lines.append("  - SiOS will create a clean rollback snapshot right after install.")
        lines.append("  - When your PC starts, it will boot straight into SiOS.")
    else:
        lines.append("Plan: Install SiOS alongside your current OS")
        if plan.shrink_partition and plan.new_old_size_bytes:
            old_gib = float(plan.shrink_partition.get("size_bytes", 0)) / GIB
            new_gib = plan.new_old_size_bytes / GIB
            fs_label = "Windows" if (plan.shrink_partition.get("fstype") or "").lower() == "ntfs" else "your current OS"
            lines.append(
                f"  - Gently resize {fs_label} from {old_gib:.1f} GiB to {new_gib:.1f} GiB "
                f"(using only empty space — none of your files will be deleted)."
            )
        else:
            lines.append("  - Use the free space already on your drive (your existing partitions stay untouched).")
        lines.append(
            f"  - Give SiOS {plan.sios_size_bytes / GIB:.1f} GiB with automatic rollback snapshots."
        )
        lines.append("  - When your PC starts, you will see only two choices: 'SiOS' and 'Your old OS'.")

    if plan.warnings:
        lines.append("Heads-up:")
        for w in plan.warnings:
            lines.append(f"  - {w}")
    lines.append("Dry-run only — nothing is written until you confirm.")
    return "\n".join(lines)
