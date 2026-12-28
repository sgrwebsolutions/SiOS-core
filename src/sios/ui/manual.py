"""Manual Mode shell backends and state for SiOS Breath evolved UI.

Provides testable, desktop-grade components for Manual Mode without coupling
business logic to GTK4 widgets:
- QuickSettingsBackend (Wi-Fi, Bluetooth, Sound, Brightness, Display Scale,
  Keyboard Layout, Default Browser) with Linux CLI hooks + journal undo.
- FileBrowserModel (breadcrumbs, Breath evolved icons, metadata, Wine-free
  double-click via sios.opener, undoable trash).
- AppLauncherIndex (.desktop discovery + SiOS built-ins + search/categories).
- WindowSwitcherBackend (Wayland wlr-foreign-toplevel / X11 + internal views).
- NotificationCenter (frosted toasts, history, Do-Not-Disturb toggle).
- ManualSearchEngine (apps + files + settings + struggle signal hooks).
"""

from __future__ import annotations

import configparser
import os
import re
import shutil
import subprocess
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

from sios import journal
from sios.config import load_config, update_config
from sios.ui.icons import FOLDER_ICONS, file_icon_path, folder_icon_path

SUPPORTED_DISPLAY_SCALES = (1.0, 1.25, 1.5, 1.75, 2.0)
SUPPORTED_KEYBOARD_LAYOUTS = ("us", "fr", "be", "ru", "de")

_HELP_QUERY_RE = re.compile(
    r"^("
    r"how\s+(do|can|to)\s+i|"
    r"where\s+(is|are|did)|"
    r"can'?t\s+(find|open|connect|change)|"
    r"why\s+(is|won'?t|can'?t)|"
    r"help\s+me|"
    r"comment\s+(faire|changer|ouvrir|connecter|trouver)|"
    r"o[uù]\s+(est|sont)|"
    r"je\s+n'?arrive\s+pas|"
    r"как\s+(сделать|изменить|открыть|подключить|найти|поменять)|"
    r"где\s+(найти|лежит|находится)|"
    r"не\s+могу\s+(найти|открыть|подключить)"
    r")\b",
    re.I,
)


def is_help_search_query(query: str) -> bool:
    """Return True when a user types a natural-language help question into manual search."""
    return bool(_HELP_QUERY_RE.search((query or "").strip()))


def _run_cmd(cmd: list[str], timeout: float = 2.0) -> tuple[int, str]:
    if not cmd or not shutil.which(cmd[0]):
        return 127, ""
    try:
        proc = subprocess.run(cmd, check=False, capture_output=True, text=True, timeout=timeout)
        return proc.returncode, (proc.stdout or "").strip()
    except (OSError, subprocess.TimeoutExpired):
        return 127, ""


def _human_size(num_bytes: int) -> str:
    size = float(max(0, num_bytes))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024.0 or unit == "TB":
            return f"{int(size)} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024.0
    return f"{size:.1f} TB"


# ---------------------------------------------------------------------------
# Quick Settings
# ---------------------------------------------------------------------------

@dataclass
class QuickSettingsState:
    wifi_enabled: bool = True
    wifi_ssid: str = "Not connected"
    bluetooth_enabled: bool = False
    bluetooth_device: str = ""
    volume_pct: int = 70
    muted: bool = False
    brightness_pct: int = 80
    display_scale: float = 1.0
    keyboard_layout: str = "us"
    default_browser: str = "firefox-esr"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "QuickSettingsState":
        if not isinstance(data, dict):
            return cls()
        known = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        return cls(**known)


class QuickSettingsBackend:
    """Manages quick settings with real Linux CLI hooks, config persistence & undo."""

    def __init__(
        self,
        *,
        dry_run: bool = False,
        runner: Callable[[list[str]], tuple[int, str]] | None = None,
    ) -> None:
        self.dry_run = dry_run
        self._runner = runner
        cfg = load_config()
        self.state = QuickSettingsState.from_dict(cfg.get("quick_settings"))

    def _exec(self, cmd: list[str]) -> tuple[int, str]:
        if self._runner is not None:
            return self._runner(cmd)
        return _run_cmd(cmd)

    def _persist(self, action: str, description: str, undo_data: dict[str, Any]) -> str | None:
        update_config(quick_settings=self.state.to_dict())
        try:
            rec = journal.record(action=action, description=description, undo=undo_data)
            return str(rec.get("id")) if isinstance(rec, dict) else None
        except Exception:
            return None

    def refresh_from_system(self) -> QuickSettingsState:
        """Probe live system state when tools are present; keep persisted defaults otherwise."""
        if self.dry_run:
            return self.state
        rc, out = _run_cmd(["nmcli", "-t", "-f", "ACTIVE,SSID", "dev", "wifi"])
        if rc == 0 and out:
            for line in out.splitlines():
                if line.startswith("yes:"):
                    self.state.wifi_enabled = True
                    self.state.wifi_ssid = line.split(":", 1)[1].strip() or "Connected"
                    break
        rc_vol, out_vol = _run_cmd(["wpctl", "get-volume", "@DEFAULT_AUDIO_SINK@"])
        if rc_vol == 0 and out_vol:
            m = re.search(r"([0-9]+.[0-9]+)", out_vol)
            if m:
                self.state.volume_pct = max(0, min(100, int(round(float(m.group(1)) * 100))))
            self.state.muted = "MUTED" in out_vol.upper()
        return self.state

    def set_wifi(self, enabled: bool) -> dict[str, Any]:
        prev = self.state.wifi_enabled
        target = bool(enabled)
        if not self.dry_run:
            rc, out = self._exec(["nmcli", "radio", "wifi", "on" if target else "off"])
            if rc != 0:
                msg = (
                    "Wi-Fi couldn't be changed because NetworkManager (nmcli) isn't available."
                    if rc == 127
                    else f"Wi-Fi couldn't be turned {'on' if target else 'off'} ({out or 'no Wi-Fi radio responded'})."
                )
                return {
                    "ok": False,
                    "wifi_enabled": self.state.wifi_enabled,
                    "error": out or "wifi_failed",
                    "message": msg,
                }
        self.state.wifi_enabled = target
        if not target:
            self.state.wifi_ssid = "Wi-Fi off"
        jid = self._persist(
            "quick_setting_wifi",
            f"Wi-Fi {'on' if target else 'off'}",
            {"type": "quick_setting", "key": "wifi_enabled", "previous": prev},
        )
        return {
            "ok": True,
            "wifi_enabled": self.state.wifi_enabled,
            "journal_id": jid,
            "message": f"Wi-Fi is now {'on' if target else 'off'}.",
        }

    def set_bluetooth(self, enabled: bool, device: str | None = None) -> dict[str, Any]:
        prev_en = self.state.bluetooth_enabled
        prev_dev = self.state.bluetooth_device
        target = bool(enabled)
        if not self.dry_run:
            rc, out = self._exec(["bluetoothctl", "power", "on" if target else "off"])
            if rc != 0:
                msg = (
                    "Bluetooth couldn't be changed because bluetoothctl isn't available."
                    if rc == 127
                    else f"Bluetooth couldn't be turned {'on' if target else 'off'} ({out or 'no Bluetooth adapter responded'})."
                )
                return {
                    "ok": False,
                    "bluetooth_enabled": self.state.bluetooth_enabled,
                    "bluetooth_device": self.state.bluetooth_device,
                    "error": out or "bluetooth_failed",
                    "message": msg,
                }
        self.state.bluetooth_enabled = target
        if device is not None:
            self.state.bluetooth_device = device.strip()
        elif not target:
            self.state.bluetooth_device = ""
        jid = self._persist(
            "quick_setting_bluetooth",
            f"Bluetooth {'on' if target else 'off'}" + (f" ({self.state.bluetooth_device})" if self.state.bluetooth_device else ""),
            {"type": "quick_setting", "key": "bluetooth_enabled", "previous": prev_en, "previous_device": prev_dev},
        )
        return {
            "ok": True,
            "bluetooth_enabled": self.state.bluetooth_enabled,
            "bluetooth_device": self.state.bluetooth_device,
            "journal_id": jid,
            "message": f"Bluetooth is now {'on' if target else 'off'}.",
        }

    def set_volume(self, pct: int, *, muted: bool | None = None) -> dict[str, Any]:
        prev_vol = self.state.volume_pct
        prev_muted = self.state.muted
        target_vol = max(0, min(100, int(pct)))
        target_muted = prev_muted if muted is None else bool(muted)
        if not self.dry_run:
            rc, out = self._exec(["wpctl", "set-volume", "@DEFAULT_AUDIO_SINK@", f"{target_vol}%"])
            use_pactl = False
            if rc != 0:
                rc, out = self._exec(["pactl", "set-sink-volume", "@DEFAULT_SINK@", f"{target_vol}%"])
                use_pactl = rc == 0
            if rc == 0 and muted is not None:
                if use_pactl:
                    rc, out = self._exec(["pactl", "set-sink-mute", "@DEFAULT_SINK@", "1" if target_muted else "0"])
                else:
                    rc, out = self._exec(["wpctl", "set-mute", "@DEFAULT_AUDIO_SINK@", "1" if target_muted else "0"])
            if rc != 0:
                return {
                    "ok": False,
                    "volume_pct": self.state.volume_pct,
                    "muted": self.state.muted,
                    "error": out or "audio_failed",
                    "message": "Sound couldn't be changed — no working audio control (wpctl or pactl) responded.",
                }
        self.state.volume_pct = target_vol
        self.state.muted = target_muted
        jid = self._persist(
            "quick_setting_volume",
            f"Volume {self.state.volume_pct}%" + (" (muted)" if self.state.muted else ""),
            {"type": "quick_setting", "key": "volume_pct", "previous": prev_vol, "previous_muted": prev_muted},
        )
        return {
            "ok": True,
            "volume_pct": self.state.volume_pct,
            "muted": self.state.muted,
            "journal_id": jid,
            "message": "Sound muted." if self.state.muted else f"Volume set to {self.state.volume_pct}%.",
        }

    def set_brightness(self, pct: int) -> dict[str, Any]:
        prev = self.state.brightness_pct
        target = max(10, min(100, int(pct)))
        if not self.dry_run:
            rc, out = self._exec(["brightnessctl", "set", f"{target}%"])
            if rc != 0:
                msg = (
                    "Brightness couldn't be changed because brightnessctl isn't installed."
                    if rc == 127
                    else "Brightness couldn't be changed — no controllable screen backlight was found."
                )
                return {
                    "ok": False,
                    "brightness_pct": self.state.brightness_pct,
                    "error": out or "brightness_failed",
                    "message": msg,
                }
        self.state.brightness_pct = target
        jid = self._persist(
            "quick_setting_brightness",
            f"Brightness {self.state.brightness_pct}%",
            {"type": "quick_setting", "key": "brightness_pct", "previous": prev},
        )
        return {
            "ok": True,
            "brightness_pct": self.state.brightness_pct,
            "journal_id": jid,
            "message": f"Brightness set to {self.state.brightness_pct}%.",
        }

    def set_display_scale(self, scale: float) -> dict[str, Any]:
        prev = self.state.display_scale
        # Snap to nearest supported scale
        snapped = min(SUPPORTED_DISPLAY_SCALES, key=lambda s: abs(s - float(scale)))
        self.state.display_scale = snapped
        compositor_applied = False
        if not self.dry_run:
            rc, _ = self._exec(["wlr-randr", "--output", "eDP-1", "--scale", str(snapped)])
            compositor_applied = rc == 0
        jid = self._persist(
            "quick_setting_display_scale",
            f"Display scale {int(round(snapped * 100))}%",
            {"type": "quick_setting", "key": "display_scale", "previous": prev},
        )
        try:
            from sios.core.human_settings import scale_to_text_size, sync_from_external

            sync_from_external("text_size", scale_to_text_size(snapped), source="quick_settings")
        except Exception:
            pass
        return {
            "ok": True,
            "display_scale": snapped,
            "compositor_applied": compositor_applied,
            "journal_id": jid,
            "message": f"Display scale set to {int(round(snapped * 100))}%.",
        }

    def set_keyboard_layout(self, layout: str) -> dict[str, Any]:
        code = (layout or "us").strip().lower()
        if code not in SUPPORTED_KEYBOARD_LAYOUTS:
            code = "us"
        prev = self.state.keyboard_layout
        if not self.dry_run:
            rc, out = self._exec(["setxkbmap", code])
            if rc != 0:
                msg = (
                    "Keyboard layout couldn't be changed because setxkbmap isn't available."
                    if rc == 127
                    else f"Keyboard layout couldn't be changed to {code.upper()} ({out or 'display server rejected it'})."
                )
                return {
                    "ok": False,
                    "keyboard_layout": self.state.keyboard_layout,
                    "error": out or "keyboard_failed",
                    "message": msg,
                }
        self.state.keyboard_layout = code
        jid = self._persist(
            "quick_setting_keyboard",
            f"Keyboard layout {code.upper()}",
            {"type": "quick_setting", "key": "keyboard_layout", "previous": prev},
        )
        return {
            "ok": True,
            "keyboard_layout": code,
            "journal_id": jid,
            "message": f"Keyboard layout set to {code.upper()}.",
        }

    def set_default_browser(self, browser: str) -> dict[str, Any]:
        prev = self.state.default_browser
        cleaned = (browser or "firefox-esr").strip()
        self.state.default_browser = cleaned
        if not self.dry_run:
            desktop = cleaned if cleaned.endswith(".desktop") else f"{cleaned}.desktop"
            _run_cmd(["xdg-settings", "set", "default-web-browser", desktop])
        jid = self._persist(
            "quick_setting_default_browser",
            f"Default browser set to {cleaned}",
            {"type": "quick_setting", "key": "default_browser", "previous": prev},
        )
        return {"ok": True, "default_browser": cleaned, "journal_id": jid}

    def undo_last_setting(self) -> bool:
        """Restore the most recent quick_setting entry from the journal."""
        entries = journal.recent(limit=20)
        for rec in entries:
            undo = rec.get("undo") if isinstance(rec, dict) else None
            if isinstance(undo, dict) and undo.get("type") == "quick_setting":
                key = str(undo.get("key", ""))
                prev = undo.get("previous")
                if hasattr(self.state, key) and prev is not None:
                    setattr(self.state, key, prev)
                    if key == "bluetooth_enabled" and "previous_device" in undo:
                        self.state.bluetooth_device = str(undo["previous_device"])
                    if key == "volume_pct" and "previous_muted" in undo:
                        self.state.muted = bool(undo["previous_muted"])
                    update_config(quick_settings=self.state.to_dict())
                    return True
        return False


# ---------------------------------------------------------------------------
# Window Switcher
# ---------------------------------------------------------------------------

@dataclass
class WindowEntry:
    window_id: str
    title: str
    app_id: str = ""
    focused: bool = False
    backend: str = "internal"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class WindowSwitcherBackend:
    """Lists and switches windows under Wayland (lswt/wlrctl), X11 (wmctrl/xdotool), or internal views."""

    def __init__(self, *, provider: Callable[[], list[WindowEntry]] | None = None) -> None:
        self._provider = provider
        self._internal: list[WindowEntry] = [
            WindowEntry("sios:files", "Files — Manual Mode", "sios-files", focused=True, backend="internal"),
        ]

    def register_internal(self, window_id: str, title: str, app_id: str = "sios", *, focused: bool = False) -> None:
        if focused:
            for w in self._internal:
                w.focused = False
        for w in self._internal:
            if w.window_id == window_id:
                w.title = title
                w.focused = focused
                return
        self._internal.append(WindowEntry(window_id, title, app_id, focused=focused, backend="internal"))

    def list_windows(self) -> list[WindowEntry]:
        if self._provider is not None:
            return list(self._provider())
        found: list[WindowEntry] = []
        if os.environ.get("WAYLAND_DISPLAY"):
            rc, out = _run_cmd(["lswt", "-c", "i,a,t,s"])
            if rc == 0 and out:
                for line in out.splitlines():
                    parts = [p.strip() for p in line.split("	")]
                    if len(parts) >= 4:
                        found.append(
                            WindowEntry(
                                window_id=parts[0],
                                app_id=parts[1],
                                title=parts[2] or parts[1],
                                focused="activated" in parts[3].lower(),
                                backend="wayland",
                            )
                        )
        elif os.environ.get("DISPLAY"):
            rc, out = _run_cmd(["wmctrl", "-l", "-x"])
            if rc == 0 and out:
                for line in out.splitlines():
                    parts = line.split(None, 4)
                    if len(parts) >= 5:
                        found.append(
                            WindowEntry(
                                window_id=parts[0],
                                app_id=parts[2],
                                title=parts[4],
                                focused=False,
                                backend="x11",
                            )
                        )
        return found if found else list(self._internal)

    def focus_window(self, window_id: str) -> bool:
        for w in self._internal:
            if w.window_id == window_id:
                for other in self._internal:
                    other.focused = (other.window_id == window_id)
                return True
        if os.environ.get("WAYLAND_DISPLAY") and shutil.which("wlrctl"):
            rc, _ = _run_cmd(["wlrctl", "toplevel", "focus", window_id])
            return rc == 0
        if os.environ.get("DISPLAY") and shutil.which("wmctrl"):
            rc, _ = _run_cmd(["wmctrl", "-i", "-a", window_id])
            return rc == 0
        return False

    def close_window(self, window_id: str) -> bool:
        before = len(self._internal)
        self._internal = [w for w in self._internal if w.window_id != window_id]
        if len(self._internal) < before:
            return True
        if os.environ.get("DISPLAY") and shutil.which("wmctrl"):
            rc, _ = _run_cmd(["wmctrl", "-i", "-c", window_id])
            return rc == 0
        return False


# ---------------------------------------------------------------------------
# App Launcher
# ---------------------------------------------------------------------------

@dataclass
class AppEntry:
    app_id: str
    name: str
    exec_cmd: str
    category: str = "Tools"
    description: str = ""
    icon_key: str = "apps"
    is_builtin: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class AppLauncherIndex:
    """Discovers .desktop apps + SiOS built-ins with fast search and category filters."""

    def __init__(self, *, app_dirs: list[Path] | None = None) -> None:
        self._app_dirs = app_dirs if app_dirs is not None else [
            Path("/usr/share/applications"),
            Path.home() / ".local" / "share" / "applications",
        ]
        self._apps: list[AppEntry] = []
        self.refresh()

    def _builtins(self) -> list[AppEntry]:
        return [
            AppEntry("sios-files", "Files", "internal:files", "System", "Browse folders & open any file", "apps", True),
            AppEntry("sios-terminal", "Terminal", "internal:terminal", "System", "Open a shell terminal", "terminal", True),
            AppEntry("sios-settings", "Settings", "internal:settings", "System", "Voice, Helper, Ants & Display", "settings", True),
            AppEntry("sios-chat", "SiOS Chat", "internal:home", "System", "Return to chat-first glass bar", "search", True),
        ]

    @staticmethod
    def _map_category(cats: str) -> str:
        low = cats.lower()
        if any(k in low for k in ("network", "webbrowser", "internet", "email")):
            return "Internet"
        if any(k in low for k in ("audio", "video", "music", "graphics", "photography")):
            return "Media"
        if "game" in low:
            return "Games"
        if any(k in low for k in ("system", "settings", "utility")):
            return "System"
        return "Tools"

    def refresh(self) -> list[AppEntry]:
        seen: dict[str, AppEntry] = {a.app_id: a for a in self._builtins()}
        for d in self._app_dirs:
            if not d.is_dir():
                continue
            try:
                entries = sorted(d.glob("*.desktop"))[:250]
            except OSError:
                continue
            for df in entries:
                cp = configparser.ConfigParser(interpolation=None)
                try:
                    cp.read(df, encoding="utf-8")
                except Exception:
                    continue
                if "Desktop Entry" not in cp:
                    continue
                sec = cp["Desktop Entry"]
                if sec.get("NoDisplay", "").lower() == "true" or sec.get("Hidden", "").lower() == "true":
                    continue
                name = sec.get("Name", "").strip()
                exec_cmd = re.sub(r"s+%[fFuUdDnNickvm]", "", sec.get("Exec", "").strip())
                if not name or not exec_cmd:
                    continue
                aid = df.stem
                if aid not in seen:
                    seen[aid] = AppEntry(
                        app_id=aid,
                        name=name,
                        exec_cmd=exec_cmd,
                        category=self._map_category(sec.get("Categories", "")),
                        description=sec.get("Comment", "").strip(),
                        icon_key="apps",
                        is_builtin=False,
                    )
        self._apps = sorted(seen.values(), key=lambda a: (0 if a.is_builtin else 1, a.name.lower()))
        return list(self._apps)

    def search(self, query: str = "", *, category: str | None = None) -> list[AppEntry]:
        q = (query or "").strip().lower()
        out = self._apps
        if category and category != "All":
            out = [a for a in out if a.category.lower() == category.lower()]
        if q:
            out = [
                a for a in out
                if q in a.name.lower() or q in a.description.lower() or q in a.category.lower() or q in a.app_id.lower()
            ]
        return out


# ---------------------------------------------------------------------------
# File Browser Model
# ---------------------------------------------------------------------------

@dataclass
class FileEntry:
    name: str
    path: Path
    is_dir: bool
    size_bytes: int
    size_label: str
    icon_path: Path
    hint: str = ""  # e.g. "Opens automatically (Windows app)"

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "path": str(self.path),
            "is_dir": self.is_dir,
            "size_bytes": self.size_bytes,
            "size_label": self.size_label,
            "icon_path": str(self.icon_path),
            "hint": self.hint,
        }


class FileBrowserModel:
    """Manual Mode file browser with breadcrumbs, Breath icons, Wine-free open & undoable trash."""

    def __init__(self, home_dir: Path | None = None) -> None:
        self.home_dir = home_dir or Path.home()
        self.current_dir: Path = self.home_dir
        self._history: list[Path] = []
        self.view_mode: str = "grid"  # "grid" | "list"

    def resolve_named_folder(self, label: str) -> Path:
        mapping = {
            "Documents": self.home_dir / "Documents",
            "Photos": self.home_dir / "Pictures",
            "Music": self.home_dir / "Music",
            "Downloads": self.home_dir / "Downloads",
            "Videos": self.home_dir / "Videos",
            "Games": self.home_dir / "Games",
            "Home": self.home_dir,
        }
        p = mapping.get(label, self.home_dir / label)
        p.mkdir(parents=True, exist_ok=True)
        return p

    def navigate(self, target: Path | str) -> Path:
        dest = Path(target)
        if not dest.is_dir():
            return self.current_dir
        if dest != self.current_dir:
            self._history.append(self.current_dir)
        self.current_dir = dest
        return self.current_dir

    def navigate_named(self, label: str) -> Path:
        return self.navigate(self.resolve_named_folder(label))

    def go_back(self) -> Path:
        if self._history:
            self.current_dir = self._history.pop()
        return self.current_dir

    def go_up(self) -> Path:
        parent = self.current_dir.parent
        if parent != self.current_dir:
            self._history.append(self.current_dir)
            self.current_dir = parent
        return self.current_dir

    def breadcrumbs(self) -> list[tuple[str, Path]]:
        crumbs: list[tuple[str, Path]] = []
        cur = self.current_dir
        try:
            rel = cur.relative_to(self.home_dir)
            crumbs.append(("Home", self.home_dir))
            acc = self.home_dir
            for part in rel.parts:
                acc = acc / part
                crumbs.append((part, acc))
            return crumbs
        except ValueError:
            parts = cur.parts
            acc = Path(parts[0]) if parts else Path("/")
            crumbs.append((str(acc), acc))
            for part in parts[1:]:
                acc = acc / part
                crumbs.append((part, acc))
            return crumbs

    @staticmethod
    def _file_hint(path: Path) -> str:
        ext = path.suffix.lower()
        if ext in {".exe", ".msi"}:
            return "Runs automatically (no Wine setup needed)"
        if ext == ".appimage":
            return "Portable Linux app"
        if ext == ".apk":
            return "Android app"
        if ext == ".dmg":
            return "macOS image (SiOS will inspect & advise)"
        return ""

    def list_entries(self, *, filter_query: str = "", show_hidden: bool = False) -> list[FileEntry]:
        q = (filter_query or "").strip().lower()
        items: list[FileEntry] = []
        try:
            raw = list(self.current_dir.iterdir())
        except OSError:
            return []
        raw.sort(key=lambda p: (not p.is_dir(), p.name.lower()))
        for p in raw:
            if not show_hidden and p.name.startswith("."):
                continue
            if q and q not in p.name.lower():
                continue
            is_dir = p.is_dir()
            try:
                sz = 0 if is_dir else p.stat().st_size
            except OSError:
                sz = 0
            icon = folder_icon_path(p.name if p.name in FOLDER_ICONS else "Generic") if is_dir else file_icon_path(p)
            items.append(
                FileEntry(
                    name=p.name,
                    path=p,
                    is_dir=is_dir,
                    size_bytes=sz,
                    size_label="Folder" if is_dir else _human_size(sz),
                    icon_path=icon,
                    hint="" if is_dir else self._file_hint(p),
                )
            )
        return items

    def open_entry(
        self,
        path: Path | str,
        *,
        dry_run: bool = False,
        confirm: Any = None,
    ) -> dict[str, Any]:
        p = Path(path)
        if p.is_dir():
            self.navigate(p)
            return {"ok": True, "action": "navigate", "path": str(p), "reply": f"Opened folder {p.name}"}
        if dry_run:
            return {"ok": True, "action": "open_dry_run", "path": str(p), "reply": f"Would open {p.name}"}
        from sios.opener.resolve import open_anything

        outcome = open_anything(str(p), confirm=confirm)
        details = dict(getattr(outcome, "details", None) or {})
        settings = dict(details.get("settings") or {})
        return {
            "ok": bool(outcome.ok),
            "action": "open_anything",
            "strategy": getattr(outcome, "strategy", ""),
            "path": str(p),
            "reply": outcome.reply or f"Opened {p.name}",
            "extracted_to": str(settings.get("extracted_to") or ""),
            "declined": bool(not outcome.ok and "won't run" in (outcome.reply or "").lower()),
            "details": details,
        }

    def search_user_files(self, query: str, *, max_results: int = 20) -> list[FileEntry]:
        q = (query or "").strip().lower()
        if not q:
            return []
        hits: list[FileEntry] = []
        roots = [self.resolve_named_folder(lbl) for lbl in ("Downloads", "Documents", "Photos", "Music", "Videos", "Games")]
        for root in roots:
            if not root.is_dir():
                continue
            try:
                for p in root.rglob("*"):
                    if p.name.startswith("."):
                        continue
                    if q in p.name.lower():
                        is_dir = p.is_dir()
                        sz = 0 if is_dir else (p.stat().st_size if p.exists() else 0)
                        hits.append(
                            FileEntry(
                                name=p.name,
                                path=p,
                                is_dir=is_dir,
                                size_bytes=sz,
                                size_label="Folder" if is_dir else _human_size(sz),
                                icon_path=folder_icon_path("Generic") if is_dir else file_icon_path(p),
                                hint="" if is_dir else self._file_hint(p),
                            )
                        )
                        if len(hits) >= max_results:
                            return hits
            except OSError:
                continue
        return hits


# ---------------------------------------------------------------------------
# Notifications Center
# ---------------------------------------------------------------------------

@dataclass
class NotificationItem:
    notif_id: str
    title: str
    body: str
    source: str = "SiOS"
    created_at: float = field(default_factory=time.time)
    read: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class NotificationCenter:
    """In-memory notification history + Do-Not-Disturb toggle synced with quiet_mode."""

    def __init__(self, *, max_items: int = 50) -> None:
        self.max_items = max_items
        self.dnd_enabled: bool = False
        try:
            from sios.core.human_settings import get_human_settings

            self.dnd_enabled = bool(get_human_settings().get("settings", {}).get("quiet_mode", False))
        except Exception:
            self.dnd_enabled = False
        self._items: list[NotificationItem] = []
        self._seq: int = 0

    def set_dnd(self, enabled: bool) -> bool:
        self.dnd_enabled = bool(enabled)
        try:
            from sios.core.human_settings import sync_from_external

            sync_from_external("quiet_mode", self.dnd_enabled, source="notifications")
        except Exception:
            pass
        return self.dnd_enabled

    def push(self, title: str, body: str, *, source: str = "SiOS") -> NotificationItem:
        self._seq += 1
        item = NotificationItem(f"notif-{self._seq}", title, body, source=source)
        self._items.insert(0, item)
        if len(self._items) > self.max_items:
            self._items = self._items[: self.max_items]
        return item

    def list_items(self) -> list[NotificationItem]:
        return list(self._items)

    def unread_count(self) -> int:
        return sum(1 for i in self._items if not i.read)

    def mark_all_read(self) -> None:
        for i in self._items:
            i.read = True

    def clear_all(self) -> None:
        self._items.clear()


# ---------------------------------------------------------------------------
# Unified Manual Mode Shell State & Search
# ---------------------------------------------------------------------------

@dataclass
class SearchResults:
    query: str
    apps: list[AppEntry] = field(default_factory=list)
    files: list[FileEntry] = field(default_factory=list)
    settings: list[str] = field(default_factory=list)
    is_help_query: bool = False

    @property
    def total(self) -> int:
        return len(self.apps) + len(self.files) + len(self.settings)


_QUICK_SETTING_TOPICS = (
    "Wi-Fi",
    "Bluetooth",
    "Sound & Volume",
    "Brightness",
    "Display Scale",
    "Keyboard Layout",
    "Default Browser",
    "Voice & Wake Word",
    "Helper & Privacy",
    "Ants Network",
)


class ManualShellState:
    """Coordinates all Manual Mode panels, search, and struggle signal emission."""

    def __init__(
        self,
        *,
        home_dir: Path | None = None,
        dry_run: bool = False,
        on_struggle_signal: Callable[[str, str, str], None] | None = None,
    ) -> None:
        self.quick_settings = QuickSettingsBackend(dry_run=dry_run)
        self.windows = WindowSwitcherBackend()
        self.apps = AppLauncherIndex()
        self.files = FileBrowserModel(home_dir=home_dir)
        self.notifications = NotificationCenter()
        self.active_view: str = "files"  # "files" | "apps" | "windows"
        self.quick_settings_open: bool = False
        self.notifications_open: bool = False
        self._on_struggle_signal = on_struggle_signal

    def search(self, query: str) -> SearchResults:
        q = (query or "").strip()
        if not q:
            return SearchResults(query="")
        help_q = is_help_search_query(q)
        matched_apps = self.apps.search(q)[:8]
        matched_files = self.files.search_user_files(q, max_results=8)
        matched_settings = [s for s in _QUICK_SETTING_TOPICS if q.lower() in s.lower()]
        res = SearchResults(
            query=q,
            apps=matched_apps,
            files=matched_files,
            settings=matched_settings,
            is_help_query=help_q,
        )
        if self._on_struggle_signal is not None:
            if help_q:
                self._on_struggle_signal("help_query_in_search", q, "User typed a help question in manual search")
            elif res.total == 0:
                self._on_struggle_signal("failed_search", q, "No matching apps, files, or settings")
        return res
