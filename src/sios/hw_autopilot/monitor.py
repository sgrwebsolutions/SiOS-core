"""Proactive boot & hot-plug (udev) Hardware Autopilot monitor (ADR 0038).

- Silently fixes safe issues automatically (rfkill unblock, unmute, wrong audio
  sink, reconnect saved Wi-Fi, regdom, hybrid offload).
- Never auto-applies risky changes (proprietary drivers, kernel modules, or
  anything requiring a reboot): queues them for calm user approval.
- Healthy machine => 0 actions taken.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

from sios.hw_autopilot.inventory import (
    DeepHardwareSnapshot,
    HardwareDiagnosis,
    diagnose_hardware,
)
from sios.hw_autopilot.recipes import (
    HardwareExecutor,
    RecipeOutcome,
    RecipePlan,
    apply_and_verify_recipe,
    plan_issue_fix,
)
from sios.hw_autopilot.watchdog import DriverStagingWatchdog


@dataclass
class AutopilotPassReport:
    trigger: str  # boot | udev_hotplug | on_demand
    healthy: bool
    auto_applied: list[RecipeOutcome] = field(default_factory=list)
    needs_approval: list[RecipePlan] = field(default_factory=list)
    advisories: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "trigger": self.trigger,
            "healthy": self.healthy,
            "auto_applied": [a.to_dict() for a in self.auto_applied],
            "needs_approval": [p.to_dict() for p in self.needs_approval],
            "advisories": list(self.advisories),
        }


class ProactiveHardwareAutopilot:
    """Runs silently on boot or udev hot-plug and separates safe_auto from ask_user fixes."""

    def __init__(self, *, lang: str = "en", watchdog: DriverStagingWatchdog | None = None) -> None:
        self.lang = lang
        self.watchdog = watchdog or DriverStagingWatchdog()

    def run_pass(
        self,
        executor: HardwareExecutor,
        *,
        trigger: str = "boot",
        subsystem_filter: str | None = None,
        allow_ask_user: bool = False,
    ) -> AutopilotPassReport:
        snap = executor.current_snapshot()
        diag: HardwareDiagnosis = diagnose_hardware(snap)
        issues = [
            i for i in diag.issues
            if subsystem_filter is None or i.subsystem == subsystem_filter
        ]

        if not issues:
            return AutopilotPassReport(trigger=trigger, healthy=True)

        report = AutopilotPassReport(trigger=trigger, healthy=diag.healthy)
        for issue in issues:
            plan = plan_issue_fix(issue, executor.current_snapshot(), lang=self.lang)
            if issue.severity == "info":
                report.advisories.append(issue.explain(self.lang))
                continue
            if issue.risk == "safe_auto" and not issue.requires_reboot and not issue.touches_boot_critical:
                outcome = apply_and_verify_recipe(plan, executor, watchdog=self.watchdog)
                report.auto_applied.append(outcome)
            elif allow_ask_user:
                outcome = apply_and_verify_recipe(plan, executor, watchdog=self.watchdog)
                report.auto_applied.append(outcome)
            else:
                report.needs_approval.append(plan)
        return report

    def handle_udev_event(
        self,
        event: dict[str, str],
        executor: HardwareExecutor,
    ) -> AutopilotPassReport:
        """React to a udev hot-plug event (USB printer/webcam/Bluetooth/phone tethering/headphones)."""
        action = (event.get("ACTION") or "").lower()
        if action not in ("add", "change", "bind"):
            return AutopilotPassReport(trigger="udev_hotplug", healthy=True)
        sub = (event.get("SUBSYSTEM") or "").lower()
        modalias = event.get("MODALIAS", "")
        snap = executor.current_snapshot()
        if modalias and modalias not in snap.sysfs_modaliases:
            snap.sysfs_modaliases.append(modalias)
        if sub == "net" and "usb" in (event.get("DEVPATH") or "").lower():
            snap.usb_tether_available = True
            snap.online = True
        sub_filter = None
        if sub in ("sound", "audio"):
            sub_filter = "sound"
        elif sub == "bluetooth":
            sub_filter = "bluetooth"
        return self.run_pass(executor, trigger="udev_hotplug", subsystem_filter=sub_filter)
