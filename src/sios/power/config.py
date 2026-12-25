"""Opt-in consent, lender limits, owner-activity monitor & PrivacyLedger logging
for SiOS Borrow Power from the Network (ADR 0048)."""

from __future__ import annotations

import json
import os
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sios.paths import ensure_home, sios_home


CONSENT_COPY_EN = (
    "Borrow power? Your request goes end-to-end encrypted to a nearby SiOS; "
    "it runs in an isolated ephemeral sandbox and can't see your files."
)


@dataclass
class LenderLimits:
    only_when_idle: bool = True
    only_when_plugged_in: bool = True
    max_cpu_pct: int = 50
    max_gpu_pct: int = 60
    max_temp_c: int = 75
    start_hour: int = 0   # 0..23 (e.g. 22 for night)
    end_hour: int = 24    # 1..24 (e.g. 7 for night -> wraps midnight)
    max_bandwidth_mbps: int = 25

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "LenderLimits":
        known = {k: v for k, v in d.items() if k in cls.__dataclass_fields__}
        return cls(**known)

    def within_hours(self, hour: int | None = None) -> bool:
        h = datetime.now().hour if hour is None else int(hour)
        if self.start_hour == 0 and self.end_hour == 24:
            return True
        if self.start_hour < self.end_hour:
            return self.start_hour <= h < self.end_hour
        # Wraps midnight, e.g. 22..7
        return h >= self.start_hour or h < self.end_hour


@dataclass
class PowerSettings:
    borrow_enabled: bool = False  # Opt-in
    lend_enabled: bool = False    # OFF by default
    limits: LenderLimits = field(default_factory=LenderLimits)

    def to_dict(self) -> dict[str, Any]:
        return {
            "borrow_enabled": self.borrow_enabled,
            "lend_enabled": self.lend_enabled,
            "limits": self.limits.to_dict(),
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "PowerSettings":
        return cls(
            borrow_enabled=bool(d.get("borrow_enabled", False)),
            lend_enabled=bool(d.get("lend_enabled", False)),
            limits=LenderLimits.from_dict(d.get("limits") or {}),
        )


def power_root(base_dir: Path | None = None) -> Path:
    if base_dir is not None:
        base_dir.mkdir(parents=True, exist_ok=True)
        return base_dir
    ensure_home()
    d = sios_home() / "power"
    d.mkdir(parents=True, exist_ok=True)
    return d


def load_power_settings(base_dir: Path | None = None) -> PowerSettings:
    p = power_root(base_dir) / "settings.json"
    if not p.is_file():
        return PowerSettings()
    try:
        return PowerSettings.from_dict(json.loads(p.read_text(encoding="utf-8")))
    except Exception:
        return PowerSettings()


def save_power_settings(st: PowerSettings, base_dir: Path | None = None) -> Path:
    p = power_root(base_dir) / "settings.json"
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(st.to_dict(), indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, p)
    return p


@dataclass
class MachineCondition:
    owner_busy: bool = False
    plugged_in: bool = True
    cpu_pct: float = 10.0
    temp_c: float = 48.0
    hour: int | None = None


class OwnerActivityMonitor:
    """Checks whether lending is allowed right now; pauses instantly if owner is busy."""

    def __init__(self, limits: LenderLimits | None = None, state_file: Path | None = None) -> None:
        self.limits = limits or LenderLimits()
        self.state_file = state_file

    def read_condition(self) -> MachineCondition:
        if self.state_file is not None and self.state_file.is_file():
            try:
                d = json.loads(self.state_file.read_text(encoding="utf-8"))
                return MachineCondition(
                    owner_busy=bool(d.get("owner_busy", False)),
                    plugged_in=bool(d.get("plugged_in", True)),
                    cpu_pct=float(d.get("cpu_pct", 10.0)),
                    temp_c=float(d.get("temp_c", 48.0)),
                    hour=d.get("hour"),
                )
            except Exception:
                pass
        return MachineCondition()

    def can_lend(self) -> tuple[bool, str]:
        cond = self.read_condition()
        if self.limits.only_when_idle and cond.owner_busy:
            return False, "paused_owner_busy"
        if self.limits.only_when_plugged_in and not cond.plugged_in:
            return False, "paused_on_battery"
        if cond.temp_c > self.limits.max_temp_c:
            return False, f"paused_temp_limit ({cond.temp_c}C > {self.limits.max_temp_c}C)"
        if cond.cpu_pct > self.limits.max_cpu_pct:
            return False, f"paused_cpu_limit ({cond.cpu_pct}% > {self.limits.max_cpu_pct}%)"
        if not self.limits.within_hours(cond.hour):
            return False, "paused_outside_allowed_hours"
        return True, "ok"


def record_power_privacy_event(
    *,
    direction: str,  # "borrow" | "lend"
    peer_id: str,
    job_kind: str,
    bytes_sent: int,
    bytes_received: int,
    files_shared: list[str] | None = None,
    encrypted: bool = True,
    base_dir: Path | None = None,
) -> dict[str, Any]:
    """Log every Borrow Power network exchange to power privacy log & Ants PrivacyLedger."""
    entry = {
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "direction": direction,
        "peer_id": peer_id,
        "job_kind": job_kind,
        "bytes_sent": int(bytes_sent),
        "bytes_received": int(bytes_received),
        "files_shared": list(files_shared or []),
        "encrypted": bool(encrypted),
    }
    log_p = power_root(base_dir) / "privacy_log.jsonl"
    with log_p.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, sort_keys=True) + "\n")
    try:
        from sios.ants.ledger import PrivacyLedger
        PrivacyLedger().record_outgoing(
            {"kind": f"power_{direction}", "job_kind": job_kind, "peer_id": peer_id, "files": len(entry["files_shared"])},
            json.dumps(entry, sort_keys=True).encode("utf-8"),
            dest=f"ants-power:{peer_id[:12]}",
        )
    except Exception:
        pass
    try:
        from sios.privacy.ledger import record_egress
        record_egress(
            "power", peer_id, bytes_sent, bytes_received=bytes_received,
            encrypted=encrypted, reason=f"{direction} {job_kind}",
        )
    except Exception:
        pass
    return entry


def read_power_privacy_log(base_dir: Path | None = None) -> list[dict[str, Any]]:
    log_p = power_root(base_dir) / "privacy_log.jsonl"
    if not log_p.is_file():
        return []
    out: list[dict[str, Any]] = []
    for line in log_p.read_text(encoding="utf-8").splitlines():
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out
