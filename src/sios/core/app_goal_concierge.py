"""Goal-to-Ready App & Game Concierge ("Ask for an app, get an app", ADR 0145).

Provides a 100% local, zero-jargon, hardware-honest app and game planning engine:
- Recognizes both direct app/game names ("Cyberpunk 2077", "VLC", "Blender",
  "Photoshop", "Spotify", "OBS", "GIMP", "LibreOffice", "Steam", "VS Code",
  "Audacity", "Kdenlive", "Firefox", "Discord", "DaVinci Resolve") and plain-English
  task goals ("edit a video", "edit photos", "play Cyberpunk", "make music",
  "open a PDF", "write a document", "record my screen", "stream games",
  "code a website").
- Queries live hardware tier (Weak / Standard / Strong) and free disk space so weak
  hardware never suffers silently: heavy apps or low-disk targets are flagged as
  hardware_fit="heavy_for_this_pc" with a calm explanation and a lightweight option.
- Never pre-installs game stores (Steam, Lutris, Heroic): compatibility layers and
  stores are planned strictly on demand when the user asks for a Windows game/app.
- Persists strictly in SIOS_HOME/app_goals.json with 0o600 permissions, atomic
  tempfile + os.replace writes, bounded to max 25 goals and max 20 undo records.
- Enforces hard sios.security.guard.is_secret_path() blocking and secret-token
  scrubbing before storing anything.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sios.paths import sios_home as default_sios_home
from sios.security.guard import is_secret_path

STATE_FILENAME = "app_goals.json"
SCHEMA_VERSION = 1
MAX_GOALS = 25
MAX_UNDO_RECORDS = 20

_CATALOG_INSTALL_SPECS: dict[str, dict[str, Any]] = {
    "cyberpunk_2077": {
        "install_target": "cyberpunk 2077",
        "use_goal_engine": True,
    },
    "davinci_resolve": {
        "install_target": "davinci resolve",
        "vendor_manual_only": True,
        "vendor_note": (
            "DaVinci Resolve isn't in the Linux package repositories — it requires downloading "
            "the official Linux installer from Blackmagic Design. If you'd like a native Linux "
            "video editor installed automatically instead, just ask for Kdenlive."
        ),
    },
    "kdenlive": {"install_target": "kdenlive", "flatpak_id": "org.kde.kdenlive"},
    "photoshop": {
        "install_target": "photoshop",
        "web_fallback": ("Photopea", "https://www.photopea.com"),
    },
    "gimp": {"install_target": "gimp", "flatpak_id": "org.gimp.GIMP"},
    "blender": {"install_target": "blender", "flatpak_id": "org.blender.Blender"},
    "vlc": {"install_target": "vlc", "flatpak_id": "org.videolan.VLC"},
    "spotify": {
        "install_target": "spotify",
        "flatpak_id": "com.spotify.Client",
        "web_fallback": ("Spotify Web Player", "https://open.spotify.com"),
    },
    "obs": {"install_target": "obs", "flatpak_id": "com.obsproject.Studio"},
    "libreoffice": {"install_target": "libreoffice", "flatpak_id": "org.libreoffice.LibreOffice"},
    "steam": {"install_target": "steam", "flatpak_id": "com.valvesoftware.Steam"},
    "vscode": {"install_target": "vscode", "flatpak_id": "com.visualstudio.code"},
    "audacity": {"install_target": "audacity", "flatpak_id": "org.audacityteam.Audacity"},
    "firefox": {"install_target": "firefox", "flatpak_id": "org.mozilla.firefox"},
    "discord": {
        "install_target": "discord",
        "flatpak_id": "com.discordapp.Discord",
        "web_fallback": ("Discord Web", "https://discord.com/app"),
    },
    "pdf_viewer": {"install_target": "evince", "flatpak_id": "org.gnome.Evince"},
}


_TIER_RANK: dict[str, int] = {
    "Weak": 1,
    "Standard": 2,
    "Strong": 3,
}

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"ghp_[A-Za-z0-9]{10,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{10,}"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{12,}"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"(?i)bearer\s+[A-Za-z0-9._\-]{12,}"),
    re.compile(r"(?i)(?:api[_-]?key|token|password|secret)\s*[:=]\s*\S+"),
)

_SECRET_HINT_RE = re.compile(
    r"(?i)(?:^|[/\\\s])(?:\.env(?:\.[a-z0-9_-]+)?|id_rsa|id_ed25519|id_ecdsa|\.ssh|\.gnupg|\.aws|credentials(?:\.json)?|shadow|wallet\.dat|secrets?\.(?:ya?ml|json|txt))(?:$|[/\\\s])"
)

_CATALOG: tuple[dict[str, Any], ...] = (
    {
        "key": "cyberpunk_2077",
        "app_name": "Cyberpunk 2077",
        "category": "game",
        "aliases": ("cyberpunk 2077", "cyberpunk", "play cyberpunk"),
        "binaries": (),
        "estimated_size_gb": 70.0,
        "min_tier": "Strong",
        "route_kind": "compatibility",
        "requires_game_store": True,
        "native_package": "Steam + Proton (installed on demand only)",
        "lightweight_alternative": {
            "name": "Lightweight Native Linux Games (e.g. SuperTuxKart or 2D Indie Titles)",
            "why": "Runs smoothly on Weak or Standard PCs without a 70 GB download or heavy GPU load.",
            "estimated_size_gb": 0.6,
        },
        "manual_option": "Install Steam on demand from your software manager, enable Steam Play (Proton), and manage storage manually.",
    },
    {
        "key": "davinci_resolve",
        "app_name": "DaVinci Resolve",
        "category": "video",
        "aliases": ("davinci resolve", "davinci", "resolve"),
        "binaries": ("resolve",),
        "estimated_size_gb": 8.0,
        "min_tier": "Strong",
        "route_kind": "native",
        "requires_game_store": False,
        "native_package": "DaVinci Resolve Linux package (official installer)",
        "lightweight_alternative": {
            "name": "Kdenlive or Shotcut",
            "why": "Clean native Linux video editors that use far less RAM and GPU power.",
            "estimated_size_gb": 0.8,
        },
        "manual_option": "Download the Linux package directly from the vendor site or pick Kdenlive from Flatpak.",
    },
    {
        "key": "kdenlive",
        "app_name": "Kdenlive",
        "category": "video",
        "aliases": ("kdenlive", "edit a video", "edit video", "video editor", "cut a video", "make a video"),
        "binaries": ("kdenlive",),
        "estimated_size_gb": 0.8,
        "min_tier": "Standard",
        "route_kind": "native",
        "requires_game_store": False,
        "native_package": "org.kde.kdenlive (Flatpak) or kdenlive",
        "lightweight_alternative": {
            "name": "Shotcut or LosslessCut",
            "why": "Fast timeline trimming and simple edits that stay responsive even on older laptops.",
            "estimated_size_gb": 0.3,
        },
        "manual_option": "Install Kdenlive or Shotcut manually via Flatpak or your system package manager.",
    },
    {
        "key": "photoshop",
        "app_name": "Adobe Photoshop",
        "category": "photo",
        "aliases": ("adobe photoshop", "photoshop"),
        "binaries": (),
        "estimated_size_gb": 6.0,
        "min_tier": "Standard",
        "route_kind": "compatibility",
        "requires_game_store": False,
        "native_package": "GIMP (native Linux) or on-demand Wine compatibility layer",
        "lightweight_alternative": {
            "name": "GIMP or Pinta",
            "why": "Native Linux photo editors with no Windows compatibility overhead and instant startup.",
            "estimated_size_gb": 0.4,
        },
        "manual_option": "Use GIMP natively on Linux or open your PSD files in a local image editor without installing Windows layers.",
    },
    {
        "key": "gimp",
        "app_name": "GIMP",
        "category": "photo",
        "aliases": ("gimp", "edit photos", "edit a photo", "photo editor", "retouch photo", "edit images"),
        "binaries": ("gimp",),
        "estimated_size_gb": 0.4,
        "min_tier": "Weak",
        "route_kind": "native",
        "requires_game_store": False,
        "native_package": "org.gimp.GIMP (Flatpak) or gimp",
        "lightweight_alternative": {
            "name": "Pinta",
            "why": "Even lighter paint and quick-crop tool for older PCs.",
            "estimated_size_gb": 0.1,
        },
        "manual_option": "Install GIMP directly from Flatpak or your package manager whenever you like.",
    },
    {
        "key": "blender",
        "app_name": "Blender",
        "category": "creative_3d",
        "aliases": ("blender", "3d modeling", "3d animation", "render 3d"),
        "binaries": ("blender",),
        "estimated_size_gb": 1.5,
        "min_tier": "Standard",
        "route_kind": "native",
        "requires_game_store": False,
        "native_package": "org.blender.Blender (Flatpak) or blender",
        "lightweight_alternative": {
            "name": "Inkscape (2D vector) or low-poly Blender Eevee preset",
            "why": "Avoids heavy ray-tracing renders on Weak PCs while keeping your system cool.",
            "estimated_size_gb": 0.3,
        },
        "manual_option": "Download the portable Linux tarball from blender.org or install via Flatpak.",
    },
    {
        "key": "vlc",
        "app_name": "VLC Media Player",
        "category": "media",
        "aliases": ("vlc", "vlc media player", "play a video", "watch a movie", "media player"),
        "binaries": ("vlc",),
        "estimated_size_gb": 0.25,
        "min_tier": "Weak",
        "route_kind": "native",
        "requires_game_store": False,
        "native_package": "org.videolan.VLC (Flatpak) or vlc",
        "lightweight_alternative": {
            "name": "mpv",
            "why": "Ultra-lightweight native player that runs smoothly on minimal RAM.",
            "estimated_size_gb": 0.08,
        },
        "manual_option": "Install VLC or mpv from your package manager or open media files with your built-in player.",
    },
    {
        "key": "spotify",
        "app_name": "Spotify",
        "category": "audio",
        "aliases": ("spotify", "listen to music", "play music", "music player", "music streaming"),
        "binaries": ("spotify",),
        "estimated_size_gb": 0.4,
        "min_tier": "Weak",
        "route_kind": "native",
        "requires_game_store": False,
        "native_package": "com.spotify.Client (Flatpak)",
        "lightweight_alternative": {
            "name": "Spotify Web Player in Firefox",
            "why": "Saves disk space and avoids running an extra background desktop app.",
            "estimated_size_gb": 0.05,
        },
        "manual_option": "Install the Spotify Flatpak manually or open open.spotify.com in your browser.",
    },
    {
        "key": "obs",
        "app_name": "OBS Studio",
        "category": "streaming",
        "aliases": ("obs", "obs studio", "record my screen", "screen recorder", "stream games", "live stream"),
        "binaries": ("obs",),
        "estimated_size_gb": 0.6,
        "min_tier": "Standard",
        "route_kind": "native",
        "requires_game_store": False,
        "native_package": "com.obsproject.Studio (Flatpak) or obs-studio",
        "lightweight_alternative": {
            "name": "SimpleScreenRecorder or built-in screenshot/recording tool",
            "why": "Records smoothly with low CPU overhead on Weak PCs.",
            "estimated_size_gb": 0.1,
        },
        "manual_option": "Install OBS Studio from Flatpak or use a lightweight desktop screen recorder.",
    },
    {
        "key": "libreoffice",
        "app_name": "LibreOffice",
        "category": "office",
        "aliases": ("libreoffice", "write a document", "word processor", "spreadsheet", "edit docx", "office suite"),
        "binaries": ("libreoffice", "soffice"),
        "estimated_size_gb": 1.2,
        "min_tier": "Weak",
        "route_kind": "native",
        "requires_game_store": False,
        "native_package": "org.libreoffice.LibreOffice (Flatpak) or libreoffice",
        "lightweight_alternative": {
            "name": "AbiWord or Mousepad",
            "why": "Instant-open writing tools when disk space or RAM is tight.",
            "estimated_size_gb": 0.12,
        },
        "manual_option": "Install LibreOffice via Flatpak or open plain-text/Markdown documents in your built-in editor.",
    },
    {
        "key": "steam",
        "app_name": "Steam",
        "category": "store",
        "aliases": ("steam", "steam store", "install steam"),
        "binaries": ("steam",),
        "estimated_size_gb": 1.0,
        "min_tier": "Weak",
        "route_kind": "compatibility",
        "requires_game_store": True,
        "native_package": "com.valvesoftware.Steam (Flatpak) or steam-installer (on demand only)",
        "lightweight_alternative": {
            "name": "Lightweight Native Linux Games (no store required)",
            "why": "SiOS never pre-installs game stores; native open-source games need no launcher.",
            "estimated_size_gb": 0.3,
        },
        "manual_option": "Install Steam manually only when you want it — SiOS keeps game stores off by default.",
    },
    {
        "key": "vscode",
        "app_name": "Visual Studio Code",
        "category": "dev",
        "aliases": ("vs code", "vscode", "visual studio code", "code a website", "write code", "programming"),
        "binaries": ("code", "codium"),
        "estimated_size_gb": 0.5,
        "min_tier": "Weak",
        "route_kind": "native",
        "requires_game_store": False,
        "native_package": "com.visualstudio.code (Flatpak) or VSCodium",
        "lightweight_alternative": {
            "name": "Geany or Mousepad",
            "why": "Fast native code editors that use a fraction of the RAM.",
            "estimated_size_gb": 0.08,
        },
        "manual_option": "Install VS Code or VSCodium from Flatpak or edit files directly in your lightweight editor.",
    },
    {
        "key": "audacity",
        "app_name": "Audacity",
        "category": "audio",
        "aliases": ("audacity", "make music", "edit audio", "record audio", "podcast"),
        "binaries": ("audacity",),
        "estimated_size_gb": 0.15,
        "min_tier": "Weak",
        "route_kind": "native",
        "requires_game_store": False,
        "native_package": "org.audacityteam.Audacity (Flatpak) or audacity",
        "lightweight_alternative": {
            "name": "ocenaudio or lightweight WAV recorder",
            "why": "Simple single-track recording and trimming with minimal memory use.",
            "estimated_size_gb": 0.08,
        },
        "manual_option": "Install Audacity manually via Flatpak or your package manager.",
    },
    {
        "key": "firefox",
        "app_name": "Firefox",
        "category": "browser",
        "aliases": ("firefox", "web browser", "browser", "browse the web"),
        "binaries": ("firefox", "firefox-esr"),
        "estimated_size_gb": 0.35,
        "min_tier": "Weak",
        "route_kind": "native",
        "requires_game_store": False,
        "native_package": "org.mozilla.firefox (Flatpak) or firefox",
        "lightweight_alternative": {
            "name": "Firefox with Tab Suspender or Epiphany",
            "why": "Keeps memory low when juggling tabs on older hardware.",
            "estimated_size_gb": 0.2,
        },
        "manual_option": "Open your installed web browser or install Firefox from your software manager.",
    },
    {
        "key": "discord",
        "app_name": "Discord",
        "category": "chat",
        "aliases": ("discord", "voice chat", "gaming chat"),
        "binaries": ("discord",),
        "estimated_size_gb": 0.35,
        "min_tier": "Weak",
        "route_kind": "native",
        "requires_game_store": False,
        "native_package": "com.discordapp.Discord (Flatpak)",
        "lightweight_alternative": {
            "name": "Discord in your Web Browser",
            "why": "Zero extra install size and lower background RAM usage.",
            "estimated_size_gb": 0.05,
        },
        "manual_option": "Install Discord from Flatpak or open discord.com/app in your browser.",
    },
    {
        "key": "pdf_viewer",
        "app_name": "Document Viewer (PDF)",
        "category": "pdf",
        "aliases": ("open a pdf", "read a pdf", "pdf viewer", "view pdf", "pdf reader", "evince", "document viewer", "document viewer (pdf)"),
        "binaries": ("evince", "okular", "atril", "xreader", "mupdf", "zathura", "firefox", "firefox-esr"),
        "estimated_size_gb": 0.1,
        "min_tier": "Weak",
        "route_kind": "native",
        "requires_game_store": False,
        "native_package": "org.gnome.Evince (Flatpak) or evince",
        "lightweight_alternative": {
            "name": "MuPDF or Firefox built-in PDF viewer",
            "why": "Opens PDFs instantly with almost zero memory overhead.",
            "estimated_size_gb": 0.03,
        },
        "manual_option": "Right-click any PDF and choose Document Viewer or Firefox.",
    },
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _resolve_home(sios_home: Path | str | None = None) -> Path:
    return Path(sios_home).resolve() if sios_home is not None else default_sios_home().resolve()


def _state_path(sios_home: Path | str | None = None) -> Path:
    return _resolve_home(sios_home) / STATE_FILENAME


def _scrub_secrets(text: str) -> str:
    out = str(text or "")
    for pat in _SECRET_PATTERNS:
        out = pat.sub("[REDACTED]", out)
    return out


def _contains_secret_path(raw_text: str) -> bool:
    clean = str(raw_text or "").strip()
    if not clean:
        return False
    if _SECRET_HINT_RE.search(clean):
        return True
    try:
        blocked, _reason = is_secret_path(clean)
        if blocked:
            return True
    except Exception:
        pass
    for token in re.findall(r"[A-Za-z0-9_./~\\:-]+", clean):
        if "/" in token or "\\" in token or token.startswith(".") or token.startswith("~"):
            try:
                blocked, _reason = is_secret_path(token)
                if blocked:
                    return True
            except Exception:
                pass
    return False


def _default_state() -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "updated_at": _now_iso(),
        "goals": [],
        "undo_history": [],
    }


def _load_state(sios_home: Path | str | None = None) -> dict[str, Any]:
    path = _state_path(sios_home)
    if not path.is_file():
        return _default_state()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return _default_state()
    except (OSError, ValueError):
        return _default_state()
    goals = raw.get("goals") if isinstance(raw.get("goals"), list) else []
    undo = raw.get("undo_history") if isinstance(raw.get("undo_history"), list) else []
    return {
        "schema_version": SCHEMA_VERSION,
        "updated_at": str(raw.get("updated_at") or _now_iso()),
        "goals": [g for g in goals if isinstance(g, dict)][:MAX_GOALS],
        "undo_history": [u for u in undo if isinstance(u, dict)][:MAX_UNDO_RECORDS],
    }


def _save_state(state: dict[str, Any], sios_home: Path | str | None = None) -> Path:
    base = _resolve_home(sios_home)
    base.mkdir(parents=True, exist_ok=True)
    target = base / STATE_FILENAME
    payload = {
        "schema_version": SCHEMA_VERSION,
        "updated_at": _now_iso(),
        "goals": list(state.get("goals") or [])[:MAX_GOALS],
        "undo_history": list(state.get("undo_history") or [])[:MAX_UNDO_RECORDS],
    }
    encoded = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".app_goals_", suffix=".tmp", dir=str(base))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(encoded)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, target)
        os.chmod(target, 0o600)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return target


def _normalize_tier(raw: str | None) -> str | None:
    if not raw:
        return None
    low = str(raw).strip().lower()
    if low == "weak":
        return "Weak"
    if low == "standard":
        return "Standard"
    if low == "strong":
        return "Strong"
    return None


def _detect_hardware(
    tier_override: str | None = None,
    free_gb_override: float | None = None,
) -> tuple[str, float]:
    tier = _normalize_tier(tier_override)
    free_gb: float | None = None
    if free_gb_override is not None:
        try:
            free_gb = max(0.0, round(float(free_gb_override), 1))
        except (TypeError, ValueError):
            free_gb = None

    if tier is None or free_gb is None:
        try:
            from sios.core.hardware_preflight import run_hardware_preflight

            pf = run_hardware_preflight()
            hw = pf.get("hardware") if isinstance(pf, dict) else {}
            if tier is None and isinstance(hw, dict):
                tier = _normalize_tier(str(hw.get("tier") or "")) or "Standard"
            if free_gb is None and isinstance(hw, dict) and hw.get("free_gib") is not None:
                free_gb = max(0.0, round(float(hw["free_gib"]), 1))
        except Exception:
            pass

    if tier is None:
        tier = "Standard"
    if free_gb is None:
        try:
            usage = shutil.disk_usage(str(Path.home()))
            free_gb = max(0.0, round(usage.free / (1024 ** 3), 1))
        except OSError:
            free_gb = 20.0
    return tier, free_gb


def _match_catalog_entry(request_text: str) -> dict[str, Any]:
    low = re.sub(r"\s+", " ", request_text.strip().lower())
    best: dict[str, Any] | None = None
    best_len = 0
    for entry in _CATALOG:
        for alias in entry["aliases"]:
            if alias in low and len(alias) > best_len:
                best = entry
                best_len = len(alias)
    if best is not None:
        return best

    # Dynamic fallback for unrecognized app/game/goal
    cleaned_name = request_text.strip()
    for _ in range(3):
        next_name = re.sub(
            r"^(?:i\s+(?:want\s+to|wanna|would\s+like\s+to)\s+|i\s+want\s+|please\s+|can\s+you\s+|get\s+me\s+|ask\s+for\s+(?:an?\s+)?(?:app|game)\s*:?\s*|install\s+|download\s+|get\s+|open\s+|launch\s+|start\s+|play\s+|run\s+)",
            "",
            cleaned_name,
            flags=re.IGNORECASE,
        ).strip(" ?!.\"'")
        if next_name == cleaned_name:
            break
        cleaned_name = next_name
    app_name = cleaned_name[:60] if cleaned_name else "Requested App"
    is_game = bool(re.search(r"\b(?:play|game|gaming|steam|proton|lutris|heroic)\b", low))
    is_windows = bool(re.search(r"\b(?:\.exe|\.msi|windows|wine|proton)\b", low))
    if is_game:
        return {
            "key": "custom_game",
            "app_name": app_name,
            "category": "game",
            "aliases": (),
            "binaries": (),
            "estimated_size_gb": 15.0,
            "min_tier": "Standard",
            "route_kind": "compatibility",
            "requires_game_store": True,
            "native_package": "Native Linux build if available, or Steam / Lutris + Proton installed on demand",
            "lightweight_alternative": {
                "name": "Lightweight Native Linux Games",
                "why": "Runs smoothly without large downloads or compatibility overhead.",
                "estimated_size_gb": 0.5,
            },
            "manual_option": f"Check if {app_name} has a Linux version or install a game launcher manually on demand.",
        }
    return {
        "key": "custom_app",
        "app_name": app_name,
        "category": "app",
        "aliases": (),
        "binaries": (re.sub(r"[^a-z0-9_-]+", "", app_name.lower()),) if len(app_name.split()) == 1 else (),
        "estimated_size_gb": 0.5,
        "min_tier": "Weak",
        "route_kind": "compatibility" if is_windows else "native",
        "requires_game_store": False,
        "native_package": f"Native Linux / Flatpak package for {app_name}",
        "lightweight_alternative": {
            "name": f"Web or lightweight native alternative for {app_name}",
            "why": "Keeps disk and memory usage low on any PC.",
            "estimated_size_gb": 0.1,
        },
        "manual_option": f"Search Flatpak or your software manager manually for {app_name}.",
    }


def _find_installed_binary(binaries: tuple[str, ...]) -> str | None:
    if os.environ.get("SIOS_OPEN", "").strip().lower() == "simulate":
        from sios.opener.system import SimulatedSystem

        sim = SimulatedSystem()
        for binary in binaries:
            if not binary:
                continue
            found = sim.which(binary)
            if found or sim.package_installed(binary):
                return found or f"/usr/bin/{binary}"
        return None
    for binary in binaries:
        if not binary:
            continue
        found = shutil.which(binary)
        if found:
            return found
    return None


def _build_steps(
    entry: dict[str, Any],
    *,
    status: str,
    hardware_fit: str,
    tier: str,
    free_gb: float,
    disk_warning: bool,
    installed_binary: str | None,
) -> tuple[str, list[dict[str, str]]]:
    app_name = str(entry["app_name"])
    est_gb = float(entry["estimated_size_gb"])
    alt = entry["lightweight_alternative"]
    route_kind = str(entry["route_kind"])
    requires_store = bool(entry.get("requires_game_store"))

    if status == "ready" and installed_binary:
        recommended_route = "native"
        steps = [
            {
                "tier": "1. Native (Ready now)",
                "detail": f"{app_name} is already installed on this PC ({Path(installed_binary).name}). No download needed.",
            },
            {
                "tier": "2. Calm handoff",
                "detail": f"Everything is ready — do you want to open {app_name} now?",
            },
            {
                "tier": "3. Manual option",
                "detail": str(entry["manual_option"]),
            },
        ]
        return recommended_route, steps

    if hardware_fit == "heavy_for_this_pc":
        recommended_route = "lightweight_alternative"
    elif route_kind == "compatibility":
        recommended_route = "compatibility"
    else:
        recommended_route = "native"

    if requires_store:
        compat_detail = (
            f"Game stores (Steam, Lutris, Heroic) are never pre-installed on SiOS. "
            f"When you confirm, SiOS will plan an on-demand install for {entry['native_package']} (~{est_gb:.1f} GB)."
        )
    elif route_kind == "compatibility":
        compat_detail = (
            f"Plan an on-demand compatibility layer (Wine/Proton) or native Linux option: {entry['native_package']} (~{est_gb:.1f} GB)."
        )
    else:
        compat_detail = f"Use the native Linux / Flatpak route: {entry['native_package']} (~{est_gb:.1f} GB)."

    disk_note = (
        f" Free disk space is {free_gb:.1f} GB, which is below the ~{est_gb:.1f} GB needed."
        if disk_warning
        else ""
    )
    alt_detail = (
        f"Recommended for {tier} hardware: {alt['name']} (~{float(alt['estimated_size_gb']):.1f} GB) — {alt['why']}{disk_note}"
    )

    steps = [
        {
            "tier": "1. Native Linux first" if route_kind == "native" else "1. On-demand compatibility",
            "detail": compat_detail,
        },
        {
            "tier": "2. Lightweight alternative",
            "detail": alt_detail,
        },
        {
            "tier": "3. Manual option",
            "detail": str(entry["manual_option"]),
        },
    ]
    return recommended_route, steps


def plan_app_goal(
    request_text: str,
    *,
    save: bool = True,
    tier_override: str | None = None,
    free_gb_override: float | None = None,
    sios_home: Path | str | None = None,
) -> dict[str, Any]:
    """Build a zero-jargon, hardware-honest preview plan for an app, game, or task goal."""
    raw = str(request_text or "").strip()
    if not raw:
        return {
            "ok": False,
            "error": "empty_request",
            "message": "Tell SiOS what app, game, or task you want (for example: 'edit a video' or 'VLC').",
            "preview_only": True,
        }
    if _contains_secret_path(raw):
        return {
            "ok": False,
            "blocked": True,
            "reason": "secret_path_blocked",
            "message": "Blocked for your privacy: secret or credential paths are never planned or stored.",
            "preview_only": True,
        }

    safe_request = _scrub_secrets(raw)[:200]
    tier, free_gb = _detect_hardware(tier_override=tier_override, free_gb_override=free_gb_override)
    entry = _match_catalog_entry(safe_request)
    installed_binary = _find_installed_binary(tuple(entry.get("binaries") or ()))

    est_gb = float(entry["estimated_size_gb"])
    min_tier = str(entry["min_tier"])
    disk_warning = free_gb < est_gb
    tier_too_light = _TIER_RANK.get(tier, 2) < _TIER_RANK.get(min_tier, 1)

    if tier_too_light or disk_warning:
        hardware_fit = "heavy_for_this_pc"
        reasons: list[str] = []
        if tier_too_light:
            reasons.append(f"this PC is in {tier} mode while {entry['app_name']} typically needs {min_tier} hardware")
        if disk_warning:
            reasons.append(f"it needs about {est_gb:.1f} GB and you have {free_gb:.1f} GB free")
        hardware_note = (
            f"Honest hardware check: {entry['app_name']} may feel heavy here because "
            + " and ".join(reasons)
            + f". A smooth alternative is {entry['lightweight_alternative']['name']}."
        )
    elif _TIER_RANK.get(tier, 2) > _TIER_RANK.get(min_tier, 1):
        hardware_fit = "runs_great"
        hardware_note = (
            f"Your PC ({tier} mode, {free_gb:.1f} GB free) has plenty of headroom for {entry['app_name']}."
        )
    else:
        hardware_fit = "good_fit"
        hardware_note = (
            f"Your PC ({tier} mode, {free_gb:.1f} GB free) is a good fit for {entry['app_name']}."
        )

    status = "ready" if installed_binary else "planned"
    app_name = str(entry["app_name"])
    if status == "ready":
        handoff_prompt = f"Everything is ready — do you want to open {app_name} now?"
    else:
        handoff_prompt = (
            f"Plan ready for {app_name} (preview only — nothing was installed yet). "
            f"Once set up, SiOS will ask: Everything is ready — do you want to open {app_name} now?"
        )

    recommended_route, steps = _build_steps(
        entry,
        status=status,
        hardware_fit=hardware_fit,
        tier=tier,
        free_gb=free_gb,
        disk_warning=disk_warning,
        installed_binary=installed_binary,
    )

    spec = _CATALOG_INSTALL_SPECS.get(str(entry.get("key") or ""), {})
    install_target = str(spec.get("install_target") or app_name).strip()
    goal_id = f"goal-{secrets.token_hex(4)}"
    plan: dict[str, Any] = {
        "ok": True,
        "id": goal_id,
        "goal_id": goal_id,
        "catalog_key": str(entry.get("key") or ""),
        "install_target": install_target,
        "flatpak_id": str(spec.get("flatpak_id") or ""),
        "web_fallback": list(spec["web_fallback"]) if spec.get("web_fallback") else None,
        "use_goal_engine": bool(spec.get("use_goal_engine")),
        "vendor_manual_only": bool(spec.get("vendor_manual_only")),
        "vendor_note": str(spec.get("vendor_note") or ""),
        "requires_game_store": bool(entry.get("requires_game_store")),
        "request_text": safe_request,
        "app_name": app_name,
        "category": str(entry["category"]),
        "status": status,
        "installed_binary": installed_binary,
        "hardware_tier": tier,
        "hardware_fit": hardware_fit,
        "hardware_note": hardware_note,
        "disk_space_warning": disk_warning,
        "estimated_size_gb": est_gb,
        "free_disk_gb": free_gb,
        "recommended_route": recommended_route,
        "game_store_on_demand": bool(entry.get("requires_game_store")),
        "steps": steps,
        "lightweight_alternative": dict(entry["lightweight_alternative"]),
        "manual_option": str(entry["manual_option"]),
        "handoff_prompt": handoff_prompt,
        "preview_only": True,
        "rollback_note": "You can dismiss or undo any saved app goal at any time in Rewind Hub; nothing was installed.",
        "created_at": _now_iso(),
    }

    if save:
        state = _load_state(sios_home)
        goals = list(state["goals"])
        goals.insert(0, dict(plan))
        state["goals"] = goals[:MAX_GOALS]
        undo_id = f"ug-{secrets.token_hex(4)}"
        undo_rec = {
            "id": undo_id,
            "action": "plan_goal",
            "goal_id": goal_id,
            "summary": f"Saved app goal plan for {app_name}",
            "timestamp": _now_iso(),
            "undone": False,
        }
        state["undo_history"] = [undo_rec, *list(state["undo_history"])][:MAX_UNDO_RECORDS]
        _save_state(state, sios_home)
        plan["saved"] = True
        plan["undo_id"] = undo_id
    else:
        plan["saved"] = False

    return plan


def list_app_goals(*, sios_home: Path | str | None = None) -> dict[str, Any]:
    """List saved local app & game goal plans without mutating disk."""
    state = _load_state(sios_home)
    goals = list(state["goals"])
    ready_count = sum(1 for g in goals if g.get("status") == "ready")
    planned_count = sum(1 for g in goals if g.get("status") != "ready")
    return {
        "ok": True,
        "count": len(goals),
        "ready_count": ready_count,
        "planned_count": planned_count,
        "goals": goals,
        "preview_only": True,
        "summary": (
            f"{len(goals)} saved app goal(s): {ready_count} ready to open, {planned_count} planned."
            if goals
            else "No saved app or game goals yet — ask for any app, game, or task in plain English."
        ),
    }


def mark_goal_ready(goal_id: str, *, sios_home: Path | str | None = None) -> dict[str, Any]:
    """Mark a saved goal as ready and return the calm ready-to-open handoff prompt."""
    gid = str(goal_id or "").strip()
    if not gid:
        return {"ok": False, "error": "missing_goal_id", "message": "Goal ID is required."}
    state = _load_state(sios_home)
    target: dict[str, Any] | None = None
    for item in state["goals"]:
        if str(item.get("id") or "") == gid:
            target = item
            break
    if target is None:
        return {"ok": False, "error": "goal_not_found", "message": f"App goal '{gid}' was not found."}

    prev_status = str(target.get("status") or "planned")
    prev_handoff = str(target.get("handoff_prompt") or "")
    app_name = str(target.get("app_name") or "App")
    target["status"] = "ready"
    target["handoff_prompt"] = f"Everything is ready — do you want to open {app_name} now?"
    target["ready_at"] = _now_iso()

    undo_id = f"ug-{secrets.token_hex(4)}"
    state["undo_history"] = [
        {
            "id": undo_id,
            "action": "mark_ready",
            "goal_id": gid,
            "prev_status": prev_status,
            "prev_handoff": prev_handoff,
            "summary": f"Marked {app_name} goal as ready to open",
            "timestamp": _now_iso(),
            "undone": False,
        },
        *list(state["undo_history"]),
    ][:MAX_UNDO_RECORDS]
    _save_state(state, sios_home)
    return {
        "ok": True,
        "goal": dict(target),
        "handoff_prompt": target["handoff_prompt"],
        "undo_id": undo_id,
    }


def dismiss_app_goal(goal_id: str, *, sios_home: Path | str | None = None) -> dict[str, Any]:
    """Dismiss a saved app goal cleanly with full undo support."""
    gid = str(goal_id or "").strip()
    if not gid:
        return {"ok": False, "error": "missing_goal_id", "message": "Goal ID is required."}
    state = _load_state(sios_home)
    removed: dict[str, Any] | None = None
    remaining: list[dict[str, Any]] = []
    for item in state["goals"]:
        if removed is None and str(item.get("id") or "") == gid:
            removed = dict(item)
        else:
            remaining.append(item)
    if removed is None:
        return {"ok": False, "error": "goal_not_found", "message": f"App goal '{gid}' was not found."}

    state["goals"] = remaining
    app_name = str(removed.get("app_name") or "App")
    undo_id = f"ug-{secrets.token_hex(4)}"
    state["undo_history"] = [
        {
            "id": undo_id,
            "action": "dismiss_goal",
            "goal_id": gid,
            "removed_goal": removed,
            "summary": f"Dismissed app goal for {app_name}",
            "timestamp": _now_iso(),
            "undone": False,
        },
        *list(state["undo_history"]),
    ][:MAX_UNDO_RECORDS]
    _save_state(state, sios_home)
    return {
        "ok": True,
        "dismissed_id": gid,
        "app_name": app_name,
        "remaining_count": len(remaining),
        "undo_id": undo_id,
        "message": f"Dismissed saved goal for {app_name}. You can undo this in Rewind Hub.",
    }


def undo_app_goal_action(
    undo_id: str | None = None,
    *,
    sios_home: Path | str | None = None,
) -> dict[str, Any]:
    """Reverse the specified (or latest) reversible app goal concierge action."""
    state = _load_state(sios_home)
    history = list(state["undo_history"])
    chosen: dict[str, Any] | None = None
    for rec in history:
        if rec.get("undone"):
            continue
        if undo_id and str(rec.get("id") or "") != str(undo_id):
            continue
        chosen = rec
        break
    if chosen is None:
        return {"ok": False, "error": "nothing_to_undo", "message": "No reversible app goal action found."}

    action = str(chosen.get("action") or "")
    gid = str(chosen.get("goal_id") or "")
    goals = list(state["goals"])

    if action == "plan_goal":
        state["goals"] = [g for g in goals if str(g.get("id") or "") != gid]
        msg = f"Removed saved app goal ({gid})."
    elif action == "dismiss_goal":
        restored = chosen.get("removed_goal")
        if isinstance(restored, dict):
            goals.insert(0, dict(restored))
            state["goals"] = goals[:MAX_GOALS]
        msg = f"Restored dismissed app goal ({gid})."
    elif action == "mark_ready":
        for g in goals:
            if str(g.get("id") or "") == gid:
                g["status"] = str(chosen.get("prev_status") or "planned")
                if chosen.get("prev_handoff"):
                    g["handoff_prompt"] = str(chosen["prev_handoff"])
                break
        state["goals"] = goals
        msg = f"Reverted ready state for app goal ({gid})."
    else:
        return {"ok": False, "error": "unsupported_undo", "message": "Unsupported undo action."}

    chosen["undone"] = True
    chosen["undone_at"] = _now_iso()
    state["undo_history"] = history[:MAX_UNDO_RECORDS]
    _save_state(state, sios_home)
    return {
        "ok": True,
        "undone_id": str(chosen.get("id") or ""),
        "action": action,
        "goal_id": gid,
        "message": msg,
    }


def _find_goal_by_id(state: dict[str, Any], goal_id: str) -> dict[str, Any] | None:
    gid = str(goal_id or "").strip()
    if not gid:
        return None
    for g in state.get("goals") or []:
        if str(g.get("id") or "") == gid:
            return g
    return None


def _call_opener_safe(
    open_fn: Any,
    target: str,
    confirm_cb: Any,
    *,
    launch: bool,
) -> tuple[bool, str, str, dict[str, Any]]:
    """Invoke open_fn with launch=False when supported, preserving compatibility with test doubles."""
    import inspect

    kwargs: dict[str, Any] = {"confirm": confirm_cb}
    try:
        sig = inspect.signature(open_fn)
        if "launch" in sig.parameters:
            kwargs["launch"] = launch
    except (TypeError, ValueError):
        pass
    res = open_fn(target, **kwargs)
    if isinstance(res, dict):
        ok = bool(res.get("ok"))
        reply = str(res.get("reply") or res.get("message") or "")
        strategy = str(res.get("strategy") or "")
        details = dict(res.get("details") or {})
        return ok, reply, strategy, details
    ok = bool(getattr(res, "ok", False))
    reply = str(getattr(res, "reply", "") or "")
    strategy = str(getattr(res, "strategy", "") or "")
    details = dict(getattr(res, "details", {}) or {})
    return ok, reply, strategy, details


def _update_goal_fields(base: Path, goal_id: str, fields: dict[str, Any]) -> None:
    state = _load_state(base)
    goal = _find_goal_by_id(state, goal_id)
    if goal is None:
        return
    goal.update(fields)
    _save_state(state, base)


def _execute_via_goal_engine(
    goal: dict[str, Any],
    *,
    base: Path,
    confirm_fn: Any = None,
    goal_system: Any = None,
) -> dict[str, Any]:
    """Run multi-step game/app setup through GoalEngine (on-demand store, Proton, etc.)."""
    from sios.core.pending_confirm import make_scoped_confirm
    from sios.goals.engine import GoalEngine
    from sios.goals.system import SimulatedGoalSystem, make_profile

    app_name = str(goal.get("app_name") or goal.get("request_text") or "App")
    gid = str(goal.get("id") or "")
    is_sim = os.environ.get("SIOS_OPEN") == "simulate" or os.environ.get("SIOS_GOAL_SIMULATE") == "1"
    sys_obj = goal_system
    if sys_obj is None and is_sim:
        sys_obj = SimulatedGoalSystem(make_profile("amd_gamer"), persist=False)

    engine = GoalEngine(system=sys_obj)
    prompt = f"I wanna play {app_name}" if str(goal.get("category") or "") == "game" else f"install {app_name}"
    plan = engine.resolve(prompt)
    if plan.blockers:
        return {
            "ok": False,
            "executed": False,
            "status": str(goal.get("status") or "planned"),
            "goal_id": gid,
            "app_name": app_name,
            "blockers": list(plan.blockers),
            "message": " ".join(plan.blockers),
        }

    scoped = make_scoped_confirm(app_name, fallback_confirm=confirm_fn, allow_safe_install=True)
    res = engine.execute(plan, confirm=scoped)
    if not res.ok:
        return {
            "ok": False,
            "executed": False,
            "status": str(goal.get("status") or "planned"),
            "goal_id": gid,
            "app_name": app_name,
            "blockers": list(res.blockers),
            "message": str(res.summary or f"Could not finish setting up {app_name}."),
        }

    ready_res = mark_goal_ready(gid, sios_home=base)
    _update_goal_fields(
        base,
        gid,
        {
            "goal_engine_used": True,
            "launch_uri": str(res.launch_uri or ""),
            "goal_engine_goal_id": str(res.goal_id or ""),
        },
    )
    handoff = str(res.ready_title or f"Everything is ready. You wanna play {app_name} now?")
    try:
        from sios.core.continuity_engine import record_activity_safe

        record_activity_safe("app", f"Prepared {app_name}", target=app_name, intent="app_goal_install", sios_home=base)
    except Exception:
        pass
    return {
        "ok": True,
        "executed": True,
        "status": "ready",
        "ready_to_open": True,
        "goal_id": gid,
        "app_name": app_name,
        "strategy": "goal_engine",
        "steps_executed": list(res.steps_executed),
        "launch_uri": str(res.launch_uri or ""),
        "handoff_prompt": handoff,
        "undo_id": ready_res.get("undo_id", ""),
        "message": handoff,
    }


def execute_app_goal(
    goal_id: str,
    *,
    confirm: bool = False,
    acknowledge_heavy: bool = False,
    online_override: bool | None = None,
    sios_home: Path | str | None = None,
    open_fn: Any = None,
    confirm_fn: Any = None,
    goal_system: Any = None,
) -> dict[str, Any]:
    """Execute a confirmed app/game goal through the real install pipeline without launching early."""
    base = _resolve_home(sios_home)
    state = _load_state(base)
    goal = _find_goal_by_id(state, goal_id)
    if goal is None:
        return {"ok": False, "executed": False, "error": "goal_not_found", "message": f"App goal '{goal_id}' was not found."}

    app_name = str(goal.get("app_name") or goal.get("request_text") or "App")
    gid = str(goal.get("id") or "")
    if not confirm:
        return {
            "ok": False,
            "executed": False,
            "requires_confirm": True,
            "goal_id": gid,
            "app_name": app_name,
            "hardware_fit": goal.get("hardware_fit"),
            "message": f"Confirmation is required before installing or preparing {app_name}.",
        }

    if str(goal.get("hardware_fit") or "") == "heavy_for_this_pc" and not acknowledge_heavy:
        note = str(goal.get("hardware_note") or f"{app_name} may feel heavy on this PC.")
        return {
            "ok": False,
            "executed": False,
            "heavy_warning": True,
            "goal_id": gid,
            "app_name": app_name,
            "hardware_fit": "heavy_for_this_pc",
            "hardware_note": note,
            "message": f"Heads up before installing {app_name}: {note} Confirm again to proceed anyway.",
        }

    if online_override is not None:
        from sios.core.offline_catchup import detect_connectivity

        conn = detect_connectivity(online_override=online_override)
        if not conn.get("online"):
            from sios.core.offline_catchup_receipt import queue_offline_item, sync_connectivity_state

            sync_connectivity_state(online_override=False, sios_home=base)
            qres = queue_offline_item(
                "app_install",
                f"Install {app_name}",
                action_hint=f"sios want {app_name}",
                target=gid,
                sios_home=base,
            )
            return {
                "ok": False,
                "executed": False,
                "offline_queued": True,
                "goal_id": gid,
                "app_name": app_name,
                "queue_item": qres.get("item"),
                "message": (
                    f"You are currently offline, so I queued '{app_name}' in your Offline Catch-Up Queue. "
                    "Nothing will install until you are back online and confirm."
                ),
            }

    if open_fn is None and goal.get("vendor_manual_only"):
        note = str(
            goal.get("vendor_note")
            or f"{app_name} requires downloading the official Linux installer from its vendor site."
        )
        return {
            "ok": False,
            "executed": False,
            "manual_only": True,
            "status": str(goal.get("status") or "planned"),
            "goal_id": gid,
            "app_name": app_name,
            "message": note,
        }

    if open_fn is None and goal.get("use_goal_engine"):
        return _execute_via_goal_engine(goal, base=base, confirm_fn=confirm_fn, goal_system=goal_system)

    install_target = str(
        goal.get("install_target") or goal.get("package_hint") or goal.get("app_id") or app_name
    ).strip()
    if open_fn is None:
        from sios.opener.resolve import open_anything

        open_fn = open_anything

    from sios.core.pending_confirm import make_scoped_confirm

    scoped_confirm = make_scoped_confirm(install_target, fallback_confirm=confirm_fn, allow_safe_install=False)

    try:
        pipe_ok, pipe_reply, pipe_strategy, details = _call_opener_safe(
            open_fn, install_target, scoped_confirm, launch=False
        )
    except Exception as exc:
        from sios.core.human_errors import record_friendly_error

        friendly = record_friendly_error(exc, context=f"install {app_name}", source="app_goal_concierge", sios_home=base)
        return {
            "ok": False,
            "executed": False,
            "status": str(goal.get("status") or "planned"),
            "goal_id": gid,
            "app_name": app_name,
            "friendly_error": friendly,
            "message": str(friendly.get("human_message") or f"Could not prepare {app_name} right now."),
        }

    if not pipe_ok:
        from sios.core.human_errors import record_friendly_error

        friendly = record_friendly_error(
            RuntimeError(pipe_reply or f"Could not install {app_name}"),
            context=f"install {app_name}",
            source="app_goal_concierge",
            sios_home=base,
        )
        web_fb = goal.get("web_fallback")
        if isinstance(web_fb, (list, tuple)) and len(web_fb) == 2:
            fb_label, fb_url = str(web_fb[0]), str(web_fb[1])
            honest = f"{pipe_reply or f'Could not install {app_name} automatically.'} You can still use {fb_label} at {fb_url}."
        else:
            honest = pipe_reply or str(friendly.get("human_message") or f"I couldn't install {app_name} automatically on this PC.")
        return {
            "ok": False,
            "executed": False,
            "status": str(goal.get("status") or "planned"),
            "goal_id": gid,
            "app_name": app_name,
            "pipeline_reply": pipe_reply,
            "friendly_error": friendly,
            "message": honest,
        }

    substitute_name = str(details.get("substitute") or "")
    already_installed = bool(details.get("already_installed"))
    settings = details.get("settings") if isinstance(details.get("settings"), dict) else {}
    open_target = str(settings.get("package") or install_target).strip()

    ready_res = mark_goal_ready(gid, sios_home=base)
    _update_goal_fields(
        base,
        gid,
        {
            "open_target": open_target,
            "substitute_name": substitute_name,
        },
    )

    if substitute_name:
        handoff = (
            f"{app_name} isn't available natively on Linux, so I installed {substitute_name} instead. "
            f"Everything is ready — do you want to open {substitute_name} now?"
        )
    elif already_installed:
        handoff = f"{app_name} is already installed. Everything is ready — do you want to open {app_name} now?"
    else:
        handoff = f"Everything is ready — do you want to open {app_name} now?"

    try:
        from sios.core.continuity_engine import record_activity_safe

        record_activity_safe(
            "app",
            f"Prepared {substitute_name or app_name}",
            target=open_target,
            intent="app_goal_install",
            sios_home=base,
        )
    except Exception:
        pass
    return {
        "ok": True,
        "executed": True,
        "status": "ready",
        "ready_to_open": True,
        "goal_id": gid,
        "app_name": app_name,
        "substitute_name": substitute_name,
        "open_target": open_target,
        "already_installed": already_installed,
        "strategy": pipe_strategy,
        "pipeline_reply": pipe_reply,
        "handoff_prompt": handoff,
        "undo_id": ready_res.get("undo_id", ""),
        "message": handoff,
    }


def open_ready_app_goal(
    goal_id: str,
    *,
    confirm: bool = False,
    sios_home: Path | str | None = None,
    open_fn: Any = None,
    confirm_fn: Any = None,
    goal_system: Any = None,
) -> dict[str, Any]:
    """Open an already-ready app goal after explicit user confirmation."""
    base = _resolve_home(sios_home)
    state = _load_state(base)
    goal = _find_goal_by_id(state, goal_id)
    if goal is None:
        return {"ok": False, "executed": False, "error": "goal_not_found", "message": f"App goal '{goal_id}' was not found."}
    display_name = str(goal.get("substitute_name") or goal.get("app_name") or "App")
    gid = str(goal.get("id") or "")
    if not confirm:
        return {
            "ok": False,
            "executed": False,
            "requires_confirm": True,
            "goal_id": gid,
            "app_name": display_name,
            "message": f"Confirmation is required before opening {display_name}.",
        }
    if str(goal.get("status") or "") != "ready":
        return {
            "ok": False,
            "executed": False,
            "error": "not_ready",
            "goal_id": gid,
            "app_name": display_name,
            "message": f"{display_name} is not marked ready yet. Install or prepare it first.",
        }

    if open_fn is None and goal.get("goal_engine_used") and goal.get("launch_uri"):
        from sios.goals.engine import GoalEngine
        from sios.goals.schema import GoalExecutionResult
        from sios.goals.system import SimulatedGoalSystem, make_profile

        is_sim = os.environ.get("SIOS_OPEN") == "simulate" or os.environ.get("SIOS_GOAL_SIMULATE") == "1"
        sys_obj = goal_system
        if sys_obj is None and is_sim:
            sys_obj = SimulatedGoalSystem(make_profile("amd_gamer"), persist=False)
        engine = GoalEngine(system=sys_obj)
        stub = GoalExecutionResult(
            ok=True,
            goal_id=str(goal.get("goal_engine_goal_id") or "play_game"),
            target=display_name,
            end_state_reached=True,
            summary="",
            launch_uri=str(goal.get("launch_uri") or ""),
        )
        ok, msg = engine.launch_ready(stub)
        return {
            "ok": bool(ok),
            "executed": bool(ok),
            "goal_id": gid,
            "app_name": display_name,
            "message": f"Opening {display_name} now." if ok else (msg or f"Could not open {display_name}."),
        }

    open_target = str(
        goal.get("open_target") or goal.get("install_target") or goal.get("installed_binary") or display_name
    ).strip()
    if open_fn is None:
        from sios.opener.resolve import open_anything

        open_fn = open_anything

    from sios.core.pending_confirm import make_scoped_confirm

    scoped_confirm = make_scoped_confirm(open_target, fallback_confirm=confirm_fn, allow_safe_install=False)

    try:
        ok, reply, _strategy, _details = _call_opener_safe(open_fn, open_target, scoped_confirm, launch=True)
    except Exception as exc:
        from sios.core.human_errors import record_friendly_error

        friendly = record_friendly_error(exc, context=f"open {display_name}", source="app_goal_concierge", sios_home=base)
        return {
            "ok": False,
            "executed": False,
            "goal_id": gid,
            "app_name": display_name,
            "friendly_error": friendly,
            "message": str(friendly.get("human_message") or f"Could not open {display_name}."),
        }

    if not ok:
        return {
            "ok": False,
            "executed": False,
            "goal_id": gid,
            "app_name": display_name,
            "message": reply or f"Could not open {display_name}.",
        }

    try:
        from sios.core.continuity_engine import record_activity_safe

        record_activity_safe("app", f"Opened {display_name}", target=open_target, intent="app_goal_open", sios_home=base)
    except Exception:
        pass
    return {
        "ok": True,
        "executed": True,
        "goal_id": gid,
        "app_name": display_name,
        "message": reply or f"Opened {display_name}.",
    }
