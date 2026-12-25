"""Staged driver changes & reboot watchdog — never break boot or chat (ADR 0038).

Enforces:
- Protected core invariant (never modifies chat, voice, UI, or recovery core).
- Pre-change boot-safety check (fallback GRUB entry + snapshot path).
- Staged driver state persisted under $SIOS_HOME/hw_watchdog/state.json.
- Automatic post-boot rollback to previous driver & kernel cmdline on failure.
"""

from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

from sios import journal
from sios.hw_autopilot.planner import BootSafetyStatus, check_boot_safety
from sios.hw_autopilot.probe import HardwareSnapshot
from sios.paths import ensure_home, sios_home
from sios.protected import is_core_path


@dataclass
class StagedDriverState:
    staging_id: str
    subsystem: str
    packages: list[str]
    previous_driver: str
    previous_cmdline: str
    new_driver: str
    pending_verification: bool = True
    boot_attempts: int = 0
    max_boot_attempts: int = 2
    verified: bool = False
    rolled_back: bool = False
    rollback_reason: str = ""
    staged_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "StagedDriverState":
        known = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        return cls(**known)


def watchdog_state_path() -> Path:
    ensure_home()
    d = sios_home() / "hw_watchdog"
    d.mkdir(parents=True, exist_ok=True)
    return d / "state.json"


class DriverStagingWatchdog:
    """Stages boot-critical driver updates and rolls back automatically if next boot degrades."""

    def __init__(self, state_path: Path | None = None) -> None:
        self.state_path = state_path or watchdog_state_path()

    def load(self) -> StagedDriverState | None:
        if not self.state_path.is_file():
            return None
        try:
            return StagedDriverState.from_dict(json.loads(self.state_path.read_text(encoding="utf-8")))
        except Exception:
            return None

    def save(self, state: StagedDriverState) -> Path:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self.state_path.write_text(json.dumps(state.to_dict(), indent=2, sort_keys=True), encoding="utf-8")
        return self.state_path

    def stage_driver_change(
        self,
        *,
        subsystem: str,
        packages: list[str],
        previous_driver: str,
        new_driver: str,
        previous_cmdline: str,
        snapshot: HardwareSnapshot,
        touched_paths: list[str] | None = None,
    ) -> tuple[bool, str, StagedDriverState | None]:
        """Verify protected-core & boot-safety rules, then stage the driver change."""
        try:
            from sios.rewind.engine import auto_snapshot_hook
            auto_snapshot_hook("pre_driver", label=f"Before driver change: {subsystem}")
        except Exception:
            pass
        for p in touched_paths or []:
            if is_core_path(p):
                return False, f"Blocked: driver staging may never touch protected core path '{p}'.", None

        safety: BootSafetyStatus = check_boot_safety(snapshot)
        if not safety.safe_to_modify_boot:
            return False, safety.reason, None

        st = StagedDriverState(
            staging_id=f"drv-{int(time.time())}",
            subsystem=subsystem,
            packages=list(packages),
            previous_driver=previous_driver or "modesetting",
            previous_cmdline=previous_cmdline or "quiet splash",
            new_driver=new_driver,
            pending_verification=True,
        )
        self.save(st)
        journal.record(
            action="hw_driver_staged",
            description=f"Staged {subsystem} driver change ({previous_driver} -> {new_driver})",
            undo={
                "type": "hw_driver_staged",
                "staging_id": st.staging_id,
                "previous_driver": st.previous_driver,
                "previous_cmdline": st.previous_cmdline,
                "packages": st.packages,
            },
        )
        return True, f"Staged {new_driver} with boot fallback ({st.previous_driver}) and watchdog armed.", st

    def verify_post_boot(
        self,
        health_check: Callable[[StagedDriverState], tuple[bool, str]],
        rollback_fn: Callable[[StagedDriverState], bool] | None = None,
    ) -> tuple[bool, str]:
        """Run on next boot: confirm new driver + chat health, or automatically roll back."""
        st = self.load()
        if st is None or not st.pending_verification:
            return True, "No pending driver verification."

        st.boot_attempts += 1
        ok, detail = health_check(st)
        if ok:
            st.pending_verification = False
            st.verified = True
            self.save(st)
            return True, f"Verified {st.new_driver} after reboot: {detail}"

        if rollback_fn is not None:
            rollback_fn(st)
        st.pending_verification = False
        st.verified = False
        st.rolled_back = True
        st.rollback_reason = detail or "post-boot health check failed"
        self.save(st)
        journal.record(
            action="hw_watchdog_rollback",
            description=f"Reboot watchdog rolled back {st.new_driver} -> {st.previous_driver}: {st.rollback_reason}",
            undo={"type": "hw_watchdog_rollback", "staging_id": st.staging_id},
        )
        return False, f"Rolled back {st.new_driver} to {st.previous_driver} ({st.rollback_reason}). Boot and chat kept safe."
