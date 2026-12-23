"""Dual-boot aware installer planner. Dry-run by default; never writes disks unless asked."""

from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

CHOICE_DUAL = "dual-boot"
CHOICE_REPLACE = "replace"
VALID_CHOICES = (CHOICE_DUAL, CHOICE_REPLACE)

QUESTION = (
    "Install SiOS alongside your current OS, or replace everything with SiOS only?"
)


@dataclass
class Disk:
    name: str
    size: str
    kind: str
    fstype: str | None = None
    mountpoint: str | None = None
    label: str | None = None
    children: list["Disk"] = field(default_factory=list)


@dataclass
class DetectedOS:
    name: str
    source: str
    device: str | None = None


@dataclass
class InstallPlan:
    choice: str
    disks: list[dict[str, Any]]
    detected_os: list[dict[str, Any]]
    boot_menu: list[str]
    steps: list[str]
    warnings: list[str]
    dry_run: bool
    question: str = QUESTION

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _run(cmd: list[str]) -> str:
    try:
        proc = subprocess.run(cmd, check=False, capture_output=True, text=True, timeout=8)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return proc.stdout if proc.returncode == 0 else ""


def parse_lsblk(data: dict[str, Any] | None = None) -> list[Disk]:
    if data is None:
        raw = _run(["lsblk", "-J", "-o", "NAME,SIZE,TYPE,FSTYPE,MOUNTPOINT,LABEL"])
        if not raw:
            return []
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return []

    def convert(node: dict[str, Any]) -> Disk:
        disk = Disk(
            name=str(node.get("name") or ""),
            size=str(node.get("size") or ""),
            kind=str(node.get("type") or ""),
            fstype=node.get("fstype"),
            mountpoint=node.get("mountpoint"),
            label=node.get("label"),
        )
        for child in node.get("children") or []:
            disk.children.append(convert(child))
        return disk

    return [convert(n) for n in data.get("blockdevices") or []]


def _walk(disks: list[Disk]) -> list[Disk]:
    out: list[Disk] = []
    for disk in disks:
        out.append(disk)
        out.extend(_walk(disk.children))
    return out


def detect_operating_systems(disks: list[Disk] | None = None) -> list[DetectedOS]:
    found: list[DetectedOS] = []
    os_release = Path("/etc/os-release")
    if os_release.is_file():
        text = os_release.read_text(encoding="utf-8", errors="replace")
        match = re.search(r'^PRETTY_NAME="?([^"\n]+)"?', text, re.M)
        name = match.group(1) if match else "Current Linux"
        found.append(DetectedOS(name=name, source="/etc/os-release", device="/"))

    probe = _run(["os-prober"])
    if probe:
        for line in probe.splitlines():
            # /dev/sda1:Windows 10:Windows:chain
            parts = line.split(":")
            if len(parts) >= 2:
                found.append(DetectedOS(name=parts[1], source="os-prober", device=parts[0]))

    disks = disks if disks is not None else parse_lsblk()
    for node in _walk(disks):
        label = (node.label or "").lower()
        fstype = (node.fstype or "").lower()
        if "windows" in label or fstype in {"ntfs"}:
            found.append(
                DetectedOS(name=node.label or "Windows", source="lsblk", device=f"/dev/{node.name}")
            )
        if "efi" in label or (node.mountpoint or "").startswith("/boot/efi"):
            found.append(
                DetectedOS(name="EFI system partition", source="lsblk", device=f"/dev/{node.name}")
            )

    # Deduplicate by name+device
    uniq: list[DetectedOS] = []
    seen: set[tuple[str, str | None]] = set()
    for item in found:
        key = (item.name, item.device)
        if key in seen:
            continue
        seen.add(key)
        uniq.append(item)
    return uniq


def build_plan(choice: str, *, dry_run: bool = True, disks: list[Disk] | None = None) -> InstallPlan:
    if choice not in VALID_CHOICES:
        raise ValueError("choice must be 'dual-boot' or 'replace'")
    disks = disks if disks is not None else parse_lsblk()
    systems = detect_operating_systems(disks)
    warnings: list[str] = []
    steps: list[str] = []

    disk_summaries = []
    for disk in disks:
        if disk.kind == "disk":
            disk_summaries.append(
                {
                    "name": disk.name,
                    "size": disk.size,
                    "partitions": [
                        {
                            "name": c.name,
                            "size": c.size,
                            "fstype": c.fstype,
                            "mountpoint": c.mountpoint,
                            "label": c.label,
                        }
                        for c in disk.children
                    ],
                }
            )

    real_disks = [d for d in disk_summaries]
    if not real_disks:
        warnings.append("No disks were visible to lsblk. The plan is based on the current OS only.")

    other_os = [s for s in systems if s.name not in {"EFI system partition"}]
    if choice == CHOICE_DUAL:
        boot_menu = ["SiOS", "Your old OS"]
        steps = [
            "Keep the existing operating system partitions.",
            "Find free space, or shrink the largest safe partition if needed.",
            "Create a SiOS root filesystem and install the base system.",
            "Install a boot menu with two entries: SiOS, and Your old OS.",
            "Reboot into SiOS for first-boot hardware setup.",
        ]
        if len(other_os) <= 1 and not any(s.source == "os-prober" for s in systems):
            warnings.append(
                "No second operating system was positively identified. "
                "Dual-boot will keep the current system if it is still present at install time."
            )
    else:
        boot_menu = ["SiOS"]
        steps = [
            "Confirm the replace choice (this is the only extra confirmation).",
            "Use the selected disk for SiOS only.",
            "Install the base system and a boot menu that shows SiOS.",
            "Reboot into SiOS for first-boot hardware setup.",
        ]
        warnings.append("Replace removes other operating systems on the target disk.")

    if dry_run:
        steps.insert(0, "Dry run: print this plan and do not change any disk.")
    else:
        steps.insert(0, "REAL MODE requested.")

    return InstallPlan(
        choice=choice,
        disks=disk_summaries,
        detected_os=[asdict(s) for s in systems],
        boot_menu=boot_menu,
        steps=steps,
        warnings=warnings,
        dry_run=dry_run,
    )


def format_plan(plan: InstallPlan) -> str:
    lines = [
        "SiOS installer",
        "",
        QUESTION,
        f"Choice: {'Install SiOS alongside your current OS' if plan.choice == CHOICE_DUAL else 'Replace everything with SiOS only'}",
        f"Mode: {'dry-run (no disks will be changed)' if plan.dry_run else 'REAL'}",
        "",
        "Detected operating systems:",
    ]
    if plan.detected_os:
        for item in plan.detected_os:
            device = f" on {item['device']}" if item.get("device") else ""
            lines.append(f"  - {item['name']}{device} ({item['source']})")
    else:
        lines.append("  - none identified")
    lines.append("")
    lines.append("Disks:")
    if plan.disks:
        for disk in plan.disks:
            lines.append(f"  - {disk['name']} ({disk['size']})")
            for part in disk.get("partitions") or []:
                mount = f", mounted at {part['mountpoint']}" if part.get("mountpoint") else ""
                fstype = f", {part['fstype']}" if part.get("fstype") else ""
                lines.append(f"      {part['name']} {part['size']}{fstype}{mount}")
    else:
        lines.append("  - none visible")
    lines.append("")
    lines.append("Plan:")
    for i, step in enumerate(plan.steps, 1):
        lines.append(f"  {i}. {step}")
    lines.append("")
    lines.append("Boot menu after install:")
    for entry in plan.boot_menu:
        lines.append(f"  - {entry}")
    if plan.warnings:
        lines.append("")
        lines.append("Notes:")
        for warning in plan.warnings:
            lines.append(f"  - {warning}")
    return "\n".join(lines)


def execute_plan(plan: InstallPlan, *, real: bool = False, understand: bool = False) -> str:
    """Apply a plan. Real disk writes are refused in this skeleton."""
    if not real:
        return format_plan(plan) + "\n\nDry run complete. No disks were changed."
    if not understand:
        return (
            "Real mode needs --i-understand-this-will-modify-disks. "
            "No disks were changed."
        )
    if os.geteuid() != 0:
        return "Real mode must run as root. No disks were changed."
    return (
        "Real disk installation is not enabled in this skeleton. "
        "The planner can show the dual-boot or replace plan, but it will not "
        "partition disks yet. No disks were changed."
    )
