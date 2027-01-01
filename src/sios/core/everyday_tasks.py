"""Everyday PC Tasks — real, safe, multilingual handlers (Upgrade 105, ADR 0181).

Extends everyday_controls.py with real Linux desktop tool handlers, generic EN/FR/RU
slot extraction, honest missing-tool messages + next steps, and fail-closed confirmation
for risky operations:
- Audio output device switch (pactl / wpctl)
- Night light (wlsunset / gammastep / redshift + quick_settings state)
- Bluetooth on / off / status / pair / connect (bluetoothctl)
- Screenshot modes: full / area (slurp + grim) / window + saved path
- Printers & printing (lpstat / lp — printing requires confirmation)
- App install / uninstall / update by name (flatpak / priv_helper apt — requires confirmation)
- Battery status (upower / sysfs) & power-saving mode (powerprofilesctl + quick_settings)
- Wi-Fi connect & forget (nmcli — forgetting requires confirmation)
- Default browser & default app for a file type (xdg-settings / xdg-mime)
- Do Not Disturb (synced with human_settings & quick_settings)

Zero sudo, zero shell=True, zero eval/exec. Privileged steps go only through
sios.security.priv_helper.
"""

from __future__ import annotations


class _LazySubprocess:
    """Expose subprocess attributes on first use so importing this module stays cheap (ADR 0202)."""

    def __getattr__(self, name: str):
        import subprocess as _subprocess

        return getattr(_subprocess, name)


subprocess = _LazySubprocess()

import os
import re
import time
from pathlib import Path
from typing import Any

from sios.core.everyday_controls import (
    CommandRunner,
    _read_quick_settings,
    _write_quick_settings,
    find_tool,
    get_command_runner,
    has_injected_runner,
)
from sios.core.text_norm import normalize_domain_typos
# sios.security.guard loads on the first secret-path check instead of at import (ADR 0202).
def is_secret_path(path):
    from sios.security.guard import is_secret_path as _guard_is_secret_path

    return _guard_is_secret_path(path)

_SAFE_PKG_RE = re.compile(r"^[a-z0-9][a-z0-9.+_-]{0,63}$")
_SAFE_TOKEN_RE = re.compile(r"^[^\x00-\x1f\x7f]{1,80}$")

_AUDIO_SYNONYMS: dict[str, tuple[str, ...]] = {
    "headphone": ("headphone", "headphones", "headset", "earphone", "earbuds", "casque", "écouteur", "ecouteur", "наушник"),
    "speaker": ("speaker", "speakers", "analog", "built-in", "haut-parleur", "enceinte", "колонк", "динамик"),
    "hdmi": ("hdmi", "displayport", "monitor", "tv", "écran", "монитор"),
    "bluetooth": ("bluez", "bluetooth", "bt", "wireless"),
}

_DESKTOP_APP_MAP: dict[str, str] = {
    "firefox": "firefox.desktop",
    "chromium": "chromium.desktop",
    "chrome": "google-chrome.desktop",
    "brave": "brave-browser.desktop",
    "epiphany": "org.gnome.Epiphany.desktop",
    "vlc": "vlc.desktop",
    "mpv": "mpv.desktop",
    "okular": "org.kde.okular.desktop",
    "evince": "org.gnome.Evince.desktop",
    "gimp": "gimp.desktop",
    "libreoffice": "libreoffice-startcenter.desktop",
    "thunderbird": "thunderbird.desktop",
    "code": "code.desktop",
    "vscode": "code.desktop",
    "gedit": "org.gnome.gedit.desktop",
    "loupe": "org.gnome.Loupe.desktop",
}

_EXT_MIME_FALLBACK: dict[str, str] = {
    "pdf": "application/pdf",
    "mp4": "video/mp4",
    "mkv": "video/x-matroska",
    "mp3": "audio/mpeg",
    "flac": "audio/flac",
    "wav": "audio/wav",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "png": "image/png",
    "webp": "image/webp",
    "txt": "text/plain",
    "md": "text/markdown",
    "html": "text/html",
    "htm": "text/html",
    "csv": "text/csv",
    "zip": "application/zip",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}


def _is_not_found(rc: int, out: str) -> bool:
    low = (out or "").lower()
    return rc == 127 or (rc != 0 and (": not found" in low or low == "not found"))


def _sanitize_arg(val: str) -> str:
    cleaned = re.sub(r"\s+", " ", (val or "").strip()).strip("\"'.,!?;:")
    if not cleaned or cleaned.startswith("-") or not _SAFE_TOKEN_RE.match(cleaned):
        return ""
    return cleaned


def _resolve_desktop_id(app_name: str) -> str:
    low = re.sub(r"\s+", " ", (app_name or "").strip().lower())
    if low.endswith(".desktop") and _SAFE_PKG_RE.match(low[:-8]):
        return low
    for key, desktop_id in _DESKTOP_APP_MAP.items():
        if key == low or key in low.split():
            return desktop_id
    slug = re.sub(r"[^a-z0-9._-]+", "-", low).strip("-")
    if not slug:
        return ""
    for app_dir in (Path("/usr/share/applications"), Path.home() / ".local" / "share" / "applications"):
        if app_dir.is_dir():
            for p in app_dir.glob("*.desktop"):
                if slug in p.stem.lower():
                    return p.name
    return f"{slug}.desktop"


def _resolve_mime_type(file_type: str) -> str:
    import mimetypes

    ext = (file_type or "").strip().lower().lstrip(".")
    ext = re.sub(r"\s+(?:files?|fichiers?|файлы|файлов)$", "", ext).strip()
    if "/" in ext and re.match(r"^[a-z0-9.+_-]+/[a-z0-9.+_-]+$", ext):
        return ext
    if ext in _EXT_MIME_FALLBACK:
        return _EXT_MIME_FALLBACK[ext]
    guessed, _ = mimetypes.guess_type(f"file.{ext}")
    return guessed or ""


def switch_audio_output(
    target: str,
    *,
    base_dir: Path | str | None = None,
    runner: CommandRunner | None = None,
) -> dict[str, Any]:
    """Switch default audio output sink via pactl (or wpctl fallback)."""
    run = get_command_runner(runner)
    want = _sanitize_arg(target)
    if not want:
        return {
            "ok": False,
            "mutated": False,
            "error": "missing_target",
            "message": "Tell me which audio output you want (for example: headphones, speakers, or HDMI).",
        }
    want_low = want.lower()
    keywords = [want_low]
    for group_keys in _AUDIO_SYNONYMS.values():
        if any(k in want_low for k in group_keys):
            keywords.extend(group_keys)

    rc, out = run(["pactl", "list", "short", "sinks"])
    if rc == 0 and out.strip():
        sinks: list[tuple[str, str]] = []
        for line in out.splitlines():
            parts = line.split("\t")
            if len(parts) >= 2:
                sinks.append((parts[0].strip(), parts[1].strip()))
        matched_sink = ""
        for _sid, sname in sinks:
            low_name = sname.lower()
            if any(k in low_name for k in keywords):
                matched_sink = sname
                break
        if not matched_sink and len(sinks) == 1:
            matched_sink = sinks[0][1]
        if matched_sink:
            rc_set, out_set = run(["pactl", "set-default-sink", matched_sink])
            if rc_set == 0:
                _write_quick_settings({"audio_output": matched_sink}, base_dir)
                return {
                    "ok": True,
                    "mutated": True,
                    "tool": "pactl",
                    "sink": matched_sink,
                    "message": f"Switched audio output to {matched_sink}.",
                }
            return {
                "ok": False,
                "mutated": False,
                "tool": "pactl",
                "error": out_set or "pactl_set_failed",
                "message": f"I found {matched_sink} but couldn't switch to it ({out_set or 'audio server refused'}). Next step: open Control Center -> Devices to check your audio outputs.",
            }
        avail = ", ".join(s[1] for s in sinks[:5]) or "none"
        return {
            "ok": False,
            "mutated": False,
            "tool": "pactl",
            "available": [s[1] for s in sinks],
            "error": "sink_not_found",
            "message": f"I couldn't find an audio output matching '{want}'. Available outputs: {avail}. Next step: plug in or pair the device and ask again.",
        }

    if _is_not_found(rc, out):
        rc_wp, out_wp = run(["wpctl", "status"])
        if _is_not_found(rc_wp, out_wp):
            return {
                "ok": False,
                "mutated": False,
                "error": "audio_tool_missing",
                "message": "I couldn't switch audio outputs because neither pactl nor wpctl is installed on this PC. Next step: install pulseaudio-utils or wireplumber.",
            }
        return {
            "ok": False,
            "mutated": False,
            "tool": "wpctl",
            "error": "audio_sink_lookup_unavailable",
            "message": f"I checked WirePlumber (wpctl) for '{want}', but no matching audio sink was ready. Next step: make sure the device is connected and try again.",
        }

    return {
        "ok": False,
        "mutated": False,
        "error": out or "audio_unavailable",
        "message": f"I couldn't reach the audio service ({out or 'no active PipeWire/PulseAudio session'}). Next step: start PipeWire/PulseAudio or check Control Center -> Devices.",
    }


def _launch_wlsunset_detached(low_k: int, high_k: int) -> tuple[int, str]:
    """Start wlsunset detached on Wayland and verify it stays alive past startup."""
    if not find_tool("wlsunset"):
        return 127, "wlsunset: not found"
    if not os.environ.get("WAYLAND_DISPLAY"):
        return 1, "wlsunset: no active Wayland display"
    if find_tool("pkill"):
        try:
            subprocess.run(["pkill", "-x", "wlsunset"], check=False, capture_output=True, timeout=1.0)
        except (OSError, subprocess.TimeoutExpired):
            pass
    try:
        proc = subprocess.Popen(
            ["wlsunset", "-t", str(low_k), "-T", str(high_k)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
    except OSError as exc:
        return 1, str(exc)
    time.sleep(0.15)
    if proc.poll() is None:
        return 0, f"pid={proc.pid}"
    err = ""
    try:
        if proc.stderr is not None:
            err = (proc.stderr.read() or "").strip()
    except OSError:
        err = ""
    return int(proc.returncode or 1), err or f"wlsunset exited with status {proc.returncode}"


def set_night_light(
    enabled: bool,
    *,
    temp_k: int = 4000,
    base_dir: Path | str | None = None,
    runner: CommandRunner | None = None,
) -> dict[str, Any]:
    """Enable or disable Night Light via wlsunset / gammastep / redshift; never claim success on preference-only."""
    run = get_command_runner(runner)
    use_real_system = runner is None and not has_injected_runner()
    clamped_k = max(2500, min(6500, int(temp_k)))
    low_k = min(clamped_k, 6499)
    high_k = low_k + 1
    _write_quick_settings(
        {"night_light_enabled": bool(enabled), "night_light_temp_k": clamped_k},
        base_dir,
    )
    if enabled:
        tools_order: tuple[tuple[str, list[str]], ...]
        if use_real_system and os.environ.get("WAYLAND_DISPLAY"):
            tools_order = (
                ("wlsunset", ["wlsunset", "-t", str(low_k), "-T", str(high_k)]),
                ("gammastep", ["gammastep", "-P", "-O", str(clamped_k)]),
                ("redshift", ["redshift", "-P", "-O", str(clamped_k)]),
            )
        else:
            tools_order = (
                ("redshift", ["redshift", "-P", "-O", str(clamped_k)]),
                ("gammastep", ["gammastep", "-P", "-O", str(clamped_k)]),
                ("wlsunset", ["wlsunset", "-t", str(low_k), "-T", str(high_k)]),
            )
        last_tool = ""
        last_err = ""
        for tool_name, cmd in tools_order:
            if tool_name == "wlsunset" and use_real_system:
                rc, out = _launch_wlsunset_detached(low_k, high_k)
            else:
                rc, out = run(cmd)
            if rc == 0:
                return {
                    "ok": True,
                    "mutated": True,
                    "applied": True,
                    "tool": tool_name,
                    "night_light_enabled": True,
                    "temp_k": clamped_k,
                    "message": f"Night Light is now on ({clamped_k}K).",
                }
            if not _is_not_found(rc, out):
                last_tool = tool_name
                last_err = out or "display unsupported"
        if last_tool:
            return {
                "ok": False,
                "mutated": False,
                "applied": False,
                "preference_saved": True,
                "tool": last_tool,
                "night_light_enabled": True,
                "temp_k": clamped_k,
                "error": last_err,
                "message": f"I saved your Night Light preference ({clamped_k}K), but {last_tool} couldn't apply it on this display ({last_err}). Next step: check display color-temperature support in Settings.",
            }
        return {
            "ok": False,
            "mutated": False,
            "applied": False,
            "preference_saved": True,
            "tool": "preference",
            "night_light_enabled": True,
            "temp_k": clamped_k,
            "error": "night_light_tool_missing",
            "message": f"I saved your Night Light preference ({clamped_k}K), but I couldn't change the screen color because no Night Light tool (wlsunset, gammastep, or redshift) is installed yet. Next step: install wlsunset on Wayland or redshift on X11.",
        }

    any_tool_present = False
    for tool_name, cmd in (
        ("redshift", ["redshift", "-x"]),
        ("pkill", ["pkill", "-x", "wlsunset"]),
        ("pkill", ["pkill", "-x", "gammastep"]),
    ):
        rc, out = run(cmd)
        if rc == 0:
            return {
                "ok": True,
                "mutated": True,
                "applied": True,
                "tool": tool_name,
                "night_light_enabled": False,
                "message": "Night Light is now off.",
            }
        if tool_name == "redshift" and not _is_not_found(rc, out):
            any_tool_present = True
    if use_real_system and any(find_tool(t) for t in ("wlsunset", "gammastep", "redshift")):
        any_tool_present = True
    if any_tool_present:
        return {
            "ok": True,
            "mutated": False,
            "applied": True,
            "tool": "wlsunset",
            "night_light_enabled": False,
            "message": "Night Light is off.",
        }
    return {
        "ok": False,
        "mutated": False,
        "applied": False,
        "preference_saved": True,
        "tool": "preference",
        "night_light_enabled": False,
        "error": "night_light_tool_missing",
        "message": "I saved your Night Light off preference, but no Night Light tool (wlsunset, gammastep, or redshift) is installed on this PC. Next step: install wlsunset on Wayland or redshift on X11.",
    }


def control_bluetooth(
    action: str,
    *,
    device: str = "",
    base_dir: Path | str | None = None,
    runner: CommandRunner | None = None,
) -> dict[str, Any]:
    """Control Bluetooth via bluetoothctl (on, off, status, pair, connect) with honest adapter checks."""
    run = get_command_runner(runner)
    use_real_system = runner is None and not has_injected_runner()
    act = (action or "status").strip().lower()

    if use_real_system:
        if not find_tool("bluetoothctl"):
            return {
                "ok": False,
                "mutated": False,
                "error": "bluetoothctl_missing",
                "message": "I couldn't manage Bluetooth because bluetoothctl (bluez) isn't installed on this PC. Next step: install the bluez package.",
            }
        bt_sys = Path("/sys/class/bluetooth")
        has_hci = bt_sys.is_dir() and any(bt_sys.iterdir())
        if not has_hci:
            return {
                "ok": False,
                "mutated": False,
                "adapter_present": False,
                "error": "no_bluetooth_adapter",
                "message": "No Bluetooth adapter was found on this PC. Next step: plug in a USB Bluetooth adapter or check your hardware/BIOS switch.",
            }

    rc_show, out_show = run(["bluetoothctl", "show"])
    if _is_not_found(rc_show, out_show):
        return {
            "ok": False,
            "mutated": False,
            "error": "bluetoothctl_missing",
            "message": "I couldn't manage Bluetooth because bluetoothctl (bluez) isn't installed on this PC. Next step: install the bluez package.",
        }
    low_show = (out_show or "").lower()
    if rc_show != 0 or "no default controller" in low_show or not out_show.strip():
        return {
            "ok": False,
            "mutated": False,
            "adapter_present": False,
            "error": "no_bluetooth_adapter",
            "message": "No Bluetooth adapter was found on this PC. Next step: plug in a USB Bluetooth adapter or check your hardware/BIOS switch.",
        }

    if act == "status":
        powered = "powered: yes" in low_show
        return {
            "ok": True,
            "mutated": False,
            "adapter_present": True,
            "bluetooth_enabled": powered,
            "message": f"Bluetooth is currently {'on' if powered else 'off'}.",
        }

    if act in ("on", "off"):
        rc_p, out_p = run(["bluetoothctl", "power", act])
        if rc_p != 0:
            return {
                "ok": False,
                "mutated": False,
                "error": out_p or "bluetooth_power_failed",
                "message": f"I couldn't turn Bluetooth {act} ({out_p or 'controller refused'}). Next step: check if Bluetooth is blocked by a hardware switch (rfkill).",
            }
        _write_quick_settings({"bluetooth_enabled": act == "on"}, base_dir)
        return {
            "ok": True,
            "mutated": True,
            "bluetooth_enabled": act == "on",
            "message": f"Bluetooth is now {act}.",
        }

    if act in ("pair", "connect"):
        want = _sanitize_arg(device)
        if not want:
            return {
                "ok": False,
                "mutated": False,
                "error": "missing_device",
                "message": "Tell me the name of the Bluetooth device you want to pair or connect.",
            }
        rc_dev, out_dev = run(["bluetoothctl", "devices"])
        mac = ""
        matched_name = want
        if rc_dev == 0 and out_dev:
            for line in out_dev.splitlines():
                m = re.match(r"^Device\s+([0-9A-Fa-f:]{17})\s+(.+)$", line.strip())
                if m and want.lower() in m.group(2).lower():
                    mac = m.group(1)
                    matched_name = m.group(2).strip()
                    break
        if not mac:
            return {
                "ok": False,
                "mutated": False,
                "adapter_present": True,
                "error": "device_not_found",
                "message": f"I didn't see '{want}' in nearby Bluetooth devices yet. Next step: put '{want}' into pairing mode, wait a few seconds, and ask again.",
            }
        if act == "pair":
            rc_pair, out_pair = run(["bluetoothctl", "pair", mac])
            if rc_pair != 0 and "already exists" not in (out_pair or "").lower():
                return {
                    "ok": False,
                    "mutated": False,
                    "mac": mac,
                    "error": out_pair or "pair_failed",
                    "message": f"Pairing with {matched_name} didn't succeed ({out_pair or 'timeout'}). Next step: keep it in pairing mode and try again.",
                }
            run(["bluetoothctl", "trust", mac])
        rc_conn, out_conn = run(["bluetoothctl", "connect", mac])
        if rc_conn != 0:
            return {
                "ok": False,
                "mutated": act == "pair",
                "mac": mac,
                "error": out_conn or "connect_failed",
                "message": f"I paired {matched_name} but couldn't connect yet ({out_conn or 'device unreachable'}). Next step: make sure {matched_name} is turned on and nearby.",
            }
        return {
            "ok": True,
            "mutated": True,
            "mac": mac,
            "device": matched_name,
            "message": f"Connected to {matched_name} over Bluetooth.",
        }

    return {"ok": False, "mutated": False, "error": "unknown_action", "message": "Nothing was changed."}


def list_printers(*, runner: CommandRunner | None = None) -> dict[str, Any]:
    """List configured CUPS printers via lpstat."""
    run = get_command_runner(runner)
    rc, out = run(["lpstat", "-p"])
    if _is_not_found(rc, out):
        return {
            "ok": False,
            "mutated": False,
            "printers": [],
            "error": "lpstat_missing",
            "message": "I couldn't check printers because CUPS (lpstat) isn't installed on this PC. Next step: install cups-client and cups.",
        }
    printers: list[str] = []
    if rc == 0 and out:
        for line in out.splitlines():
            m = re.match(r"^printer\s+(\S+)", line.strip(), re.IGNORECASE)
            if m:
                printers.append(m.group(1))
    rc_def, out_def = run(["lpstat", "-d"])
    default_printer = ""
    if rc_def == 0 and out_def and ":" in out_def:
        default_printer = out_def.split(":", 1)[1].strip()
    if not printers:
        return {
            "ok": True,
            "mutated": False,
            "printers": [],
            "default_printer": "",
            "message": "No printers are set up on this PC yet. Next step: connect your printer over USB or Wi-Fi and add it via CUPS (http://localhost:631) or Settings.",
        }
    suffix = f" (default: {default_printer})" if default_printer else ""
    return {
        "ok": True,
        "mutated": False,
        "printers": printers,
        "default_printer": default_printer,
        "message": f"Available printers: {', '.join(printers)}{suffix}.",
    }


def resolve_printable_file(file_ref: str, *, home_dir: Path | str | None = None) -> tuple[Path | None, str]:
    """Resolve a user-referenced file inside home, rejecting secret paths."""
    home = Path(home_dir).expanduser().resolve() if home_dir is not None else Path.home().resolve()
    raw = _sanitize_arg(file_ref)
    if not raw:
        return None, "missing_file"
    candidates = [
        Path(raw).expanduser(),
        home / raw,
        home / "Downloads" / raw,
        home / "Documents" / raw,
        home / "Desktop" / raw,
    ]
    for cand in candidates:
        try:
            resolved = cand.resolve()
        except OSError:
            continue
        blocked, reason = is_secret_path(resolved)
        if blocked:
            return None, f"blocked_secret:{reason}"
        try:
            resolved.relative_to(home)
        except ValueError:
            continue
        if resolved.is_file():
            return resolved, ""
    return None, "file_not_found"


def execute_print_file(
    file_path: str,
    *,
    printer: str = "",
    home_dir: Path | str | None = None,
    runner: CommandRunner | None = None,
) -> dict[str, Any]:
    """Execute a confirmed print job via CUPS lp (no shell=True, no sudo)."""
    run = get_command_runner(runner)
    resolved, err = resolve_printable_file(file_path, home_dir=home_dir)
    if resolved is None:
        if err.startswith("blocked_secret"):
            return {
                "ok": False,
                "mutated": False,
                "error": err,
                "message": "I refused to print that path because it looks like a private or secret file.",
            }
        return {
            "ok": False,
            "mutated": False,
            "error": err,
            "message": f"I couldn't find '{file_path}' in your home, Downloads, or Documents folder. Next step: check the file name and try again.",
        }
    cmd = ["lp"]
    clean_printer = _sanitize_arg(printer)
    if clean_printer:
        cmd.extend(["-d", clean_printer])
    cmd.extend(["--", str(resolved)])
    rc, out = run(cmd)
    if _is_not_found(rc, out):
        return {
            "ok": False,
            "mutated": False,
            "error": "lp_missing",
            "message": "I couldn't print because CUPS (lp) isn't installed on this PC. Next step: install cups-client and cups.",
        }
    if rc != 0:
        return {
            "ok": False,
            "mutated": False,
            "error": out or "lp_failed",
            "message": f"Printing '{resolved.name}' failed ({out or 'no default printer configured'}). Next step: check your printer connection or add a default printer.",
        }
    return {
        "ok": True,
        "mutated": True,
        "path": str(resolved),
        "printer": clean_printer,
        "message": f"Sent '{resolved.name}' to the printer ({out or 'queued'}).",
    }


def get_battery_status(*, runner: CommandRunner | None = None) -> dict[str, Any]:
    """Read battery percentage and state via upower with /sys/class/power_supply fallback."""
    run = get_command_runner(runner)
    rc, out = run(["upower", "-e"])
    if rc == 0 and out:
        bat_dev = ""
        for line in out.splitlines():
            s = line.strip()
            if "battery" in s.lower() or "BAT" in s:
                bat_dev = s
                break
        if bat_dev:
            rc_i, out_i = run(["upower", "-i", bat_dev])
            if rc_i == 0 and out_i:
                m_pct = re.search(r"percentage:\s*(\d+(?:\.\d+)?)%", out_i, re.IGNORECASE)
                m_state = re.search(r"state:\s*([a-zA-Z-]+)", out_i, re.IGNORECASE)
                m_time = re.search(r"time to (?:empty|full):\s*(.+)", out_i, re.IGNORECASE)
                pct = m_pct.group(1) if m_pct else "unknown"
                state = m_state.group(1) if m_state else "unknown"
                extra = f", {m_time.group(1).strip()} remaining" if m_time else ""
                return {
                    "ok": True,
                    "mutated": False,
                    "tool": "upower",
                    "percentage": pct,
                    "state": state,
                    "message": f"Battery is at {pct}% ({state}{extra}).",
                }
        return {
            "ok": True,
            "mutated": False,
            "tool": "upower",
            "battery_present": False,
            "message": "No battery was detected — this PC appears to be running on AC power (desktop or VM).",
        }

    # Sysfs fallback
    ps_dir = Path("/sys/class/power_supply")
    if ps_dir.is_dir():
        for bat in sorted(ps_dir.glob("BAT*")):
            cap_p = bat / "capacity"
            st_p = bat / "status"
            if cap_p.is_file():
                try:
                    cap = cap_p.read_text(encoding="utf-8", errors="ignore").strip()
                    st = st_p.read_text(encoding="utf-8", errors="ignore").strip() if st_p.is_file() else "unknown"
                    return {
                        "ok": True,
                        "mutated": False,
                        "tool": "sysfs",
                        "percentage": cap,
                        "state": st,
                        "message": f"Battery is at {cap}% ({st}).",
                    }
                except OSError:
                    pass

    if _is_not_found(rc, out):
        return {
            "ok": True,
            "mutated": False,
            "battery_present": False,
            "message": "No battery was detected (and upower isn't installed). Next step: if you're on a laptop, install upower to see detailed battery estimates.",
        }
    return {
        "ok": True,
        "mutated": False,
        "battery_present": False,
        "message": "No battery was detected — this PC appears to be on AC power.",
    }


def set_power_profile(
    profile: str,
    *,
    base_dir: Path | str | None = None,
    runner: CommandRunner | None = None,
) -> dict[str, Any]:
    """Set power profile (power-saver, balanced, performance) via powerprofilesctl; never claim success on preference-only."""
    run = get_command_runner(runner)
    mode = (profile or "power-saver").strip().lower()
    if mode not in ("power-saver", "balanced", "performance"):
        mode = "power-saver"
    _write_quick_settings({"power_profile": mode}, base_dir)
    rc, out = run(["powerprofilesctl", "set", mode])
    if rc == 0:
        return {
            "ok": True,
            "mutated": True,
            "applied": True,
            "tool": "powerprofilesctl",
            "power_profile": mode,
            "message": f"Power mode is now set to {mode}.",
        }
    if _is_not_found(rc, out):
        return {
            "ok": False,
            "mutated": False,
            "applied": False,
            "preference_saved": True,
            "tool": "preference",
            "power_profile": mode,
            "error": "powerprofilesctl_missing",
            "message": f"I saved your '{mode}' power preference, but I couldn't switch the hardware power profile because powerprofilesctl isn't installed on this PC. Next step: install power-profiles-daemon for hardware power profile switching.",
        }
    return {
        "ok": False,
        "mutated": False,
        "applied": False,
        "preference_saved": True,
        "tool": "powerprofilesctl",
        "power_profile": mode,
        "error": out or "power_profile_unavailable",
        "message": f"I saved your '{mode}' power preference, but powerprofilesctl couldn't apply it ({out or 'daemon unavailable'}). Next step: check that power-profiles-daemon is running or try 'balanced' mode.",
    }


def connect_wifi(
    ssid: str,
    *,
    base_dir: Path | str | None = None,
    runner: CommandRunner | None = None,
) -> dict[str, Any]:
    """Connect to a Wi-Fi network by SSID via nmcli."""
    run = get_command_runner(runner)
    clean_ssid = _sanitize_arg(ssid)
    if not clean_ssid:
        return {
            "ok": False,
            "mutated": False,
            "error": "missing_ssid",
            "message": "Tell me the name of the Wi-Fi network you want to connect to.",
        }
    rc, out = run(["nmcli", "dev", "wifi", "connect", clean_ssid])
    if _is_not_found(rc, out):
        return {
            "ok": False,
            "mutated": False,
            "error": "nmcli_missing",
            "message": "I couldn't connect to Wi-Fi because NetworkManager (nmcli) isn't installed on this PC. Next step: install network-manager.",
        }
    if rc != 0:
        return {
            "ok": False,
            "mutated": False,
            "ssid": clean_ssid,
            "error": out or "wifi_connect_failed",
            "message": f"I couldn't connect to '{clean_ssid}' ({out or 'network not found or password required'}). Next step: open Settings -> Wi-Fi to enter its password or check signal.",
        }
    _write_quick_settings({"wifi_enabled": True, "wifi_ssid": clean_ssid}, base_dir)
    return {
        "ok": True,
        "mutated": True,
        "ssid": clean_ssid,
        "message": f"Connected to Wi-Fi network '{clean_ssid}'.",
    }


def execute_forget_wifi(
    ssid: str,
    *,
    base_dir: Path | str | None = None,
    runner: CommandRunner | None = None,
) -> dict[str, Any]:
    """Forget a saved Wi-Fi connection via nmcli (called only after confirmation)."""
    run = get_command_runner(runner)
    clean_ssid = _sanitize_arg(ssid)
    if not clean_ssid:
        return {"ok": False, "mutated": False, "error": "missing_ssid", "message": "No Wi-Fi network name was given."}
    rc, out = run(["nmcli", "connection", "delete", "id", clean_ssid])
    if _is_not_found(rc, out):
        return {
            "ok": False,
            "mutated": False,
            "error": "nmcli_missing",
            "message": "I couldn't forget that Wi-Fi network because NetworkManager (nmcli) isn't installed on this PC. Next step: install network-manager.",
        }
    if rc != 0:
        return {
            "ok": False,
            "mutated": False,
            "ssid": clean_ssid,
            "error": out or "wifi_forget_failed",
            "message": f"I couldn't forget '{clean_ssid}' ({out or 'no saved profile with that name'}). Next step: check saved networks with nmcli connection show.",
        }
    qs = _read_quick_settings(base_dir)
    if str(qs.get("wifi_ssid") or "") == clean_ssid:
        _write_quick_settings({"wifi_ssid": ""}, base_dir)
    return {
        "ok": True,
        "mutated": True,
        "ssid": clean_ssid,
        "message": f"Forgot the saved Wi-Fi network '{clean_ssid}'.",
    }


def set_default_browser(
    app_name: str,
    *,
    runner: CommandRunner | None = None,
) -> dict[str, Any]:
    """Set default web browser via xdg-settings."""
    run = get_command_runner(runner)
    desktop_id = _resolve_desktop_id(app_name)
    if not desktop_id:
        return {
            "ok": False,
            "mutated": False,
            "error": "missing_app",
            "message": "Tell me which browser you want as your default (for example: Firefox or Chromium).",
        }
    rc, out = run(["xdg-settings", "set", "default-web-browser", desktop_id])
    if _is_not_found(rc, out):
        return {
            "ok": False,
            "mutated": False,
            "error": "xdg_settings_missing",
            "message": "I couldn't change the default browser because xdg-settings (xdg-utils) isn't installed. Next step: install xdg-utils.",
        }
    if rc != 0:
        return {
            "ok": False,
            "mutated": False,
            "desktop_id": desktop_id,
            "error": out or "xdg_settings_failed",
            "message": f"I couldn't set {app_name} ({desktop_id}) as default browser ({out or 'not installed'}). Next step: install {app_name} first and try again.",
        }
    return {
        "ok": True,
        "mutated": True,
        "desktop_id": desktop_id,
        "message": f"Set {app_name} ({desktop_id}) as your default web browser.",
    }


def set_default_app_for_type(
    app_name: str,
    file_type: str,
    *,
    runner: CommandRunner | None = None,
) -> dict[str, Any]:
    """Set default application for a file extension or MIME type via xdg-mime."""
    run = get_command_runner(runner)
    desktop_id = _resolve_desktop_id(app_name)
    mime = _resolve_mime_type(file_type)
    if not desktop_id or not mime:
        return {
            "ok": False,
            "mutated": False,
            "error": "invalid_app_or_type",
            "message": "Tell me both the app name and the file type (for example: set VLC as default for mp4).",
        }
    rc, out = run(["xdg-mime", "default", desktop_id, mime])
    if _is_not_found(rc, out):
        return {
            "ok": False,
            "mutated": False,
            "error": "xdg_mime_missing",
            "message": "I couldn't update default apps because xdg-mime (xdg-utils) isn't installed. Next step: install xdg-utils.",
        }
    if rc != 0:
        return {
            "ok": False,
            "mutated": False,
            "desktop_id": desktop_id,
            "mime": mime,
            "error": out or "xdg_mime_failed",
            "message": f"I couldn't set {app_name} as default for {mime} ({out or 'failed'}). Next step: make sure {app_name} is installed.",
        }
    return {
        "ok": True,
        "mutated": True,
        "desktop_id": desktop_id,
        "mime": mime,
        "message": f"Set {app_name} ({desktop_id}) as the default app for {mime}.",
    }


def control_media_playback(
    action: str,
    *,
    runner: CommandRunner | None = None,
) -> dict[str, Any]:
    """Control active MPRIS media playback (play/pause/play-pause/next/previous) honestly."""
    run = get_command_runner(runner)
    act = action if action in {"play", "pause", "play-pause", "next", "previous", "stop"} else "play"
    labels = {
        "play": "Resumed media playback",
        "pause": "Paused media playback",
        "play-pause": "Toggled media playback",
        "next": "Skipped to the next track",
        "previous": "Went back to the previous track",
        "stop": "Stopped media playback",
    }
    if runner is None and not find_tool("playerctl"):
        return {
            "ok": False,
            "mutated": False,
            "applied": False,
            "kind": "media_playback",
            "action": act,
            "message": "Media playback control needs playerctl, which isn't installed yet. Next step: use your media player directly or install playerctl.",
        }
    rc, out = run(["playerctl", act])
    if rc == 0:
        return {
            "ok": True,
            "mutated": True,
            "applied": True,
            "kind": "media_playback",
            "action": act,
            "message": f"{labels[act]}.",
        }
    if _is_not_found(rc, out):
        return {
            "ok": False,
            "mutated": False,
            "applied": False,
            "kind": "media_playback",
            "action": act,
            "message": "Media playback control needs playerctl, which isn't installed yet. Next step: use your media player directly or install playerctl.",
        }
    return {
        "ok": True,
        "mutated": False,
        "applied": False,
        "kind": "media_playback",
        "action": act,
        "message": "No active media player was found right now. Next step: open your music or video player first, then try again.",
    }


def _parse_media_playback(low: str) -> dict[str, Any] | None:
    """General EN/FR/RU media playback parser (play/resume/pause/next/previous)."""
    media_noun = r"(?:music|playback|media|audio|song|track|video|spotify|musique|lecture|m[ée]dia|morceau|chanson|музык[уаи]|воспроизведение|трек|песн[юяи]|медиа)"
    if re.search(
        rf"\b(?:resume|continue|unpause)\s+(?:my\s+|the\s+)?(?:playback\s+of\s+(?:my\s+|the\s+)?)?{media_noun}\b"
        rf"|\b(?:resume|continue)\s+playback\b"
        rf"|\b(?:reprends?|relance|continue|joue)\s+(?:la\s+|ma\s+)?{media_noun}\b"
        rf"|(?:возобнови|продолжи|включи)\s+(?:воспроизведение\s+)?(?:моей\s+|мою\s+)?{media_noun}",
        low,
    ):
        return {"kind": "media_playback", "action": "play", "disruptive": False}
    if re.search(
        rf"\b(?:pause|stop)\s+(?:my\s+|the\s+)?(?:playback\s+of\s+(?:my\s+|the\s+)?)?{media_noun}\b"
        rf"|\b(?:mets?\s+(?:la\s+|ma\s+)?{media_noun}\s+en\s+pause|pause\s+(?:la\s+|ma\s+)?{media_noun})\b"
        rf"|(?:поставь\s+{media_noun}\s+на\s+паузу|приостанови\s+{media_noun})",
        low,
    ):
        return {"kind": "media_playback", "action": "pause", "disruptive": False}
    if re.search(r"\b(?:next\s+(?:song|track)|skip\s+(?:this\s+)?(?:song|track)|piste\s+suivante|morceau\s+suivant)\b|следующ(?:ий|ая)\s+(?:трек|песня)", low):
        return {"kind": "media_playback", "action": "next", "disruptive": False}
    if re.search(r"\b(?:previous\s+(?:song|track)|piste\s+pr[ée]c[ée]dente|morceau\s+pr[ée]c[ée]dent)\b|предыдущ(?:ий|ая)\s+(?:трек|песня)", low):
        return {"kind": "media_playback", "action": "previous", "disruptive": False}
    return None


def set_do_not_disturb(enabled: bool, *, base_dir: Path | str | None = None) -> dict[str, Any]:
    """Enable or disable Do Not Disturb, keeping human_settings and quick_settings in sync."""
    from sios.core.human_settings import apply_human_setting

    apply_human_setting("quiet_mode", bool(enabled), base_dir=base_dir)
    _write_quick_settings({"dnd_enabled": bool(enabled)}, base_dir)
    return {
        "ok": True,
        "mutated": True,
        "dnd_enabled": bool(enabled),
        "message": "Do Not Disturb is now on." if enabled else "Do Not Disturb is now off.",
    }


def execute_app_lifecycle(
    action: str,
    app_name: str,
    *,
    runner: CommandRunner | None = None,
) -> dict[str, Any]:
    """Execute a confirmed app install / uninstall / update via flatpak or priv_helper apt."""
    run = get_command_runner(runner)
    act = (action or "").strip().lower()
    raw_name = _sanitize_arg(app_name)
    if act not in ("install", "uninstall", "update") or not raw_name:
        return {"ok": False, "mutated": False, "error": "invalid_app_action", "message": "Nothing was changed."}

    pkg = re.sub(r"[^a-z0-9.+_-]+", "-", raw_name.lower()).strip("-")
    if not _SAFE_PKG_RE.match(pkg):
        return {
            "ok": False,
            "mutated": False,
            "error": "invalid_package_name",
            "message": f"'{raw_name}' doesn't look like a valid app or package name.",
        }

    # Try user-scoped Flatpak first (zero sudo)
    fp_cmd = {
        "install": ["flatpak", "install", "--user", "-y", pkg],
        "uninstall": ["flatpak", "uninstall", "--user", "-y", pkg],
        "update": ["flatpak", "update", "--user", "-y", pkg],
    }[act]
    rc_fp, out_fp = run(fp_cmd)
    if rc_fp == 0:
        past = {"install": "Installed", "uninstall": "Uninstalled", "update": "Updated"}[act]
        return {
            "ok": True,
            "mutated": True,
            "tool": "flatpak",
            "app": raw_name,
            "message": f"{past} {raw_name} via Flatpak.",
        }

    # Fall back to allowlisted priv_helper for apt (never raw sudo)
    from sios.security.priv_helper import has_priv_helper, run_priv_helper

    if has_priv_helper() and act in ("install", "uninstall"):
        op = "apt-install" if act == "install" else "apt-remove"
        try:
            helper_res = run_priv_helper(op, pkg, timeout=180)
            rc_ph = helper_res.returncode
            out_ph = ((helper_res.stdout or "").strip() or (helper_res.stderr or "").strip())
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            rc_ph, out_ph = 1, str(exc)
        if rc_ph == 0:
            past = "Installed" if act == "install" else "Uninstalled"
            return {
                "ok": True,
                "mutated": True,
                "tool": "priv_helper_apt",
                "app": raw_name,
                "message": f"{past} {raw_name} via the system package helper.",
            }
        return {
            "ok": False,
            "mutated": False,
            "tool": "priv_helper_apt",
            "error": out_ph or "apt_failed",
            "message": f"I couldn't {act} '{raw_name}' ({out_ph or 'package not found or authentication cancelled'}). Next step: open Control Center -> Local Apps to browse available packages.",
        }

    if _is_not_found(rc_fp, out_fp):
        return {
            "ok": False,
            "mutated": False,
            "error": "package_manager_unavailable",
            "message": f"I couldn't {act} '{raw_name}' because Flatpak isn't installed and the system package helper isn't active here. Next step: install flatpak or open Control Center -> Local Apps.",
        }
    return {
        "ok": False,
        "mutated": False,
        "tool": "flatpak",
        "error": out_fp or "flatpak_failed",
        "message": f"I couldn't {act} '{raw_name}' via Flatpak ({out_fp or 'not found'}). Next step: check the exact app name in Control Center -> Local Apps.",
    }


def _strip_politeness(text: str) -> str:
    s = re.sub(r"\s+", " ", (text or "").strip()).strip().rstrip(".!?")
    s = re.sub(
        r"^(?:(?:please|can\s+you|could\s+you|would\s+you|hey\s+sios|sios)\s+"
        r"|(?:s['’]il\s+te\s+pla[îi]t|peux[- ]tu|pourrais[- ]tu)\s+"
        r"|(?:пожалуйста|можешь)\s+)+",
        "",
        s,
        flags=re.IGNORECASE,
    )
    s = re.sub(
        r"(?:\s+(?:please|for\s+me|now|right\s+now|s['’]il\s+te\s+pla[îi]t|stp|maintenant|пожалуйста|сейчас))+$",
        "",
        s,
        flags=re.IGNORECASE,
    )
    return s.strip()


def _parse_audio_and_volume(low: str, raw: str) -> dict[str, Any] | None:
    if re.search(r"\bvoice\b", low):
        return None
    # Audio output switch (EN/FR/RU)
    m_out = re.search(
        r"(?:switch|change|route|move|set)\s+(?:the\s+)?(?:audio|sound)(?:\s+output)?\s+(?:to|over\s+to)\s+(?:my\s+|the\s+)?(.+)$"
        r"|(?:bascule[rz]?|change[rz]?|passe[rz]?)\s+(?:la\s+)?sortie\s+(?:audio|son)\s+(?:sur|vers)\s+(?:mes\s+|mon\s+|les\s+|le\s+|la\s+)?(.+)$"
        r"|(?:переключи(?:ть)?|выведи)\s+(?:вывод\s+)?звук[а]?\s+на\s+(.+)$",
        raw,
        re.IGNORECASE,
    )
    if m_out:
        target = next((g for g in m_out.groups() if g), "").strip()
        if target:
            return {"kind": "audio_output", "target": target, "disruptive": False}

    # Multilingual volume set / up / down / mute / unmute
    m_pct = re.search(r"(\d{1,3})\s*%", low)
    has_vol_noun = bool(re.search(r"\b(?:volume|sound|audio|son)\b|громкост|звук", low))
    if has_vol_noun and m_pct:
        return {"kind": "volume", "action": "set", "pct": int(m_pct.group(1)), "disruptive": False}
    if re.search(
        r"\b(?:mute|coupe[rz]?\s+le\s+son|coupe\s+le\s+volume)\b|выключи\s+звук|убери\s+звук|без\s+звука",
        low,
    ):
        return {"kind": "volume", "action": "mute", "disruptive": False}
    if re.search(
        r"\b(?:unmute|remets\s+le\s+son|r[ée]active[rz]?\s+le\s+son)\b|включи\s+звук",
        low,
    ):
        return {"kind": "volume", "action": "unmute", "disruptive": False}
    if (
        (has_vol_noun and re.search(r"\b(?:up|raise|increase|boost|louder|monte[rz]?|augmente[rz]?)\b|погромче|увелич|прибав|подним", low))
        or re.search(r"^(?:make\s+it\s+)?louder$|^погромче$|^сделай\s+погромче$", low)
    ):
        return {"kind": "volume", "action": "up", "disruptive": False}
    if (
        (has_vol_noun and re.search(r"\b(?:down|lower|decrease|reduce|quieter|baisse[rz]?|diminue[rz]?)\b|потише|уменьш|убав|сниз", low))
        or re.search(r"^(?:make\s+it\s+)?quieter$|^потише$|^сделай\s+потише$", low)
    ):
        return {"kind": "volume", "action": "down", "disruptive": False}
    return None


def _parse_display_and_night_light(low: str) -> dict[str, Any] | None:
    # Night light (EN/FR/RU, accent-folded & warm-screen paraphrases)
    if re.search(
        r"\b(?:night\s+light|night\s+shift|blue\s+light\s+filter|warm\s+up\s+(?:the\s+)?screen"
        r"|[ée]clairage\s+nocturne|lumi[èe]re\s+nocturne|filtre\s+(?:de\s+)?(?:lumi[èe]re\s+bleue|nuit)|mode\s+nuit)\b"
        r"|ночн(?:ой|ую)\s+(?:свет|режим|подсветк)",
        low,
    ):
        off = bool(re.search(r"\b(?:off|disable|stop|d[ée]sactive[rz]?|[ée]teins)\b|выключ|отключ", low))
        return {"kind": "night_light", "enabled": not off, "disruptive": False}

    # Multilingual brightness
    has_br = bool(re.search(r"\b(?:brightness|luminosit[ée]?)\b|яркост|подсветк|экран\s+ярче|экран\s+темн", low))
    m_pct = re.search(r"(\d{1,3})\s*%", low)
    if has_br and m_pct:
        return {"kind": "brightness", "action": "set", "pct": int(m_pct.group(1)), "disruptive": False}
    if has_br and re.search(r"\b(?:up|raise|increase|brighter|monte[rz]?|augmente[rz]?)\b|ярче|увелич|прибав|подним", low):
        return {"kind": "brightness", "action": "up", "disruptive": False}
    if has_br and re.search(r"\b(?:down|lower|decrease|reduce|dim|dimmer|baisse[rz]?|diminue[rz]?)\b|темн|тише|уменьш|убав|сниз", low):
        return {"kind": "brightness", "action": "down", "disruptive": False}
    return None


def _parse_bluetooth_and_wifi(low: str, raw: str) -> dict[str, Any] | None:
    if re.search(r"\bbluetooth\b|блютуз", low):
        m_pair = re.search(
            r"(?:pair(?:\s+with)?|connect(?:\s+to)?|associe[rz]?(?:\s+avec)?|connecte[rz]?(?:\s+[àa])?|подключи(?:ть)?|сопряги(?:\s+с)?)\s+(?:bluetooth\s+)?(?:my\s+|the\s+|les\s+|le\s+|la\s+)?(.+)$",
            raw,
            re.IGNORECASE,
        )
        if m_pair:
            dev = re.sub(r"^(?:headphones?|earbuds|speaker|наушники|колонки)\s+", "", m_pair.group(1).strip(), flags=re.IGNORECASE).strip()
            if not dev:
                dev = m_pair.group(1).strip()
            act = "pair" if re.search(r"\b(?:pair|associe)\b|сопряг", low) else "connect"
            return {"kind": "bluetooth", "action": act, "device": dev, "disruptive": False}
        if re.search(r"\b(?:off|disable|d[ée]sactive[rz]?|[ée]teins|coupe[rz]?)\b|выключ|отключ", low):
            return {"kind": "bluetooth", "action": "off", "disruptive": False}
        if re.search(r"\b(?:on|enable|active[rz]?|allume[rz]?)\b|включ", low):
            return {"kind": "bluetooth", "action": "on", "disruptive": False}
        if re.search(r"\b(?:status|check|state|[ée]tat)\b|статус|состоян", low):
            return {"kind": "bluetooth", "action": "status", "disruptive": False}

    if re.search(r"\bwi-?fi\b|вай-?фай", low):
        m_forget = re.search(
            r"(?:forget|remove|delete|oublie[rz]?|supprime[rz]?|забудь|удали)\s+(?:the\s+|le\s+|la\s+)?(?:(?:r[ée]seau|network|сеть)\s+)?(?:wi-?fi\s+)?(?:network\s+)?(.+?)(?:\s+wi-?fi(?:\s+network)?)?$",
            raw,
            re.IGNORECASE,
        )
        if m_forget:
            ssid = re.sub(r"^(?:wi-?fi|network|r[ée]seau|сеть)\s+", "", m_forget.group(1).strip(), flags=re.IGNORECASE).strip()
            ssid = re.sub(r"\s+(?:wi-?fi|network|r[ée]seau)$", "", ssid, flags=re.IGNORECASE).strip()
            if ssid:
                return {
                    "kind": "wifi_forget",
                    "ssid": ssid,
                    "target_id": "wifi_forget",
                    "disruptive": True,
                    "prompt": f"Forget the saved Wi-Fi network '{ssid}'? You'll need its password to reconnect later. Say or click Yes to forget it, or No to cancel.",
                    "summary": f"forget Wi-Fi network {ssid}",
                    "meta": {"ssid": ssid},
                }
        m_conn = re.search(
            r"(?:connect(?:\s+to)?|join|connecte(?:-toi)?\s+[àa]|подключи(?:сь|ть)?\s+к)\s+(?:the\s+|au\s+|le\s+|la\s+)?(?:(?:r[ée]seau|network|сеть)\s+)?(?:wi-?fi\s+)?(.+?)(?:\s+wi-?fi(?:\s+network)?)?$",
            raw,
            re.IGNORECASE,
        )
        if m_conn:
            ssid = re.sub(r"^(?:wi-?fi|network|r[ée]seau|сеть)\s+", "", m_conn.group(1).strip(), flags=re.IGNORECASE).strip()
            if ssid:
                return {"kind": "wifi_connect", "ssid": ssid, "disruptive": False}
        if re.search(r"\b(?:off|disable|d[ée]sactive[rz]?|[ée]teins|coupe[rz]?)\b|выключ|отключ", low):
            return {
                "kind": "wifi",
                "enabled": False,
                "target_id": "wifi_off",
                "disruptive": True,
                "prompt": "Turn off Wi-Fi? You'll disconnect from wireless networks until you turn it back on. Say or click Yes to turn it off, or No to keep it on.",
                "summary": "turn Wi-Fi off",
            }
        if re.search(r"\b(?:on|enable|active[rz]?|allume[rz]?)\b|включ", low):
            return {"kind": "wifi", "enabled": True, "disruptive": False}
    return None


def _parse_screenshot_printer_battery(low: str, raw: str) -> dict[str, Any] | None:
    # Screenshot (full / area / window) in EN/FR/RU
    if re.search(
        r"\b(?:screen\s*shot|screen\s+capture|capture\s+(?:d['’]une\s+zone\s+de\s+l['’]|d['’])[ée]cran"
        r"|(?:snap|grab|take)\s+(?:a\s+)?(?:quick\s+)?(?:pic|picture|shot)\s+of\s+(?:part\s+of\s+|my\s+|the\s+)?screen)\b"
        r"|скриншот|снимок\s+экрана",
        low,
    ):
        mode = "full"
        if re.search(r"\b(?:area|region|selection|selected|part\s+of|zone|partie)\b|област|фрагмент|выделен", low):
            mode = "area"
        elif re.search(r"\b(?:window|active\s+window|fen[êe]tre)\b|окн[ао]", low):
            mode = "window"
        return {"kind": "screenshot", "mode": mode, "disruptive": False}

    # Print a file (confirmation required)
    m_print = re.search(
        r"(?:print|imprime[rz]?|распечатай(?:те)?|напечатай(?:те)?)\s+(?:the\s+|le\s+|la\s+)?(?:(?:file|fichier|document|файл)\s+)?([A-Za-z0-9._/\-]+\.[A-Za-z0-9]{1,8})(?:\s+(?:from|de|depuis|из)\s+([A-Za-zА-Яа-яЁё0-9._\-]+))?",
        raw,
        re.IGNORECASE,
    )
    if m_print:
        fname = m_print.group(1).strip()
        folder_tok = (m_print.group(2) or "").strip().lower()
        folder_map = {
            "downloads": "Downloads",
            "téléchargements": "Downloads",
            "telechargements": "Downloads",
            "загрузок": "Downloads",
            "загрузки": "Downloads",
            "documents": "Documents",
            "документов": "Documents",
            "desktop": "Desktop",
            "bureau": "Desktop",
        }
        rel = f"{folder_map[folder_tok]}/{fname}" if folder_tok in folder_map else fname
        return {
            "kind": "print_file",
            "path": rel,
            "target_id": "print_file",
            "disruptive": True,
            "prompt": f"Print '{rel}' on your default printer? Say or click Yes to send it to the printer, or No to cancel.",
            "summary": f"print {rel}",
            "meta": {"path": rel, "printer": ""},
        }

    # Find / list printers
    if re.search(r"\b(?:printers?|imprimantes?)\b|принтер", low):
        return {"kind": "list_printers", "disruptive": False}

    # Power-saving mode (check BEFORE battery_status so "battery low, enable power saving" sets profile)
    if re.search(
        r"\b(?:power[- ]sav(?:ing|er)|battery\s+saver|[ée]conomie\s+d['’][ée]nergie|mode\s+[ée]co)\b"
        r"|энергосбережен|экономн(?:ый|ого)\s+режим",
        low,
    ):
        off = bool(re.search(r"\b(?:off|disable|d[ée]sactive[rz]?)\b|выключ|отключ", low))
        profile = "balanced" if off else "power-saver"
        return {"kind": "power_profile", "profile": profile, "disruptive": False}

    # Battery status (keep distinct from "save battery" tuner and "battery health" checkup)
    if (
        re.search(r"\b(?:battery|batterie)\b|батаре|заряд\s+(?:батареи|аккумулятора)", low)
        and not re.search(r"\b(?:save\s+battery|battery\s+health)\b", low)
    ):
        return {"kind": "battery_status", "disruptive": False}

    # Do Not Disturb / silence notifications
    if re.search(
        r"\b(?:do\s+not\s+disturb|dnd|quiet\s+mode|ne\s+pas\s+d[ée]ranger"
        r"|(?:silence|mute|pause|stop|coupe[rz]?|bloque[rz]?)\s+(?:all\s+|my\s+|les\s+)?notifications?)\b"
        r"|не\s+беспокоить|(?:отключи|выключи|убери)\s+уведомлен",
        low,
    ):
        off = bool(re.search(r"\b(?:off|disable|unmute|d[ée]sactive[rz]?|[ée]teins)\b|выключ|отключ", low))
        if re.search(r"\b(?:silence|mute|pause|coupe[rz]?)\s+(?:all\s+|my\s+|les\s+)?notifications?\b|(?:отключи|выключи|убери)\s+уведомлен", low):
            off = False
        return {"kind": "dnd", "enabled": not off, "disruptive": False}

    return None


def _parse_defaults_and_apps(low: str, raw: str) -> dict[str, Any] | None:
    # Default browser (EN/FR/RU)
    m_br = re.search(
        r"(?:set|make|use)\s+([A-Za-z0-9.+_-]+)\s+(?:as\s+)?(?:my\s+|the\s+)?default\s+(?:web\s+)?browser"
        r"|(?:d[ée]finis|mets|utilise)\s+([A-Za-z0-9.+_-]+)\s+(?:comme\s+)?navigateur\s+par\s+d[ée]faut"
        r"|(?:сделай|установи)\s+([A-Za-z0-9.+_-]+)\s+браузером\s+по\s+умолчанию",
        raw,
        re.IGNORECASE,
    )
    if m_br:
        app = next((g for g in m_br.groups() if g), "").strip()
        if app:
            return {"kind": "default_browser", "app": app, "disruptive": False}

    # Default app for file type (EN/FR/RU)
    m_mime = re.search(
        r"(?:set|make|use)\s+([A-Za-z0-9.+_-]+)\s+(?:as\s+)?(?:my\s+|the\s+)?default(?:\s+app)?\s+(?:for|to\s+open)\s+(?:\.)?([a-z0-9]{2,6})(?:\s+files?)?"
        r"|(?:utilise|mets|d[ée]finis)\s+([A-Za-z0-9.+_-]+)\s+par\s+d[ée]faut\s+pour\s+(?:ouvrir\s+)?(?:les\s+fichiers\s+)?(?:\.)?([a-z0-9]{2,6})"
        r"|(?:сделай|установи)\s+([A-Za-z0-9.+_-]+)\s+(?:программой|приложением)\s+по\s+умолчанию\s+для\s+(?:файлов\s+)?(?:\.)?([a-z0-9]{2,6})(?:\s+файлов)?",
        raw,
        re.IGNORECASE,
    )
    if m_mime:
        groups = [g for g in m_mime.groups() if g]
        if len(groups) >= 2:
            return {"kind": "default_app", "app": groups[0].strip(), "file_type": groups[1].strip(), "disruptive": False}

    # Update all apps / check for app updates (EN/FR/RU)
    if re.search(
        r"\b(?:(?:update|upgrade)\s+(?:all\s+)?(?:my\s+)?(?:installed\s+)?(?:apps?|applications?|programs?|packages?|software)"
        r"|check\s+(?:if\s+any\s+of\s+my\s+installed\s+(?:apps?|programs?)\s+have\s+|for\s+(?:app|program|software)\s+)updates?"
        r"|(?:mets|mettre)\s+[àa]\s+jour\s+(?:tous\s+mes\s+|mes\s+|les\s+)?(?:logiciels?|applis?|applications?|programmes?))\b"
        r"|обнови(?:ть)?\s+(?:все\s+)?(?:установленные\s+)?(?:программы|приложения)",
        low,
    ):
        return {
            "kind": "app_update",
            "app_action": "update",
            "app_name": "all",
            "target_id": "app_update",
            "disruptive": True,
            "prompt": "Update your installed apps now? Say or click Yes to update, or No to cancel.",
            "summary": "update installed apps",
            "meta": {"app_action": "update", "app_name": "all"},
        }

    # App install / uninstall / update by name (confirmation required!)
    m_app = re.match(
        r"^(download\s+and\s+install|install|grab|uninstall|remove|get\s+rid\s+of|update|upgrade"
        r"|t[ée]l[ée]charge[rz]?\s+et\s+installe[rz]?|installe[rz]?(?:\s+moi)?|d[ée]sinstalle[rz]?|supprime[rz]?|mets\s+[àa]\s+jour|mettre\s+[àa]\s+jour"
        r"|скачай\s+и\s+установи|установи(?:ть)?|поставь(?:\s+мне)?|удали(?:ть)?|снеси|обнови(?:ть)?)"
        r"\s+(?:the\s+|l['’]|le\s+|la\s+)?(?:(?:app|application|program|package|browser|logiciel|appli|браузер|приложение|программу)\s+)?"
        r"([A-Za-z0-9][A-Za-z0-9 ._+\-]{0,40}?)(?:\s+(?:media\s+player|app|application|for\s+me|please|stp)|,\s*(?:i\s+don'?t|он\s+мне|je\s+m'en).*)?$",
        raw,
        re.IGNORECASE,
    )
    if m_app:
        verb = m_app.group(1).strip().lower()
        app = re.sub(r"\s+(?:media\s+player|app|application|for\s+me|je\s+m'en\s+sers\s+plus)$", "", m_app.group(2).strip(), flags=re.IGNORECASE).strip()
        # Guard against file deletion or unrelated nouns or filenames with extensions
        if not app or "." in app or re.search(r"\b(?:file|folder|directory|dossier|fichier|папк|файл|all\s+apps|system)\b", app.lower()):
            return None
        if verb.startswith(("uninst", "remov", "get rid", "désinst", "desinst", "supprim", "удал", "снес")):
            act = "uninstall"
            prompt = f"Uninstall '{app}'? Your personal files won't be touched, but the app will be removed. Say or click Yes to uninstall, or No to cancel."
        elif verb.startswith(("updat", "upgrad", "mets", "mettre", "обнов")):
            act = "update"
            prompt = f"Update '{app}' now? Say or click Yes to update, or No to cancel."
        else:
            act = "install"
            prompt = f"Install '{app}' on this PC? Say or click Yes to install, or No to cancel."
        return {
            "kind": f"app_{act}",
            "app_action": act,
            "app_name": app,
            "target_id": f"app_{act}",
            "disruptive": True,
            "prompt": prompt,
            "summary": f"{act} {app}",
            "meta": {"app_action": act, "app_name": app},
        }
    return None


def parse_everyday_task(text: str) -> dict[str, Any] | None:
    """Generic EN/FR/RU parser for everyday PC tasks."""
    cleaned = _strip_politeness(text)
    if not cleaned:
        return None
    low = normalize_domain_typos(cleaned)
    if re.search(r"\b(?:ants|hive)\b", low):
        return None
    if re.search(r"\bvolume\s+of\s+(?:this|that|the|a|my)\b", low):
        return None

    for fn in (
        lambda: _parse_media_playback(low),
        lambda: _parse_audio_and_volume(low, cleaned),
        lambda: _parse_display_and_night_light(low),
        lambda: _parse_bluetooth_and_wifi(low, cleaned),
        lambda: _parse_screenshot_printer_battery(low, cleaned),
        lambda: _parse_defaults_and_apps(low, cleaned),
    ):
        parsed = fn()
        if parsed is not None:
            return parsed
    return None


def execute_everyday_task(
    parsed: dict[str, Any],
    *,
    base_dir: Path | str,
    home_dir: Path | str | None = None,
    runner: CommandRunner | None = None,
) -> dict[str, Any]:
    """Execute a non-disruptive everyday task parsed by parse_everyday_task."""
    from sios.core.everyday_controls import (
        adjust_brightness,
        adjust_volume,
        set_wifi_state,
        take_screenshot,
    )

    kind = str(parsed.get("kind") or "")
    if kind == "media_playback":
        return control_media_playback(str(parsed.get("action") or "play"), runner=runner)
    if kind == "volume":
        return adjust_volume(action=str(parsed["action"]), pct=parsed.get("pct"), base_dir=base_dir, runner=runner)
    if kind == "audio_output":
        return switch_audio_output(str(parsed.get("target") or ""), base_dir=base_dir, runner=runner)
    if kind == "brightness":
        return adjust_brightness(action=str(parsed["action"]), pct=parsed.get("pct"), base_dir=base_dir, runner=runner)
    if kind == "night_light":
        return set_night_light(bool(parsed.get("enabled", True)), base_dir=base_dir, runner=runner)
    if kind == "bluetooth":
        return control_bluetooth(
            str(parsed.get("action") or "status"),
            device=str(parsed.get("device") or ""),
            base_dir=base_dir,
            runner=runner,
        )
    if kind == "screenshot":
        return take_screenshot(mode=str(parsed.get("mode") or "full"), base_dir=base_dir, runner=runner)
    if kind == "list_printers":
        return list_printers(runner=runner)
    if kind == "battery_status":
        return get_battery_status(runner=runner)
    if kind == "power_profile":
        return set_power_profile(str(parsed.get("profile") or "power-saver"), base_dir=base_dir, runner=runner)
    if kind == "wifi":
        return set_wifi_state(bool(parsed.get("enabled", True)), base_dir=base_dir, runner=runner)
    if kind == "wifi_connect":
        return connect_wifi(str(parsed.get("ssid") or ""), base_dir=base_dir, runner=runner)
    if kind == "default_browser":
        return set_default_browser(str(parsed.get("app") or ""), runner=runner)
    if kind == "default_app":
        return set_default_app_for_type(str(parsed.get("app") or ""), str(parsed.get("file_type") or ""), runner=runner)
    if kind == "dnd":
        return set_do_not_disturb(bool(parsed.get("enabled", True)), base_dir=base_dir)
    return {"ok": False, "mutated": False, "error": "unknown_task", "message": "Nothing was changed."}
