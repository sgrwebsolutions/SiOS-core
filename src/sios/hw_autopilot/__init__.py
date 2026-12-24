"""Hardware Autopilot for SiOS (ADR 0025): Debian driver/firmware detection & boot-safe Goal plans."""

from sios.hw_autopilot.planner import BootSafetyStatus, build_driver_plan, check_boot_safety
from sios.hw_autopilot.probe import DriverFinding, HardwareSnapshot, collect_live_snapshot, detect_driver_gaps

__all__ = [
    "BootSafetyStatus",
    "DriverFinding",
    "HardwareSnapshot",
    "build_driver_plan",
    "check_boot_safety",
    "collect_live_snapshot",
    "detect_driver_gaps",
]
