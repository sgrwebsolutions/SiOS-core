"""Plain-English Battery, Thermal & Startup Speed Advisor (ADR 0120).

100%-read-only, zero-sudo advisor that inspects Linux sysfs power supply and
thermal sensors plus /proc/uptime, /proc/loadavg, and user autostart .desktop
entries. Works gracefully on laptops, desktops, and headless VMs/containers,
accepting optional sys_root / proc_root / home_dir overrides for deterministic
unit testing.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _read_text_safe(path: Path) -> str | None:
    try:
        if not path.is_file():
            return None
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None


def _read_float_safe(path: Path) -> float | None:
    raw = _read_text_safe(path)
    if raw is None or raw == "":
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def _read_int_safe(path: Path) -> int | None:
    raw = _read_text_safe(path)
    if raw is None or raw == "":
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def _format_uptime(seconds: float) -> str:
    total = max(0, int(seconds))
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    parts: list[str] = []
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    if minutes:
        parts.append(f"{minutes}m")
    if not parts:
        parts.append(f"{secs}s")
    return " ".join(parts)


def _inspect_battery(sys_path: Path) -> dict[str, Any]:
    ps_dir = sys_path / "class" / "power_supply"
    batteries: list[dict[str, Any]] = []
    ac_online: bool | None = None

    if ps_dir.is_dir():
        try:
            entries = sorted(ps_dir.iterdir(), key=lambda p: p.name)
        except OSError:
            entries = []

        for entry in entries:
            if not entry.is_dir():
                continue
            name = entry.name
            ps_type = (_read_text_safe(entry / "type") or "").lower()

            if name.startswith(("AC", "ADP")) or ps_type == "mains":
                online = _read_int_safe(entry / "online")
                if online is not None:
                    ac_online = bool(online == 1)
                continue

            if not (name.startswith("BAT") or ps_type == "battery"):
                continue

            status = _read_text_safe(entry / "status") or "Unknown"
            capacity = _read_float_safe(entry / "capacity")

            energy_full = _read_float_safe(entry / "energy_full")
            energy_design = _read_float_safe(entry / "energy_full_design")
            energy_now = _read_float_safe(entry / "energy_now")

            charge_full = _read_float_safe(entry / "charge_full")
            charge_design = _read_float_safe(entry / "charge_full_design")
            charge_now = _read_float_safe(entry / "charge_now")

            if capacity is None:
                if energy_now is not None and energy_full and energy_full > 0:
                    capacity = round(min(100.0, max(0.0, (energy_now / energy_full) * 100.0)), 1)
                elif charge_now is not None and charge_full and charge_full > 0:
                    capacity = round(min(100.0, max(0.0, (charge_now / charge_full) * 100.0)), 1)
            else:
                capacity = round(min(100.0, max(0.0, capacity)), 1)

            health_pct: float | None = None
            if energy_full is not None and energy_design and energy_design > 0:
                health_pct = round(min(100.0, max(0.0, (energy_full / energy_design) * 100.0)), 1)
            elif charge_full is not None and charge_design and charge_design > 0:
                health_pct = round(min(100.0, max(0.0, (charge_full / charge_design) * 100.0)), 1)

            cycle_count = _read_int_safe(entry / "cycle_count")
            if cycle_count is not None and cycle_count < 0:
                cycle_count = None

            power_w: float | None = None
            power_now = _read_float_safe(entry / "power_now")
            if power_now is not None and power_now >= 0:
                power_w = round(power_now / 1_000_000.0, 2)
            else:
                current_now = _read_float_safe(entry / "current_now")
                voltage_now = _read_float_safe(entry / "voltage_now")
                if current_now is not None and voltage_now is not None and current_now >= 0 and voltage_now > 0:
                    power_w = round((current_now * voltage_now) / 1_000_000_000_000.0, 2)

            batteries.append(
                {
                    "name": name,
                    "status": status,
                    "charge_pct": capacity,
                    "health_pct": health_pct,
                    "cycle_count": cycle_count,
                    "power_watts": power_w,
                }
            )

    if not batteries:
        return {
            "present": False,
            "ac_online": ac_online,
            "charge_pct": None,
            "status": "AC only" if ac_online else "No battery detected",
            "health_pct": None,
            "cycle_count": None,
            "power_watts": None,
            "verdict": "Desktop / AC only",
            "summary": "No laptop battery detected — running on desktop or AC power.",
            "batteries": [],
        }

    primary = batteries[0]
    health = primary["health_pct"]
    if health is not None and health < 80.0:
        verdict = "Aging"
    else:
        verdict = "Healthy"

    parts: list[str] = []
    if primary["charge_pct"] is not None:
        parts.append(f"{primary['charge_pct']:.0f}% ({primary['status']})")
    else:
        parts.append(primary["status"])
    if health is not None:
        parts.append(f"health {health:.0f}%")
    if primary["power_watts"] is not None:
        parts.append(f"{primary['power_watts']:.1f} W draw")
    if primary["cycle_count"] is not None:
        parts.append(f"{primary['cycle_count']} cycles")

    return {
        "present": True,
        "ac_online": ac_online,
        "charge_pct": primary["charge_pct"],
        "status": primary["status"],
        "health_pct": health,
        "cycle_count": primary["cycle_count"],
        "power_watts": primary["power_watts"],
        "verdict": verdict,
        "summary": f"Battery {verdict.lower()}: " + ", ".join(parts) + ".",
        "batteries": batteries,
    }


def _parse_temp_c(raw_val: float | None) -> float | None:
    if raw_val is None:
        return None
    temp_c = raw_val / 1000.0 if abs(raw_val) > 200.0 else raw_val
    if temp_c <= 0.0 or temp_c > 150.0:
        return None
    return round(temp_c, 1)


def _inspect_thermals(sys_path: Path) -> dict[str, Any]:
    zones: list[dict[str, Any]] = []

    thermal_dir = sys_path / "class" / "thermal"
    if thermal_dir.is_dir():
        try:
            entries = sorted(thermal_dir.iterdir(), key=lambda p: p.name)
        except OSError:
            entries = []
        for entry in entries:
            if not entry.name.startswith("thermal_zone") or not entry.is_dir():
                continue
            temp_c = _parse_temp_c(_read_float_safe(entry / "temp"))
            if temp_c is None:
                continue
            label = _read_text_safe(entry / "type") or entry.name
            zones.append(
                {
                    "id": entry.name,
                    "label": label,
                    "temp_c": temp_c,
                    "source": "thermal_zone",
                }
            )

    hwmon_dir = sys_path / "class" / "hwmon"
    if hwmon_dir.is_dir():
        try:
            hw_entries = sorted(hwmon_dir.iterdir(), key=lambda p: p.name)
        except OSError:
            hw_entries = []
        for hw in hw_entries:
            if not hw.name.startswith("hwmon") or not hw.is_dir():
                continue
            chip_name = _read_text_safe(hw / "name") or hw.name
            try:
                temp_files = sorted(hw.glob("temp*_input"), key=lambda p: p.name)
            except OSError:
                temp_files = []
            for tf in temp_files:
                temp_c = _parse_temp_c(_read_float_safe(tf))
                if temp_c is None:
                    continue
                prefix = tf.name.replace("_input", "")
                sensor_label = _read_text_safe(hw / f"{prefix}_label") or prefix
                zones.append(
                    {
                        "id": f"{hw.name}/{prefix}",
                        "label": f"{chip_name} ({sensor_label})",
                        "temp_c": temp_c,
                        "source": "hwmon",
                    }
                )

    if not zones:
        return {
            "sensor_count": 0,
            "hottest_c": None,
            "hottest_sensor": None,
            "verdict": "No sensors reported",
            "summary": "No hardware temperature sensors reported (common in virtual machines).",
            "zones": [],
        }

    hottest = max(zones, key=lambda z: z["temp_c"])
    hottest_c = float(hottest["temp_c"])
    if hottest_c < 65.0:
        verdict = "Cool"
    elif hottest_c <= 82.0:
        verdict = "Warm"
    else:
        verdict = "Hot"

    return {
        "sensor_count": len(zones),
        "hottest_c": hottest_c,
        "hottest_sensor": hottest["label"],
        "verdict": verdict,
        "summary": (
            f"Thermals are {verdict.lower()}: hottest sensor is {hottest['label']} "
            f"at {hottest_c:.1f} C across {len(zones)} sensor(s)."
        ),
        "zones": zones[:24],
    }


def _parse_desktop_entry(path: Path) -> dict[str, Any] | None:
    raw = _read_text_safe(path)
    if raw is None:
        return None
    in_section = False
    fields: dict[str, str] = {}
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("[") and stripped.endswith("]"):
            in_section = stripped == "[Desktop Entry]"
            continue
        if not in_section or "=" not in stripped:
            continue
        key, val = stripped.split("=", 1)
        key = key.strip()
        if key not in fields:
            fields[key] = val.strip()

    hidden = fields.get("Hidden", "").lower() == "true"
    gnome_enabled = fields.get("X-GNOME-Autostart-enabled", "true").lower() != "false"
    enabled = (not hidden) and gnome_enabled
    name = fields.get("Name") or path.stem
    exec_raw = fields.get("Exec") or ""
    exec_bin = Path(exec_raw.split()[0]).name if exec_raw.split() else ""

    return {
        "file": path.name,
        "name": name,
        "exec_name": exec_bin,
        "enabled": enabled,
    }


def _inspect_startup(proc_path: Path, home_path: Path) -> dict[str, Any]:
    uptime_seconds: float | None = None
    uptime_raw = _read_text_safe(proc_path / "uptime")
    if uptime_raw:
        first = uptime_raw.split()[0]
        try:
            uptime_seconds = round(float(first), 1)
        except ValueError:
            uptime_seconds = None

    load_avg: dict[str, float] | None = None
    load_raw = _read_text_safe(proc_path / "loadavg")
    if load_raw:
        parts = load_raw.split()
        if len(parts) >= 3:
            try:
                load_avg = {
                    "1m": round(float(parts[0]), 2),
                    "5m": round(float(parts[1]), 2),
                    "15m": round(float(parts[2]), 2),
                }
            except ValueError:
                load_avg = None

    autostart_dir = home_path / ".config" / "autostart"
    enabled_apps: list[dict[str, Any]] = []
    disabled_count = 0
    if autostart_dir.is_dir():
        try:
            desktop_files = sorted(autostart_dir.glob("*.desktop"), key=lambda p: p.name)
        except OSError:
            desktop_files = []
        for df in desktop_files:
            if df.is_symlink():
                continue
            parsed = _parse_desktop_entry(df)
            if parsed is None:
                continue
            if parsed["enabled"]:
                enabled_apps.append(parsed)
            else:
                disabled_count += 1

    uptime_human = _format_uptime(uptime_seconds) if uptime_seconds is not None else "Unknown"
    count = len(enabled_apps)
    if count == 0:
        autostart_verdict = "Clean"
    elif count <= 5:
        autostart_verdict = "Light"
    else:
        autostart_verdict = "Heavy"

    load_str = (
        f"load {load_avg['1m']:.2f} / {load_avg['5m']:.2f} / {load_avg['15m']:.2f}"
        if load_avg
        else "load unavailable"
    )
    summary = (
        f"Up for {uptime_human} ({load_str}); "
        f"{count} enabled autostart app(s) ({autostart_verdict.lower()})."
    )

    return {
        "uptime_seconds": uptime_seconds,
        "uptime_human": uptime_human,
        "load_avg": load_avg,
        "autostart_enabled_count": count,
        "autostart_disabled_count": disabled_count,
        "autostart_verdict": autostart_verdict,
        "autostart_apps": enabled_apps[:50],
        "summary": summary,
    }


def _build_recommendations(
    battery: dict[str, Any],
    thermals: dict[str, Any],
    startup: dict[str, Any],
) -> list[str]:
    recs: list[str] = []
    if battery.get("verdict") == "Aging":
        recs.append(
            "Your battery capacity is below 80% of its original design. Switch to the 'eco' power profile and lower screen brightness when unplugged."
        )
    elif battery.get("present") and str(battery.get("status", "")).lower() == "discharging":
        pct = battery.get("charge_pct")
        if pct is not None and pct <= 25.0:
            recs.append(
                "Battery charge is low — plug in soon or switch to the 'eco' power profile to stretch runtime."
            )

    t_verdict = thermals.get("verdict")
    if t_verdict == "Hot":
        recs.append(
            "Your PC is running hot (> 82 C). Check that air vents are clear, close heavy background apps, or switch to the 'eco' power profile."
        )
    elif t_verdict == "Warm":
        recs.append(
            "Temperatures are warm (65-82 C). Normal under heavy work; if fans stay loud while idle, check Health & Activity for busy apps."
        )

    if int(startup.get("autostart_enabled_count") or 0) > 5:
        recs.append(
            f"You have {startup['autostart_enabled_count']} apps launching automatically at login. Disabling unused ones in ~/.config/autostart speeds up boot."
        )

    if not recs:
        recs.append(
            "Power, temperatures, and startup apps all look healthy — no action needed right now."
        )
    return recs


def get_power_startup_report(
    sys_root: Path | str | None = None,
    home_dir: Path | str | None = None,
    proc_root: Path | str | None = None,
) -> dict[str, Any]:
    """Return a read-only plain-English Battery, Thermal & Startup Speed report."""
    sys_path = Path(sys_root).expanduser() if sys_root is not None else Path("/sys")
    proc_path = Path(proc_root).expanduser() if proc_root is not None else Path("/proc")
    home_path = Path(home_dir).expanduser() if home_dir is not None else Path.home()

    battery = _inspect_battery(sys_path)
    thermals = _inspect_thermals(sys_path)
    startup = _inspect_startup(proc_path, home_path)
    recommendations = _build_recommendations(battery, thermals, startup)

    b_verdict = battery["verdict"]
    t_verdict = thermals["verdict"]
    s_count = startup["autostart_enabled_count"]

    if t_verdict == "Hot":
        headline = f"Running hot ({thermals['hottest_c']:.1f} C) — check vents or switch to eco mode."
    elif b_verdict == "Aging":
        headline = f"Battery is aging ({battery['health_pct']:.0f}% health); thermals are {t_verdict.lower()}."
    elif s_count > 5:
        headline = f"Battery/power: {b_verdict}; thermals: {t_verdict}; {s_count} startup apps may slow login."
    else:
        headline = f"Power: {b_verdict} | Thermals: {t_verdict} | Startup: {s_count} autostart app(s)."

    return {
        "ok": True,
        "checked_at": _utc_now(),
        "headline": headline,
        "battery": battery,
        "thermals": thermals,
        "startup": startup,
        "recommendations": recommendations,
    }
