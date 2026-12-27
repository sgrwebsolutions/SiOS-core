"""Plain-English Connected Device Helper (ADR 0112).

Turns cryptic Linux device nodes (/sys/block, /proc/mounts, /sys/class/drm,
/dev/video*, /sys/class/bluetooth, and read-only wpctl/pactl) into calm,
human-friendly summaries. Zero sudo, zero fabricated hardware, graceful
degradation on headless/container hosts.
"""

from __future__ import annotations

from pathlib import Path
import re
import shutil
import subprocess
from typing import Any, Callable


AudioRunner = Callable[[list[str]], tuple[int, str]]

_VIDEO_DEV_RE = re.compile(r"^video(\d+)$")
_VIRTUAL_BLOCK_PREFIXES = ("loop", "ram", "zram", "dm-", "sr", "fd")


def _read_text_safe(path: Path, max_bytes: int = 8192) -> str:
    try:
        if not path.is_file():
            return ""
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            return fh.read(max_bytes).strip()
    except OSError:
        return ""


def _human_bytes(num_bytes: int) -> str:
    if num_bytes <= 0:
        return "Unknown size"
    units = ("B", "KB", "MB", "GB", "TB")
    val = float(num_bytes)
    idx = 0
    while val >= 1024.0 and idx < len(units) - 1:
        val /= 1024.0
        idx += 1
    if idx == 0:
        return f"{int(val)} B"
    return f"{val:.1f} {units[idx]}"


def _unescape_mount_path(raw: str) -> str:
    return (
        raw.replace("\\040", " ")
        .replace("\\011", "\t")
        .replace("\\012", "\n")
        .replace("\\134", "\\")
    )


def _parse_mounts(proc_mounts_path: Path) -> list[tuple[str, str, str]]:
    """Return list of (device, mount_point, fstype) from /proc/mounts."""
    text = _read_text_safe(proc_mounts_path, max_bytes=131072)
    if not text:
        return []
    entries: list[tuple[str, str, str]] = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 3:
            entries.append((parts[0], _unescape_mount_path(parts[1]), parts[2]))
    return entries


def _match_drive_mounts(dev_name: str, mounts: list[tuple[str, str, str]]) -> list[str]:
    prefix = f"/dev/{dev_name}"
    part_re = re.compile(rf"^/dev/{re.escape(dev_name)}(?:p?\d+)?$")
    found: list[str] = []
    for src, mnt, _fstype in mounts:
        if src == prefix or part_re.match(src):
            if mnt not in found:
                found.append(mnt)
    return found


def _inspect_removable_drives(
    sys_block_dir: Path,
    proc_mounts_path: Path,
) -> list[dict[str, Any]]:
    if not sys_block_dir.is_dir():
        return []
    mounts = _parse_mounts(proc_mounts_path)
    drives: list[dict[str, Any]] = []
    try:
        children = sorted(sys_block_dir.iterdir(), key=lambda p: p.name)
    except OSError:
        return []
    for entry in children:
        name = entry.name
        if not name or name.startswith(_VIRTUAL_BLOCK_PREFIXES):
            continue
        removable = _read_text_safe(entry / "removable")
        if removable != "1":
            continue
        sectors_raw = _read_text_safe(entry / "size")
        try:
            sectors = int(sectors_raw) if sectors_raw else 0
        except ValueError:
            sectors = 0
        size_bytes = max(0, sectors) * 512
        vendor = _read_text_safe(entry / "device" / "vendor")
        model = _read_text_safe(entry / "device" / "model")
        model_parts = [p for p in (vendor, model) if p]
        label = " ".join(model_parts) if model_parts else f"Removable drive ({name})"
        mount_points = _match_drive_mounts(name, mounts)
        mounted = bool(mount_points)
        if mounted:
            hints = [
                "Open with Old-OS Importer",
                "Scan before opening",
            ]
        else:
            hints = [
                "Plugged in but not mounted yet — check Files or wait a moment",
                "Scan before opening once mounted",
            ]
        drives.append(
            {
                "name": name,
                "device_path": f"/dev/{name}",
                "label": label,
                "size_bytes": size_bytes,
                "human_size": _human_bytes(size_bytes),
                "mounted": mounted,
                "mount_path": mount_points[0] if mount_points else None,
                "mount_points": mount_points,
                "next_steps": hints,
            }
        )
    return drives


def _inspect_displays(sys_drm_dir: Path) -> list[dict[str, Any]]:
    if not sys_drm_dir.is_dir():
        return []
    displays: list[dict[str, Any]] = []
    try:
        children = sorted(sys_drm_dir.iterdir(), key=lambda p: p.name)
    except OSError:
        return []
    for entry in children:
        name = entry.name
        if not name.startswith("card") or "-" not in name:
            continue
        status = _read_text_safe(entry / "status").lower()
        if status != "connected":
            continue
        modes_text = _read_text_safe(entry / "modes")
        modes = [m.strip() for m in modes_text.splitlines() if m.strip()][:6]
        preferred = modes[0] if modes else "resolution unknown"
        connector = name.split("-", 1)[1]
        displays.append(
            {
                "id": name,
                "connector": connector,
                "status": "connected",
                "resolution": preferred,
                "modes": modes,
            }
        )
    return displays


def _inspect_cameras(dev_dir: Path, sys_video_dir: Path) -> list[dict[str, Any]]:
    if not dev_dir.is_dir():
        return []
    matched: list[tuple[int, str]] = []
    try:
        for entry in dev_dir.iterdir():
            m = _VIDEO_DEV_RE.match(entry.name)
            if m:
                matched.append((int(m.group(1)), entry.name))
    except OSError:
        return []
    cameras: list[dict[str, Any]] = []
    for _idx, name in sorted(matched):
        friendly = _read_text_safe(sys_video_dir / name / "name")
        cameras.append(
            {
                "name": name,
                "device_path": f"/dev/{name}",
                "label": friendly or f"Camera ({name})",
            }
        )
    return cameras


def _inspect_bluetooth(sys_bluetooth_dir: Path) -> list[dict[str, Any]]:
    if not sys_bluetooth_dir.is_dir():
        return []
    adapters: list[dict[str, Any]] = []
    try:
        children = sorted(sys_bluetooth_dir.iterdir(), key=lambda p: p.name)
    except OSError:
        return []
    for entry in children:
        name = entry.name
        if name.startswith("hci"):
            adapters.append(
                {
                    "name": name,
                    "label": f"Bluetooth adapter ({name})",
                    "kind": "adapter",
                }
            )
    return adapters


def _default_audio_runner(cmd: list[str]) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        return proc.returncode, (proc.stdout or "")
    except (OSError, subprocess.SubprocessError):
        return 1, ""


def _parse_wpctl_status(output: str) -> tuple[list[str], list[str]]:
    outputs: list[str] = []
    inputs: list[str] = []
    section = ""
    for raw in output.splitlines():
        line = raw.strip()
        if "Sinks:" in line:
            section = "sinks"
            continue
        if "Sources:" in line:
            section = "sources"
            continue
        if line.endswith(":") and any(k in line for k in ("Video", "Settings", "Filters", "Streams", "Devices")):
            section = ""
            continue
        if section in ("sinks", "sources"):
            cleaned = re.sub(r"^[│├└─\s\*]+", "", raw).strip()
            m = re.match(r"^\d+\.\s+(.+?)(?:\s+\[vol:.*\])?$", cleaned)
            if m:
                label = m.group(1).strip()
                if section == "sinks" and label not in outputs:
                    outputs.append(label)
                elif section == "sources" and label not in inputs:
                    inputs.append(label)
    return outputs[:8], inputs[:8]


def _parse_pactl_short(output: str) -> list[str]:
    items: list[str] = []
    for raw in output.splitlines():
        parts = raw.split("\t")
        if len(parts) >= 2 and parts[1].strip():
            name = parts[1].strip()
            if name not in items:
                items.append(name)
    return items[:8]


def _inspect_audio(audio_runner: AudioRunner | None = None) -> dict[str, Any]:
    runner = audio_runner or _default_audio_runner
    if audio_runner is not None or shutil.which("wpctl"):
        code, out = runner(["wpctl", "status"])
        if code == 0 and out.strip():
            outputs, inputs = _parse_wpctl_status(out)
            return {
                "available": True,
                "backend": "wpctl",
                "outputs": outputs,
                "inputs": inputs,
                "note": (
                    f"{len(outputs)} speaker/output device(s) and {len(inputs)} microphone/input device(s) ready."
                    if (outputs or inputs)
                    else "Audio service is running, with no active speakers or microphones listed."
                ),
            }
    if audio_runner is not None or shutil.which("pactl"):
        code_s, out_s = runner(["pactl", "list", "short", "sinks"])
        code_i, out_i = runner(["pactl", "list", "short", "sources"])
        if code_s == 0 or code_i == 0:
            outputs = _parse_pactl_short(out_s) if code_s == 0 else []
            inputs = _parse_pactl_short(out_i) if code_i == 0 else []
            return {
                "available": True,
                "backend": "pactl",
                "outputs": outputs,
                "inputs": inputs,
                "note": (
                    f"{len(outputs)} audio output(s) and {len(inputs)} audio input(s) detected."
                    if (outputs or inputs)
                    else "Audio service is running, with no active outputs or inputs listed."
                ),
            }
    return {
        "available": False,
        "backend": None,
        "outputs": [],
        "inputs": [],
        "note": "No audio daemon detected on this host.",
    }


def _display_sentence(displays: list[dict[str, Any]]) -> str:
    if not displays:
        return "No physical display detected on this headless host."
    if len(displays) == 1:
        return f"1 display connected ({displays[0]['resolution']})."
    res_list = ", ".join(d["resolution"] for d in displays[:3])
    return f"{len(displays)} displays connected ({res_list})."


def _usb_sentence(usb_drives: list[dict[str, Any]]) -> str:
    if not usb_drives:
        return "No removable USB drives are plugged in."
    if len(usb_drives) == 1:
        d = usb_drives[0]
        where = f"mounted at {d['mount_path']}" if d["mounted"] else "not mounted yet"
        return f"1 removable drive plugged in: {d['label']} ({d['human_size']}, {where})."
    names = ", ".join(f"{d['label']} ({d['human_size']})" for d in usb_drives[:3])
    return f"{len(usb_drives)} removable drives plugged in: {names}."


def _peripherals_sentence(
    cameras: list[dict[str, Any]],
    bluetooth: list[dict[str, Any]],
    audio: dict[str, Any],
) -> str:
    parts: list[str] = []
    if cameras:
        parts.append(f"{len(cameras)} camera(s) ready")
    else:
        parts.append("no webcam detected")
    if bluetooth:
        parts.append(f"{len(bluetooth)} Bluetooth adapter(s)")
    else:
        parts.append("no Bluetooth adapter")
    if audio.get("available"):
        outs = len(audio.get("outputs") or [])
        ins = len(audio.get("inputs") or [])
        parts.append(f"{outs} audio output(s) and {ins} input(s)")
    else:
        parts.append("no audio daemon active")
    return "Peripherals: " + ", ".join(parts) + "."


def get_connected_devices_summary(
    *,
    sys_block_dir: Path | str | None = None,
    proc_mounts_path: Path | str | None = None,
    sys_drm_dir: Path | str | None = None,
    dev_dir: Path | str | None = None,
    sys_video_dir: Path | str | None = None,
    sys_bluetooth_dir: Path | str | None = None,
    audio_runner: AudioRunner | None = None,
) -> dict[str, Any]:
    """Inspect real attached devices read-only (zero sudo, zero fabrication)."""
    usb_drives = _inspect_removable_drives(
        Path(sys_block_dir) if sys_block_dir is not None else Path("/sys/block"),
        Path(proc_mounts_path) if proc_mounts_path is not None else Path("/proc/mounts"),
    )
    displays = _inspect_displays(
        Path(sys_drm_dir) if sys_drm_dir is not None else Path("/sys/class/drm")
    )
    cameras = _inspect_cameras(
        Path(dev_dir) if dev_dir is not None else Path("/dev"),
        Path(sys_video_dir) if sys_video_dir is not None else Path("/sys/class/video4linux"),
    )
    bluetooth = _inspect_bluetooth(
        Path(sys_bluetooth_dir) if sys_bluetooth_dir is not None else Path("/sys/class/bluetooth")
    )
    audio = _inspect_audio(audio_runner=audio_runner)

    summary = " ".join(
        [
            _usb_sentence(usb_drives),
            _display_sentence(displays),
            _peripherals_sentence(cameras, bluetooth, audio),
        ]
    )

    next_steps: list[str] = []
    if usb_drives:
        if any(d["mounted"] for d in usb_drives):
            next_steps.append("Open with Old-OS Importer to copy files safely with Undo.")
        next_steps.append("Scan before opening unfamiliar files with Download Guardian.")
    if not audio.get("available"):
        next_steps.append("If you expected sound here, run Fix It For Me -> Sound.")
    if not next_steps:
        next_steps.append("Everything looks calm. Plug in a USB drive, monitor, or webcam anytime and refresh.")

    counts = {
        "usb_drives": len(usb_drives),
        "displays": len(displays),
        "cameras": len(cameras),
        "bluetooth_adapters": len(bluetooth),
        "audio_outputs": len(audio.get("outputs") or []),
        "audio_inputs": len(audio.get("inputs") or []),
    }

    return {
        "ok": True,
        "read_only": True,
        "usb_drives": usb_drives,
        "displays": displays,
        "cameras": cameras,
        "bluetooth": bluetooth,
        "audio": audio,
        "counts": counts,
        "display_summary": _display_sentence(displays),
        "usb_summary": _usb_sentence(usb_drives),
        "summary": summary,
        "next_steps": next_steps,
    }


def answer_device_question(
    query: str,
    *,
    sys_block_dir: Path | str | None = None,
    proc_mounts_path: Path | str | None = None,
    sys_drm_dir: Path | str | None = None,
    dev_dir: Path | str | None = None,
    sys_video_dir: Path | str | None = None,
    sys_bluetooth_dir: Path | str | None = None,
    audio_runner: AudioRunner | None = None,
) -> dict[str, Any]:
    """Answer a plain-English question about connected hardware honestly."""
    inv = get_connected_devices_summary(
        sys_block_dir=sys_block_dir,
        proc_mounts_path=proc_mounts_path,
        sys_drm_dir=sys_drm_dir,
        dev_dir=dev_dir,
        sys_video_dir=sys_video_dir,
        sys_bluetooth_dir=sys_bluetooth_dir,
        audio_runner=audio_runner,
    )
    low = (query or "").strip().lower()

    if any(k in low for k in ("usb", "flash drive", "thumb drive", "pendrive", "removable", "external drive")):
        focus = "usb_drives"
        drives = inv["usb_drives"]
        if drives:
            details = "; ".join(
                f"{d['label']} ({d['human_size']}, "
                + (f"mounted at {d['mount_path']}" if d["mounted"] else "not mounted")
                + ")"
                for d in drives
            )
            answer = f"{inv['usb_summary']} Details: {details}. Tip: Open with Old-OS Importer or Scan before opening."
        else:
            answer = inv["usb_summary"] + " Plug one in and ask again anytime."
    elif any(k in low for k in ("webcam", "camera", "video device")):
        focus = "cameras"
        cams = inv["cameras"]
        if cams:
            names = ", ".join(f"{c['label']} ({c['device_path']})" for c in cams)
            answer = f"Yes — {len(cams)} camera(s) detected: {names}."
        else:
            answer = "No webcam or camera device is currently detected on this PC."
    elif any(k in low for k in ("monitor", "display", "screen", "hdmi")):
        focus = "displays"
        disps = inv["displays"]
        if disps:
            names = ", ".join(f"{d['connector']} ({d['resolution']})" for d in disps)
            answer = f"{inv['display_summary']} Connected outputs: {names}."
        else:
            answer = inv["display_summary"]
    elif "bluetooth" in low:
        focus = "bluetooth"
        bt = inv["bluetooth"]
        if bt:
            names = ", ".join(b["label"] for b in bt)
            answer = f"Yes — {len(bt)} Bluetooth adapter(s) detected: {names}."
        else:
            answer = "No Bluetooth adapter is currently detected on this host."
    elif any(k in low for k in ("audio", "speaker", "microphone", "mic", "headphone", "sound device")):
        focus = "audio"
        audio = inv["audio"]
        answer = str(audio.get("note") or "No audio daemon detected on this host.")
    else:
        focus = "all"
        answer = inv["summary"]

    return {
        "ok": True,
        "read_only": True,
        "query": (query or "").strip(),
        "focus": focus,
        "answer": answer,
        "summary": inv["summary"],
        "counts": inv["counts"],
        "next_steps": inv["next_steps"],
        "inventory": inv,
    }
