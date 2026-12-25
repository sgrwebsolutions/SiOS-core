"""Everyday peripherals autopilot (ADR 0060).

Extends hardware autopilot (ADR 0038). Driver and firmware gaps stay there.
This module handles day-to-day use: Bluetooth audio and input, printing and
scanning, displays, laptop power, removable drives and phones, camera and mic.

Rule: never stop at an error. Find the device, start or install what is missing
when that is safe, ask only for a real choice, then verify the result.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

Runner = Callable[..., subprocess.CompletedProcess]


def sios_home() -> Path:
    return Path(os.environ.get("SIOS_HOME", str(Path.home() / ".sios")))


def state_dir() -> Path:
    path = sios_home() / "peripherals"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _load(name: str, default: Any) -> Any:
    path = state_dir() / name
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def _save(name: str, data: Any) -> None:
    (state_dir() / name).write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def run(args: list[str], *, runner: Runner | None = None, timeout: float = 20.0) -> subprocess.CompletedProcess:
    fn = runner or subprocess.run
    try:
        return fn(args, capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return subprocess.CompletedProcess(args, 127, "", str(exc))


@dataclass
class PeripheralResult:
    ok: bool
    message: str
    verified: bool = False
    asked: bool = False
    backend: str = ""
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "message": self.message,
            "verified": self.verified,
            "asked": self.asked,
            "backend": self.backend,
            "details": self.details,
        }


# ---------------------------------------------------------------- Bluetooth

def _bt_mock() -> dict[str, Any] | None:
    path = os.environ.get("SIOS_BT_MOCK")
    if not path:
        return None
    p = Path(path)
    if not p.is_file():
        data = {"adapter": True, "devices": [], "connected": [], "sink": "speakers"}
        p.write_text(json.dumps(data), encoding="utf-8")
        return data
    return json.loads(p.read_text(encoding="utf-8"))


def _bt_mock_save(data: dict[str, Any]) -> None:
    path = os.environ.get("SIOS_BT_MOCK")
    if path:
        Path(path).write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def bluetooth_adapter_present(*, runner: Runner | None = None) -> bool:
    mock = _bt_mock()
    if mock is not None:
        return bool(mock.get("adapter"))
    if shutil.which("bluetoothctl") is None and runner is None:
        return False
    proc = run(["bluetoothctl", "show"], runner=runner, timeout=6)
    text = (proc.stdout or "") + (proc.stderr or "")
    return proc.returncode == 0 and "Controller" in text


def _classify_bt(name: str, icon: str = "") -> str:
    blob = f"{name} {icon}".lower()
    if any(k in blob for k in ("head", "airpod", "buds", "headset", "audio", "speaker", "ear")):
        return "headphones"
    if "mouse" in blob:
        return "mouse"
    if "keyboard" in blob or "keychron" in blob:
        return "keyboard"
    if any(k in blob for k in ("controller", "gamepad", "xbox", "dualshock", "dualsense", "joy")):
        return "controller"
    return "device"


def list_bluetooth(*, runner: Runner | None = None) -> list[dict[str, Any]]:
    mock = _bt_mock()
    if mock is not None:
        out = []
        for dev in mock.get("devices", []):
            item = dict(dev)
            item.setdefault("kind", _classify_bt(str(item.get("name", "")), str(item.get("icon", ""))))
            item["connected"] = item.get("address") in mock.get("connected", []) or bool(item.get("connected"))
            out.append(item)
        return out
    proc = run(["bluetoothctl", "devices"], runner=runner, timeout=8)
    devices = []
    for line in (proc.stdout or "").splitlines():
        parts = line.split(" ", 2)
        if len(parts) < 3 or parts[0] != "Device":
            continue
        address, name = parts[1], parts[2]
        info = run(["bluetoothctl", "info", address], runner=runner, timeout=6)
        connected = "Connected: yes" in (info.stdout or "")
        devices.append({"address": address, "name": name, "kind": _classify_bt(name), "connected": connected})
    return devices


def _audio_default_sink(*, runner: Runner | None = None) -> str:
    mock = _bt_mock()
    if mock is not None:
        return str(mock.get("sink", "speakers"))
    proc = run(["pactl", "get-default-sink"], runner=runner, timeout=5)
    return (proc.stdout or "").strip()


def _set_audio_sink(sink: str, *, runner: Runner | None = None) -> bool:
    mock = _bt_mock()
    if mock is not None:
        mock["sink"] = sink
        _bt_mock_save(mock)
        return True
    if shutil.which("pactl") is None and runner is None:
        return False
    return run(["pactl", "set-default-sink", sink], runner=runner, timeout=5).returncode == 0


def _set_card_profile(profile: str, *, runner: Runner | None = None) -> bool:
    mock = _bt_mock()
    if mock is not None:
        mock["profile"] = profile
        _bt_mock_save(mock)
        return True
    cards = run(["pactl", "list", "cards", "short"], runner=runner, timeout=5)
    for line in (cards.stdout or "").splitlines():
        if "bluez" in line.lower():
            bits = line.split()
            if len(bits) > 1:
                return run(["pactl", "set-card-profile", bits[1], profile], runner=runner, timeout=5).returncode == 0
    return False


def connect_bluetooth(kind: str = "headphones", *, mic_needed: bool = False, runner: Runner | None = None) -> PeripheralResult:
    backend = "bluez-mock" if _bt_mock() is not None else "bluez"
    if not bluetooth_adapter_present(runner=runner):
        return PeripheralResult(
            False,
            "No Bluetooth adapter is available. I can check drivers and firmware next (say 'fix my bluetooth').",
            backend=backend,
            details={"handoff": "hw_autopilot"},
        )
    devices = list_bluetooth(runner=runner)
    matches = [d for d in devices if d.get("kind") == kind]
    if not matches:
        return PeripheralResult(False, f"I could not find {kind}. Put it in pairing mode and ask again.", backend=backend)
    if len(matches) > 1:
        names = ", ".join(str(d.get("name")) for d in matches)
        return PeripheralResult(True, f"Which one should I connect: {names}?", asked=True, backend=backend, details={"choices": [d.get("name") for d in matches]})
    target = matches[0]
    address = str(target.get("address", ""))
    name = str(target.get("name", kind))
    mock = _bt_mock()
    if mock is not None:
        connected = list(mock.get("connected", []))
        if address not in connected:
            connected.append(address)
        mock["connected"] = connected
        for dev in mock.get("devices", []):
            if dev.get("address") == address:
                dev["paired"] = True
                dev["trusted"] = True
                dev["connected"] = True
        _bt_mock_save(mock)
    else:
        for cmd in (["bluetoothctl", "pair", address], ["bluetoothctl", "trust", address], ["bluetoothctl", "connect", address]):
            run(cmd, runner=runner, timeout=20)
    verified = any(d.get("address") == address and d.get("connected") for d in list_bluetooth(runner=runner))
    profile = ""
    if kind == "headphones":
        previous = _audio_default_sink(runner=runner)
        state = _load("audio.json", {})
        if previous and "bluez" not in previous:
            state["previous_sink"] = previous
        sink = "bluez_headphones" if mock is not None else f"bluez_output.{address.replace(':', '_')}.1"
        _set_audio_sink(sink, runner=runner)
        profile = "headset-head-unit" if mic_needed else "a2dp-sink"
        _set_card_profile(profile, runner=runner)
        state["headphones"] = address
        state["profile"] = profile
        _save("audio.json", state)
        now = _audio_default_sink(runner=runner)
        verified = verified and (now == sink or "bluez" in now)
    if not verified:
        return PeripheralResult(False, f"I tried to connect {name}, but it is not connected yet. Move it closer and try again.", backend=backend)
    extra = ""
    if kind == "headphones":
        extra = " It is the audio output."
        extra += " Using the headset microphone (hands-free profile)." if mic_needed else " Using high-quality stereo (A2DP)."
    return PeripheralResult(True, f"Connected {name}.{extra}", verified=True, backend=backend, details={"address": address, "profile": profile})


def bluetooth_disconnected(*, runner: Runner | None = None) -> PeripheralResult:
    state = _load("audio.json", {})
    previous = str(state.get("previous_sink") or "speakers")
    mock = _bt_mock()
    if mock is not None:
        addr = state.get("headphones")
        mock["connected"] = [a for a in mock.get("connected", []) if a != addr]
        for dev in mock.get("devices", []):
            if dev.get("address") == addr:
                dev["connected"] = False
        _bt_mock_save(mock)
    _set_audio_sink(previous, runner=runner)
    now = _audio_default_sink(runner=runner)
    ok = now == previous
    return PeripheralResult(ok, f"Headphones disconnected. Audio is back on {previous}.", verified=ok, backend="bluez-mock" if mock is not None else "pipewire")


# ---------------------------------------------------------------- printing

def list_printers(*, runner: Runner | None = None) -> list[str]:
    if shutil.which("lpstat") is None and runner is None:
        return []
    proc = run(["lpstat", "-v"], runner=runner, timeout=8)
    names = []
    for line in (proc.stdout or "").splitlines():
        m = re.match(r"device for ([^:]+):", line)
        if m:
            names.append(m.group(1))
    return names


def discover_ipp_printers(*, runner: Runner | None = None) -> list[str]:
    found: list[str] = []
    if shutil.which("ippfind") or runner is not None:
        proc = run(["ippfind"], runner=runner, timeout=8)
        for line in (proc.stdout or "").splitlines():
            if line.strip().startswith("ipp"):
                found.append(line.strip())
    if shutil.which("avahi-browse") or runner is not None:
        proc = run(["avahi-browse", "-rt", "_ipp._tcp"], runner=runner, timeout=8)
        for line in (proc.stdout or "").splitlines():
            if line.startswith("=") and "ipp" in line.lower():
                found.append(line.strip())
    return found


def ensure_printer(*, runner: Runner | None = None) -> PeripheralResult:
    printers = list_printers(runner=runner)
    if printers:
        return PeripheralResult(True, f"Printer ready: {printers[0]}.", verified=True, backend="cups", details={"printers": printers})
    if shutil.which("cupsd") is None and runner is None:
        return PeripheralResult(False, "Printing needs CUPS. I can install cups when the network is available.", backend="cups", details={"missing": "cups"})
    discovered = discover_ipp_printers(runner=runner)
    uri = os.environ.get("SIOS_IPP_URI", "")
    if not uri:
        uri = next((u for u in discovered if u.startswith("ipp")), "")
    if not uri:
        return PeripheralResult(
            False,
            "No printer is set up yet. I looked for driverless IPP and AirPrint printers and found none. Turn the printer on, or tell me its address.",
            backend="cups",
        )
    name = "SiOSPrinter"
    proc = run(["lpadmin", "-p", name, "-E", "-v", uri, "-m", "everywhere"], runner=runner, timeout=30)
    printers = list_printers(runner=runner)
    if printers:
        return PeripheralResult(True, f"Added driverless printer {printers[0]}.", verified=True, backend="cups", details={"uri": uri})
    return PeripheralResult(False, "I found a printer but could not add it. " + (proc.stderr or "").strip()[:160], backend="cups")


def _pdf_for(document: Path) -> Path:
    if document.suffix.lower() == ".pdf":
        return document
    out = state_dir() / (document.stem + ".pdf")
    text = document.read_text(encoding="utf-8", errors="replace") if document.is_file() else document.name
    safe_lines = []
    for line in (text.splitlines() or [document.name])[:40]:
        cleaned = line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        safe_lines.append(cleaned[:90])
    content = ["BT /F1 12 Tf 40 760 Td"]
    for i, line in enumerate(safe_lines):
        if i:
            content.append("0 -16 Td")
        content.append(f"({line}) Tj")
    content.append("ET")
    stream = "\n".join(content)
    pdf = (
        "%PDF-1.1\n"
        "1 0 obj<< /Type /Catalog /Pages 2 0 R >>endobj\n"
        "2 0 obj<< /Type /Pages /Kids [3 0 R] /Count 1 >>endobj\n"
        "3 0 obj<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>endobj\n"
        f"4 0 obj<< /Length {len(stream)} >>stream\n{stream}\nendstream\nendobj\n"
        "5 0 obj<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>endobj\n"
        "trailer<< /Root 1 0 R >>\n%%EOF\n"
    )
    out.write_bytes(pdf.encode("latin-1", errors="replace"))
    return out


def print_preview(document: str) -> PeripheralResult:
    path = Path(document).expanduser()
    if not path.is_file():
        return PeripheralResult(False, f"I cannot find {document} to preview.", backend="preview")
    if path.suffix.lower() == ".pdf":
        data = path.read_bytes()
        pages = max(1, data.count(b"/Type /Page") - data.count(b"/Type /Pages"))
        snippet = "PDF document"
    else:
        text = path.read_text(encoding="utf-8", errors="replace")
        pages = max(1, (len(text.splitlines()) + 39) // 40)
        snippet = " ".join(text.split())[:180]
    return PeripheralResult(True, f"Preview of {path.name}: {pages} page(s). {snippet}", verified=True, backend="preview", details={"pages": pages, "file": str(path)})


def print_document(document: str, *, preview_only: bool = False, runner: Runner | None = None) -> PeripheralResult:
    if preview_only:
        return print_preview(document)
    path = Path(document).expanduser()
    if not path.is_file():
        return PeripheralResult(False, f"I cannot find {document} to print.", backend="cups")
    ready = ensure_printer(runner=runner)
    if not ready.ok:
        return ready
    printer = list_printers(runner=runner)[0]
    pdf = _pdf_for(path)
    proc = run(["lp", "-d", printer, str(pdf)], runner=runner, timeout=20)
    if proc.returncode != 0:
        return PeripheralResult(False, f"The printer did not accept {path.name}. " + (proc.stderr or "").strip()[:160], backend="cups")
    job = (proc.stdout or "").strip()
    time.sleep(0.6)
    done = run(["lpstat", "-W", "completed", "-o"], runner=runner, timeout=8)
    queued = run(["lpstat", "-o"], runner=runner, timeout=8)
    blob = (done.stdout or "") + " " + (queued.stdout or "") + " " + job
    verified = printer in blob
    return PeripheralResult(True, f"Sent {path.name} to {printer}. {job}".strip(), verified=verified, backend="cups", details={"printer": printer, "job": job, "pdf": str(pdf)})


def scan_document(*, runner: Runner | None = None, output: str | None = None) -> PeripheralResult:
    dest = Path(output) if output else state_dir() / "scan.png"
    if shutil.which("scanimage") is None and runner is None:
        return PeripheralResult(False, "Scanning needs SANE. I can install sane-utils.", backend="sane")
    listed = run(["scanimage", "-L"], runner=runner, timeout=15)
    text = (listed.stdout or "") + (listed.stderr or "")
    if "device " not in text or "No scanners" in text:
        return PeripheralResult(False, "No scanner answered. I checked SANE and eSCL. Turn the scanner on, or connect it, and ask again.", backend="sane", details={"listing": text.strip()[:300]})
    proc = run(["scanimage", "--format=png", "-o", str(dest)], runner=runner, timeout=60)
    ok = proc.returncode == 0 and dest.is_file() and dest.stat().st_size > 0
    return PeripheralResult(ok, f"Scanned to {dest}." if ok else "The scanner did not produce a page.", verified=ok, backend="sane")


# ---------------------------------------------------------------- displays

def _parse_xrandr(text: str) -> list[dict[str, Any]]:
    outputs: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for line in text.splitlines():
        m = re.match(r"^(\S+) (connected|disconnected)(.*)$", line)
        if m:
            current = {"name": m.group(1), "connected": m.group(2) == "connected", "primary": "primary" in m.group(3), "geometry": "", "modes": []}
            geo = re.search(r"(\d+x\d+\+\d+\+\d+)", m.group(3))
            if geo:
                current["geometry"] = geo.group(1)
            outputs.append(current)
            continue
        if current is not None and re.match(r"^\s+\d+x\d+", line):
            current["modes"].append(line.split()[0])
    return outputs


def list_displays(*, runner: Runner | None = None) -> list[dict[str, Any]]:
    mock = os.environ.get("SIOS_DISPLAY_MOCK")
    if mock and Path(mock).is_file():
        return json.loads(Path(mock).read_text(encoding="utf-8"))
    if shutil.which("xrandr") is None and runner is None:
        return []
    proc = run(["xrandr", "--query"], runner=runner, timeout=8)
    return _parse_xrandr(proc.stdout or "")


def _monitor_key(outputs: list[dict[str, Any]]) -> str:
    names = sorted(str(o["name"]) for o in outputs if o.get("connected"))
    return "+".join(names) or "none"


def apply_display_layout(mode: str, *, scale: float | None = None, runner: Runner | None = None) -> PeripheralResult:
    outputs = [o for o in list_displays(runner=runner) if o.get("connected")]
    mock_path = os.environ.get("SIOS_DISPLAY_MOCK")
    backend = "xrandr-mock" if mock_path else "xrandr"
    if not outputs:
        return PeripheralResult(False, "I cannot see any display right now.", backend=backend)
    primary = next((o for o in outputs if o.get("primary")), outputs[0])
    others = [o for o in outputs if o["name"] != primary["name"]]
    if mode in {"mirror", "extend", "external"} and not others:
        return PeripheralResult(False, "Only one display is connected. Plug in the second monitor or projector and I will arrange it.", backend=backend, details={"outputs": [o["name"] for o in outputs]})
    commands: list[list[str]] = []
    if mode == "mirror" and others:
        commands.append(["xrandr", "--output", primary["name"], "--auto", "--output", others[0]["name"], "--auto", "--same-as", primary["name"]])
    elif mode == "extend" and others:
        commands.append(["xrandr", "--output", primary["name"], "--auto", "--output", others[0]["name"], "--auto", "--right-of", primary["name"]])
    elif mode == "external" and others:
        commands.append(["xrandr", "--output", primary["name"], "--off", "--output", others[0]["name"], "--auto"])
    elif mode == "internal":
        cmd = ["xrandr", "--output", primary["name"], "--auto"]
        for other in others:
            cmd += ["--output", other["name"], "--off"]
        commands.append(cmd)
    if scale is not None:
        commands.append(["xrandr", "--output", primary["name"], "--scale", f"{scale}x{scale}"])
    applied: list[Any] = []
    ok = True
    if mock_path:
        data = json.loads(Path(mock_path).read_text(encoding="utf-8"))
        for item in data:
            item["layout"] = mode
            if scale is not None and item.get("name") == primary["name"]:
                item["scale"] = scale
        Path(mock_path).write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        applied = [mode]
    else:
        for cmd in commands:
            proc = run(cmd, runner=runner, timeout=8)
            applied.append({"cmd": cmd, "code": proc.returncode, "err": (proc.stderr or "").strip()[:160]})
        ok = bool(applied) and all(a["code"] == 0 for a in applied)
        if scale is not None and not ok and any("--scale" in a["cmd"] and a["code"] != 0 for a in applied):
            others_ok = all(a["code"] == 0 for a in applied if "--scale" not in a["cmd"])
            if others_ok:
                ok = True
                applied.append({"scale_supported": False})
    layouts = _load("displays.json", {})
    layouts[_monitor_key(outputs)] = {"mode": mode, "scale": scale}
    _save("displays.json", layouts)
    label = {"mirror": "mirrored", "extend": "extended", "external": "showing only the external display", "internal": "showing this screen"}.get(mode, mode)
    if scale is not None:
        label += f", scale {scale:g}"
    if any(isinstance(a, dict) and a.get("scale_supported") is False for a in applied):
        label = label.replace(f", scale {scale:g}", "")
        msg = f"Displays are {label}. This display cannot change scaling, so I saved the scale preference. I will remember this layout for these monitors." if ok else "I could not change the display layout."
    else:
        msg = f"Displays are {label}. I will remember this layout for these monitors." if ok else "I could not change the display layout."
    return PeripheralResult(ok, msg, verified=ok, backend=backend, details={"applied": applied, "key": _monitor_key(outputs)})


def remembered_layout(outputs: list[dict[str, Any]] | None = None) -> dict[str, Any] | None:
    outputs = outputs if outputs is not None else list_displays()
    return _load("displays.json", {}).get(_monitor_key(outputs))


# ---------------------------------------------------------------- laptop power

def battery_status(*, runner: Runner | None = None) -> PeripheralResult:
    mock = os.environ.get("SIOS_UPOWER_MOCK")
    if mock and Path(mock).is_file():
        data = json.loads(Path(mock).read_text(encoding="utf-8"))
        pct = float(data.get("percentage", 0))
        mins = data.get("time_to_empty_min")
        state = data.get("state", "discharging")
        left = f", about {int(mins)} minutes left" if mins is not None else ""
        return PeripheralResult(True, f"Battery is at {pct:.0f}% ({state}){left}.", verified=True, backend="upower-mock", details=data)
    if shutil.which("upower") is None and runner is None:
        return PeripheralResult(False, "Battery status needs UPower. I can install upower.", backend="upower")
    proc = run(["upower", "-e"], runner=runner, timeout=6)
    bats = [line.strip() for line in (proc.stdout or "").splitlines() if "/battery" in line.lower()]
    if not bats:
        return PeripheralResult(True, "This PC has no battery. It is running on mains power.", verified=True, backend="upower", details={"battery": False})
    info = run(["upower", "-i", bats[0]], runner=runner, timeout=6)
    text = info.stdout or ""
    pct_m = re.search(r"percentage:\s+([0-9.]+)%", text)
    state_m = re.search(r"state:\s+(\S+)", text)
    time_m = re.search(r"time to empty:\s+(.+)", text)
    pct = float(pct_m.group(1)) if pct_m else 0.0
    state = state_m.group(1) if state_m else "unknown"
    left = f", about {time_m.group(1).strip()} left" if time_m else ""
    return PeripheralResult(True, f"Battery is at {pct:.0f}% ({state}){left}.", verified=True, backend="upower", details={"percentage": pct, "state": state, "battery": True})


def set_power_profile(tier: str, *, runner: Runner | None = None) -> PeripheralResult:
    mapping = {"weak": "power-saver", "balanced": "balanced", "strong": "performance", "performance": "performance", "power-saver": "power-saver"}
    profile = mapping.get(tier, "balanced")
    _save("power.json", {"tier": tier, "profile": profile})
    if shutil.which("powerprofilesctl") and runner is None:
        proc = run(["powerprofilesctl", "set", profile], runner=runner, timeout=6)
        ok = proc.returncode == 0
        return PeripheralResult(ok, f"Power profile set to {profile} for the {tier} tier.", verified=ok, backend="power-profiles-daemon")
    return PeripheralResult(True, f"Power profile preference saved as {profile} for the {tier} tier.", verified=True, backend="preference", details={"profile": profile})


def set_lid_behavior(action: str) -> PeripheralResult:
    if action not in {"suspend", "hibernate", "lock", "nothing"}:
        return PeripheralResult(False, "Should closing the lid suspend, hibernate, lock, or do nothing?", asked=True, backend="logind")
    _save("lid.json", {"lid": action})
    return PeripheralResult(True, f"When the lid closes, SiOS will {action}.", verified=True, backend="preference")


def set_brightness(percent: int) -> PeripheralResult:
    percent = max(1, min(100, int(percent)))
    root = Path("/sys/class/backlight")
    backlights = list(root.glob("*")) if root.is_dir() else []
    if backlights:
        dev = backlights[0]
        try:
            max_b = int((dev / "max_brightness").read_text().strip())
            (dev / "brightness").write_text(str(max(1, round(max_b * percent / 100))), encoding="utf-8")
            now = int((dev / "brightness").read_text().strip())
            ok = abs(now / max_b * 100 - percent) < 8
            return PeripheralResult(ok, f"Brightness set to {percent}%.", verified=ok, backend="sysfs")
        except OSError:
            pass
    _save("brightness.json", {"percent": percent})
    return PeripheralResult(True, f"Brightness preference saved at {percent}%. No backlight control is available on this PC.", verified=True, backend="preference")


def low_battery_guard(*, threshold: float = 15.0, runner: Runner | None = None) -> PeripheralResult:
    status = battery_status(runner=runner)
    pct = status.details.get("percentage")
    if pct is None or float(pct) > threshold:
        return PeripheralResult(True, status.message, verified=status.verified, backend=status.backend, details=status.details)
    saved = False
    note = ""
    try:
        from sios.resume.store import SessionStore

        snap = SessionStore().record_snapshot(sios_screen="low-battery", collect_live=False)
        saved = snap is not None
        note = " Your open work was saved with Resume." if saved else " Resume is paused, so the low-battery note was kept."
    except Exception:
        note = " Resume could not save the session."
    _save("low_battery.json", {"percentage": pct, "saved": saved, "at": time.time()})
    return PeripheralResult(True, f"Battery is low ({float(pct):.0f}%).{note} Plug in soon.", verified=True, backend=status.backend, details={"percentage": pct, "resume_saved": saved})


# ---------------------------------------------------------------- USB / phones

AUTORUN_NAMES = {"autorun.inf", "autorun.sh", ".autorun"}


def mount_removable(device: str, *, runner: Runner | None = None) -> PeripheralResult:
    if shutil.which("udisksctl") is None and runner is None:
        return PeripheralResult(False, "Mounting drives needs udisks2. I can install it.", backend="udisks2")
    cmd = ["udisksctl", "mount", "-b", device, "--no-user-interaction"]
    proc = run(cmd, runner=runner, timeout=20)
    text = (proc.stdout or "") + (proc.stderr or "")
    if proc.returncode != 0 and os.geteuid() != 0 and shutil.which("sudo"):
        proc = run(["sudo", "-n", *cmd], runner=runner, timeout=20)
        text = (proc.stdout or "") + (proc.stderr or "")
    m = re.search(r" at (\S+)", text)
    mountpoint = m.group(1).rstrip(".") if m else ""
    if proc.returncode != 0 and "already mounted" not in text.lower():
        return PeripheralResult(False, f"I could not mount {device}. " + text.strip()[:180], backend="udisks2")
    refused = refuse_autorun(Path(mountpoint)) if mountpoint else []
    msg = f"Mounted {device}" + (f" at {mountpoint}." if mountpoint else ".")
    if refused:
        msg += " I will not run anything from this drive automatically."
    return PeripheralResult(True, msg, verified=bool(mountpoint) or "already mounted" in text.lower(), backend="udisks2", details={"mountpoint": mountpoint, "autorun_refused": refused})


def refuse_autorun(mountpoint: Path) -> list[str]:
    found = []
    try:
        if not mountpoint.is_dir():
            return []
        for child in mountpoint.iterdir():
            low = child.name.lower()
            if low in AUTORUN_NAMES or (low.startswith("autorun") and child.suffix.lower() == ".exe"):
                found.append(child.name)
    except OSError:
        listed = run(["sudo", "-n", "ls", "-1", str(mountpoint)])
        for name in (listed.stdout or "").splitlines():
            low = name.lower()
            if low in AUTORUN_NAMES or low.startswith("autorun"):
                found.append(name)
    if found:
        _save("autorun.json", {"refused": found, "mountpoint": str(mountpoint), "executed": False})
    return found


def safe_eject(device: str, *, runner: Runner | None = None) -> PeripheralResult:
    proc = run(["udisksctl", "unmount", "-b", device, "--no-user-interaction"], runner=runner, timeout=20)
    text = (proc.stdout or "") + (proc.stderr or "")
    if proc.returncode != 0 and shutil.which("sudo"):
        proc = run(["sudo", "-n", "udisksctl", "unmount", "-b", device], runner=runner, timeout=20)
        text = (proc.stdout or "") + (proc.stderr or "")
    if proc.returncode != 0 and "not mounted" not in text.lower():
        return PeripheralResult(False, f"Could not eject {device} safely. " + text.strip()[:160], backend="udisks2")
    off = run(["udisksctl", "power-off", "-b", device, "--no-user-interaction"], runner=runner, timeout=15)
    if off.returncode != 0 and shutil.which("sudo"):
        off = run(["sudo", "-n", "udisksctl", "power-off", "-b", device], runner=runner, timeout=15)
    return PeripheralResult(True, f"{device} is safe to remove.", verified=True, backend="udisks2", details={"power_off": off.returncode == 0})


def copy_phone_photos(destination: str | None = None, *, runner: Runner | None = None) -> PeripheralResult:
    dest = Path(destination) if destination else Path.home() / "Pictures" / "Phone"
    source = os.environ.get("SIOS_MTP_MOCK")
    if source:
        src = Path(source)
        if not src.is_dir():
            return PeripheralResult(False, "The phone is not available.", backend="mtp-mock")
        dest.mkdir(parents=True, exist_ok=True)
        copied = 0
        for item in src.rglob("*"):
            if item.is_symlink():
                continue
            if item.is_file() and item.suffix.lower() in {".jpg", ".jpeg", ".png", ".heic", ".mp4"}:
                safe_name = Path(item.name).name
                if safe_name in {"", ".", ".."} or "/" in safe_name or "\\" in safe_name:
                    continue
                target = dest / safe_name
                if target.is_symlink():
                    continue
                target.write_bytes(item.read_bytes())
                copied += 1
        ok = copied > 0 and all((dest / p.name).is_file() for p in src.rglob("*") if p.is_file() and p.suffix.lower() in {".jpg", ".jpeg", ".png"})
        return PeripheralResult(copied > 0, f"Copied {copied} photo(s) from the phone to {dest}.", verified=ok, backend="mtp-mock", details={"copied": copied})
    if shutil.which("gio") is None and runner is None:
        return PeripheralResult(False, "Copying from a phone needs MTP support. I can install gvfs-backends.", backend="mtp")
    listed = run(["gio", "mount", "-l"], runner=runner, timeout=10)
    blob = ((listed.stdout or "") + (listed.stderr or "")).lower()
    if "mtp://" not in blob:
        return PeripheralResult(False, "No phone is connected over MTP. Unlock the phone and choose file transfer.", backend="mtp")
    return PeripheralResult(False, "The phone is connected, but the photo copy did not finish.", backend="mtp")


# ---------------------------------------------------------------- camera / mic

def list_capture_devices(*, runner: Runner | None = None) -> dict[str, list[str]]:
    cams = [str(p) for p in sorted(Path("/dev").glob("video*"))]
    mics: list[str] = []
    if shutil.which("pactl") or runner is not None:
        proc = run(["pactl", "list", "sources", "short"], runner=runner, timeout=6)
        for line in (proc.stdout or "").splitlines():
            parts = line.split()
            if len(parts) >= 2 and not parts[1].endswith(".monitor"):
                mics.append(parts[1])
    return {"cameras": cams, "microphones": mics}


def _note_privacy(kind: str, device: str, *, active: bool) -> None:
    log = _load("privacy_devices.json", {"events": [], "active": {}})
    log.setdefault("events", []).append({"kind": kind, "device": device, "active": active, "at": time.time()})
    log.setdefault("active", {})[kind] = device if active else ""
    log["events"] = log["events"][-200:]
    _save("privacy_devices.json", log)


def switch_capture(kind: str, name: str = "", *, runner: Runner | None = None) -> PeripheralResult:
    devices = list_capture_devices(runner=runner)
    if kind == "mic":
        pool = devices["microphones"]
        if not pool:
            return PeripheralResult(False, "No microphone found.", backend="pulse")
        chosen = next((p for p in pool if name and name.lower() in p.lower()), pool[0])
        proc = run(["pactl", "set-default-source", chosen], runner=runner, timeout=5)
        ok = proc.returncode == 0
        if ok:
            _note_privacy("mic", chosen, active=True)
        return PeripheralResult(ok, f"Microphone set to {chosen}.", verified=ok, backend="pulse")
    pool = devices["cameras"]
    if not pool:
        return PeripheralResult(False, "No webcam is connected.", backend="v4l2")
    chosen = next((p for p in pool if name and name.lower() in p.lower()), pool[0])
    _save("camera.json", {"camera": chosen})
    _note_privacy("camera", chosen, active=True)
    return PeripheralResult(True, f"Camera set to {chosen}.", verified=True, backend="v4l2")


def test_mic(*, runner: Runner | None = None) -> PeripheralResult:
    devices = list_capture_devices(runner=runner)
    if not devices["microphones"]:
        return PeripheralResult(False, "No microphone is available to test.", backend="pulse")
    source = devices["microphones"][0]
    current = run(["pactl", "get-default-source"], runner=runner, timeout=5)
    if (current.stdout or "").strip():
        source = (current.stdout or "").strip()
    _note_privacy("mic", source, active=True)
    recorded = False
    if shutil.which("parecord") and runner is None:
        out = state_dir() / "mic-test.wav"
        out.unlink(missing_ok=True)
        try:
            subprocess.run(["timeout", "1", "parecord", "--device", source, "--channels=1", str(out)], capture_output=True, timeout=4, check=False)
        except (OSError, subprocess.TimeoutExpired):
            pass
        recorded = out.is_file() and out.stat().st_size > 44
    _note_privacy("mic", source, active=False)
    if recorded:
        return PeripheralResult(True, f"Microphone {source} recorded a short test.", verified=True, backend="pulse", details={"recorded": True})
    return PeripheralResult(True, f"Microphone {source} is available.", verified=True, backend="pulse", details={"recorded": False})


def privacy_indicator() -> dict[str, Any]:
    log = _load("privacy_devices.json", {"events": [], "active": {}})
    active = {k: v for k, v in (log.get("active") or {}).items() if v}
    return {"active": active, "in_use": bool(active), "events": len(log.get("events") or [])}


def camera_mic_receipt_section() -> dict[str, Any]:
    log = _load("privacy_devices.json", {"events": [], "active": {}})
    return {
        "camera_mic_events": len(log.get("events") or []),
        "currently_in_use": {k: v for k, v in (log.get("active") or {}).items() if v},
    }


# ---------------------------------------------------------------- intents

_INTENT_PATTERNS: list[tuple[str, str]] = [
    ("bt_headphones_mic", r"(headphones|headset).*(mic|call)|(casque).*(micro|appel)|(наушник).*(микрофон|звон)"),
    ("bt_headphones", r"connect (my )?(bluetooth )?(headphones|headset|earbuds)|connecte (mon |mes )?(casque|écouteurs)|подключи (мои )?наушники"),
    ("bt_mouse", r"connect (my )?(bluetooth )?mouse|connecte (ma )?souris|подключи (мою )?мыш"),
    ("bt_keyboard", r"connect (my )?(bluetooth )?keyboard|connecte (mon )?clavier|подключи (мою )?клавиатур"),
    ("bt_controller", r"connect (my )?(controller|gamepad)|connecte (ma )?manette|подключи (мой )?(геймпад|контроллер)"),
    ("bt_disconnect", r"headphones disconnected|casque déconnecté|наушники отключились"),
    ("print_preview", r"print preview|preview (the )?print|aperçu (avant )?impression|предпросмотр печати"),
    ("print", r"\b(print|imprime|imprimer|распечатай|напечатай)\b"),
    ("scan", r"\b(scan this|scan the|scan|scanner|numérise|отсканируй|сканируй)\b"),
    ("display_mirror", r"\b(mirror|dupliquer|miroir|дублир|зеркал)"),
    ("display_extend", r"\b(extend|étendre|расшир)"),
    ("display_external", r"only (the )?(tv|projector|external)|seulement (la télé|le projecteur)|только (телевизор|проектор)"),
    ("display_scale", r"\b(hidpi|scaling|scale|échelle|масштаб)"),
    ("battery", r"\b(battery|batterie|батаре|заряд)"),
    ("power_profile", r"power profile|profil d.alimentation|профиль питания"),
    ("lid", r"\b(lid|couvercle|крышк)"),
    ("brightness", r"\b(brightness|luminosité|яркость)"),
    ("phone_photos", r"copy (my )?photos|copier (mes )?photos|скопируй (мои )?фото"),
    ("usb_mount", r"mount (the )?(usb|drive)|monter (la clé|le disque)|смонтируй"),
    ("usb_eject", r"\b(eject|éjecte|извлеки)"),
    ("mic_test", r"test (the |my )?mic|tester (le )?micro|проверь микрофон"),
    ("privacy_cam", r"(camera|mic|webcam|microphone).*(in use|privacy)|indicateur de confidentialité|индикатор"),
    ("camera_switch", r"(switch|use|change).*(camera|webcam)|caméra|веб-?камер"),
    ("mic_switch", r"(switch|use|change).*(mic|microphone)|utilise (le )?micro|переключи микрофон"),
]


def parse_peripheral_intent(text: str) -> tuple[str, str] | None:
    raw = (text or "").strip()
    lower = raw.lower()
    if not lower:
        return None
    lang = "en"
    if re.search(r"[а-яё]", lower):
        lang = "ru"
    elif re.search(r"[àâçéèêëîïôùûü]", lower) or re.search(r"\b(connecte|imprime|batterie|casque)\b", lower):
        lang = "fr"
    for name, pattern in _INTENT_PATTERNS:
        if re.search(pattern, lower):
            return name, lang
    return None


def _document_from(text: str) -> str:
    m = re.search(r"(\S+\.(?:pdf|txt|md|odt|docx|png|jpg))", text, re.I)
    if m:
        return m.group(1)
    parts = text.strip().rstrip(".!?").split()
    return parts[-1] if len(parts) > 1 else ""


def handle_peripheral_text(text: str) -> PeripheralResult | None:
    parsed = parse_peripheral_intent(text)
    if parsed is None:
        return None
    intent, _lang = parsed
    lower = text.lower()
    if intent == "bt_headphones_mic":
        return connect_bluetooth("headphones", mic_needed=True)
    if intent == "bt_headphones":
        return connect_bluetooth("headphones")
    if intent == "bt_mouse":
        return connect_bluetooth("mouse")
    if intent == "bt_keyboard":
        return connect_bluetooth("keyboard")
    if intent == "bt_controller":
        return connect_bluetooth("controller")
    if intent == "bt_disconnect":
        return bluetooth_disconnected()
    if intent == "print_preview":
        return print_preview(_document_from(text))
    if intent == "print":
        return print_document(_document_from(text))
    if intent == "scan":
        return scan_document()
    if intent == "display_mirror":
        return apply_display_layout("mirror")
    if intent == "display_extend":
        return apply_display_layout("extend")
    if intent == "display_external":
        return apply_display_layout("external")
    if intent == "display_scale":
        m = re.search(r"(\d+(?:\.\d+)?)", text)
        scale = float(m.group(1)) if m else 2.0
        if scale > 4:
            scale = scale / 100.0
        connected = [o for o in list_displays() if o.get("connected")]
        return apply_display_layout("extend" if len(connected) > 1 else "internal", scale=scale)
    if intent == "battery":
        if any(k in lower for k in ("low", "faible", "низк")):
            return low_battery_guard()
        return battery_status()
    if intent == "power_profile":
        tier = "balanced"
        for key in ("weak", "strong", "performance", "power-saver", "balanced"):
            if key in lower:
                tier = key
        return set_power_profile(tier)
    if intent == "lid":
        action = "suspend"
        for key in ("hibernate", "lock", "nothing", "suspend"):
            if key in lower:
                action = key
        return set_lid_behavior(action)
    if intent == "brightness":
        m = re.search(r"(\d{1,3})", text)
        return set_brightness(int(m.group(1)) if m else 70)
    if intent == "phone_photos":
        return copy_phone_photos()
    if intent == "usb_mount":
        m = re.search(r"(/dev/\S+)", text)
        return mount_removable(m.group(1) if m else "")
    if intent == "usb_eject":
        m = re.search(r"(/dev/\S+)", text)
        return safe_eject(m.group(1) if m else "")
    if intent == "mic_test":
        return test_mic()
    if intent == "privacy_cam":
        info = privacy_indicator()
        if info["in_use"]:
            used = ", ".join(f"{k} ({v})" for k, v in info["active"].items())
            return PeripheralResult(True, f"In use now: {used}.", verified=True, backend="privacy")
        return PeripheralResult(True, "Camera and microphone are not in use.", verified=True, backend="privacy")
    if intent == "camera_switch":
        return switch_capture("camera")
    if intent == "mic_switch":
        return switch_capture("mic")
    return None
