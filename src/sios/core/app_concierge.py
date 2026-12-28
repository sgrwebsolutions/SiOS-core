"""One-Ask 'Run Anything' App & Game Concierge (ADR 0122).

Unifies installed-app discovery, Linux/Windows/macOS/game compatibility planning,
hardware-aware launch readiness, and local pinned favorites into one zero-jargon
offline concierge.

Safety & Design Invariants:
- Zero sudo, zero shell=True, zero eval/exec, 100% offline.
- Strictly preview-first: never installs packages or launches binaries silently.
- Install-on-demand policy: game stores (Steam, Lutris, Wine) are never pre-installed.
- Local favorites stored in SIOS_HOME/app_concierge.json with 0o600 atomic writes.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any

from sios.core.compat_runner import detect_local_runtimes, resolve_compat
from sios.core.hardware_tuner import detect_hardware_tier
from sios.paths import sios_home as default_sios_home

APP_CONCIERGE_FILENAME = "app_concierge.json"
MAX_PINNED_APPS = 50
MAX_DISCOVERED_APPS = 120
_ALLOWED_CATEGORIES = frozenset({"app", "game", "tool", "web"})

_RUNTIME_PROBES: tuple[str, ...] = (
    "flatpak",
    "wine",
    "steam",
    "lutris",
    "firefox",
    "google-chrome",
    "chromium",
    "vlc",
    "libreoffice",
    "python3",
    "git",
    "blender",
    "gimp",
    "obs",
    "code",
)

_QUERY_PREFIX_RE = re.compile(
    r"^(?:please\s+|hey\s+sios\s+|can\s+you\s+|could\s+you\s+|"
    r"see\s+if\s+i\s+can\s+|check\s+if\s+i\s+can\s+|can\s+i\s+|"
    r"i\s+want\s+to\s+|i\s+wanna\s+|help\s+me\s+)?"
    r"(?:plan\s+app\s+|app\s+concierge\s+|check\s+app\s+|"
    r"play\s+|open\s+|launch\s+|start\s+|install\s+|run\s+)?",
    re.IGNORECASE,
)

_KNOWN_LINUX_APPS: dict[str, dict[str, Any]] = {
    "vlc": {
        "display_name": "VLC Media Player",
        "category": "app",
        "flatpak_id": "org.videolan.VLC",
        "apt_pkg": "vlc",
        "binaries": ("vlc",),
        "description": "Plays almost any video or audio file offline.",
        "heavy": False,
    },
    "firefox": {
        "display_name": "Mozilla Firefox",
        "category": "app",
        "flatpak_id": "org.mozilla.firefox",
        "apt_pkg": "firefox",
        "binaries": ("firefox", "firefox-esr"),
        "description": "Privacy-focused web browser.",
        "heavy": False,
    },
    "blender": {
        "display_name": "Blender",
        "category": "app",
        "flatpak_id": "org.blender.Blender",
        "apt_pkg": "blender",
        "binaries": ("blender",),
        "description": "Free 3D creation, modeling, and video editing suite.",
        "heavy": True,
    },
    "gimp": {
        "display_name": "GIMP",
        "category": "app",
        "flatpak_id": "org.gimp.GIMP",
        "apt_pkg": "gimp",
        "binaries": ("gimp",),
        "description": "Full-featured offline photo and image editor.",
        "heavy": False,
    },
    "libreoffice": {
        "display_name": "LibreOffice",
        "category": "app",
        "flatpak_id": "org.libreoffice.LibreOffice",
        "apt_pkg": "libreoffice",
        "binaries": ("libreoffice", "soffice"),
        "description": "Offline documents, spreadsheets, and presentations.",
        "heavy": False,
    },
    "obs": {
        "display_name": "OBS Studio",
        "category": "app",
        "flatpak_id": "com.obsproject.Studio",
        "apt_pkg": "obs-studio",
        "binaries": ("obs",),
        "description": "Screen recording and live streaming studio.",
        "heavy": True,
    },
    "audacity": {
        "display_name": "Audacity",
        "category": "app",
        "flatpak_id": "org.audacityteam.Audacity",
        "apt_pkg": "audacity",
        "binaries": ("audacity",),
        "description": "Offline audio recorder and editor.",
        "heavy": False,
    },
    "krita": {
        "display_name": "Krita",
        "category": "app",
        "flatpak_id": "org.kde.krita",
        "apt_pkg": "krita",
        "binaries": ("krita",),
        "description": "Digital painting and illustration studio.",
        "heavy": False,
    },
    "vscode": {
        "display_name": "Visual Studio Code",
        "category": "tool",
        "flatpak_id": "com.visualstudio.code",
        "apt_pkg": "code",
        "binaries": ("code",),
        "description": "Code and text editor.",
        "heavy": False,
    },
    "steam": {
        "display_name": "Steam",
        "category": "game",
        "flatpak_id": "com.valvesoftware.Steam",
        "apt_pkg": "steam",
        "binaries": ("steam",),
        "description": "PC gaming library and Proton runtime (installed only on demand).",
        "heavy": True,
    },
    "spotify": {
        "display_name": "Spotify",
        "category": "app",
        "flatpak_id": "com.spotify.Client",
        "apt_pkg": "",
        "binaries": ("spotify",),
        "description": "Music and podcast streaming app.",
        "heavy": False,
    },
    "discord": {
        "display_name": "Discord",
        "category": "app",
        "flatpak_id": "com.discordapp.Discord",
        "apt_pkg": "",
        "binaries": ("discord",),
        "description": "Voice, video, and text chat app.",
        "heavy": False,
    },
    "chromium": {
        "display_name": "Chromium",
        "category": "app",
        "flatpak_id": "org.chromium.Chromium",
        "apt_pkg": "chromium",
        "binaries": ("chromium", "chromium-browser"),
        "description": "Open-source web browser.",
        "heavy": False,
    },
    "inkscape": {
        "display_name": "Inkscape",
        "category": "app",
        "flatpak_id": "org.inkscape.Inkscape",
        "apt_pkg": "inkscape",
        "binaries": ("inkscape",),
        "description": "Vector graphics and SVG editor.",
        "heavy": False,
    },
    "kdenlive": {
        "display_name": "Kdenlive",
        "category": "app",
        "flatpak_id": "org.kde.kdenlive",
        "apt_pkg": "kdenlive",
        "binaries": ("kdenlive",),
        "description": "Offline multi-track video editor.",
        "heavy": True,
    },
}

_KNOWN_GAMES: dict[str, dict[str, Any]] = {
    "cyberpunk": {
        "display_name": "Cyberpunk 2077",
        "heavy": True,
        "native_linux": False,
        "store_hint": "Steam (Proton) or Lutris (GOG/Epic)",
    },
    "cyberpunk 2077": {
        "display_name": "Cyberpunk 2077",
        "heavy": True,
        "native_linux": False,
        "store_hint": "Steam (Proton) or Lutris (GOG/Epic)",
    },
    "elden ring": {
        "display_name": "Elden Ring",
        "heavy": True,
        "native_linux": False,
        "store_hint": "Steam with Proton enabled",
    },
    "witcher": {
        "display_name": "The Witcher 3",
        "heavy": True,
        "native_linux": False,
        "store_hint": "Steam (Proton) or Lutris (GOG)",
    },
    "witcher 3": {
        "display_name": "The Witcher 3",
        "heavy": True,
        "native_linux": False,
        "store_hint": "Steam (Proton) or Lutris (GOG)",
    },
    "minecraft": {
        "display_name": "Minecraft",
        "heavy": False,
        "native_linux": True,
        "store_hint": "Official Linux launcher or Prism Launcher (Flatpak)",
    },
    "stardew valley": {
        "display_name": "Stardew Valley",
        "heavy": False,
        "native_linux": True,
        "store_hint": "Native Linux build via Steam or GOG",
    },
    "hollow knight": {
        "display_name": "Hollow Knight",
        "heavy": False,
        "native_linux": True,
        "store_hint": "Native Linux build via Steam or GOG",
    },
    "hades": {
        "display_name": "Hades",
        "heavy": False,
        "native_linux": False,
        "store_hint": "Steam with Proton enabled",
    },
}

_KNOWN_WINDOWS_APPS: dict[str, dict[str, Any]] = {
    "photoshop": {
        "display_name": "Adobe Photoshop",
        "alternatives": ["Photopea (instant web editor)", "GIMP (offline Linux app)", "Krita (offline painting & retouching)"],
        "note": "Adobe Photoshop does not ship a native Linux build. Most people switch cleanly to Photopea in the browser or GIMP/Krita offline.",
    },
    "adobe photoshop": {
        "display_name": "Adobe Photoshop",
        "alternatives": ["Photopea (instant web editor)", "GIMP (offline Linux app)", "Krita (offline painting & retouching)"],
        "note": "Adobe Photoshop does not ship a native Linux build. Most people switch cleanly to Photopea in the browser or GIMP/Krita offline.",
    },
    "microsoft office": {
        "display_name": "Microsoft Office",
        "alternatives": ["LibreOffice (offline .docx/.xlsx/.pptx)", "OnlyOffice Desktop (high Office compatibility)", "Office on the web"],
        "note": "LibreOffice and OnlyOffice open Word, Excel, and PowerPoint files natively offline.",
    },
    "excel": {
        "display_name": "Microsoft Excel",
        "alternatives": ["LibreOffice Calc (offline .xlsx)", "OnlyOffice Spreadsheets", "Excel for the web"],
        "note": "LibreOffice Calc opens and saves .xlsx spreadsheets natively offline.",
    },
    "word": {
        "display_name": "Microsoft Word",
        "alternatives": ["LibreOffice Writer (offline .docx)", "OnlyOffice Document Editor", "Word for the web"],
        "note": "LibreOffice Writer opens and saves .docx documents natively offline.",
    },
}


def _concierge_store_path(sios_home: Path | str | None = None) -> Path:
    base = Path(sios_home) if sios_home is not None else default_sios_home()
    return base / APP_CONCIERGE_FILENAME


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".app_concierge_", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(raw)
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
        os.chmod(path, 0o600)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def _load_concierge_store(sios_home: Path | str | None = None) -> dict[str, Any]:
    path = _concierge_store_path(sios_home)
    if not path.exists():
        return {"pinned": []}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("pinned"), list):
            return {"pinned": list(data["pinned"])}
    except (OSError, json.JSONDecodeError):
        pass
    return {"pinned": []}


def _parse_desktop_file(path: Path) -> dict[str, Any] | None:
    """Safely parse a single .desktop file's [Desktop Entry] section without executing anything."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    in_entry = False
    fields: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            if line == "[Desktop Entry]":
                in_entry = True
                continue
            if in_entry:
                break
            continue
        if not in_entry or "=" not in line:
            continue
        key, _, val = line.partition("=")
        k = key.strip()
        if k not in fields:
            fields[k] = val.strip()

    if fields.get("NoDisplay", "").lower() == "true" or fields.get("Hidden", "").lower() == "true":
        return None
    entry_type = fields.get("Type", "Application")
    if entry_type and entry_type != "Application":
        return None
    name = fields.get("Name", "").strip()
    if not name:
        return None

    exec_raw = fields.get("Exec", "").strip()
    exec_clean = re.sub(r"\s+%[fFuUdDnNickvm]", "", exec_raw).strip()
    first_tok = exec_clean.split()[0].strip('"\' ') if exec_clean else ""
    binary = Path(first_tok).name if first_tok else ""
    cats = [c.strip() for c in fields.get("Categories", "").split(";") if c.strip()]
    return {
        "name": name,
        "exec": exec_clean,
        "binary": binary,
        "comment": fields.get("Comment", "").strip(),
        "categories": cats[:6],
        "desktop_file": str(path),
    }


def _detect_concierge_runtimes(override: dict[str, bool] | None = None) -> dict[str, bool]:
    base = detect_local_runtimes(override=override)
    out = dict(base)
    for name in _RUNTIME_PROBES:
        if override is not None and name in override:
            out[name] = bool(override[name])
        elif name not in out:
            out[name] = shutil.which(name) is not None
    return out


def discover_installed_apps(
    app_dirs: list[Path | str] | tuple[Path | str, ...] | None = None,
    *,
    max_apps: int = MAX_DISCOVERED_APPS,
    runtimes_override: dict[str, bool] | None = None,
) -> dict[str, Any]:
    """Scan local .desktop entries and available runtimes without modifying anything."""
    dirs: list[Path]
    if app_dirs is not None:
        dirs = [Path(d) for d in app_dirs]
    else:
        dirs = [
            Path("/usr/share/applications"),
            Path.home() / ".local" / "share" / "applications",
        ]

    seen: dict[str, dict[str, Any]] = {}
    scanned_dirs: list[str] = []
    for folder in dirs:
        if not folder.exists() or not folder.is_dir():
            continue
        scanned_dirs.append(str(folder))
        try:
            candidates = sorted(folder.glob("*.desktop"))
        except OSError:
            continue
        for entry_path in candidates:
            parsed = _parse_desktop_file(entry_path)
            if parsed is None:
                continue
            key = parsed["name"].strip().lower()
            if key not in seen:
                seen[key] = parsed

    ordered = sorted(seen.values(), key=lambda item: item["name"].lower())
    cap = max(1, min(int(max_apps or MAX_DISCOVERED_APPS), 500))
    apps = ordered[:cap]
    runtimes = _detect_concierge_runtimes(override=runtimes_override)
    available_runtimes = sorted(k for k, v in runtimes.items() if v)

    summary = (
        f"Found {len(ordered)} installed desktop app(s) and {len(available_runtimes)} ready runtime(s)."
        if ordered
        else f"No .desktop apps found in scanned folders; {len(available_runtimes)} local runtime(s) are ready."
    )
    return {
        "ok": True,
        "apps": apps,
        "app_count": len(apps),
        "total_found": len(ordered),
        "scanned_dirs": scanned_dirs,
        "runtimes": runtimes,
        "available_runtimes": available_runtimes,
        "summary": summary,
    }


def _clean_query_target(query: str) -> str:
    raw = str(query or "").strip()
    cleaned = _QUERY_PREFIX_RE.sub("", raw).strip()
    cleaned = re.sub(r"\s+(?:on\s+this\s+pc|on\s+my\s+pc|please|now)\s*[?!.]*$", "", cleaned, flags=re.IGNORECASE)
    cleaned = cleaned.strip(" \"'?!.")
    return cleaned or raw.strip(" \"'?!.")


def _recommend_profile_for_app(hw: dict[str, Any], *, heavy: bool) -> tuple[str, str]:
    tier_key = str(hw.get("tier_key") or "mid")
    if tier_key == "weak":
        if heavy:
            return (
                "eco",
                "This PC is happiest in Eco mode — heavy apps or 3D games may need lower settings or a lighter alternative.",
            )
        return ("eco", "Eco mode keeps this PC cool and snappy while running everyday apps.")
    if tier_key == "mid":
        if heavy:
            return (
                "balanced",
                "Balanced mode gives steady performance; medium graphics settings are a comfortable starting point.",
            )
        return ("balanced", "Balanced mode runs everyday apps smoothly with good battery and quiet fans.")
    return ("full", "Full mode lets this PC run demanding apps and modern games comfortably.")


def _is_installer_launcher(app: dict[str, Any]) -> bool:
    name = str(app.get("name") or "").strip().lower()
    binary = str(app.get("binary") or "").strip().lower()
    desktop = str(app.get("desktop_file") or "").strip().lower()
    if name.startswith(("install ", "setup ", "uninstall ")) or name.endswith((" installer", " setup")):
        return True
    if binary.endswith("-installer") or "installer" in Path(desktop).name:
        return True
    return False


def _match_installed_app(
    target: str,
    installed: list[dict[str, Any]],
    *,
    allow_which: bool,
) -> dict[str, Any] | None:
    low = target.strip().lower()
    if not low:
        return None
    wants_installer = low.startswith(("install ", "setup ")) or low.endswith((" installer", " setup"))
    candidates = [a for a in installed if wants_installer or not _is_installer_launcher(a)]
    for app in candidates:
        app_name = str(app.get("name") or "").strip().lower()
        app_bin = str(app.get("binary") or "").strip().lower()
        if low == app_name or low == app_bin:
            return app
    for app in candidates:
        app_name = str(app.get("name") or "").strip().lower()
        if low in app_name.split() or (len(low) >= 4 and low in app_name):
            return app
    if allow_which and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,48}", low):
        found = shutil.which(low)
        if found:
            return {
                "name": target.strip(),
                "exec": found,
                "binary": low,
                "comment": "Installed local command",
                "categories": [],
                "desktop_file": "",
            }
    return None


def _plan_installed_ready(
    query: str,
    target: str,
    matched: dict[str, Any],
    hw: dict[str, Any],
    runtimes: dict[str, bool],
) -> dict[str, Any]:
    app_name = str(matched.get("name") or target)
    rec_profile, hw_note = _recommend_profile_for_app(hw, heavy=False)
    prompt = f"Everything is ready — open {app_name} now?"
    return {
        "ok": True,
        "query": query,
        "target": target,
        "status": "ready",
        "ready": True,
        "blocked": False,
        "kind": "installed_app",
        "prompt": prompt,
        "summary": prompt,
        "app": matched,
        "hardware_tier": hw["tier"],
        "recommended_profile": rec_profile,
        "hardware_note": hw_note,
        "runtimes": runtimes,
        "missing_runtimes": [],
        "steps": [
            f"{app_name} is already installed on this PC.",
            f"Launch {app_name} directly from Local Apps or your launcher.",
        ],
        "alternatives": [],
        "requires_confirmation": False,
        "mutated": False,
    }


def _plan_macos_image(
    query: str,
    target: str,
    hw: dict[str, Any],
    runtimes: dict[str, bool],
    compat_alternatives: list[str],
) -> dict[str, Any]:
    rec_profile, hw_note = _recommend_profile_for_app(hw, heavy=False)
    alts = compat_alternatives or [
        "Check if the developer offers an official Linux build, Flatpak, or AppImage.",
        "Use the official web version in your browser if available.",
        "If a Windows .exe version exists, SiOS can plan a compatibility launch via Wine/Proton.",
    ]
    summary = (
        f"{target} is a macOS installer, which doesn't run natively on Linux — "
        "no worries, here are clean Linux, web, or Windows-compat alternatives."
    )
    return {
        "ok": True,
        "query": query,
        "target": target,
        "status": "alternative_suggested",
        "ready": False,
        "blocked": False,
        "kind": "macos_image",
        "prompt": summary,
        "summary": summary,
        "hardware_tier": hw["tier"],
        "recommended_profile": rec_profile,
        "hardware_note": hw_note,
        "runtimes": runtimes,
        "missing_runtimes": [],
        "steps": [
            f"Look up the Linux/Flatpak or web version of {Path(target).stem}.",
            "If you only need documents inside the archive, extract them safely into a user folder.",
        ],
        "alternatives": alts,
        "requires_confirmation": True,
        "mutated": False,
    }


def _plan_game_or_windows(
    query: str,
    target: str,
    *,
    kind: str,
    display_name: str,
    heavy: bool,
    hw: dict[str, Any],
    runtimes: dict[str, bool],
    compat: Any,
    extra_note: str = "",
    extra_alts: list[str] | None = None,
) -> dict[str, Any]:
    rec_profile, hw_note = _recommend_profile_for_app(hw, heavy=heavy)
    missing = list(getattr(compat, "missing_runtimes", []) or [])
    steps = list(getattr(compat, "dry_run_steps", []) or [])
    if not steps:
        if kind == "game":
            steps = [
                f"Install the needed game store on demand (Steam/Lutris — never pre-installed) after your confirmation.",
                f"Enable Proton/Wine compatibility and launch {display_name} in {rec_profile.title()} mode.",
            ]
        else:
            steps = [
                "Inspect the Windows installer safely (preview only — nothing is executed automatically).",
                "Install Wine on demand if needed, then run in an isolated compatibility prefix after your confirmation.",
            ]
    if not any("on demand" in s.lower() or "pre-installed" in s.lower() for s in steps) and kind == "game":
        steps.append("Note: SiOS keeps your PC lean — game stores are install-on-demand and never pre-installed.")

    alts = list(extra_alts or getattr(compat, "alternatives", []) or [])
    summary = (
        f"Ready to plan {display_name}: recommended {rec_profile.title()} mode on this {hw['tier']} PC. "
        + (extra_note or getattr(compat, "plain_summary", ""))
    ).strip()
    return {
        "ok": True,
        "query": query,
        "target": target,
        "display_name": display_name,
        "status": "preview_plan",
        "ready": False,
        "blocked": False,
        "kind": kind,
        "prompt": summary,
        "summary": summary,
        "hardware_tier": hw["tier"],
        "hardware_fit": getattr(compat, "hardware_fit", "ok"),
        "recommended_profile": rec_profile,
        "hardware_note": hw_note,
        "runtimes": runtimes,
        "missing_runtimes": missing,
        "steps": steps,
        "alternatives": alts,
        "requires_confirmation": True,
        "mutated": False,
    }


def _plan_linux_native(
    query: str,
    target: str,
    entry: dict[str, Any],
    hw: dict[str, Any],
    runtimes: dict[str, bool],
) -> dict[str, Any]:
    name = str(entry["display_name"])
    rec_profile, hw_note = _recommend_profile_for_app(hw, heavy=bool(entry.get("heavy")))
    has_flatpak = bool(runtimes.get("flatpak"))
    steps: list[str] = []
    if entry.get("flatpak_id"):
        if has_flatpak:
            steps.append(f"Install {name} on demand via Flatpak ({entry['flatpak_id']}) after your confirmation.")
        else:
            steps.append(f"Enable Flatpak support, then install {name} ({entry['flatpak_id']}) after your confirmation.")
    if entry.get("apt_pkg"):
        steps.append(f"Or install the native Linux package '{entry['apt_pkg']}' after your confirmation.")
    steps.append(f"Once installed, launch {name} directly from Local Apps.")
    summary = (
        f"{name} isn't installed yet, but it runs natively on Linux. "
        "Preview the on-demand install plan below — nothing is installed until you confirm."
    )
    return {
        "ok": True,
        "query": query,
        "target": target,
        "display_name": name,
        "status": "install_plan",
        "ready": False,
        "blocked": False,
        "kind": "linux_app",
        "prompt": summary,
        "summary": summary,
        "hardware_tier": hw["tier"],
        "recommended_profile": rec_profile,
        "hardware_note": hw_note,
        "runtimes": runtimes,
        "missing_runtimes": ([] if has_flatpak else ["flatpak"]),
        "install_plan": {
            "flatpak_id": entry.get("flatpak_id", ""),
            "apt_pkg": entry.get("apt_pkg", ""),
            "preview_only": True,
        },
        "steps": steps,
        "alternatives": [],
        "requires_confirmation": True,
        "mutated": False,
    }


def plan_app_request(
    query: str,
    *,
    app_dirs: list[Path | str] | tuple[Path | str, ...] | None = None,
    sios_home: Path | str | None = None,
    hardware: Any | None = None,
    runtimes_override: dict[str, bool] | None = None,
) -> dict[str, Any]:
    """Turn any natural-language app or game ask into a safe, plain-English readiness/install plan."""
    raw = str(query or "").strip()
    if not raw:
        return {
            "ok": False,
            "error": "empty_query",
            "status": "empty",
            "ready": False,
            "blocked": False,
            "prompt": "Tell me which app, game, or file you want to run (e.g. 'open Firefox', 'install VLC', or 'play Cyberpunk').",
            "summary": "No app or game specified.",
            "steps": [],
            "mutated": False,
        }

    target = _clean_query_target(raw)
    hw = detect_hardware_tier(hardware)
    discovery = discover_installed_apps(app_dirs=app_dirs, runtimes_override=runtimes_override)
    runtimes = discovery["runtimes"]

    compat = resolve_compat(
        target,
        base_dir=sios_home,
        hardware=hardware,
        runtimes_override=runtimes,
    )
    if compat.blocked:
        return {
            "ok": False,
            "error": "blocked_target",
            "query": raw,
            "target": target,
            "status": "blocked",
            "ready": False,
            "blocked": True,
            "prompt": compat.block_reason,
            "summary": compat.block_reason,
            "hardware_tier": hw["tier"],
            "recommended_profile": hw["recommended_profile"],
            "steps": [],
            "mutated": False,
        }

    low = target.lower()
    ext = Path(low).suffix

    # 1. Check already-installed desktop apps (and PATH binaries when using real system dirs).
    if ext not in (".exe", ".msi", ".dmg", ".pkg", ".appimage"):
        matched = _match_installed_app(target, discovery["apps"], allow_which=(app_dirs is None))
        if matched is not None:
            return _plan_installed_ready(raw, target, matched, hw, runtimes)

    # 2. macOS installers (.dmg / .pkg) -> friendly alternatives, never a dead-end error.
    if ext in (".dmg", ".pkg"):
        return _plan_macos_image(raw, target, hw, runtimes, list(compat.alternatives))

    # 3. AppImage -> preview-first portable run plan.
    if ext == ".appimage":
        rec_profile, hw_note = _recommend_profile_for_app(hw, heavy=False)
        summary = f"{target} is a portable Linux AppImage — preview permissions and launch safely from your user folder."
        return {
            "ok": True,
            "query": raw,
            "target": target,
            "status": "preview_plan",
            "ready": False,
            "blocked": False,
            "kind": "appimage",
            "prompt": summary,
            "summary": summary,
            "hardware_tier": hw["tier"],
            "recommended_profile": rec_profile,
            "hardware_note": hw_note,
            "runtimes": runtimes,
            "missing_runtimes": [],
            "steps": [
                f"Verify {target} came from the official developer.",
                "Mark it executable inside your user folder (no sudo needed) and launch after your confirmation.",
            ],
            "alternatives": [],
            "requires_confirmation": True,
            "mutated": False,
        }

    # 4. Windows installers (.exe / .msi) -> compatibility + hardware-aware plan.
    if ext in (".exe", ".msi"):
        return _plan_game_or_windows(
            raw,
            target,
            kind="windows_installer",
            display_name=target,
            heavy=False,
            hw=hw,
            runtimes=runtimes,
            compat=compat,
        )

    # 5. Known PC games (install-on-demand stores + hardware-aware tier).
    for g_key, g_info in _KNOWN_GAMES.items():
        if low == g_key or g_key in low:
            return _plan_game_or_windows(
                raw,
                target,
                kind="game",
                display_name=str(g_info["display_name"]),
                heavy=bool(g_info["heavy"]),
                hw=hw,
                runtimes=runtimes,
                compat=compat,
                extra_note=f"Recommended path: {g_info['store_hint']}.",
            )

    # 6. Known Windows-only desktop apps -> friendly alternatives + compat guidance.
    for w_key, w_info in _KNOWN_WINDOWS_APPS.items():
        if low == w_key or w_key in low:
            return _plan_game_or_windows(
                raw,
                target,
                kind="windows_app",
                display_name=str(w_info["display_name"]),
                heavy=True,
                hw=hw,
                runtimes=runtimes,
                compat=compat,
                extra_note=str(w_info["note"]),
                extra_alts=list(w_info["alternatives"]),
            )

    # 7. Known Linux native apps -> preview-first install-on-demand plan.
    for a_key, a_info in _KNOWN_LINUX_APPS.items():
        if low == a_key or low == str(a_info["display_name"]).lower():
            return _plan_linux_native(raw, target, a_info, hw, runtimes)

    # 8. Graceful guidance fallback for unknown apps.
    rec_profile, hw_note = _recommend_profile_for_app(hw, heavy=False)
    summary = (
        f"I didn't find '{target}' installed yet. You can check Flathub/Flatpak, an official Linux AppImage, "
        "or its web version — nothing is installed until you confirm."
    )
    return {
        "ok": True,
        "query": raw,
        "target": target,
        "status": "guidance",
        "ready": False,
        "blocked": False,
        "kind": "unknown",
        "prompt": summary,
        "summary": summary,
        "hardware_tier": hw["tier"],
        "recommended_profile": rec_profile,
        "hardware_note": hw_note,
        "runtimes": runtimes,
        "missing_runtimes": list(compat.missing_runtimes),
        "steps": [
            f"Search Flathub or your package catalog for '{target}'.",
            f"If the developer offers a Linux .AppImage, save it in your Downloads folder and ask SiOS to plan it.",
            f"If '{target}' is Windows-only, download its official installer and ask SiOS to plan a Wine/Proton launch.",
        ],
        "alternatives": list(compat.alternatives),
        "requires_confirmation": True,
        "mutated": False,
    }


def list_pinned_apps(sios_home: Path | str | None = None) -> dict[str, Any]:
    """List locally pinned favorite apps/games from SIOS_HOME/app_concierge.json."""
    store = _load_concierge_store(sios_home)
    pinned = list(store.get("pinned") or [])
    return {
        "ok": True,
        "pinned": pinned,
        "count": len(pinned),
        "max_pinned": MAX_PINNED_APPS,
        "summary": f"{len(pinned)} pinned favorite(s)." if pinned else "No pinned apps yet.",
    }


def pin_app(
    name: str,
    category: str = "app",
    *,
    sios_home: Path | str | None = None,
) -> dict[str, Any]:
    """Pin a favorite app or game locally (max 50, 0o600 atomic write)."""
    clean = str(name or "").strip()
    if not clean or len(clean) > 80:
        return {"ok": False, "error": "invalid_name", "message": "Provide an app name between 1 and 80 characters."}
    cat = str(category or "app").strip().lower()
    if cat not in _ALLOWED_CATEGORIES:
        cat = "app"

    store = _load_concierge_store(sios_home)
    pinned: list[dict[str, Any]] = list(store.get("pinned") or [])
    norm = clean.lower()
    for item in pinned:
        if str(item.get("name") or "").strip().lower() == norm:
            item["category"] = cat
            item["updated_at"] = round(time.time(), 2)
            _atomic_write_json(_concierge_store_path(sios_home), {"pinned": pinned})
            return {"ok": True, "pinned": pinned, "count": len(pinned), "item": item, "already_pinned": True}

    if len(pinned) >= MAX_PINNED_APPS:
        return {
            "ok": False,
            "error": "pin_limit_reached",
            "message": f"You can pin up to {MAX_PINNED_APPS} favorite apps. Unpin one first.",
        }

    entry = {
        "name": clean,
        "category": cat,
        "pinned_at": round(time.time(), 2),
    }
    pinned.append(entry)
    _atomic_write_json(_concierge_store_path(sios_home), {"pinned": pinned})
    return {"ok": True, "pinned": pinned, "count": len(pinned), "item": entry, "already_pinned": False}


def unpin_app(
    name: str,
    *,
    sios_home: Path | str | None = None,
) -> dict[str, Any]:
    """Remove a pinned app or game from local favorites."""
    clean = str(name or "").strip()
    if not clean:
        return {"ok": False, "error": "invalid_name", "message": "Provide an app name to unpin."}
    store = _load_concierge_store(sios_home)
    pinned: list[dict[str, Any]] = list(store.get("pinned") or [])
    norm = clean.lower()
    kept = [item for item in pinned if str(item.get("name") or "").strip().lower() != norm]
    removed = len(kept) != len(pinned)
    if removed:
        _atomic_write_json(_concierge_store_path(sios_home), {"pinned": kept})
    return {
        "ok": True,
        "removed": removed,
        "pinned": kept,
        "count": len(kept),
        "summary": f"Unpinned {clean}." if removed else f"{clean} was not pinned.",
    }
