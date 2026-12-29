"""Universal 'Open Anything' File & Installer Concierge (Upgrade 64, ADR 0140).

Strictly read-only planning by default (no elevated commands, no shell execution, < 50 ms).
Enforces is_secret_path() before any filesystem stat or magic-byte read so
secret/credential files are hard-blocked and never inspected.

3-tier honest routing:
  1. Native Linux way first (installed handlers + native Linux versions of
     well-known Windows/macOS apps).
  2. Compatibility layer second (isolated Wine/Proton for Windows .exe/.msi;
     honest macOS explanation + safe 7z/dmg2img extraction for .dmg/.pkg).
  3. Safe manual option always included.
"""

from __future__ import annotations

import os
import re
import shutil
from pathlib import Path
from typing import Any

from sios.security.guard import is_secret_path

_MAGIC_READ_BYTES = 512

_RUNTIME_BINS: tuple[str, ...] = (
    "xdg-open",
    "libreoffice",
    "vlc",
    "mpv",
    "evince",
    "okular",
    "file-roller",
    "7z",
    "unzip",
    "tar",
    "dmg2img",
    "flatpak",
    "dpkg",
    "apt",
    "rpm",
    "wine",
    "proton",
    "steam",
    "bottles",
    "fusermount",
)

# Well-known Windows/macOS apps that have native Linux builds or first-class equivalents.
_NATIVE_LINUX_EQUIVALENTS: dict[str, dict[str, str]] = {
    "vlc": {
        "name": "VLC Media Player",
        "bin": "vlc",
        "install_hint": "Install native VLC via Flatpak or APT (faster and safer than running a Windows/macOS installer).",
    },
    "spotify": {
        "name": "Spotify",
        "bin": "spotify",
        "install_hint": "Install the native Linux Spotify app via Flatpak (com.spotify.Client).",
    },
    "discord": {
        "name": "Discord",
        "bin": "discord",
        "install_hint": "Install the native Linux Discord app via Flatpak (com.discordapp.Discord).",
    },
    "blender": {
        "name": "Blender",
        "bin": "blender",
        "install_hint": "Install native Linux Blender via Flatpak or APT for full GPU acceleration.",
    },
    "steam": {
        "name": "Steam",
        "bin": "steam",
        "install_hint": "Install native Linux Steam (includes Proton for Windows games automatically).",
    },
    "obs": {
        "name": "OBS Studio",
        "bin": "obs",
        "install_hint": "Install native Linux OBS Studio via Flatpak (com.obsproject.Studio).",
    },
    "gimp": {
        "name": "GIMP",
        "bin": "gimp",
        "install_hint": "Install native Linux GIMP via Flatpak or APT.",
    },
    "firefox": {
        "name": "Firefox",
        "bin": "firefox",
        "install_hint": "Use native Linux Firefox (already standard on Linux or install via APT/Flatpak).",
    },
    "chrome": {
        "name": "Chromium / Google Chrome",
        "bin": "chromium",
        "install_hint": "Install native Linux Chromium or Google Chrome (.deb / Flatpak).",
    },
    "chromium": {
        "name": "Chromium",
        "bin": "chromium",
        "install_hint": "Install native Linux Chromium via APT or Flatpak.",
    },
    "vscode": {
        "name": "Visual Studio Code",
        "bin": "code",
        "install_hint": "Install native Linux VS Code (.deb / Flatpak) instead of a Windows/macOS installer.",
    },
    "libreoffice": {
        "name": "LibreOffice",
        "bin": "libreoffice",
        "install_hint": "Use native Linux LibreOffice (APT or Flatpak).",
    },
    "audacity": {
        "name": "Audacity",
        "bin": "audacity",
        "install_hint": "Install native Linux Audacity via Flatpak or APT.",
    },
    "inkscape": {
        "name": "Inkscape",
        "bin": "inkscape",
        "install_hint": "Install native Linux Inkscape via Flatpak or APT.",
    },
    "krita": {
        "name": "Krita",
        "bin": "krita",
        "install_hint": "Install native Linux Krita via Flatpak or AppImage.",
    },
    "kdenlive": {
        "name": "Kdenlive",
        "bin": "kdenlive",
        "install_hint": "Install native Linux Kdenlive via Flatpak or APT.",
    },
    "thunderbird": {
        "name": "Thunderbird",
        "bin": "thunderbird",
        "install_hint": "Install native Linux Thunderbird via APT or Flatpak.",
    },
    "signal": {
        "name": "Signal Desktop",
        "bin": "signal-desktop",
        "install_hint": "Install native Linux Signal Desktop via Flatpak (org.signal.Signal).",
    },
    "telegram": {
        "name": "Telegram Desktop",
        "bin": "telegram-desktop",
        "install_hint": "Install native Linux Telegram Desktop via Flatpak or APT.",
    },
    "zoom": {
        "name": "Zoom",
        "bin": "zoom",
        "install_hint": "Install the native Linux Zoom package via Flatpak (us.zoom.Zoom).",
    },
    "slack": {
        "name": "Slack",
        "bin": "slack",
        "install_hint": "Install native Linux Slack via Flatpak (com.slack.Slack).",
    },
    "handbrake": {
        "name": "HandBrake",
        "bin": "ghb",
        "install_hint": "Install native Linux HandBrake via Flatpak or APT.",
    },
    "calibre": {
        "name": "Calibre",
        "bin": "calibre",
        "install_hint": "Install native Linux Calibre via Flatpak or APT.",
    },
    "keepassxc": {
        "name": "KeePassXC",
        "bin": "keepassxc",
        "install_hint": "Install native Linux KeePassXC via Flatpak or APT.",
    },
    "7zip": {
        "name": "7-Zip / Archive Manager",
        "bin": "7z",
        "install_hint": "Use native Linux 7z or Archive Manager (file-roller) — no Windows installer needed.",
    },
}

_EXT_CATEGORIES: dict[str, tuple[str, str]] = {
    ".exe": ("windows_executable", "Windows executable (.exe)"),
    ".msi": ("windows_installer", "Windows installer (.msi)"),
    ".dmg": ("macos_disk_image", "macOS disk image (.dmg)"),
    ".pkg": ("macos_package", "macOS installer package (.pkg)"),
    ".appimage": ("linux_appimage", "Linux AppImage"),
    ".deb": ("linux_package_deb", "Debian/Ubuntu Linux package (.deb)"),
    ".rpm": ("linux_package_rpm", "RPM Linux package (.rpm)"),
    ".flatpakref": ("linux_flatpak", "Flatpak app reference (.flatpakref)"),
    ".flatpak": ("linux_flatpak", "Flatpak bundle (.flatpak)"),
    ".zip": ("archive", "ZIP archive"),
    ".7z": ("archive", "7-Zip archive"),
    ".tar": ("archive", "TAR archive"),
    ".tgz": ("archive", "Gzipped TAR archive (.tgz)"),
    ".txz": ("archive", "XZ TAR archive (.txz)"),
    ".rar": ("archive", "RAR archive"),
    ".gz": ("archive", "Gzip compressed archive"),
    ".xz": ("archive", "XZ compressed archive"),
    ".bz2": ("archive", "Bzip2 compressed archive"),
    ".pdf": ("document", "PDF document"),
    ".docx": ("document", "Word document (.docx)"),
    ".xlsx": ("document", "Excel spreadsheet (.xlsx)"),
    ".pptx": ("document", "PowerPoint presentation (.pptx)"),
    ".odt": ("document", "OpenDocument text (.odt)"),
    ".ods": ("document", "OpenDocument spreadsheet (.ods)"),
    ".odp": ("document", "OpenDocument presentation (.odp)"),
    ".csv": ("document", "CSV table (.csv)"),
    ".md": ("document", "Markdown text (.md)"),
    ".txt": ("document", "Plain text document (.txt)"),
    ".rtf": ("document", "Rich text document (.rtf)"),
    ".mp4": ("media", "MP4 video"),
    ".mkv": ("media", "Matroska video (.mkv)"),
    ".webm": ("media", "WebM video"),
    ".mov": ("media", "QuickTime video (.mov)"),
    ".avi": ("media", "AVI video"),
    ".mp3": ("media", "MP3 audio"),
    ".flac": ("media", "FLAC lossless audio"),
    ".wav": ("media", "WAV audio"),
    ".ogg": ("media", "Ogg audio"),
    ".m4a": ("media", "M4A audio"),
    ".png": ("image", "PNG image"),
    ".jpg": ("image", "JPEG image"),
    ".jpeg": ("image", "JPEG image"),
    ".webp": ("image", "WebP image"),
    ".svg": ("image", "SVG vector image"),
    ".gif": ("image", "GIF image"),
    ".bmp": ("image", "Bitmap image"),
    ".iso": ("disk_image", "ISO disk image (.iso)"),
}

_SUPPORTED_CATEGORY_DESCRIPTIONS: tuple[dict[str, Any], ...] = (
    {
        "id": "windows_executable",
        "label": "Windows apps & installers",
        "extensions": [".exe", ".msi"],
        "strategy": "Checks for a native Linux version first, then plans isolated Wine/Proton execution on demand.",
    },
    {
        "id": "macos_disk_image",
        "label": "macOS disk images & packages",
        "extensions": [".dmg", ".pkg"],
        "strategy": "Honestly explains macOS binaries do not run natively on Linux, offers native Linux equivalents when known, and plans safe 7z/dmg2img content extraction.",
    },
    {
        "id": "linux_apps",
        "label": "Linux apps & packages",
        "extensions": [".AppImage", ".deb", ".rpm", ".flatpakref"],
        "strategy": "Runs or installs natively with clear permission/sandbox guidance.",
    },
    {
        "id": "archive",
        "label": "Archives",
        "extensions": [".zip", ".7z", ".tar.gz", ".tar.xz", ".tgz", ".rar"],
        "strategy": "Extracts safely into a new folder with native tools (file-roller, 7z, unzip, tar).",
    },
    {
        "id": "document",
        "label": "Documents & Office files",
        "extensions": [".pdf", ".docx", ".xlsx", ".pptx", ".odt", ".csv", ".md", ".txt"],
        "strategy": "Opens natively with LibreOffice, Document Viewer (evince/okular), or xdg-open.",
    },
    {
        "id": "media",
        "label": "Video, audio & images",
        "extensions": [".mp4", ".mkv", ".webm", ".mp3", ".flac", ".wav", ".png", ".jpg", ".webp", ".svg"],
        "strategy": "Plays or views natively with VLC, mpv, or your default Linux viewer.",
    },
    {
        "id": "disk_image",
        "label": "Disk images",
        "extensions": [".iso"],
        "strategy": "Inspects contents read-only or flashes safely with SiOS USB Maker.",
    },
)


def detect_local_runtimes(runtimes: dict[str, bool] | None = None) -> dict[str, bool]:
    """Detect locally installed handlers/runtimes using shutil.which (zero sudo, zero subprocesses)."""
    if runtimes is not None:
        base = {name: bool(shutil.which(name)) for name in _RUNTIME_BINS}
        for k, v in runtimes.items():
            base[str(k)] = bool(v)
        return base
    return {name: bool(shutil.which(name)) for name in _RUNTIME_BINS}


def _extract_extension(filename: str) -> str:
    low = filename.lower()
    for compound in (".tar.gz", ".tar.xz", ".tar.bz2"):
        if low.endswith(compound):
            return compound
    return Path(low).suffix


def _detect_magic(header: bytes, ext: str) -> tuple[str | None, str | None, str | None]:
    """Return (category, format_label, magic_label) from up to 512 header bytes."""
    if not header:
        return None, None, None
    if header[:2] == b"MZ":
        return "windows_executable", "Windows executable (.exe)", "MZ/PE header"
    if header[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        if ext == ".msi":
            return "windows_installer", "Windows installer (.msi)", "OLE2/MSI header"
        return "document", "Legacy Office document", "OLE2 header"
    if header[:4] == b"\x7fELF":
        if ext == ".appimage" or header[8:11] == b"AI\x02" or header[8:10] == b"AI":
            return "linux_appimage", "Linux AppImage", "ELF/AppImage header"
        return "linux_binary", "Linux native executable (ELF)", "ELF header"
    if header[:8] == b"!<arch>\n" and ext == ".deb":
        return "linux_package_deb", "Debian/Ubuntu Linux package (.deb)", "ar/deb header"
    if header[:4] == b"\xed\xab\xee\xdb":
        return "linux_package_rpm", "RPM Linux package (.rpm)", "RPM header"
    if header[:4] == b"xar!":
        return "macos_package", "macOS installer package (.pkg)", "xar header"
    if header[:5] == b"%PDF-":
        return "document", "PDF document", "PDF header"
    if header[:4] in (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08"):
        if ext in (".docx", ".xlsx", ".pptx", ".odt", ".ods", ".odp"):
            _, lbl = _EXT_CATEGORIES.get(ext, ("document", "Office document"))
            return "document", lbl, "ZIP/Office header"
        return "archive", "ZIP archive", "ZIP header"
    if header[:6] == b"7z\xbc\xaf\x27\x1c":
        return "archive", "7-Zip archive", "7z header"
    if header[:2] == b"\x1f\x8b":
        return "archive", "Gzip compressed archive", "gzip header"
    if header[:6] == b"\xfd7zXZ\x00":
        return "archive", "XZ compressed archive", "xz header"
    if header[:3] == b"BZh":
        return "archive", "Bzip2 compressed archive", "bzip2 header"
    if header[:7] == b"Rar!\x1a\x07\x00" or header[:8] == b"Rar!\x1a\x07\x01\x00":
        return "archive", "RAR archive", "RAR header"
    if header[:8] == b"\x89PNG\r\n\x1a\n":
        return "image", "PNG image", "PNG header"
    if header[:3] == b"\xff\xd8\xff":
        return "image", "JPEG image", "JPEG header"
    if header[:4] == b"RIFF" and header[8:12] == b"WEBP":
        return "image", "WebP image", "WebP header"
    if header[:4] == b"RIFF" and header[8:12] == b"WAVE":
        return "media", "WAV audio", "WAV header"
    if len(header) >= 8 and header[4:8] == b"ftyp":
        return "media", "MP4/QuickTime media", "ISO BMFF/ftyp header"
    if header[:4] == b"\x1a\x45\xdf\xa3":
        return "media", "Matroska/WebM video", "EBML header"
    if header[:3] == b"ID3" or header[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"):
        return "media", "MP3 audio", "MP3/ID3 header"
    if header[:4] == b"fLaC":
        return "media", "FLAC lossless audio", "FLAC header"
    return None, None, None


def _match_native_equivalent(filename: str) -> dict[str, str] | None:
    stem = Path(filename).stem.lower()
    # Normalize separators and strip common installer suffixes
    tokens = [t for t in re.split(r"[^a-z0-9+]+", stem) if t]
    joined = "".join(tokens)
    for key, info in _NATIVE_LINUX_EQUIVALENTS.items():
        if key in tokens or (len(key) >= 4 and key in joined):
            return {"key": key, **info}
    return None


def _read_magic_header_safe(target: str) -> tuple[bool, bytes]:
    """Read up to 512 bytes from an existing regular file. Caller MUST check is_secret_path first."""
    try:
        p = Path(os.path.expanduser(target))
        if p.exists() and p.is_file():
            with p.open("rb") as fh:
                return True, fh.read(_MAGIC_READ_BYTES)
    except OSError:
        return False, b""
    return False, b""


def _build_windows_plan(
    filename: str,
    category: str,
    rt: dict[str, bool],
    native_eq: dict[str, str] | None,
) -> tuple[str, dict[str, Any], dict[str, Any], str, str]:
    wine_ok = bool(rt.get("wine") or rt.get("proton") or rt.get("bottles"))
    layer = "Wine" if rt.get("wine") else ("Proton" if rt.get("proton") else ("Bottles" if rt.get("bottles") else "Wine (on-demand)"))
    installer_word = "installer" if category == "windows_installer" else "app"

    if native_eq is not None:
        native_installed = bool(rt.get(native_eq["bin"]) or shutil.which(native_eq["bin"]))
        native_route = {
            "available": True,
            "installed": native_installed,
            "handler": native_eq["bin"],
            "native_app": native_eq["name"],
            "summary": (
                f"{native_eq['name']} is already installed natively on Linux — open it directly instead of running {filename}."
                if native_installed
                else f"{native_eq['name']} has an official native Linux version. {native_eq['install_hint']}"
            ),
            "steps": (
                [f"Launch native {native_eq['name']} directly from Local Apps or your menu."]
                if native_installed
                else [
                    f"Use the native Linux version of {native_eq['name']} instead of the Windows {installer_word}.",
                    native_eq["install_hint"],
                ]
            ),
        }
        compat_route = {
            "applicable": True,
            "installed": wine_ok,
            "layer": layer,
            "honest_note": "Windows compatibility is only needed if you specifically require the Windows build.",
            "summary": (
                f"Fallback: run {filename} inside an isolated {layer} prefix."
                if wine_ok
                else f"Fallback: install Wine on demand (never pre-installed bloat) and run {filename} in an isolated prefix."
            ),
            "steps": [
                f"Prepare an isolated {layer} prefix for {filename}.",
                "Run inside the sandboxed prefix so your Linux system stays clean.",
            ],
        }
        manual_option = f"Manual option: open a terminal and run 'wine {filename}' (after installing Wine) or install native {native_eq['name']} from your package manager."
        plain_summary = (
            f"Good news: {native_eq['name']} has a native Linux version, so you do not need to run {filename} through Windows compatibility. "
            f"If you still want the Windows build, SiOS can run it in an isolated {layer} prefix."
        )
        return "native", native_route, compat_route, manual_option, plain_summary

    native_route = {
        "available": False,
        "installed": False,
        "handler": "",
        "native_app": None,
        "summary": f"{filename} is a Windows {installer_word} with no automatic native Linux match.",
        "steps": [f"Check if the publisher offers a native Linux (.AppImage, Flatpak, or .deb) download."],
    }
    compat_route = {
        "applicable": True,
        "installed": wine_ok,
        "layer": layer,
        "honest_note": (
            f"{layer} is already available on this PC for isolated Windows app execution."
            if wine_ok
            else "Wine is not pre-installed to keep SiOS fast and light; SiOS can install it on demand when you approve."
        ),
        "summary": (
            f"Run {filename} inside an isolated {layer} prefix so it cannot touch your Linux system files."
            if wine_ok
            else f"Install Wine on demand (with your approval) and run {filename} inside an isolated prefix."
        ),
        "steps": (
            [
                f"Create a dedicated isolated {layer} prefix for {filename}.",
                f"Launch {filename} inside that prefix.",
            ]
            if wine_ok
            else [
                "Approve on-demand Wine installation (kept out of the base OS to avoid bloat).",
                f"Create a dedicated isolated Wine prefix and launch {filename} inside it.",
            ]
        ),
    }
    manual_option = f"Manual option: right-click {filename} in Files to inspect it, or run 'wine {filename}' (or 'msiexec /i {filename}' for .msi) in a terminal once Wine is installed."
    plain_summary = (
        f"{filename} is a Windows {installer_word}. "
        + (
            f"{layer} is ready on this PC, so SiOS can run it in an isolated prefix — or you can launch it manually."
            if wine_ok
            else "SiOS keeps Wine off the base image to stay fast; with your approval it can install Wine on demand and run it in an isolated prefix."
        )
    )
    return "compatibility", native_route, compat_route, manual_option, plain_summary


def _build_macos_plan(
    filename: str,
    category: str,
    rt: dict[str, bool],
    native_eq: dict[str, str] | None,
) -> tuple[str, dict[str, Any], dict[str, Any], str, str]:
    extract_tool = "7z" if rt.get("7z") else ("dmg2img" if rt.get("dmg2img") else "7z (on-demand)")
    extract_installed = bool(rt.get("7z") or rt.get("dmg2img"))
    kind_word = "macOS installer package (.pkg)" if category == "macos_package" else "macOS disk image (.dmg)"

    if native_eq is not None:
        native_installed = bool(rt.get(native_eq["bin"]) or shutil.which(native_eq["bin"]))
        native_route = {
            "available": True,
            "installed": native_installed,
            "handler": native_eq["bin"],
            "native_app": native_eq["name"],
            "summary": (
                f"{filename} is a {kind_word}, but {native_eq['name']} is already installed natively on Linux — use it directly."
                if native_installed
                else f"{filename} is a {kind_word} (macOS apps do not run natively on Linux), but {native_eq['name']} has a native Linux version. {native_eq['install_hint']}"
            ),
            "steps": (
                [f"Open native {native_eq['name']} directly."]
                if native_installed
                else [native_eq["install_hint"]]
            ),
        }
        compat_route = {
            "applicable": True,
            "installed": extract_installed,
            "layer": extract_tool,
            "honest_note": "macOS binaries inside a .dmg/.pkg cannot run natively on Linux, but any documents, images, or assets inside can be extracted safely.",
            "summary": f"If you need files packed inside {filename}, inspect or extract them safely with {extract_tool}.",
            "steps": [f"Inspect contents of {filename} read-only using {extract_tool}."],
        }
        manual_option = f"Manual option: install native {native_eq['name']} via Flatpak/APT, or run '7z l {filename}' to list files inside the macOS archive."
        plain_summary = (
            f"{filename} is a {kind_word} — macOS binaries do not run natively on Linux, "
            f"but {native_eq['name']} has a native Linux version you can use right away. "
            f"You can also safely extract any documents inside with {extract_tool}."
        )
        return "native", native_route, compat_route, manual_option, plain_summary

    native_route = {
        "available": False,
        "installed": False,
        "handler": "",
        "native_app": None,
        "summary": f"{filename} is a {kind_word}. macOS applications cannot run natively on Linux.",
        "steps": ["Check if the app offers a native Linux version (Flatpak, AppImage, or .deb) or a web version."],
    }
    compat_route = {
        "applicable": True,
        "installed": extract_installed,
        "layer": extract_tool,
        "honest_note": "SiOS is honest about macOS files: macOS executables will not run natively on Linux, but SiOS can safely extract documents, media, or assets stored inside the image.",
        "summary": (
            f"Extract or inspect documents and assets inside {filename} safely using {extract_tool}."
            if extract_installed
            else f"Install 7z (p7zip) or dmg2img on demand to inspect or extract documents inside {filename}."
        ),
        "steps": [
            f"List contents of {filename} read-only with {extract_tool}.",
            "Extract any documents, PDFs, or media into a clean new folder.",
        ],
    }
    manual_option = f"Manual option: run '7z l {filename}' (or 'dmg2img {filename}') in a terminal to inspect files inside, or look for the Linux version of the app."
    plain_summary = (
        f"{filename} is a {kind_word}. macOS apps cannot run natively on Linux, "
        f"but SiOS can safely extract any documents or assets inside using {extract_tool} — or help you find a native Linux equivalent."
    )
    return "extract_or_native", native_route, compat_route, manual_option, plain_summary


def _build_linux_and_general_plan(
    filename: str,
    category: str,
    format_label: str,
    ext: str,
    rt: dict[str, bool],
) -> tuple[str, dict[str, Any], dict[str, Any], str, str]:
    no_compat = {
        "applicable": False,
        "installed": False,
        "layer": "none",
        "honest_note": "No compatibility layer needed — Linux handles this natively.",
        "summary": "Handled natively on Linux.",
        "steps": [],
    }
    if category == "linux_appimage":
        fuse_ok = bool(rt.get("fusermount"))
        native_route = {
            "available": True,
            "installed": True,
            "handler": "AppImage",
            "native_app": filename,
            "summary": (
                f"{filename} is a portable Linux AppImage — mark it executable and launch it directly."
                if fuse_ok
                else f"{filename} is a portable Linux AppImage — launch with --appimage-extract-and-run (works even without FUSE)."
            ),
            "steps": [
                f"Make {filename} executable (chmod +x) with your confirmation.",
                "Run directly (or with --appimage-extract-and-run if FUSE is not present).",
            ],
        }
        manual = f"Manual option: run 'chmod +x {filename} && ./{filename}' in a terminal (or add --appimage-extract-and-run)."
        summary = f"{filename} is a native Linux AppImage. It runs directly on Linux with no compatibility layer needed."
        return "native", native_route, no_compat, manual, summary

    if category == "linux_package_deb":
        has_apt = bool(rt.get("apt") or rt.get("dpkg"))
        native_route = {
            "available": True,
            "installed": has_apt,
            "handler": "apt" if rt.get("apt") else "dpkg",
            "native_app": filename,
            "summary": f"{filename} is a native Debian/Ubuntu package. SiOS can install it via APT after your password approval.",
            "steps": [
                f"Inspect package metadata for {filename} read-only.",
                "Install with APT after explicit admin password confirmation.",
            ],
        }
        manual = f"Manual option: inspect with 'dpkg-deb --info {filename}' or install with 'sudo apt install ./{filename}'."
        summary = f"{filename} is a native Linux .deb package. It installs cleanly via APT after your approval."
        return "native", native_route, no_compat, manual, summary

    if category == "linux_package_rpm":
        has_rpm = bool(rt.get("rpm"))
        native_route = {
            "available": has_rpm,
            "installed": has_rpm,
            "handler": "rpm" if has_rpm else "dpkg",
            "native_app": None,
            "summary": (
                f"{filename} is an RPM Linux package; rpm tools are present to inspect it."
                if has_rpm
                else f"{filename} is an RPM package (for Fedora/openSUSE). On Debian-based SiOS, prefer a .deb, Flatpak, or AppImage version."
            ),
            "steps": ["Prefer the Debian (.deb), Flatpak, or AppImage download of this app when available."],
        }
        manual = f"Manual option: download the .deb or Flatpak build for Debian-based Linux, or inspect {filename} with 'rpm -qip'."
        summary = f"{filename} is an RPM Linux package. On Debian-based SiOS, a .deb, Flatpak, or AppImage build is the cleanest native route."
        return "native", native_route, no_compat, manual, summary

    if category == "linux_flatpak":
        has_fp = bool(rt.get("flatpak"))
        native_route = {
            "available": True,
            "installed": has_fp,
            "handler": "flatpak",
            "native_app": filename,
            "summary": (
                f"{filename} is a sandboxed Flatpak app. Flatpak is ready on this PC."
                if has_fp
                else f"{filename} is a Flatpak app reference. Install Flatpak support first to open it."
            ),
            "steps": [f"Install {filename} using Flatpak after your confirmation."],
        }
        manual = f"Manual option: run 'flatpak install {filename}' in a terminal."
        summary = f"{filename} is a native sandboxed Flatpak package."
        return "native", native_route, no_compat, manual, summary

    if category == "linux_binary":
        native_route = {
            "available": True,
            "installed": True,
            "handler": "native-elf",
            "native_app": filename,
            "summary": f"{filename} is a native Linux binary (ELF). Run it only if you trust where it came from.",
            "steps": [f"Verify {filename} came from a trusted source before running."],
        }
        manual = f"Manual option: inspect with 'file {filename}' and run './{filename}' in a terminal if trusted."
        summary = f"{filename} is a native Linux executable."
        return "native", native_route, no_compat, manual, summary

    if category == "archive":
        handler = (
            "file-roller" if rt.get("file-roller")
            else ("7z" if rt.get("7z") else ("unzip" if (ext == ".zip" and rt.get("unzip")) else ("tar" if rt.get("tar") else "xdg-open")))
        )
        installed = bool(rt.get(handler))
        native_route = {
            "available": True,
            "installed": installed,
            "handler": handler,
            "native_app": None,
            "summary": f"Extract {filename} safely into a new folder using native {handler}.",
            "steps": [
                f"List contents of {filename} first to avoid clutter.",
                f"Extract into a dedicated subfolder using {handler}.",
            ],
        }
        manual = f"Manual option: open {filename} in Files / Archive Manager, or run 'unzip -l {filename}' / '7z l {filename}' in a terminal."
        summary = f"{filename} is a {format_label}. Linux can extract it natively into a clean subfolder using {handler}."
        return "native", native_route, no_compat, manual, summary

    if category == "document":
        if ext == ".pdf":
            handler = "evince" if rt.get("evince") else ("okular" if rt.get("okular") else "xdg-open")
        elif ext in (".docx", ".xlsx", ".pptx", ".odt", ".ods", ".odp", ".rtf"):
            handler = "libreoffice" if rt.get("libreoffice") else "xdg-open"
        else:
            handler = "xdg-open"
        installed = bool(rt.get(handler))
        native_route = {
            "available": True,
            "installed": installed,
            "handler": handler,
            "native_app": None,
            "summary": f"Open {filename} natively with {handler}.",
            "steps": [f"Launch {filename} with {handler}."],
        }
        manual = f"Manual option: double-click {filename} in Files or run '{handler} {filename}' in a terminal."
        summary = f"{filename} is a {format_label}. It opens natively on Linux using {handler}."
        return "native", native_route, no_compat, manual, summary

    if category in ("media", "image"):
        if category == "media":
            handler = "vlc" if rt.get("vlc") else ("mpv" if rt.get("mpv") else "xdg-open")
        else:
            handler = "xdg-open"
        installed = bool(rt.get(handler))
        native_route = {
            "available": True,
            "installed": installed,
            "handler": handler,
            "native_app": None,
            "summary": f"Open {filename} natively with {handler}.",
            "steps": [f"Play or view {filename} with {handler}."],
        }
        manual = f"Manual option: double-click {filename} in Files or run '{handler} {filename}' in a terminal."
        summary = f"{filename} is a {format_label}. It opens natively with {handler}."
        return "native", native_route, no_compat, manual, summary

    if category == "disk_image":
        handler = "file-roller" if rt.get("file-roller") else ("7z" if rt.get("7z") else "xdg-open")
        native_route = {
            "available": True,
            "installed": bool(rt.get(handler)),
            "handler": handler,
            "native_app": None,
            "summary": f"Inspect {filename} read-only with {handler}, or write it to a USB stick using SiOS USB Maker.",
            "steps": [
                f"To browse files inside {filename}, inspect read-only with {handler}.",
                "To make a bootable USB, open SiOS USB Maker and confirm the target drive.",
            ],
        }
        manual = f"Manual option: mount read-only or run '7z l {filename}' to browse contents, or use SiOS USB Maker to flash a USB drive."
        summary = f"{filename} is an ISO disk image. You can browse it natively or flash it safely with SiOS USB Maker."
        return "native", native_route, no_compat, manual, summary

    # Unknown file type
    native_route = {
        "available": False,
        "installed": bool(rt.get("xdg-open")),
        "handler": "xdg-open" if rt.get("xdg-open") else "",
        "native_app": None,
        "summary": f"SiOS does not recognize the format of {filename} yet, so it will not guess blindly.",
        "steps": [
            "Inspect the file safely as plain text or check its metadata with the 'file' command.",
            "If you know which app created it, open it from that app directly.",
        ],
    }
    manual = f"Manual option: run 'file {filename}' in a terminal to see what kind of file it is, or open it with 'xdg-open {filename}'."
    summary = f"{filename} has an unrecognized format. SiOS will not guess blindly — use the manual inspection option or open it in the app that created it."
    return "manual", native_route, no_compat, manual, summary


def plan_open_anything(
    target: str,
    *,
    runtimes: dict[str, bool] | None = None,
) -> dict[str, Any]:
    """Build a strictly read-only, 3-tier plain-English plan for opening any file or installer."""
    raw = str(target or "").strip()
    if not raw:
        return {
            "ok": False,
            "blocked": False,
            "read_only": True,
            "error": "empty_target",
            "plain_summary": "Tell SiOS which file or installer you want to open (for example setup.exe, spotify.dmg, or app.AppImage).",
            "native_route": None,
            "compat_route": None,
            "manual_option": "Provide a filename or path, such as 'sios open-any setup.exe'.",
        }

    # Hard privacy gate BEFORE any stat() or open()
    blocked, why = is_secret_path(raw)
    if blocked:
        return {
            "ok": False,
            "blocked": True,
            "read_only": True,
            "error": "secret_path_blocked",
            "reason": why,
            "target": Path(raw).name,
            "bytes_read": 0,
            "plain_summary": f"Blocked for your privacy: {why}. SiOS never inspects or opens secret or credential files.",
            "native_route": None,
            "compat_route": None,
            "manual_option": "Secret and credential files are protected and cannot be inspected by the Open Anything concierge.",
        }

    filename = Path(raw).name or raw
    ext = _extract_extension(filename)
    exists, header = _read_magic_header_safe(raw)

    magic_cat, magic_label, magic_name = _detect_magic(header, ext)
    ext_cat, ext_label = _EXT_CATEGORIES.get(ext, ("unknown", "Unknown file"))

    if magic_cat is not None:
        category = magic_cat
        format_label = magic_label or ext_label
        detection_method = "magic+extension" if ext_cat != "unknown" else "magic"
    elif ext_cat != "unknown":
        category = ext_cat
        format_label = ext_label
        detection_method = "extension"
    else:
        category = "unknown"
        format_label = "Unknown file"
        detection_method = "unknown"

    rt = detect_local_runtimes(runtimes)
    native_eq = _match_native_equivalent(filename) if category in (
        "windows_executable",
        "windows_installer",
        "macos_disk_image",
        "macos_package",
    ) else None

    if category in ("windows_executable", "windows_installer"):
        rec_tier, native_route, compat_route, manual_option, plain_summary = _build_windows_plan(
            filename, category, rt, native_eq
        )
    elif category in ("macos_disk_image", "macos_package"):
        rec_tier, native_route, compat_route, manual_option, plain_summary = _build_macos_plan(
            filename, category, rt, native_eq
        )
    else:
        rec_tier, native_route, compat_route, manual_option, plain_summary = _build_linux_and_general_plan(
            filename, category, format_label, ext, rt
        )

    file_health = "not_on_disk" if not exists else "ok"
    next_step = manual_option
    if exists:
        head_low = header.lstrip()[:64].lower()
        strict_binary_cats = {
            "windows_executable", "windows_installer", "linux_appimage",
            "linux_package_deb", "linux_package_rpm", "document_pdf",
        }
        if len(header) == 0:
            file_health = "empty"
            rec_tier = "manual"
            next_step = "Download the file again from the original source or check whether the copy finished."
            mac_hint = " Note: macOS .dmg/.pkg apps cannot run on Linux; look for a Linux version instead." if category in ("macos_disk_image", "macos_package") else ""
            plain_summary = f"{filename} is empty (0 bytes), so it cannot be opened yet. Next step: {next_step}{mac_hint}"
        elif (
            category in strict_binary_cats | {"macos_disk_image", "macos_package", "archive"}
            and head_low.startswith((b"<!doctype html", b"<html", b"<head", b"<body"))
        ):
            file_health = "html_download"
            rec_tier = "manual"
            next_step = "Open the download page in your browser and download the actual file again."
            mac_hint = " Note: macOS .dmg/.pkg apps cannot run on Linux; look for a Linux version instead." if category in ("macos_disk_image", "macos_package") else ""
            plain_summary = f"{filename} contains an HTML webpage instead of a valid {format_label}. Next step: {next_step}{mac_hint}"
        elif category in strict_binary_cats and magic_cat is None:
            file_health = "corrupt_header"
            rec_tier = "manual"
            next_step = "Re-download the file from a trusted source and verify it is complete."
            plain_summary = f"{filename} looks damaged or incomplete (its header does not match {format_label}). Next step: {next_step}"

    return {
        "ok": True,
        "blocked": False,
        "read_only": True,
        "target": raw,
        "filename": filename,
        "exists": exists,
        "bytes_read": len(header),
        "file_health": file_health,
        "next_step": next_step,
        "category": category,
        "format_label": format_label,
        "detection_method": detection_method,
        "magic_detected": magic_name,
        "recommended_tier": rec_tier,
        "native_route": native_route,
        "compat_route": compat_route,
        "manual_option": manual_option,
        "plain_summary": plain_summary,
        "runtimes": rt,
    }


def list_supported_formats(*, runtimes: dict[str, bool] | None = None) -> dict[str, Any]:
    """Return supported Open Anything categories and locally detected runtimes."""
    rt = detect_local_runtimes(runtimes)
    installed = sorted(k for k, v in rt.items() if v)
    return {
        "ok": True,
        "read_only": True,
        "categories": [dict(c) for c in _SUPPORTED_CATEGORY_DESCRIPTIONS],
        "native_equivalents_count": len(_NATIVE_LINUX_EQUIVALENTS),
        "runtimes": rt,
        "installed_runtimes": installed,
        "plain_summary": (
            f"Open Anything supports {len(_SUPPORTED_CATEGORY_DESCRIPTIONS)} file categories "
            f"(.exe, .msi, .dmg, .AppImage, .deb, archives, documents, media, and ISOs) "
            f"with {len(installed)} local Linux handlers ready on this PC."
        ),
    }
