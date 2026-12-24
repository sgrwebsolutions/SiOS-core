"""The comfort budget: how much of the machine the AI may use right now.

A slice of the machine is always reserved for the user (headroom). The
AI's share shrinks when the user is active, the machine is hot, on
battery, short on memory or under pressure, and grows when the machine is
idle and plugged in. Modes: quiet, balanced (default), turbo.
"""

from __future__ import annotations

import json
import math
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from sios.comfort import MODES
from sios.comfort.sensors import Reading

# Reserved headroom as a fraction of cores, per mode (at least one core when possible).
HEADROOM = {"quiet": 0.5, "balanced": 0.25, "turbo": 0.125}


@dataclass
class Budget:
    mode: str
    cores: int
    reserved_cores: int  # headroom the AI never touches
    ai_cores: int  # cores the AI may use right now
    background_cores: int
    background_allowed: bool
    background_slots: int  # parallel background jobs allowed
    priority: str  # "normal" or "low" scheduling priority for background work
    memory_tight: bool
    reasons: list[str] = field(default_factory=list)
    reading: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def get_mode(home: Path | None = None) -> str:
    import os

    env = os.environ.get("SIOS_COMFORT")
    if env in MODES:
        return env
    if home is None:
        from sios.paths import sios_home

        home = sios_home()
    try:
        mode = json.loads((Path(home) / "comfort.json").read_text(encoding="utf-8")).get("mode")
    except (OSError, ValueError, AttributeError):
        mode = None
    return mode if mode in MODES else "balanced"


def set_mode(mode: str, home: Path | None = None) -> None:
    if mode not in MODES:
        raise ValueError(f"mode must be one of {', '.join(MODES)}")
    if home is None:
        from sios.paths import sios_home

        home = sios_home()
    Path(home).mkdir(parents=True, exist_ok=True)
    (Path(home) / "comfort.json").write_text(json.dumps({"mode": mode}) + "\n", encoding="utf-8")


def compute(reading: Reading, mode: str = "balanced") -> Budget:
    if mode not in MODES:
        mode = "balanced"
    cores = max(1, int(reading.cores or 1))
    reserved = 0 if cores == 1 else max(1, math.ceil(cores * HEADROOM[mode]))
    usable = max(1, cores - reserved)
    share = 1.0
    reasons: list[str] = []

    if reading.user_active:
        share *= {"quiet": 0.35, "balanced": 0.5, "turbo": 0.75}[mode]
        reasons.append("you're typing" if (reading.idle_seconds or 0) < 10 else "you're using the computer")
    # Other programs busy: keep out of their way too.
    others = reading.cpu_busy * cores
    if not reading.user_active and reading.load1 > cores * 0.8:
        share *= 0.6
        reasons.append("other programs are busy")
    hot = reading.temperature_c
    if hot is not None and hot >= 90:
        share *= 0.3
        reasons.append("the computer is very hot")
    elif hot is not None and hot >= 80:
        share *= 0.6
        reasons.append("the computer is warm")
    if reading.on_battery:
        share *= 0.5 if mode != "turbo" else 0.75
        reasons.append("running on battery")
        if reading.battery_percent is not None and reading.battery_percent < 20:
            share *= 0.5
            reasons.append("battery is low")
    pressure = max(reading.psi_cpu or 0.0, reading.psi_memory or 0.0)
    if pressure > 40:
        share *= 0.5
        reasons.append("the computer is under heavy load")
    elif pressure > 15:
        share *= 0.75
        reasons.append("the computer is under load")

    mem_frac = reading.mem_available_mb / reading.mem_total_mb if reading.mem_total_mb else 1.0
    memory_tight = mem_frac < 0.15 or reading.swap_used_fraction > 0.5 or (reading.psi_memory or 0) > 20
    if memory_tight:
        reasons.append("memory is tight")

    ai = max(1, min(usable, int(math.floor(usable * share + 1e-9))))
    if mode == "turbo" and not reasons:
        ai = usable

    idle_long = reading.idle_seconds is not None and reading.idle_seconds >= 120
    background_allowed = not reading.user_active and not memory_tight
    if hot is not None and hot >= 85:
        background_allowed = False
    if reading.on_battery and mode == "quiet":
        background_allowed = False
    if pressure > 25:
        background_allowed = False
    bg_share = 1.0 if idle_long or reading.idle_seconds is None else 0.6
    background = max(1, int(ai * bg_share)) if background_allowed else 0
    if background_allowed and mode == "quiet":
        background = max(1, background // 2)
    slots = 0
    if background_allowed:
        slots = 1
        if cores >= 8 and reading.mem_total_mb >= 12000 and (idle_long or not reading.user_active) and mode != "quiet":
            slots = 2
        if cores >= 16 and mode == "turbo":
            slots = 4
    del others
    return Budget(
        mode=mode,
        cores=cores,
        reserved_cores=reserved,
        ai_cores=ai,
        background_cores=background,
        background_allowed=background_allowed,
        background_slots=slots,
        priority="low" if (reading.user_active or mode == "quiet") else "normal",
        memory_tight=memory_tight,
        reasons=reasons,
        reading=reading.to_dict(),
    )


def current(mode: str | None = None) -> Budget:
    from sios.comfort.sensors import sample

    return compute(sample(), mode or get_mode())


def describe(budget: Budget) -> str:
    """One plain sentence for the user."""
    text = f"AI may use {budget.ai_cores} of {budget.cores} cores, keeping {budget.reserved_cores} free for you"
    if budget.reasons:
        text += "; holding back because " + ", ".join(budget.reasons)
    if budget.background_allowed:
        text += f". Background work: allowed ({budget.background_slots} at a time)"
    else:
        why = "you're using the computer" if budget.reading.get("user_active") else "the computer isn't comfortable"
        text += f". Background work: paused because {why}"
    return text + f". Mode: {budget.mode}."
