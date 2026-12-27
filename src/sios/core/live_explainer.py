"""Plain-English 'What's My PC Doing Right Now?' Live Explainer (ADR 0105).

Turns real, read-only local machine telemetry (zero sudo, graceful degradation
in headless/container hosts) into a friendly, jargon-free 3-line summary plus
a structured plain-English breakdown.

Security:
- Zero sudo, zero subprocesses, zero network calls.
- Process names are sanitized strictly to executable basename / /proc/<pid>/comm
  only — /proc/<pid>/cmdline is NEVER read so secrets/tokens in CLI flags can
  never leak.
"""

from __future__ import annotations

import os
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sios.core.hardware_tuner import get_tuning_profile
from sios.core.workspace_mode import get_interface_mode

_FRIENDLY_APP_NAMES: dict[str, str] = {
    "chrome": "Web browser",
    "chromium": "Web browser",
    "chromium-browser": "Web browser",
    "google-chrome": "Web browser",
    "firefox": "Firefox browser",
    "firefox-esr": "Firefox browser",
    "brave": "Brave browser",
    "python": "Python / SiOS",
    "python3": "Python / SiOS",
    "code": "Code editor",
    "codium": "Code editor",
    "node": "Node.js app",
    "bash": "Terminal shell",
    "zsh": "Terminal shell",
    "sh": "Terminal shell",
    "dash": "Terminal shell",
    "fish": "Terminal shell",
    "ffmpeg": "Video converter",
    "vlc": "Media player",
    "mpv": "Media player",
    "soffice.bin": "Office suite",
    "libreoffice": "Office suite",
    "gimp": "Image editor",
    "blender": "3D studio",
    "steam": "Steam games",
    "obsidian": "Notes app",
    "thunderbird": "Mail app",
    "git": "Git version control",
    "go": "Go compiler",
    "rustc": "Rust compiler",
    "cargo": "Rust build tool",
    "gcc": "C compiler",
    "clang": "C/C++ compiler",
}

_SAFE_COMM_RE = re.compile(r"[^A-Za-z0-9._+-]+")


def sanitize_process_name(raw_name: str) -> str:
    """Sanitize a process name to a safe executable basename only (no paths, no flags)."""
    cleaned = str(raw_name or "").strip()
    if not cleaned:
        return "app"
    # Drop any whitespace-separated arguments if a caller ever passes more than comm
    cleaned = cleaned.split()[0]
    cleaned = os.path.basename(cleaned.replace("\\", "/"))
    cleaned = _SAFE_COMM_RE.sub("", cleaned)[:48]
    return cleaned or "app"


def friendly_app_name(raw_name: str) -> str:
    """Map a sanitized process basename to a plain-English app name."""
    base = sanitize_process_name(raw_name)
    low = base.lower()
    if low in _FRIENDLY_APP_NAMES:
        return _FRIENDLY_APP_NAMES[low]
    # Strip trailing version digits like python3.13 -> python3
    if low.startswith("python3"):
        return "Python / SiOS"
    if low.startswith("chrome"):
        return "Web browser"
    if low.startswith("firefox"):
        return "Firefox browser"
    return base


def _read_cpu_info(proc_root: Path = Path("/proc")) -> dict[str, Any]:
    cores = max(1, int(os.cpu_count() or 1))
    load1 = 0.0
    load5 = 0.0
    available = False
    loadavg = proc_root / "loadavg"
    if loadavg.is_file():
        try:
            parts = loadavg.read_text(encoding="utf-8").strip().split()
            if len(parts) >= 2:
                load1 = float(parts[0])
                load5 = float(parts[1])
                available = True
        except (OSError, ValueError):
            pass
    ratio = load1 / cores
    if ratio < 0.5:
        feel = "relaxed"
        sentence = f"Your processor is relaxed ({cores} core(s), light background load)."
    elif ratio < 1.0:
        feel = "busy"
        sentence = f"Your processor is moderately busy across {cores} core(s)."
    else:
        feel = "working hard"
        sentence = f"Your processor is working hard right now across {cores} core(s)."
    return {
        "available": available,
        "cores": cores,
        "load_1m": round(load1, 2),
        "load_5m": round(load5, 2),
        "load_ratio": round(ratio, 2),
        "feel": feel,
        "plain": sentence,
    }


def _read_memory_info(proc_root: Path = Path("/proc")) -> dict[str, Any]:
    meminfo = proc_root / "meminfo"
    total_kb = 0
    avail_kb = 0
    available = False
    if meminfo.is_file():
        try:
            for line in meminfo.read_text(encoding="utf-8").splitlines():
                if line.startswith("MemTotal:"):
                    total_kb = int(line.split()[1])
                elif line.startswith("MemAvailable:"):
                    avail_kb = int(line.split()[1])
            available = total_kb > 0
        except (OSError, ValueError, IndexError):
            pass
    if not available:
        return {
            "available": False,
            "total_gb": 0.0,
            "used_gb": 0.0,
            "free_gb": 0.0,
            "used_pct": 0.0,
            "feel": "plenty of room",
            "plain": "Memory details are unavailable in this environment.",
        }
    used_kb = max(0, total_kb - avail_kb)
    used_pct = round((used_kb / total_kb) * 100.0, 1)
    total_gb = round(total_kb / (1024 * 1024), 1)
    used_gb = round(used_kb / (1024 * 1024), 1)
    free_gb = round(avail_kb / (1024 * 1024), 1)
    if used_pct < 60.0:
        feel = "plenty of room"
        plain = f"Memory has plenty of room ({used_gb} GB of {total_gb} GB used, {free_gb} GB free)."
    elif used_pct < 82.0:
        feel = "moderate"
        plain = f"Memory use is moderate ({used_gb} GB of {total_gb} GB used, {free_gb} GB free)."
    else:
        feel = "tight"
        plain = f"Memory is getting tight ({used_gb} GB of {total_gb} GB used, only {free_gb} GB free)."
    return {
        "available": True,
        "total_gb": total_gb,
        "used_gb": used_gb,
        "free_gb": free_gb,
        "used_pct": used_pct,
        "feel": feel,
        "plain": plain,
    }


def _read_top_user_apps(
    proc_root: Path = Path("/proc"),
    *,
    uid: int | None = None,
    limit: int = 5,
) -> list[dict[str, Any]]:
    """List top user-owned apps by RSS using ONLY /proc/<pid>/comm and /proc/<pid>/status."""
    target_uid = os.getuid() if uid is None else int(uid)
    grouped: dict[str, dict[str, Any]] = {}
    if not proc_root.is_dir():
        return []
    try:
        entries = list(proc_root.iterdir())
    except OSError:
        return []

    for entry in entries:
        if not entry.name.isdigit():
            continue
        try:
            st = entry.stat()
            if st.st_uid != target_uid:
                continue
            comm_path = entry / "comm"
            status_path = entry / "status"
            raw_comm = comm_path.read_text(encoding="utf-8", errors="replace").strip() if comm_path.is_file() else ""
            rss_kb = 0
            if status_path.is_file():
                for line in status_path.read_text(encoding="utf-8", errors="replace").splitlines():
                    if line.startswith("VmRSS:"):
                        parts = line.split()
                        if len(parts) >= 2:
                            rss_kb = int(parts[1])
                        break
        except (OSError, ValueError):
            continue

        proc_base = sanitize_process_name(raw_comm)
        app_label = friendly_app_name(proc_base)
        bucket = grouped.get(app_label)
        if bucket is None:
            bucket = {
                "name": app_label,
                "process": proc_base,
                "rss_kb": 0,
                "instances": 0,
            }
            grouped[app_label] = bucket
        bucket["rss_kb"] += rss_kb
        bucket["instances"] += 1

    ranked = sorted(grouped.values(), key=lambda x: (-int(x["rss_kb"]), str(x["name"])))[: max(1, limit)]
    result: list[dict[str, Any]] = []
    for item in ranked:
        mb = round(int(item["rss_kb"]) / 1024.0, 1)
        result.append(
            {
                "name": item["name"],
                "process": item["process"],
                "memory_mb": mb,
                "instances": item["instances"],
            }
        )
    return result


def _read_storage_info(home_dir: Path | str | None = None) -> dict[str, Any]:
    target = Path(home_dir) if home_dir is not None else Path.home()
    if not target.exists():
        target = Path("/")
    try:
        usage = shutil.disk_usage(target)
        total_gb = round(usage.total / (1024 ** 3), 1)
        free_gb = round(usage.free / (1024 ** 3), 1)
        used_pct = round(((usage.total - usage.free) / max(1, usage.total)) * 100.0, 1)
    except OSError:
        return {
            "available": False,
            "total_gb": 0.0,
            "free_gb": 0.0,
            "used_pct": 0.0,
            "feel": "unknown",
            "plain": "Storage details are unavailable right now.",
        }
    if free_gb < 5.0 or used_pct >= 92.0:
        feel = "very low"
        plain = f"Storage is very low ({free_gb} GB free out of {total_gb} GB)."
    elif free_gb < 15.0 or used_pct >= 80.0:
        feel = "getting full"
        plain = f"Storage is getting full ({free_gb} GB free out of {total_gb} GB)."
    else:
        feel = "plenty of space"
        plain = f"Storage has plenty of space ({free_gb} GB free out of {total_gb} GB)."
    return {
        "available": True,
        "total_gb": total_gb,
        "free_gb": free_gb,
        "used_pct": used_pct,
        "feel": feel,
        "plain": plain,
    }


def _read_battery_info(power_supply_root: Path = Path("/sys/class/power_supply")) -> dict[str, Any] | None:
    """Read real battery/AC state if present; honestly return None on desktops/VMs without a battery."""
    if not power_supply_root.is_dir():
        return None
    try:
        entries = sorted(power_supply_root.iterdir(), key=lambda p: p.name)
    except OSError:
        return None

    for entry in entries:
        type_file = entry / "type"
        if not type_file.is_file():
            continue
        try:
            supply_type = type_file.read_text(encoding="utf-8", errors="replace").strip().lower()
        except OSError:
            continue
        if supply_type != "battery":
            continue
        cap_file = entry / "capacity"
        status_file = entry / "status"
        percent: int | None = None
        status = "Unknown"
        try:
            if cap_file.is_file():
                percent = max(0, min(100, int(cap_file.read_text(encoding="utf-8").strip())))
        except (OSError, ValueError):
            percent = None
        try:
            if status_file.is_file():
                status = status_file.read_text(encoding="utf-8").strip() or "Unknown"
        except OSError:
            pass
        if percent is None:
            continue
        low_status = status.lower()
        if "charging" in low_status and "discharging" not in low_status:
            plain = f"Battery is at {percent}% and charging."
        elif "full" in low_status:
            plain = f"Battery is full ({percent}%) and plugged in."
        else:
            plain = f"Running on battery ({percent}% remaining)."
        return {
            "present": True,
            "percent": percent,
            "status": status,
            "plain": plain,
        }
    return None


def _read_network_summary(sys_net_root: Path = Path("/sys/class/net")) -> dict[str, Any]:
    active_ifaces: list[str] = []
    if sys_net_root.is_dir():
        try:
            for iface in sorted(sys_net_root.iterdir(), key=lambda p: p.name):
                name = iface.name
                if name == "lo":
                    continue
                oper = iface / "operstate"
                state = ""
                try:
                    if oper.is_file():
                        state = oper.read_text(encoding="utf-8", errors="replace").strip().lower()
                except OSError:
                    pass
                if state in ("up", "unknown"):
                    active_ifaces.append(name)
        except OSError:
            pass
    if active_ifaces:
        kind = "Wi-Fi or wired network"
        if any(i.startswith(("wl", "wifi")) for i in active_ifaces):
            kind = "Wi-Fi"
        elif any(i.startswith(("en", "eth")) for i in active_ifaces):
            kind = "wired connection"
        plain = f"Network looks connected ({kind}, {len(active_ifaces)} active link(s))."
        connected = True
    else:
        plain = "No active network link detected right now (working offline)."
        connected = False
    return {
        "connected": connected,
        "active_interfaces": active_ifaces,
        "plain": plain,
    }


def explain_pc_now(
    *,
    base_dir: Path | str | None = None,
    home_dir: Path | str | None = None,
    proc_root: Path = Path("/proc"),
    power_supply_root: Path = Path("/sys/class/power_supply"),
    sys_net_root: Path = Path("/sys/class/net"),
) -> dict[str, Any]:
    """Build a friendly, jargon-free live snapshot of what this PC is doing right now."""
    cpu = _read_cpu_info(proc_root)
    memory = _read_memory_info(proc_root)
    top_apps = _read_top_user_apps(proc_root, limit=5)
    storage = _read_storage_info(home_dir)
    battery = _read_battery_info(power_supply_root)
    network = _read_network_summary(sys_net_root)
    mode_state = get_interface_mode(base_dir)
    tune_state = get_tuning_profile(base_dir)

    mode_label = str(mode_state.get("label") or "Talk")
    profile_label = str(tune_state.get("profile") or "balanced")

    # 3-line plain-English summary
    line1 = f"Right now your PC feels {cpu['feel']} and memory has {memory['feel']}."
    if top_apps:
        top_names = ", ".join(f"{a['name']} ({a['memory_mb']} MB)" for a in top_apps[:3])
        line2 = f"Busiest apps: {top_names}."
    else:
        line2 = "No heavy user apps are running right now."

    tail_parts = [f"Storage has {storage['feel']} ({storage['free_gb']} GB free)"]
    if battery is not None:
        tail_parts.append(f"battery {battery['percent']}% ({battery['status'].lower()})")
    tail_parts.append(f"{mode_label} mode / {profile_label} power")
    line3 = "; ".join(tail_parts) + "."

    summary_lines = [line1, line2, line3]
    healthy = (
        cpu["feel"] != "working hard"
        and memory["feel"] != "tight"
        and storage["feel"] != "very low"
    )

    return {
        "ok": True,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "overall_ok": healthy,
        "summary_lines": summary_lines,
        "summary": " ".join(summary_lines),
        "cpu": cpu,
        "memory": memory,
        "top_apps": top_apps,
        "storage": storage,
        "battery": battery,
        "network": network,
        "interface_mode": {
            "mode": str(mode_state.get("mode") or "talk"),
            "label": mode_label,
        },
        "power_profile": {
            "profile": profile_label,
            "label": profile_label.capitalize(),
        },
    }


def answer_live_question(
    question: str,
    *,
    base_dir: Path | str | None = None,
    home_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Answer a natural question ('what is my pc doing right now', 'what's using my ram', 'is everything okay')."""
    snap = explain_pc_now(base_dir=base_dir, home_dir=home_dir)
    low = str(question or "").strip().lower()

    if re.search(r"\bram\b|\bmemory\b", low):
        apps = snap["top_apps"]
        if apps:
            top_str = ", ".join(f"{a['name']} ({a['memory_mb']} MB)" for a in apps[:3])
            answer = f"{snap['memory']['plain']} Biggest memory users right now: {top_str}."
        else:
            answer = snap["memory"]["plain"]
    elif re.search(r"\bis\s+everything\s+ok(?:ay)?\b|\beverything\s+alright\b|\bhow\s+is\s+my\s+pc\b", low):
        verdict = "Everything looks good right now." if snap["overall_ok"] else "A couple of things are under pressure right now."
        answer = f"{verdict} {snap['summary']}"
    else:
        answer = snap["summary"]

    return {
        "ok": True,
        "answer": answer,
        "snapshot": snap,
    }
