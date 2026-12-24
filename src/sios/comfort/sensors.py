"""Cheap, continuous measurements of how the machine feels right now.

Every reader is defensive: a missing sensor returns None and the budget
treats it as "no signal". Tests inject fake readings through the
SIOS_COMFORT_FAKE environment variable (a JSON file).
"""

from __future__ import annotations

import ctypes
import json
import os
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any


@dataclass
class Reading:
    cores: int = 1
    cpu_busy: float = 0.0  # fraction 0..1 since the previous sample
    load1: float = 0.0
    mem_total_mb: float = 0.0
    mem_available_mb: float = 0.0
    swap_used_fraction: float = 0.0
    psi_cpu: float | None = None  # "some avg10" percentages
    psi_memory: float | None = None
    psi_io: float | None = None
    disk_busy: float | None = None  # fraction 0..1
    temperature_c: float | None = None
    on_battery: bool | None = None  # None = no battery / unknown
    battery_percent: float | None = None
    idle_seconds: float | None = None  # time since last keyboard/mouse input
    user_active: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _read(path: str | Path) -> str | None:
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


class Sensors:
    """Keeps the previous CPU and disk counters so usage is a delta."""

    def __init__(self, proc: str = "/proc", sysfs: str = "/sys") -> None:
        self.proc = Path(proc)
        self.sysfs = Path(sysfs)
        self._cpu_prev: tuple[int, int] | None = None
        self._disk_prev: tuple[float, int] | None = None
        self._irq_prev: int | None = None

    # ------------------------------------------------------------ cpu
    def _cpu_times(self) -> tuple[int, int] | None:
        text = _read(self.proc / "stat")
        if not text:
            return None
        try:
            values = [int(x) for x in text.splitlines()[0].split()[1:]]
        except ValueError:
            return None
        idle = values[3] + (values[4] if len(values) > 4 else 0)
        return sum(values), idle

    def cpu_busy(self) -> float:
        now = self._cpu_times()
        if now is None:
            return 0.0
        prev = self._cpu_prev
        if prev is None:
            time.sleep(0.1)
            prev, now = now, self._cpu_times() or now
        self._cpu_prev = now
        total = now[0] - prev[0]
        idle = now[1] - prev[1]
        if total <= 0:
            return 0.0
        return max(0.0, min(1.0, 1.0 - idle / total))

    # ------------------------------------------------------------ memory
    def memory(self) -> tuple[float, float, float]:
        info: dict[str, float] = {}
        for line in (_read(self.proc / "meminfo") or "").splitlines():
            key, _, rest = line.partition(":")
            try:
                info[key] = float(rest.split()[0]) / 1024.0
            except (IndexError, ValueError):
                continue
        total = info.get("MemTotal", 0.0)
        avail = info.get("MemAvailable", total)
        swap_total = info.get("SwapTotal", 0.0)
        swap_used = swap_total - info.get("SwapFree", swap_total)
        return total, avail, (swap_used / swap_total if swap_total > 0 else 0.0)

    def psi(self, kind: str) -> float | None:
        text = _read(self.proc / "pressure" / kind)
        if not text:
            return None
        for line in text.splitlines():
            if line.startswith("some"):
                for part in line.split():
                    if part.startswith("avg10="):
                        try:
                            return float(part.split("=")[1])
                        except ValueError:
                            return None
        return None

    # ------------------------------------------------------------ disk
    def disk_busy(self) -> float | None:
        text = _read(self.proc / "diskstats")
        if not text:
            return None
        busy_ms = 0
        for line in text.splitlines():
            f = line.split()
            if len(f) < 13:
                continue
            name = f[2]
            if name.startswith(("loop", "ram", "dm-")):
                continue
            if name[-1].isdigit() and not name.startswith(("nvme", "mmcblk")):
                continue  # partitions
            try:
                busy_ms += int(f[12])
            except ValueError:
                continue
        now = time.monotonic()
        prev = self._disk_prev
        self._disk_prev = (now, busy_ms)
        if prev is None or now - prev[0] <= 0:
            return None
        return max(0.0, min(1.0, (busy_ms - prev[1]) / ((now - prev[0]) * 1000.0)))

    # ------------------------------------------------------------ thermal / power
    def temperature(self) -> float | None:
        temps: list[float] = []
        for base in (self.sysfs / "class" / "thermal", self.sysfs / "class" / "hwmon"):
            if not base.is_dir():
                continue
            for path in list(base.glob("thermal_zone*/temp")) + list(base.glob("hwmon*/temp*_input")):
                try:
                    value = float((_read(path) or "").strip()) / 1000.0
                except ValueError:
                    continue
                if 0 < value < 150:
                    temps.append(value)
        return max(temps) if temps else None

    def battery(self) -> tuple[bool | None, float | None]:
        base = self.sysfs / "class" / "power_supply"
        if not base.is_dir():
            return None, None
        on_battery: bool | None = None
        percent: float | None = None
        saw_battery = False
        for supply in base.iterdir():
            kind = (_read(supply / "type") or "").strip()
            if kind == "Battery":
                saw_battery = True
                status = (_read(supply / "status") or "").strip().lower()
                if status:
                    on_battery = status == "discharging"
                try:
                    percent = float((_read(supply / "capacity") or "").strip())
                except ValueError:
                    pass
            elif kind in {"Mains", "USB", "ADP"} and (_read(supply / "online") or "").strip() == "1":
                on_battery = False
        if not saw_battery:
            return None, None
        return on_battery, percent

    # ------------------------------------------------------------ user activity
    def x_idle_seconds(self) -> float | None:
        if not os.environ.get("DISPLAY"):
            return None
        try:
            x11 = ctypes.CDLL("libX11.so.6")
            xss = ctypes.CDLL("libXss.so.1")
        except OSError:
            return None

        class XScreenSaverInfo(ctypes.Structure):
            _fields_ = [
                ("window", ctypes.c_ulong),
                ("state", ctypes.c_int),
                ("kind", ctypes.c_int),
                ("since", ctypes.c_ulong),
                ("idle", ctypes.c_ulong),
                ("event_mask", ctypes.c_ulong),
            ]

        try:
            x11.XOpenDisplay.restype = ctypes.c_void_p
            display = x11.XOpenDisplay(None)
            if not display:
                return None
            xss.XScreenSaverAllocInfo.restype = ctypes.POINTER(XScreenSaverInfo)
            info = xss.XScreenSaverAllocInfo()
            x11.XDefaultRootWindow.restype = ctypes.c_ulong
            x11.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
            root = x11.XDefaultRootWindow(display)
            xss.XScreenSaverQueryInfo.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(XScreenSaverInfo)]
            ok = xss.XScreenSaverQueryInfo(display, root, info)
            idle_ms = info.contents.idle if ok else None
            x11.XFree.argtypes = [ctypes.c_void_p]
            x11.XFree(info)
            x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
            x11.XCloseDisplay(display)
            return idle_ms / 1000.0 if idle_ms is not None else None
        except Exception:
            return None

    def input_interrupts(self) -> int | None:
        text = _read(self.proc / "interrupts")
        if not text:
            return None
        total = 0
        found = False
        for line in text.splitlines():
            low = line.lower()
            if any(k in low for k in ("i8042", "keyboard", "mouse", "touchpad")):
                found = True
                for part in line.split()[1:]:
                    if part.isdigit():
                        total += int(part)
                    else:
                        break
        return total if found else None

    def idle(self) -> float | None:
        idle = self.x_idle_seconds()
        if idle is not None:
            return idle
        irq = self.input_interrupts()
        if irq is None:
            return None
        prev = self._irq_prev
        self._irq_prev = irq
        if prev is not None and irq != prev:
            return 0.0
        return None  # unknown: no recent input seen, but cannot tell how long

    def sample(self) -> Reading:
        fake = os.environ.get("SIOS_COMFORT_FAKE")
        if fake and Path(fake).is_file():
            data = json.loads(Path(fake).read_text(encoding="utf-8"))
            fields = {k: v for k, v in data.items() if k in Reading.__dataclass_fields__}
            reading = Reading(**fields)
            if "user_active" not in data:
                reading.user_active = reading.idle_seconds is not None and reading.idle_seconds < 30
            return reading
        total, avail, swap = self.memory()
        try:
            load1 = os.getloadavg()[0]
        except OSError:
            load1 = 0.0
        on_battery, percent = self.battery()
        idle = self.idle()
        return Reading(
            cores=os.cpu_count() or 1,
            cpu_busy=self.cpu_busy(),
            load1=load1,
            mem_total_mb=total,
            mem_available_mb=avail,
            swap_used_fraction=swap,
            psi_cpu=self.psi("cpu"),
            psi_memory=self.psi("memory"),
            psi_io=self.psi("io"),
            disk_busy=self.disk_busy(),
            temperature_c=self.temperature(),
            on_battery=on_battery,
            battery_percent=percent,
            idle_seconds=idle,
            user_active=idle is not None and idle < 30,
        )


_SENSORS = Sensors()


def sample() -> Reading:
    return _SENSORS.sample()
