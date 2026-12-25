"""Privacy-first session context adapters (metadata only: no screenshots, no keystrokes)."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import urllib.parse
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from sios.resume.models import (
    BrowserTab,
    DocumentEntry,
    GoalProgressEntry,
    TerminalEntry,
    WindowEntry,
    WineSessionEntry,
    is_heavy_app,
    is_private_or_excluded,
)


def collect_x11_windows(*, display: str | None = None, excluded_apps: list[str] | None = None) -> list[WindowEntry]:
    """Collect open X11/XWayland window geometry & titles via wmctrl, stripping private/excluded windows."""
    env = dict(os.environ)
    if display:
        env["DISPLAY"] = display
    if not env.get("DISPLAY"):
        return []
    wmctrl = shutil.which("wmctrl")
    if not wmctrl:
        return []
    proc = subprocess.run([wmctrl, "-lGpx"], env=env, capture_output=True, text=True, timeout=4, check=False)
    if proc.returncode != 0:
        return []
    out: list[WindowEntry] = []
    for line in proc.stdout.splitlines():
        parts = line.split(None, 8)
        if len(parts) < 9:
            continue
        _wid, ws_s, _pid_s, xs, ys, ws, hs, wm_cls, rest = parts
        # rest is "<host> <title>"
        title_parts = rest.split(None, 1)
        title = title_parts[1] if len(title_parts) > 1 else rest
        app_id = wm_cls.split(".")[0] if "." in wm_cls else wm_cls
        if is_private_or_excluded(title, app_id, excluded_apps):
            continue
        try:
            out.append(WindowEntry(
                app_id=app_id, title=title, wm_class=wm_cls,
                x=int(xs), y=int(ys), width=int(ws), height=int(hs),
                workspace=int(ws_s) if ws_s.lstrip("-").isdigit() else 0,
                heavy=is_heavy_app(app_id, title),
            ))
        except ValueError:
            continue
    return out


def collect_firefox_tabs(profile_dir: Path, *, excluded_apps: list[str] | None = None) -> list[BrowserTab]:
    """Read Firefox sessionstore JSON (or recovery.json / sessionstore.jsonlz4) skipping private windows/tabs."""
    candidates = [
        profile_dir / "sessionstore-backups" / "recovery.json",
        profile_dir / "sessionstore.json",
        profile_dir / "sessionstore-backups" / "recovery.jsonlz4",
        profile_dir / "sessionstore.jsonlz4",
    ]
    raw_data: dict[str, Any] | None = None
    for p in candidates:
        if not p.is_file():
            continue
        try:
            b = p.read_bytes()
            if b.startswith(b"mozLz40\x00"):
                try:
                    import lz4.block  # type: ignore
                    raw_data = json.loads(lz4.block.decompress(b[8:]).decode("utf-8"))
                except Exception:
                    continue
            else:
                raw_data = json.loads(b.decode("utf-8"))
            break
        except Exception:
            continue
    if not raw_data:
        return []
    tabs: list[BrowserTab] = []
    for win in raw_data.get("windows", []):
        if win.get("isPrivate"):
            continue
        for tab in win.get("tabs", []):
            if tab.get("isPrivate"):
                continue
            entries = tab.get("entries") or []
            idx = max(0, min(int(tab.get("index", len(entries))) - 1, len(entries) - 1)) if entries else -1
            if idx < 0:
                continue
            e = entries[idx]
            url = str(e.get("url") or "")
            title = str(e.get("title") or url)
            if not url or url.startswith("about:") or is_private_or_excluded(title, "firefox", excluded_apps):
                continue
            tabs.append(BrowserTab(url=url, title=title, browser="firefox"))
    return tabs


def collect_chromium_tabs(profile_dir: Path, *, excluded_apps: list[str] | None = None) -> list[BrowserTab]:
    """Read Chromium/Chrome session tabs from session_tabs.json or Preferences/Bookmarks fallback (skipping incognito)."""
    tabs: list[BrowserTab] = []
    for name in ("session_tabs.json", "Current_Tabs.json"):
        p = profile_dir / name
        if p.is_file():
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                for item in data.get("tabs", []):
                    if item.get("incognito") or item.get("isPrivate"):
                        continue
                    url = str(item.get("url") or "")
                    title = str(item.get("title") or url)
                    if not url or url.startswith("chrome://") or is_private_or_excluded(title, "chromium", excluded_apps):
                        continue
                    tabs.append(BrowserTab(url=url, title=title, browser="chromium"))
            except Exception:
                pass
    return tabs


def collect_libreoffice_docs(lo_user_dir: Path, *, watch_dirs: list[Path] | None = None) -> list[DocumentEntry]:
    """Parse LibreOffice registrymodifications.xcu for recent docs/page hints and scan for .~lock.* crash files."""
    docs: dict[str, DocumentEntry] = {}
    xcu = lo_user_dir / "registrymodifications.xcu"
    if xcu.is_file():
        try:
            raw_xml = xcu.read_bytes()[: 4 * 1024 * 1024]
            if b"<!ENTITY" in raw_xml or b"<!DOCTYPE" in raw_xml:
                raise ValueError("Refused XML with DTD/ENTITY declaration")
            root = ET.fromstring(raw_xml)  # nosec B314: bounded <=4MB & DTD/ENTITY rejected above
            for item in root.iter():
                if item.tag.endswith("item"):
                    path_attr = item.attrib.get("{http://openoffice.org/2001/registry}path") or item.attrib.get("oor:path") or ""
                    if "PickList" in path_attr or "Views" in path_attr:
                        url = ""
                        page: int | None = None
                        for prop in item.iter():
                            pname = prop.attrib.get("{http://openoffice.org/2001/registry}name") or prop.attrib.get("oor:name") or ""
                            text = "".join(prop.itertext()).strip()
                            if pname in ("URL", "FileURL") and text.startswith("file://"):
                                url = urllib.parse.unquote(urllib.parse.urlparse(text).path)
                            elif pname in ("Page", "ViewTop", "LastPage") and text.isdigit():
                                page = int(text)
                        if url:
                            prev = docs.get(url)
                            docs[url] = DocumentEntry(path=url, app="libreoffice", page=page if page is not None else (prev.page if prev else None))
        except Exception:
            pass

    # Scan for LibreOffice crash lockfiles (.~lock.<filename>#) or swap recovery files
    scan_roots = list(watch_dirs or [])
    for d in scan_roots:
        if not d.is_dir():
            continue
        for f in d.iterdir():
            if f.name.startswith(".~lock.") and f.name.endswith("#"):
                orig_name = f.name[len(".~lock."):-1]
                orig_path = str(d / orig_name)
                entry = docs.get(orig_path) or DocumentEntry(path=orig_path, app="libreoffice")
                entry.unsaved_recovery_hint = f"Unsaved lockfile detected ({f.name}); LibreOffice AutoRecovery can restore edits."
                docs[orig_path] = entry
    return list(docs.values())


def collect_terminal_cwds(proc_root: Path = Path("/proc"), *, uid: int | None = None) -> list[TerminalEntry]:
    """Read working directories of running user terminals/shells from /proc/<pid>/cwd."""
    my_uid = os.getuid() if uid is None else uid
    seen_cwds: set[str] = set()
    out: list[TerminalEntry] = []
    shell_names = {"bash", "zsh", "fish", "xfce4-terminal", "gnome-terminal", "xterm", "lxterminal"}
    if not proc_root.is_dir():
        return out
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            if entry.stat().st_uid != my_uid:
                continue
            comm = (entry / "comm").read_text(encoding="utf-8", errors="ignore").strip()
            if comm not in shell_names:
                continue
            cwd = os.readlink(entry / "cwd")
            if cwd and cwd not in seen_cwds and Path(cwd).is_dir():
                seen_cwds.add(cwd)
                out.append(TerminalEntry(cwd=cwd, shell=comm, title=f"Terminal — {Path(cwd).name or cwd}", pid=int(entry.name)))
        except OSError:
            continue
    return out[:12]


def collect_wine_sessions(proc_root: Path = Path("/proc"), *, uid: int | None = None) -> list[WineSessionEntry]:
    """Detect running Wine/game sessions and their WINEPREFIX from /proc."""
    my_uid = os.getuid() if uid is None else uid
    out: list[WineSessionEntry] = []
    seen: set[tuple[str, str]] = set()
    if not proc_root.is_dir():
        return out
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            if entry.stat().st_uid != my_uid:
                continue
            cmdline = (entry / "cmdline").read_bytes().decode("utf-8", errors="ignore").split("\x00")
            exe = next((a for a in cmdline if a.lower().endswith(".exe")), "")
            if not exe or exe.lower().endswith(("services.exe", "winedevice.exe", "plugplay.exe", "svchost.exe", "rpcss.exe", "explorer.exe", "conhost.exe", "start.exe", "wineboot.exe", "winemenubuilder.exe")):
                continue
            env_raw = (entry / "environ").read_bytes().decode("utf-8", errors="ignore").split("\x00")
            prefix = ""
            for kv in env_raw:
                if kv.startswith("WINEPREFIX="):
                    prefix = kv.split("=", 1)[1]
                    break
            key = (prefix, exe)
            if key not in seen:
                seen.add(key)
                out.append(WineSessionEntry(prefix=prefix, exe=exe, title=Path(exe.replace("\\", "/")).name))
        except OSError:
            continue
    return out
