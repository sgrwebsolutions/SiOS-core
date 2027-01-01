"""Everyday PC Controls — real, honest, reversible & confirmed system actions (Upgrade 80, ADR 0156).

Connects natural chat requests and Quick Settings to real Linux desktop tools
without sudo or shell=True:
- Volume: wpctl (PipeWire) with pactl (PulseAudio) fallback
- Brightness: brightnessctl
- Wi-Fi: nmcli radio wifi on|off
- Screenshot: grim (Wayland) -> gnome-screenshot -> scrot -> import
- Lock screen: loginctl lock-session
- Power actions (confirmed yes/no): systemctl suspend | reboot | poweroff

Every operation checks the real command exit code and reports honest plain-English
outcomes when a tool or hardware device is missing or fails. Tests and probes can
inject a fake command runner so host settings are never touched.
"""

from __future__ import annotations


class _LazySubprocess:
    """Expose subprocess attributes on first use so importing this module stays cheap (ADR 0202)."""

    def __getattr__(self, name: str):
        import subprocess as _subprocess

        return getattr(_subprocess, name)


subprocess = _LazySubprocess()

import errno
import json
import os
import re
import shutil
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from sios.core.atomic import write_atomic_json
from sios.paths import sios_home
from sios.ui.home_scope import HOME_LOCK

CommandRunner = Callable[[list[str]], tuple[int, str]]

_INJECTED_RUNNER: CommandRunner | None = None


def set_command_runner(runner: CommandRunner | None) -> None:
    """Set or clear a process-local command runner (for tests/probes only)."""
    global _INJECTED_RUNNER
    _INJECTED_RUNNER = runner


_TOOL_PATH_CACHE: dict[tuple[str, str], tuple[float, str | None]] = {}
_TOOL_CACHE_TTL = 30.0
_WAYLAND_ONLY_TOOLS = frozenset({"grim", "slurp", "wlsunset", "gammastep", "swaylock", "wlr-randr"})
_X11_ONLY_TOOLS = frozenset({"scrot", "import", "redshift", "gnome-screenshot"})
_DBUS_ONDEMAND_TOOLS = frozenset({"bluetoothctl", "powerprofilesctl", "lpstat", "lp"})


def clear_tool_cache() -> None:
    """Clear cached PATH lookups for system tools (for tests or after installs)."""
    _TOOL_PATH_CACHE.clear()


def find_tool(name: str) -> str | None:
    """Cached shutil.which() lookup keyed by (tool, PATH) to avoid repeated stat storms."""
    if not name:
        return None
    key = (name, os.environ.get("PATH", ""))
    now = time.monotonic()
    cached = _TOOL_PATH_CACHE.get(key)
    if cached is not None and now - cached[0] < _TOOL_CACHE_TTL:
        return cached[1]
    found = shutil.which(name)
    _TOOL_PATH_CACHE[key] = (now, found)
    return found


def has_injected_runner() -> bool:
    """Return True when a test/probe command runner is injected."""
    return _INJECTED_RUNNER is not None


def get_command_runner(runner: CommandRunner | None = None) -> CommandRunner:
    if runner is not None:
        return runner
    if _INJECTED_RUNNER is not None:
        return _INJECTED_RUNNER
    return default_run_cmd


def default_run_cmd(cmd: list[str], timeout: float = 1.5) -> tuple[int, str]:
    """Run an argv-list command with zero shell=True, zero sudo, cached tool lookup, and fast display preflight."""
    if not cmd or not find_tool(cmd[0]):
        return 127, f"{cmd[0] if cmd else 'command'}: not found"
    tool = cmd[0]
    if tool in _WAYLAND_ONLY_TOOLS and not os.environ.get("WAYLAND_DISPLAY"):
        return 1, f"{tool}: no active Wayland display"
    if tool in _X11_ONLY_TOOLS and not os.environ.get("DISPLAY"):
        return 1, f"{tool}: no active X11 display"
    effective_timeout = timeout
    if tool == "slurp":
        effective_timeout = max(timeout, 10.0)
    elif tool == "nmcli":
        if cmd[1:4] == ["dev", "wifi", "connect"]:
            effective_timeout = max(timeout, 20.0)
        else:
            effective_timeout = max(timeout, 4.0)
    elif tool == "bluetoothctl" and len(cmd) > 1 and cmd[1] in ("pair", "connect"):
        effective_timeout = max(timeout, 15.0)
    elif tool == "flatpak":
        effective_timeout = max(timeout, 4.0)
    elif tool in _DBUS_ONDEMAND_TOOLS or tool == "grim":
        effective_timeout = max(timeout, 4.0)
    elif tool in ("gnome-screenshot", "scrot") and any(a in ("-a", "-s") for a in cmd[1:]):
        effective_timeout = max(timeout, 10.0)
    try:
        proc = subprocess.run(
            cmd,
            check=False,
            capture_output=True,
            text=True,
            timeout=effective_timeout,
        )
        out = (proc.stdout or "").strip()
        err = (proc.stderr or "").strip()
        combined = out if out else err
        return int(proc.returncode), combined
    except subprocess.TimeoutExpired:
        return 124, f"{tool}: timed out"
    except OSError as exc:
        code = 127 if exc.errno == errno.ENOENT else 126
        if exc.errno == errno.ENOENT:
            _TOOL_PATH_CACHE.pop((tool, os.environ.get("PATH", "")), None)
        return code, str(exc)


def _resolve_root(base_dir: Path | str | None = None) -> Path:
    return Path(base_dir).resolve() if base_dir is not None else sios_home()


def _read_quick_settings(base_dir: Path | str | None = None) -> dict[str, Any]:
    path = _resolve_root(base_dir) / "config.json"
    defaults: dict[str, Any] = {
        "wifi_enabled": True,
        "wifi_ssid": "Not connected",
        "bluetooth_enabled": False,
        "bluetooth_device": "",
        "volume_pct": 70,
        "muted": False,
        "brightness_pct": 80,
        "display_scale": 1.0,
        "keyboard_layout": "us",
        "default_browser": "firefox-esr",
    }
    if path.is_file():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("quick_settings"), dict):
                defaults.update(raw["quick_settings"])
        except (OSError, ValueError, TypeError):
            pass
    return defaults


def _write_quick_settings(updates: dict[str, Any], base_dir: Path | str | None = None) -> dict[str, Any]:
    root = _resolve_root(base_dir)
    path = root / "config.json"
    with HOME_LOCK:
        cfg: dict[str, Any] = {}
        if path.is_file():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    cfg = loaded
            except (OSError, ValueError, TypeError):
                cfg = {}
        qs = _read_quick_settings(root)
        qs.update(updates)
        cfg["quick_settings"] = qs
        root.mkdir(parents=True, exist_ok=True)
        write_atomic_json(path, cfg)
    return qs


def _probe_volume(run: CommandRunner) -> tuple[int | None, bool | None]:
    rc, out = run(["wpctl", "get-volume", "@DEFAULT_AUDIO_SINK@"])
    if rc == 0 and out:
        m = re.search(r"([0-9]+(?:\.[0-9]+)?)", out)
        pct = max(0, min(100, int(round(float(m.group(1)) * 100)))) if m else None
        muted = "MUTED" in out.upper()
        return pct, muted
    rc2, out2 = run(["pactl", "get-sink-volume", "@DEFAULT_SINK@"])
    if rc2 == 0 and out2:
        m2 = re.search(r"(\d{1,3})%", out2)
        pct2 = max(0, min(100, int(m2.group(1)))) if m2 else None
        rc_m, out_m = run(["pactl", "get-sink-mute", "@DEFAULT_SINK@"])
        muted2 = ("yes" in out_m.lower()) if rc_m == 0 else None
        return pct2, muted2
    return None, None


def adjust_volume(
    *,
    action: str = "set",
    pct: int | None = None,
    step: int = 10,
    base_dir: Path | str | None = None,
    runner: CommandRunner | None = None,
) -> dict[str, Any]:
    """Adjust or mute/unmute system audio via wpctl with pactl fallback."""
    run = get_command_runner(runner)
    qs = _read_quick_settings(base_dir)
    live_pct, live_muted = _probe_volume(run)
    cur_pct = live_pct if live_pct is not None else int(qs.get("volume_pct", 70))
    cur_muted = live_muted if live_muted is not None else bool(qs.get("muted", False))

    if action == "mute":
        target_pct, target_muted = cur_pct, True
        rc, out = run(["wpctl", "set-mute", "@DEFAULT_AUDIO_SINK@", "1"])
        tool = "wpctl"
        if rc != 0:
            rc, out = run(["pactl", "set-sink-mute", "@DEFAULT_SINK@", "1"])
            tool = "pactl"
        if rc != 0:
            return {
                "ok": False,
                "mutated": False,
                "volume_pct": cur_pct,
                "muted": cur_muted,
                "error": out or "audio_unavailable",
                "message": "I couldn't mute the sound — no working audio control (wpctl or pactl) responded on this PC.",
            }
        _write_quick_settings({"volume_pct": target_pct, "muted": True}, base_dir)
        return {
            "ok": True,
            "mutated": True,
            "tool": tool,
            "volume_pct": target_pct,
            "muted": True,
            "previous": {"volume_pct": cur_pct, "muted": cur_muted},
            "message": "Sound is now muted.",
        }

    if action == "unmute":
        target_pct, target_muted = cur_pct, False
        rc, out = run(["wpctl", "set-mute", "@DEFAULT_AUDIO_SINK@", "0"])
        tool = "wpctl"
        if rc != 0:
            rc, out = run(["pactl", "set-sink-mute", "@DEFAULT_SINK@", "0"])
            tool = "pactl"
        if rc != 0:
            return {
                "ok": False,
                "mutated": False,
                "volume_pct": cur_pct,
                "muted": cur_muted,
                "error": out or "audio_unavailable",
                "message": "I couldn't unmute the sound — no working audio control (wpctl or pactl) responded on this PC.",
            }
        _write_quick_settings({"volume_pct": target_pct, "muted": False}, base_dir)
        return {
            "ok": True,
            "mutated": True,
            "tool": tool,
            "volume_pct": target_pct,
            "muted": False,
            "previous": {"volume_pct": cur_pct, "muted": cur_muted},
            "message": f"Sound is unmuted (volume {target_pct}%).",
        }

    delta = abs(int(step))
    relative_only = live_pct is None and action in ("up", "down")
    if action == "up":
        target_pct = max(0, min(100, cur_pct + delta))
        wp_arg = f"{delta}%+" if relative_only else f"{target_pct}%"
        pa_arg = f"+{delta}%" if relative_only else f"{target_pct}%"
    elif action == "down":
        target_pct = max(0, min(100, cur_pct - delta))
        wp_arg = f"{delta}%-" if relative_only else f"{target_pct}%"
        pa_arg = f"-{delta}%" if relative_only else f"{target_pct}%"
    else:
        target_pct = max(0, min(100, int(pct if pct is not None else cur_pct)))
        wp_arg = f"{target_pct}%"
        pa_arg = f"{target_pct}%"

    rc, out = run(["wpctl", "set-volume", "@DEFAULT_AUDIO_SINK@", wp_arg])
    tool = "wpctl"
    if rc == 0:
        if cur_muted and (action == "up" or target_pct > 0):
            run(["wpctl", "set-mute", "@DEFAULT_AUDIO_SINK@", "0"])
    else:
        rc, out = run(["pactl", "set-sink-volume", "@DEFAULT_SINK@", pa_arg])
        tool = "pactl"
        if rc == 0 and cur_muted and (action == "up" or target_pct > 0):
            run(["pactl", "set-sink-mute", "@DEFAULT_SINK@", "0"])

    if rc != 0:
        return {
            "ok": False,
            "mutated": False,
            "volume_pct": cur_pct,
            "muted": cur_muted,
            "error": out or "audio_unavailable",
            "message": "I couldn't change the volume — no working audio control (wpctl or pactl) responded on this PC.",
        }

    post_pct, post_muted = _probe_volume(run)
    if post_pct is not None and (relative_only or post_pct != live_pct):
        reported_pct: int | None = post_pct
    elif relative_only:
        reported_pct = None
    else:
        reported_pct = target_pct

    final_muted = (
        post_muted
        if post_muted is not None
        else (False if (action == "up" or (reported_pct is not None and reported_pct > 0)) else cur_muted)
    )
    if reported_pct is not None:
        _write_quick_settings({"volume_pct": reported_pct, "muted": final_muted}, base_dir)
        msg = f"Volume is now {reported_pct}%."
    else:
        _write_quick_settings({"muted": final_muted}, base_dir)
        msg = "Turned the volume up." if action == "up" else "Turned the volume down."
    return {
        "ok": True,
        "mutated": True,
        "tool": tool,
        "volume_pct": reported_pct if reported_pct is not None else cur_pct,
        "muted": final_muted,
        "previous": {"volume_pct": cur_pct, "muted": cur_muted},
        "message": msg,
    }


def _probe_brightness(run: CommandRunner) -> int | None:
    rc_g, out_g = run(["brightnessctl", "get"])
    rc_m, out_m = run(["brightnessctl", "max"])
    if rc_g == 0 and rc_m == 0:
        try:
            cur_v = float(out_g.strip().splitlines()[0])
            max_v = float(out_m.strip().splitlines()[0])
            if max_v > 0:
                return max(5, min(100, int(round((cur_v / max_v) * 100))))
        except (ValueError, IndexError):
            pass
    return None


def adjust_brightness(
    *,
    action: str = "set",
    pct: int | None = None,
    step: int = 15,
    base_dir: Path | str | None = None,
    runner: CommandRunner | None = None,
) -> dict[str, Any]:
    """Adjust screen brightness via brightnessctl with honest failure reporting."""
    run = get_command_runner(runner)
    qs = _read_quick_settings(base_dir)
    live_pct = _probe_brightness(run)
    cur_pct = live_pct if live_pct is not None else int(qs.get("brightness_pct", 80))

    delta = abs(int(step))
    relative_only = live_pct is None and action in ("up", "down")
    if action == "up":
        target_pct = max(10, min(100, cur_pct + delta))
        br_arg = f"+{delta}%" if relative_only else f"{target_pct}%"
    elif action == "down":
        target_pct = max(10, min(100, cur_pct - delta))
        br_arg = f"{delta}%-" if relative_only else f"{target_pct}%"
    else:
        target_pct = max(10, min(100, int(pct if pct is not None else cur_pct)))
        br_arg = f"{target_pct}%"

    rc, out = run(["brightnessctl", "set", br_arg])
    if rc != 0:
        # Try sysfs backlight via allowlisted priv_helper when brightnessctl is missing or lacks permission
        if Path("/sys/class/backlight").is_dir():
            from sios.security.priv_helper import has_priv_helper, run_priv_helper

            if has_priv_helper():
                try:
                    helper_res = run_priv_helper("backlight-set", str(target_pct), timeout=5)
                    rc_ph = helper_res.returncode
                except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                    rc_ph = 1
                if rc_ph == 0:
                    _write_quick_settings({"brightness_pct": target_pct}, base_dir)
                    return {
                        "ok": True,
                        "mutated": True,
                        "tool": "priv_helper_backlight",
                        "brightness_pct": target_pct,
                        "previous": {"brightness_pct": cur_pct},
                        "message": f"Screen brightness is now {target_pct}%.",
                    }
        low_out = (out or "").lower()
        if "not found" in low_out or rc == 127:
            msg = "I couldn't change screen brightness because brightnessctl isn't installed on this PC. Next step: install brightnessctl or use your monitor's brightness buttons."
        else:
            msg = "I couldn't change screen brightness — this display doesn't expose a controllable backlight. Next step: use your monitor's hardware controls."
        return {
            "ok": False,
            "mutated": False,
            "brightness_pct": cur_pct,
            "error": out or "brightness_unavailable",
            "message": msg,
        }

    post_pct = _probe_brightness(run)
    if post_pct is not None and (relative_only or post_pct != live_pct):
        reported_pct: int | None = post_pct
    elif relative_only:
        reported_pct = None
    else:
        reported_pct = target_pct

    if reported_pct is not None:
        _write_quick_settings({"brightness_pct": reported_pct}, base_dir)
        msg = f"Screen brightness is now {reported_pct}%."
    else:
        msg = "Turned screen brightness up." if action == "up" else "Turned screen brightness down."
    return {
        "ok": True,
        "mutated": True,
        "brightness_pct": reported_pct if reported_pct is not None else cur_pct,
        "previous": {"brightness_pct": cur_pct},
        "message": msg,
    }


def set_wifi_state(
    enabled: bool,
    *,
    base_dir: Path | str | None = None,
    runner: CommandRunner | None = None,
) -> dict[str, Any]:
    """Turn Wi-Fi radio on or off via nmcli with honest failure reporting."""
    run = get_command_runner(runner)
    qs = _read_quick_settings(base_dir)
    prev = bool(qs.get("wifi_enabled", True))
    state_arg = "on" if enabled else "off"
    rc, out = run(["nmcli", "radio", "wifi", state_arg])
    if rc != 0:
        low_out = (out or "").lower()
        if "not found" in low_out or rc == 127:
            msg = "I couldn't change Wi-Fi because NetworkManager (nmcli) isn't available on this PC."
        else:
            msg = f"I couldn't turn Wi-Fi {state_arg} ({out or 'no Wi-Fi radio responded'})."
        return {
            "ok": False,
            "mutated": False,
            "wifi_enabled": prev,
            "error": out or "wifi_unavailable",
            "message": msg,
        }

    updates: dict[str, Any] = {"wifi_enabled": bool(enabled)}
    if not enabled:
        updates["wifi_ssid"] = "Wi-Fi off"
    _write_quick_settings(updates, base_dir)
    return {
        "ok": True,
        "mutated": True,
        "wifi_enabled": bool(enabled),
        "previous": {"wifi_enabled": prev},
        "message": "Wi-Fi is now on." if enabled else "Wi-Fi is now off.",
    }


def take_screenshot(
    *,
    mode: str = "full",
    base_dir: Path | str | None = None,
    runner: CommandRunner | None = None,
) -> dict[str, Any]:
    """Capture a full, area, or window screenshot using grim/slurp, gnome-screenshot, scrot, or import."""
    run = get_command_runner(runner)
    cap_mode = (mode or "full").strip().lower()
    if cap_mode not in ("full", "area", "window"):
        cap_mode = "full"
    shots_dir = Path.home() / "Pictures" / "Screenshots"
    try:
        shots_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        shots_dir = _resolve_root(base_dir) / "screenshots"
        shots_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    dest = shots_dir / f"sios-screenshot-{stamp}.png"

    last_err = ""
    any_found = False

    if cap_mode == "area":
        rc_sl, out_sl = run(["slurp"])
        geom = (out_sl or "").strip()
        if rc_sl == 0 and geom:
            rc_gr, out_gr = run(["grim", "-g", geom, str(dest)])
            if rc_gr == 0:
                return {
                    "ok": True,
                    "mutated": True,
                    "tool": "grim+slurp",
                    "mode": "area",
                    "path": str(dest),
                    "message": f"Saved an area screenshot to {dest}.",
                }
            if rc_gr != 127 and "not found" not in (out_gr or "").lower():
                any_found = True
                last_err = out_gr or f"grim exited with status {rc_gr}"
        elif rc_sl != 127 and "not found" not in (out_sl or "").lower():
            any_found = True
            last_err = out_sl or "area selection cancelled"
        candidates: list[tuple[str, list[str]]] = [
            ("gnome-screenshot", ["gnome-screenshot", "-a", "-f", str(dest)]),
            ("scrot", ["scrot", "-s", str(dest)]),
        ]
    elif cap_mode == "window":
        # Honesty (Upgrade 106): only genuine single-window capture tools belong here;
        # never silently fall back to full-screen grim/import and report a window capture.
        candidates = [
            ("gnome-screenshot", ["gnome-screenshot", "-w", "-f", str(dest)]),
            ("scrot", ["scrot", "-u", str(dest)]),
        ]
    else:
        candidates = [
            ("grim", ["grim", str(dest)]),
            ("gnome-screenshot", ["gnome-screenshot", "-f", str(dest)]),
            ("scrot", ["scrot", str(dest)]),
            ("import", ["import", "-window", "root", "-define", "png:compression-level=1", str(dest)]),
        ]

    for tool_name, cmd in candidates:
        rc, out = run(cmd)
        if rc == 0:
            label = "window screenshot" if cap_mode == "window" else ("area screenshot" if cap_mode == "area" else "screenshot")
            return {
                "ok": True,
                "mutated": True,
                "applied": True,
                "tool": tool_name,
                "mode": cap_mode,
                "path": str(dest),
                "message": f"Saved a {label} to {dest}.",
            }
        if rc != 127 and "not found" not in (out or "").lower():
            any_found = True
            last_err = out or f"{tool_name} exited with status {rc}"

    if cap_mode == "window":
        if not any_found:
            msg = "I couldn't capture a single window because no single-window screenshot tool (gnome-screenshot or scrot) is installed on this PC. Next step: ask for an area screenshot to select that window, or ask for a full-screen screenshot."
        else:
            msg = f"I couldn't capture a single window ({last_err or 'no active window responded'}). Next step: ask for an area screenshot to select that window, or ask for a full-screen screenshot."
        return {
            "ok": False,
            "mutated": False,
            "applied": False,
            "mode": "window",
            "path": "",
            "error": last_err or "window_screenshot_unsupported",
            "message": msg,
        }

    if not any_found:
        if cap_mode == "area":
            msg = "I couldn't take an area screenshot because no region-selection tool (slurp + grim, gnome-screenshot, or scrot) is installed on this PC. Next step: install slurp and grim on Wayland or scrot on X11."
        else:
            msg = "I couldn't take a screenshot because no screenshot tool (grim, slurp, gnome-screenshot, scrot, or import) is installed on this PC. Next step: install grim and slurp on Wayland or scrot on X11."
    else:
        msg = f"I couldn't take a screenshot ({last_err or 'no display was reachable'}). Next step: make sure your desktop display session is active."
    return {
        "ok": False,
        "mutated": False,
        "applied": False,
        "mode": cap_mode,
        "path": "",
        "error": last_err or "screenshot_unavailable",
        "message": msg,
    }


def lock_screen(*, runner: CommandRunner | None = None) -> dict[str, Any]:
    """Lock the active desktop session (swaylock on Wayland/labwc, loginctl fallback) without sudo."""
    run = get_command_runner(runner)
    if os.environ.get("WAYLAND_DISPLAY"):
        rc_sw, _ = run(["swaylock", "-f", "-c", "0e1420"])
        if rc_sw == 0:
            return {"ok": True, "mutated": True, "tool": "swaylock", "message": "Locked your screen."}
    rc, out = run(["loginctl", "lock-session"])
    if rc != 0:
        if rc == 127 or "not found" in (out or "").lower():
            msg = "I couldn't lock the screen because no screen locker (swaylock or loginctl) is available on this PC."
        else:
            msg = f"I couldn't lock the screen ({out or 'no active desktop session responded'})."
        return {"ok": False, "mutated": False, "error": out or "lock_unavailable", "message": msg}
    return {"ok": True, "mutated": True, "tool": "loginctl", "message": "Locked your screen."}


def execute_power_action(
    action: str,
    *,
    runner: CommandRunner | None = None,
) -> dict[str, Any]:
    """Execute a confirmed power action (sleep, restart, shutdown) via systemctl without sudo."""
    run = get_command_runner(runner)
    mapping = {
        "sleep": (["systemctl", "suspend"], "Putting your PC to sleep now.", "put your PC to sleep"),
        "restart": (["systemctl", "reboot"], "Restarting your PC now.", "restart your PC"),
        "shutdown": (["systemctl", "poweroff"], "Shutting down your PC now.", "shut down your PC"),
    }
    entry = mapping.get(action)
    if entry is None:
        return {"ok": False, "mutated": False, "error": "unknown_action", "message": "Nothing was changed."}
    cmd, ok_msg, verb = entry
    rc, out = run(cmd)
    if rc != 0:
        if rc == 127 or "not found" in (out or "").lower():
            msg = f"I couldn't {verb} because systemctl isn't available on this PC."
        else:
            msg = f"I couldn't {verb} ({out or 'system power control was unavailable'})."
        return {"ok": False, "mutated": False, "action": action, "error": out or "power_unavailable", "message": msg}
    return {"ok": True, "mutated": True, "action": action, "message": ok_msg}


def execute_confirmed_everyday_control(
    target_id: str,
    *,
    base_dir: Path | str | None = None,
    runner: CommandRunner | None = None,
    meta: dict[str, Any] | None = None,
    home_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Execute a confirmed disruptive everyday control bound to target_id."""
    tid = str(target_id or "").strip().lower()
    info = dict(meta or {})
    if tid == "wifi_off":
        return set_wifi_state(False, base_dir=base_dir, runner=runner)
    if tid in ("sleep", "restart", "shutdown"):
        return execute_power_action(tid, runner=runner)
    if tid == "wifi_forget":
        from sios.core.everyday_tasks import execute_forget_wifi

        return execute_forget_wifi(str(info.get("ssid") or ""), base_dir=base_dir, runner=runner)
    if tid == "print_file":
        from sios.core.everyday_tasks import execute_print_file

        return execute_print_file(
            str(info.get("path") or ""),
            printer=str(info.get("printer") or ""),
            home_dir=home_dir,
            runner=runner,
        )
    if tid in ("app_install", "app_uninstall", "app_update"):
        from sios.core.everyday_tasks import execute_app_lifecycle

        return execute_app_lifecycle(
            str(info.get("app_action") or tid.replace("app_", "")),
            str(info.get("app_name") or ""),
            runner=runner,
        )
    return {"ok": False, "mutated": False, "error": "unknown_target", "message": "Nothing was changed."}


def parse_everyday_control_request(text: str) -> dict[str, Any] | None:
    """Deterministically parse natural everyday PC control requests without hijacking unrelated chat."""
    raw = str(text or "").strip()
    if not raw:
        return None
    low = re.sub(r"\s+", " ", raw.lower()).strip().rstrip(".!?")

    # Guard against unrelated topics that share words with controls
    if re.search(r"\b(?:ants|hive)\b", low):
        return None
    if re.search(r"\bvolume\s+of\s+(?:this|that|the|a|my)\b", low):
        return None
    if re.search(r"\b(?:restart|reboot)\s+(?:the\s+)?(?:download|upload|transfer|install|installation|app|game|browser|server|ollama|service|firefox|steam|chrome)\b", low):
        return None
    if re.search(r"\b(?:what|how|why|check|show|list)\b", low) and not re.search(r"\b(?:screenshot|capture\s+(?:the\s+)?screen)\b", low):
        return None

    # Screenshot
    if re.search(
        r"^(?:please\s+)?(?:take|grab|snap|capture|save)\s+(?:a\s+)?(?:screen\s*shot|screen\s+capture)$"
        r"|^(?:please\s+)?capture\s+(?:the\s+|my\s+)?screen$"
        r"|^(?:please\s+)?screenshot$",
        low,
    ):
        return {"kind": "screenshot", "disruptive": False}

    # Lock screen
    if re.search(
        r"^(?:please\s+)?lock\s+(?:the\s+|my\s+)?(?:screen|pc|computer|laptop|session)$",
        low,
    ):
        return {"kind": "lock", "disruptive": False}

    # Disruptive power controls (always confirm yes/no)
    if re.search(
        r"^(?:please\s+)?(?:shut\s*down|power\s*off)(?:\s+(?:the\s+|my\s+)?(?:pc|computer|laptop|machine|system))?$"
        r"|^(?:please\s+)?turn\s+off\s+(?:the\s+|my\s+)?(?:pc|computer|laptop|machine)$",
        low,
    ):
        return {
            "kind": "power",
            "target_id": "shutdown",
            "disruptive": True,
            "prompt": "Shut down this PC now? Any unsaved work in open apps could be lost. Say or click Yes to shut down, or No to cancel.",
            "summary": "shut down the PC",
        }

    if re.search(
        r"^(?:please\s+)?(?:restart|reboot)(?:\s+(?:the\s+|my\s+)?(?:pc|computer|laptop|machine|system))?$",
        low,
    ):
        return {
            "kind": "power",
            "target_id": "restart",
            "disruptive": True,
            "prompt": "Restart this PC now? Any unsaved work in open apps could be lost. Say or click Yes to restart, or No to cancel.",
            "summary": "restart the PC",
        }

    if re.search(
        r"^(?:please\s+)?(?:put\s+(?:the\s+|my\s+)?(?:pc|computer|laptop|machine)\s+to\s+sleep|suspend(?:\s+(?:the\s+|my\s+)?(?:pc|computer|laptop|machine))?|sleep\s+(?:the\s+|my\s+)?(?:pc|computer|laptop)|go\s+to\s+sleep\s+mode)$",
        low,
    ):
        return {
            "kind": "power",
            "target_id": "sleep",
            "disruptive": True,
            "prompt": "Put this PC to sleep now? Say or click Yes to suspend, or No to stay awake.",
            "summary": "put the PC to sleep",
        }

    # Wi-Fi on / off
    if re.search(
        r"^(?:please\s+)?(?:turn\s+on|enable|switch\s+on)\s+wi-?fi$"
        r"|^(?:please\s+)?(?:turn|switch)\s+wi-?fi\s+on$"
        r"|^wi-?fi\s+on$",
        low,
    ):
        return {"kind": "wifi", "enabled": True, "disruptive": False}

    if re.search(
        r"^(?:please\s+)?(?:turn\s+off|disable|switch\s+off)\s+wi-?fi$"
        r"|^(?:please\s+)?(?:turn|switch)\s+wi-?fi\s+off$"
        r"|^wi-?fi\s+off$",
        low,
    ):
        return {
            "kind": "wifi",
            "enabled": False,
            "target_id": "wifi_off",
            "disruptive": True,
            "prompt": "Turn off Wi-Fi? You'll disconnect from wireless networks until you turn it back on. Say or click Yes to turn it off, or No to keep it on.",
            "summary": "turn Wi-Fi off",
        }

    # Volume controls (keep distinct from "mute your voice" which is SiOS TTS)
    if not re.search(r"\bvoice\b", low):
        m_vol_set = re.search(
            r"^(?:please\s+)?(?:set\s+)?(?:the\s+)?(?:sound\s+|audio\s+)?volume\s+(?:to\s+)?(\d{1,3})\s*%?$",
            low,
        )
        if m_vol_set:
            return {"kind": "volume", "action": "set", "pct": int(m_vol_set.group(1)), "disruptive": False}

        if re.search(
            r"^(?:please\s+)?(?:turn\s+up|raise|increase|boost)\s+(?:the\s+)?(?:sound|audio|volume)$"
            r"|^(?:please\s+)?(?:sound|audio|volume)\s+up$"
            r"|^(?:please\s+)?(?:make\s+it\s+)?louder$",
            low,
        ):
            return {"kind": "volume", "action": "up", "disruptive": False}

        if re.search(
            r"^(?:please\s+)?(?:turn\s+down|lower|decrease|reduce)\s+(?:the\s+)?(?:sound|audio|volume)$"
            r"|^(?:please\s+)?(?:sound|audio|volume)\s+down$"
            r"|^(?:please\s+)?(?:make\s+it\s+)?quieter$",
            low,
        ):
            return {"kind": "volume", "action": "down", "disruptive": False}

        if re.search(
            r"^(?:please\s+)?mute(?:\s+(?:the\s+|my\s+)?(?:sound|audio|volume|pc|computer|speakers))?$",
            low,
        ):
            return {"kind": "volume", "action": "mute", "disruptive": False}

        if re.search(
            r"^(?:please\s+)?unmute(?:\s+(?:the\s+|my\s+)?(?:sound|audio|volume|pc|computer|speakers))?$",
            low,
        ):
            return {"kind": "volume", "action": "unmute", "disruptive": False}

    # Brightness controls
    m_br_set = re.search(
        r"^(?:please\s+)?(?:set\s+)?(?:the\s+)?(?:screen\s+)?brightness\s+(?:to\s+)?(\d{1,3})\s*%?$",
        low,
    )
    if m_br_set:
        return {"kind": "brightness", "action": "set", "pct": int(m_br_set.group(1)), "disruptive": False}

    if re.search(
        r"^(?:please\s+)?(?:turn\s+up|raise|increase)\s+(?:the\s+)?(?:screen\s+)?brightness$"
        r"|^(?:please\s+)?(?:screen\s+)?brightness\s+up$"
        r"|^(?:please\s+)?(?:make\s+(?:the\s+)?screen\s+)?brighter$",
        low,
    ):
        return {"kind": "brightness", "action": "up", "disruptive": False}

    if re.search(
        r"^(?:please\s+)?(?:turn\s+down|lower|decrease|reduce)\s+(?:the\s+)?(?:screen\s+)?brightness$"
        r"|^(?:please\s+)?(?:screen\s+)?brightness\s+down$"
        r"|^(?:please\s+)?(?:dim\s+(?:the\s+)?screen|make\s+(?:the\s+)?screen\s+dimmer|dimmer)$",
        low,
    ):
        return {"kind": "brightness", "action": "down", "disruptive": False}

    return None
