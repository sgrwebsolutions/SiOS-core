"""Goal Engine plan builder & boot-safety guard for Hardware Autopilot (ADR 0025)."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

from sios.goals.schema import GoalIntent, GoalPlan, PlanStep
from sios.hw_autopilot.probe import DriverFinding, HardwareSnapshot


@dataclass
class BootSafetyStatus:
    safe_to_modify_boot: bool
    has_boot_fallback: bool
    has_snapshot_path: bool
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def check_boot_safety(snapshot: HardwareSnapshot) -> BootSafetyStatus:
    """Verify that a boot fallback entry AND a snapshot/rollback path exist before kernel/GPU changes."""
    has_fb = bool(snapshot.boot_fallback_ready)
    has_snap = bool(snapshot.snapshot_capable)
    if has_fb and has_snap:
        return BootSafetyStatus(
            safe_to_modify_boot=True,
            has_boot_fallback=True,
            has_snapshot_path=True,
            reason="Verified GRUB fallback boot entry and snapshot rollback path are available.",
        )
    missing = []
    if not has_fb:
        missing.append("verified boot fallback entry")
    if not has_snap:
        missing.append("snapshot/rollback path")
    return BootSafetyStatus(
        safe_to_modify_boot=False,
        has_boot_fallback=has_fb,
        has_snapshot_path=has_snap,
        reason=f"Boot-critical driver change blocked: missing {' and '.join(missing)}. SiOS will never risk breaking boot.",
    )


def build_driver_plan(
    findings: list[DriverFinding],
    snapshot: HardwareSnapshot,
) -> GoalPlan:
    """Turn hardware autopilot findings into a Goal Engine plan with boot-safety guards and journal undo."""
    intent = GoalIntent(
        goal_id="hardware_autopilot",
        raw_text="Install missing drivers and firmware",
        target="hardware drivers",
        end_state="All detected GPUs, Wi-Fi, Bluetooth, audio, printers, and scanners have working drivers",
        required_capabilities=[f"driver_{f.category}" for f in findings],
        ready_title="Hardware drivers and firmware are up to date.",
        ready_primary_label="Done",
        ready_secondary_label="Later",
    )

    if not findings:
        return GoalPlan(
            intent=intent,
            steps=[],
            already_satisfied=["All detected hardware already has appropriate drivers and firmware."],
        )

    steps: list[PlanStep] = []
    warnings: list[str] = []
    blockers: list[str] = []

    needs_nonfree = any(f.requires_nonfree for f in findings)
    needs_boot_guard = any(f.touches_boot_critical for f in findings)
    boot_safety = check_boot_safety(snapshot)

    if needs_nonfree:
        steps.append(
            PlanStep(
                id="hw.enable-nonfree",
                capability="apt_nonfree",
                recipe_id="apt.enable-nonfree",
                title="Enable contrib, non-free, and non-free-firmware repositories",
                working_text="Enabling Debian firmware and driver repositories…",
                action="apt_repo_component",
                params={"components": ["contrib", "non-free", "non-free-firmware"]},
                undoable=True,
            )
        )

    if needs_boot_guard:
        if not boot_safety.safe_to_modify_boot:
            blockers.append(boot_safety.reason)
        else:
            steps.append(
                PlanStep(
                    id="hw.pre-driver-snapshot",
                    capability="boot_safety",
                    recipe_id="hw.pre-driver-snapshot",
                    title="Create pre-driver rollback snapshot and verify fallback boot entry",
                    working_text="Saving rollback snapshot before touching GPU/kernel drivers…",
                    action="hardware_advisory",
                    params={
                        "message": boot_safety.reason,
                        "snapshot_label": "pre-driver-autopilot",
                        "keep_boot_fallback": True,
                    },
                    undoable=False,
                )
            )

    for idx, f in enumerate(findings):
        if f.touches_boot_critical and not boot_safety.safe_to_modify_boot:
            warnings.append(f"Skipped boot-critical driver ({', '.join(f.recommended_packages)}) because rollback safety check failed.")
            continue
        steps.append(
            PlanStep(
                id=f"hw.install-{f.category}-{idx}",
                capability=f"driver_{f.category}",
                recipe_id=f"hw.driver.{f.category}",
                title=f"Install {f.category} driver/firmware: {', '.join(f.recommended_packages)}",
                working_text=f"Installing {', '.join(f.recommended_packages)}…",
                action="apt_install",
                params={"packages": list(f.recommended_packages)},
                requires_confirmation=f.touches_boot_critical,
                confirmation_reason=(
                    f"{f.reason} A pre-change rollback snapshot and safe fallback boot entry are kept."
                    if f.touches_boot_critical
                    else ""
                ),
                requires_reboot=f.touches_boot_critical,
                undoable=True,
            )
        )

    return GoalPlan(
        intent=intent,
        steps=steps,
        warnings=warnings,
        blockers=blockers,
    )
