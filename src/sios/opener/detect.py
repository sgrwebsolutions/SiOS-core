"""Work out what the user wants to open: a file (by magic bytes, libmagic
fallback, and extension) or an app name (ADR 0024 + ADR 0039)."""

from __future__ import annotations


class _LazySubprocess:
    """Load subprocess on first attribute access (ADR 0202)."""

    def __getattr__(self, name: str):
        import subprocess as _mod

        return getattr(_mod, name)


subprocess = _LazySubprocess()


class _LazyZipfile:
    """Load zipfile on first attribute access (ADR 0202)."""

    def __getattr__(self, name: str):
        import zipfile as _mod

        return getattr(_mod, name)


zipfile = _LazyZipfile()

import os
import re
import shutil
import struct
from dataclasses import dataclass, field
from pathlib import Path

from sios.opener.security import format_hexdump_preview, inspect_pe_authenticode
from sios.toolkit import resolve_path, user_home

# kind -> human label
LABELS = {
    "windows_exe": "a Windows program",
    "windows_msi": "a Windows installer",
    "windows_dll": "a Windows library",
    "windows_lnk": "a Windows shortcut (.lnk)",
    "windows_script": "a Windows script",
    "macos_dmg": "a Mac disk image",
    "macos_pkg": "a Mac installer",
    "macos_app": "a Mac app",
    "appimage": "a Linux AppImage program",
    "deb": "a Debian software package",
    "rpm": "an RPM software package",
    "snap": "a Snap software package",
    "flatpakref": "a Flatpak app reference",
    "android_apk": "an Android app package (.apk)",
    "java_jar": "a Java application (.jar)",
    "linux_elf": "a Linux program",
    "shell_script": "a script",
    "disk_image": "a disk image (.iso/.img)",
    "font": "a font file",
    "ebook": "an eBook",
    "cad_3d": "a 3D / CAD model",
    "raw_photo": "a RAW camera photo",
    "design_image": "a layered design image (.psd/.xcf)",
    "torrent": "a BitTorrent file",
    "calendar_contact": "a calendar or contact file (.ics/.vcf)",
    "subtitle": "a subtitle file",
    "pdf": "a PDF document",
    "text": "a text file",
    "office": "an office document",
    "image": "an image",
    "audio": "an audio file",
    "video": "a video",
    "archive": "an archive",
    "folder": "a folder",
    "web_link": "a web link",
    "url": "a web link",
    "ambiguous": "multiple matching files",
    "unknown": "a file of unknown type",
    "app": "an app",
}

EXT_KIND = {
    ".exe": "windows_exe", ".msi": "windows_msi", ".dll": "windows_dll",
    ".lnk": "windows_lnk",
    ".bat": "windows_script", ".cmd": "windows_script", ".ps1": "windows_script", ".vbs": "windows_script",
    ".dmg": "macos_dmg", ".pkg": "macos_pkg", ".app": "macos_app",
    ".appimage": "appimage", ".deb": "deb", ".rpm": "rpm", ".snap": "snap", ".flatpakref": "flatpakref",
    ".apk": "android_apk", ".jar": "java_jar",
    ".sh": "shell_script", ".run": "linux_elf", ".bin": "linux_elf",
    ".iso": "disk_image", ".img": "disk_image", ".qcow2": "disk_image", ".vdi": "disk_image", ".vhd": "disk_image",
    ".ttf": "font", ".otf": "font", ".woff": "font", ".woff2": "font",
    ".epub": "ebook", ".mobi": "ebook", ".azw3": "ebook", ".fb2": "ebook",
    ".stl": "cad_3d", ".obj": "cad_3d", ".blend": "cad_3d", ".step": "cad_3d", ".stp": "cad_3d", ".gltf": "cad_3d", ".glb": "cad_3d",
    ".cr2": "raw_photo", ".nef": "raw_photo", ".arw": "raw_photo", ".dng": "raw_photo", ".orf": "raw_photo", ".rw2": "raw_photo",
    ".psd": "design_image", ".xcf": "design_image",
    ".torrent": "torrent",
    ".ics": "calendar_contact", ".vcf": "calendar_contact",
    ".srt": "subtitle", ".vtt": "subtitle", ".ass": "subtitle", ".ssa": "subtitle",
    ".pdf": "pdf",
    ".txt": "text", ".md": "text", ".log": "text", ".csv": "text", ".json": "text", ".py": "text",
    ".ini": "text", ".cfg": "text", ".yml": "text", ".yaml": "text", ".xml": "text", ".html": "text",
    ".doc": "office", ".docx": "office", ".odt": "office", ".rtf": "office", ".xls": "office",
    ".xlsx": "office", ".ods": "office", ".ppt": "office", ".pptx": "office", ".odp": "office",
    ".jpg": "image", ".jpeg": "image", ".png": "image", ".gif": "image", ".bmp": "image",
    ".webp": "image", ".svg": "image", ".tif": "image", ".tiff": "image", ".heic": "image", ".heif": "image",
    ".mp3": "audio", ".wav": "audio", ".flac": "audio", ".ogg": "audio", ".m4a": "audio", ".aac": "audio",
    ".mp4": "video", ".mkv": "video", ".avi": "video", ".mov": "video", ".webm": "video", ".wmv": "video",
    ".zip": "archive", ".tar": "archive", ".gz": "archive", ".tgz": "archive", ".bz2": "archive",
    ".xz": "archive", ".7z": "archive", ".rar": "archive", ".zst": "archive",
    ".url": "web_link", ".desktop": "linux_elf",
}

EXECUTABLE_KINDS = {
    "windows_exe", "windows_msi", "windows_lnk", "windows_script",
    "appimage", "linux_elf", "shell_script", "deb", "rpm", "snap",
    "flatpakref", "android_apk", "java_jar",
}


@dataclass
class Target:
    request: str
    kind: str
    path: Path | None = None
    app: str = ""  # app name for app requests, or app name guessed from a file
    detail: dict[str, str] = field(default_factory=dict)

    @property
    def label(self) -> str:
        return LABELS.get(self.kind, "a file")

    @property
    def name(self) -> str:
        return self.path.name if self.path else self.app

    @property
    def key(self) -> str:
        """Stable recipe key: app name, or file kind plus extension."""
        if self.kind == "app":
            return "app:" + normalize_app(self.app)
        ext = self.path.suffix.lower() if self.path else ""
        if self.app:
            return f"{self.kind}:{normalize_app(self.app)}"
        return f"{self.kind}:{ext}"


def normalize_app(name: str) -> str:
    text = (name or "").strip().strip("'\"").lower()
    text = re.sub(r"\b(the|app|application|program)\b", " ", text)
    text = re.sub(r"[^a-z0-9+#. ]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _pe_info(data: bytes) -> dict[str, str]:
    info: dict[str, str] = {}
    try:
        offset = struct.unpack_from("<I", data, 0x3C)[0]
        if data[offset:offset + 4] == b"PE\0\0":
            machine = struct.unpack_from("<H", data, offset + 4)[0]
            info["arch"] = {0x14C: "x86", 0x8664: "x86-64", 0xAA64: "arm64"}.get(machine, hex(machine))
            opt_off = offset + 24
            magic = struct.unpack_from("<H", data, opt_off)[0]
            info["pe_format"] = "PE32+" if magic == 0x20B else "PE32" if magic == 0x10B else "PE"
            if len(data) > opt_off + 70:
                subsystem = struct.unpack_from("<H", data, opt_off + 68)[0]
                info["subsystem"] = "console" if subsystem == 3 else "gui"
            clr_off = opt_off + (208 if magic == 0x10B else 224 if magic == 0x20B else 0)
            if clr_off > opt_off and len(data) >= clr_off + 8:
                clr_rva, clr_size = struct.unpack_from("<II", data, clr_off)
                if clr_rva > 0 and clr_size > 0:
                    info["dotnet"] = "true"
    except (struct.error, IndexError):
        pass

    if "dotnet" not in info and (b"mscoree.dll" in data.lower() or b"BSJB" in data):
        info["dotnet"] = "true"

    if b"NullsoftInst" in data or b"Nullsoft.NSIS" in data or b"NSIS Error" in data:
        info["installer"] = "nsis"
    elif b"Inno Setup Setup Data" in data or b"Inno Setup Messages" in data:
        info["installer"] = "inno"
    elif b"InstallShield" in data or b"ISSetupStream" in data:
        info["installer"] = "installshield"

    signed, publisher = inspect_pe_authenticode(data)
    info["signed"] = "true" if signed else "false"
    if publisher:
        info["publisher"] = publisher
    return info


def _libmagic_mime(path: Path) -> str:
    """Optional libmagic fallback via file --brief --mime-type when available."""
    if not shutil.which("file"):
        return ""
    try:
        out = subprocess.run(
            ["file", "--brief", "--mime-type", str(path)],
            capture_output=True, text=True, timeout=2, check=False,
        )
        return (out.stdout or "").strip() if out.returncode == 0 else ""
    except Exception:
        return ""


def _inspect_zip_kind(path: Path, ext: str) -> tuple[str, dict[str, str]]:
    """Inspect ZIP-based container formats by internal manifest rather than extension alone."""
    detail: dict[str, str] = {}
    try:
        with zipfile.ZipFile(path) as zf:
            names = set(zf.namelist()[:200])
            if "AndroidManifest.xml" in names:
                return "android_apk", detail
            if "mimetype" in names:
                try:
                    mt = zf.read("mimetype").decode("ascii", errors="ignore").strip()
                    if mt == "application/epub+zip":
                        return "ebook", {"format": "epub"}
                    if mt.startswith("application/vnd.oasis.opendocument."):
                        return "office", detail
                except Exception:
                    pass
            if "META-INF/MANIFEST.MF" in names or ext == ".jar":
                return "java_jar", detail
            if any(n.startswith(("word/", "xl/", "ppt/")) for n in names):
                return "office", detail
            nested = [n for n in names if n.lower().endswith((".zip", ".tar", ".gz", ".7z", ".rar"))]
            if nested:
                detail["nested_archives"] = ",".join(nested[:5])
    except (zipfile.BadZipFile, OSError):
        detail["broken"] = "true"
        detail["broken_reason"] = "corrupt_archive"
    if ext == ".apk":
        return "android_apk", detail
    if ext == ".jar":
        return "java_jar", detail
    if ext == ".epub":
        return "ebook", {"format": "epub"}
    if ext in {".docx", ".xlsx", ".pptx", ".odt", ".ods", ".odp"}:
        return "office", detail
    return "archive", detail


def sniff(path: Path) -> tuple[str | None, dict[str, str]]:
    """Return (kind from magic bytes or None, details)."""
    try:
        with path.open("rb") as fh:
            head = fh.read(65536)
            size = path.stat().st_size
            tail = b""
            if size >= 512:
                fh.seek(-512, os.SEEK_END)
                tail = fh.read(512)
            iso_sig = b""
            if size >= 0x8006:
                fh.seek(0x8001)
                iso_sig = fh.read(5)
    except OSError:
        return None, {}

    ext = path.suffix.lower()
    if size == 0:
        return None, {"empty": "true", "broken": "true", "broken_reason": "empty"}

    _binary_exts = {
        ".exe", ".msi", ".appimage", ".deb", ".rpm", ".dmg", ".pkg",
        ".zip", ".pdf", ".7z", ".rar", ".gz", ".tgz", ".xz", ".bz2", ".iso", ".apk", ".jar",
    }
    head_strip = head.lstrip()[:64].lower()
    if ext in _binary_exts and (
        head_strip.startswith((b"<!doctype html", b"<html", b"<head", b"<body"))
        or (head_strip.startswith(b"<?xml") and b"<error" in head[:256].lower())
    ):
        return None, {"broken": "true", "broken_reason": "html_download"}

    if head.startswith(b"MZ"):
        info = _pe_info(head)
        kind = "windows_msi" if ext == ".msi" else "windows_dll" if ext == ".dll" else "windows_exe"
        return kind, info
    if head.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        if ext == ".msi" or b"Windows Installer" in head or (b"SummaryInformation" in head and ext == ".msi"):
            return "windows_msi", {"installer": "msi"}
        if ext in {".doc", ".xls", ".ppt"}:
            return "office", {}
    if head.startswith(b"\x4c\x00\x00\x00\x01\x14\x02\x00"):
        return "windows_lnk", {}

    if tail.startswith(b"koly") or head.startswith(b"koly"):
        return "macos_dmg", {}
    if head.startswith(b"xar!"):
        return "macos_pkg", {}

    if head.startswith(b"\x7fELF"):
        if (len(head) > 10 and head[8:11] == b"AI\x02") or (len(head) > 10 and head[8:10] == b"AI"):
            return "appimage", {}
        return "linux_elf", {}
    if head.startswith(b"!<arch>"):
        return ("deb" if ext == ".deb" or b"debian" in head[:80] else "archive"), {}
    if head.startswith(b"\xed\xab\xee\xdb"):
        return "rpm", {}
    if head.startswith(b"hsqs") and ext == ".snap":
        return "snap", {}

    if iso_sig == b"CD001":
        return "disk_image", {"format": "iso9660"}
    if head.startswith(b"QFI\xfb"):
        return "disk_image", {"format": "qcow2"}

    if head.startswith(b"\x00\x01\x00\x00\x00") and ext == ".ttf":
        return "font", {"format": "ttf"}
    if head.startswith(b"OTTO"):
        return "font", {"format": "otf"}
    if head.startswith(b"wOFF"):
        return "font", {"format": "woff"}
    if head.startswith(b"wOF2"):
        return "font", {"format": "woff2"}

    if len(head) >= 68 and head[60:68] == b"BOOKMOBI":
        return "ebook", {"format": "mobi"}

    if head.startswith(b"BLENDER"):
        return "cad_3d", {"format": "blender"}
    if head.startswith(b"glTF"):
        return "cad_3d", {"format": "glb"}

    if head.startswith(b"8BPS"):
        return "design_image", {"format": "psd"}
    if head.startswith(b"gimp xcf "):
        return "design_image", {"format": "xcf"}

    if head.startswith((b"II*\x00", b"MM\x00*")):
        if len(head) >= 10 and head[8:10] == b"CR":
            return "raw_photo", {"format": "cr2"}
        if ext in {".cr2", ".nef", ".arw", ".dng", ".orf", ".rw2"}:
            return "raw_photo", {"format": ext.lstrip(".")}

    if head.startswith(b"d8:announce") or (head.startswith(b"d") and b":announce" in head[:64]):
        return "torrent", {}

    if head.startswith(b"%PDF"):
        return "pdf", {}
    if head.startswith(b"\x89PNG") or head.startswith(b"\xff\xd8\xff") or head[:6] in (b"GIF87a", b"GIF89a") or head.startswith(b"BM"):
        return "image", {}
    if head.startswith(b"RIFF") and head[8:12] == b"WEBP":
        return "image", {"format": "webp"}

    if head.startswith(b"ID3") or (len(head) > 1 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0):
        return "audio", {}
    if head.startswith(b"fLaC") or (head.startswith(b"RIFF") and head[8:12] == b"WAVE"):
        return "audio", {}
    if head.startswith(b"OggS"):
        return ("video" if ext in {".ogv"} else "audio"), {}
    if head[4:8] == b"ftyp":
        brand = head[8:12]
        if brand in (b"heic", b"heix", b"hevc", b"mif1", b"msf1") or ext in {".heic", ".heif"}:
            return "image", {"format": "heic"}
        return ("audio" if ext in {".m4a", ".m4b"} else "video"), {}
    if head.startswith(b"\x1aE\xdf\xa3"):
        return ("audio" if ext == ".weba" else "video"), {}
    if head.startswith(b"RIFF") and head[8:12] == b"AVI ":
        return "video", {}

    if head.startswith(b"7z\xbc\xaf\x27\x1c") or head.startswith(b"Rar!"):
        return "archive", {}
    if head.startswith(b"PK\x03\x04"):
        return _inspect_zip_kind(path, ext)
    if head.startswith(b"\x1f\x8b") or head.startswith(b"BZh") or head.startswith(b"\xfd7zXZ") or head.startswith(b"\x28\xb5\x2f\xfd"):
        return "archive", {}
    if len(head) > 262 and head[257:262] == b"ustar":
        return "archive", {}

    if head.startswith(b"#!"):
        return "shell_script", {}
    if ext == ".flatpakref" and b"[Flatpak Ref]" in head:
        return "flatpakref", {}
    if head.startswith(b"BEGIN:VCALENDAR") or head.startswith(b"BEGIN:VCARD"):
        return "calendar_contact", {"format": "ics" if b"VCALENDAR" in head[:32] else "vcf"}
    if head.startswith(b"WEBVTT"):
        return "subtitle", {"format": "vtt"}
    if head.startswith(b"solid ") and ext == ".stl":
        return "cad_3d", {"format": "stl"}

    if head and b"\0" not in head:
        try:
            text_head = head.decode("utf-8")
            if ext in {".bat", ".cmd", ".ps1", ".vbs"}:
                return "windows_script", {}
            if ext in {".srt", ".ass", ".ssa"} or re.match(r"^\s*1\r?\n\d{2}:\d{2}:\d{2},\d{3}\s*-->", text_head):
                return "subtitle", {"format": ext.lstrip(".") or "srt"}
            if ext in {".obj", ".step", ".stp"}:
                return "cad_3d", {"format": ext.lstrip(".")}
            if ext in EXT_KIND and EXT_KIND[ext] not in {"text"}:
                return EXT_KIND[ext] if EXT_KIND[ext] in {"office", "web_link", "calendar_contact", "subtitle"} else "text", {}
            return "text", {}
        except UnicodeDecodeError:
            pass

    mime = _libmagic_mime(path)
    if mime and mime not in ("application/octet-stream", "inode/x-empty"):
        return None, {"mime": mime}

    return None, {}


def _extract_url(text: str) -> str | None:
    m = re.search(r"https?://[^\s<>'\"\)]+", text or "", re.IGNORECASE)
    if not m:
        return None
    return m.group(0).rstrip(".,;:!?")


def inspect_windows_compatibility(path: Path) -> dict[str, str]:
    """Inspect a Windows .exe/.msi/.sys for known unsupported Wine cases.

    Returns {} when compatible/unknown, or {category, detail, message, next_step}
    for kernel anti-cheat, Windows kernel drivers, or admin system-service installers.
    """
    name = path.name
    low_name = name.lower()
    ext = path.suffix.lower()
    try:
        blob = path.read_bytes()[: 2 * 1024 * 1024]
    except OSError:
        return {}
    low_blob = blob.lower()

    anticheat_markers = (
        (b"vgk.sys", "Riot Vanguard kernel anti-cheat"),
        (b"riot vanguard", "Riot Vanguard kernel anti-cheat"),
        (b"easyanticheat.sys", "Easy Anti-Cheat kernel driver"),
        (b"easyanticheat_eos", "Easy Anti-Cheat"),
        (b"bedaisy.sys", "BattlEye kernel anti-cheat"),
        (b"battleye", "BattlEye anti-cheat"),
        (b"faceit.sys", "FACEIT kernel anti-cheat"),
        (b"ricochet", "Ricochet kernel anti-cheat"),
        (b"mhyprot", "kernel anti-cheat driver"),
        (b"xhunter1.sys", "XIGNCODE3 kernel anti-cheat"),
        (b"gameguard", "nProtect GameGuard anti-cheat"),
    )
    for tok, label in anticheat_markers:
        if tok in low_blob or tok.decode("ascii", errors="ignore") in low_name:
            return {
                "category": "kernel_anticheat",
                "detail": label,
                "message": f"{name} uses {label}, which cannot run under Wine on Linux.",
                "next_step": "Check if a native Linux or Steam/Proton-verified version exists, or run it on Windows.",
            }

    pe_subsystem = 0
    if blob.startswith(b"MZ") and len(blob) >= 0x40:
        try:
            pe_off = struct.unpack_from("<I", blob, 0x3C)[0]
            if pe_off + 24 + 70 <= len(blob) and blob[pe_off : pe_off + 4] == b"PE\x00\x00":
                pe_subsystem = struct.unpack_from("<H", blob, pe_off + 24 + 68)[0]
        except struct.error:
            pe_subsystem = 0

    driver_markers = (b"ntoskrnl.exe", b"hal.dll", b"wdfldr.sys", b"fltmgr.sys", b"ndis.sys")
    if ext == ".sys" or pe_subsystem == 1 or any(tok in low_blob for tok in driver_markers):
        detail = "Windows kernel driver (.sys / native subsystem)"
        return {
            "category": "kernel_driver",
            "detail": detail,
            "message": f"{name} is a {detail}, which cannot run on Linux.",
            "next_step": "Linux already includes most hardware drivers; check Devices in Control Center or look for a Linux driver package.",
        }

    admin_svc_markers = (b"vssadmin", b"bcdedit", b"wuauserv", b"winmgmt", b"bitlocker")
    has_sc_create = (b"sc.exe create" in low_blob or b"sc create" in low_blob) and b"start= auto" in low_blob
    has_scm_driver = (
        (b"createservicew" in low_blob or b"createservicea" in low_blob)
        and b"requireadministrator" in low_blob
        and b"system32\\drivers" in low_blob
    )
    if any(tok in low_blob for tok in admin_svc_markers) or has_sc_create or has_scm_driver:
        return {
            "category": "admin_service",
            "detail": "Windows administrator system services",
            "message": f"{name} requires Windows administrator system services that are not available under Wine.",
            "next_step": "Look for a portable/user-space version of this app or a native Linux / Flatpak equivalent.",
        }

    return {}


def _search_folders(home_dir: Path | str | None = None) -> list[Path]:
    home = Path(home_dir) if home_dir is not None else user_home()
    folders: list[Path] = []
    seen: set[str] = set()
    for folder in (Path.cwd(), home / "Downloads", home / "Documents", home / "Desktop", home / "Pictures", home):
        try:
            key = str(folder.resolve())
        except OSError:
            key = str(folder)
        if key not in seen:
            seen.add(key)
            folders.append(folder)
    return folders


def find_matching_files(text: str, *, home_dir: Path | str | None = None) -> list[Path]:
    """Find matching existing files for a request, skipping secret paths on bare-name searches."""
    from sios.security.guard import is_secret_path

    raw = (text or "").strip()
    candidates = [raw.strip("'\"")]
    candidates += re.findall(r"['\"]([^'\"]+)['\"]", raw)
    candidates += [tok.strip("'\",?!()") for tok in raw.split()]

    seen_cands: set[str] = set()
    for cand in candidates:
        if not cand or cand in seen_cands:
            continue
        seen_cands.add(cand)
        if cand.lower() in {"this", "that", "it", "open", "run", "launch", "start", "extract", "install"}:
            continue
        if cand.lower().startswith(("http://", "https://")):
            continue

        # Explicit path (contains path separator or starts with ~) — resolve directly
        # so secret-path guards in Opener can explicitly refuse it.
        if "/" in cand or cand.startswith("~"):
            try:
                p = resolve_path(cand)
            except (OSError, RuntimeError):
                continue
            if p.exists():
                return [p]
            continue

        # Bare filename: search CWD first for exact match, then common user folders safely.
        matches: list[Path] = []
        seen_paths: set[str] = set()
        for folder in _search_folders(home_dir):
            if not folder.is_dir():
                continue
            q = folder / cand
            if q.exists():
                try:
                    rq = q.resolve()
                except OSError:
                    rq = q
                blocked, _ = is_secret_path(rq)
                if blocked:
                    continue
                sk = str(rq)
                if sk not in seen_paths:
                    seen_paths.add(sk)
                    matches.append(rq)
        if not matches:
            # Case-insensitive fallback in common user folders (skipping secret paths)
            cand_low = cand.lower()
            for folder in _search_folders(home_dir):
                if not folder.is_dir():
                    continue
                try:
                    for entry in folder.iterdir():
                        if entry.name.lower() == cand_low:
                            try:
                                rq = entry.resolve()
                            except OSError:
                                rq = entry
                            blocked, _ = is_secret_path(rq)
                            if blocked:
                                continue
                            sk = str(rq)
                            if sk not in seen_paths:
                                seen_paths.add(sk)
                                matches.append(rq)
                except OSError:
                    continue
        if matches:
            return matches
    return []


def _find_file(text: str) -> Path | None:
    """Find an existing file mentioned in the request."""
    matches = find_matching_files(text)
    return matches[0] if matches else None


APP_PATTERNS = [
    r"^(?:please\s+)?(?:can you\s+)?(?:open|launch|start|run)\s+(?:the\s+)?(?:app\s+|application\s+|program\s+)?(.+?)[?.!]*$",
    r"^(?:i\s+)?(?:need|want)\s+(?:to\s+(?:use|have|install)\s+)?(.+?)[?.!]*$",
    r"^(?:install|get)\s+(?:me\s+)?(.+?)[?.!]*$",
]


def detect(request: str, *, home_dir: Path | str | None = None) -> Target:
    text = (request or "").strip()
    url = _extract_url(text)
    if url:
        return Target(text, "url", None, app=url, detail={"url": url})

    matches = find_matching_files(text, home_dir=home_dir)
    if len(matches) > 1:
        return Target(
            text,
            "ambiguous",
            None,
            app=matches[0].name,
            detail={"matches": "\n".join(str(p) for p in matches[:8])},
        )
    path = matches[0] if matches else None
    if path is not None:
        if path.is_dir():
            kind = "macos_app" if path.suffix.lower() == ".app" else "folder"
            detail: dict[str, str] = {}
            app_guess = ""
            if kind == "macos_app":
                app_guess = normalize_app(path.stem)
                plist = path / "Contents" / "Info.plist"
                if plist.is_file():
                    try:
                        pt = plist.read_text(errors="ignore")
                        m = re.search(r"<key>CFBundle(?:Display)?Name</key>\s*<string>([^<]+)</string>", pt)
                        if m:
                            app_guess = normalize_app(m.group(1))
                            detail["bundle_name"] = m.group(1).strip()
                    except OSError:
                        pass
            return Target(text, kind, path, app=app_guess, detail=detail)

        kind, detail = sniff(path)
        ext = path.suffix.lower()
        ext_kind = EXT_KIND.get(ext)
        if kind is None:
            kind = ext_kind or "unknown"
            if detail.get("broken") != "true" and ext_kind in {
                "windows_exe", "windows_msi", "appimage", "deb", "rpm", "pdf", "macos_pkg",
            }:
                detail["broken"] = "true"
                detail["broken_reason"] = "corrupt_header"
            elif detail.get("broken") != "true" and ext_kind == "macos_dmg":
                try:
                    if path.stat().st_size < 512:
                        detail["broken"] = "true"
                        detail["broken_reason"] = "corrupt_header"
                except OSError:
                    pass
        elif ext_kind == "appimage" and kind == "text":
            kind = "appimage"
            detail["broken"] = "true"
            detail["broken_reason"] = "corrupt_header"
        elif ext_kind in {"macos_dmg", "macos_pkg", "appimage", "flatpakref"} and kind in {"archive", "unknown", "text"}:
            if ext_kind in {"macos_dmg", "macos_pkg"} and kind == "text":
                detail["broken"] = "true"
                detail["broken_reason"] = "corrupt_header"
            kind = ext_kind
        elif ext_kind == "windows_msi" and kind == "archive":
            kind = "windows_msi"
        elif ext_kind and ext_kind != kind:
            detail["mislabeled"] = "true"
            detail["claimed_ext"] = ext
            detail["claimed_kind"] = ext_kind

        if kind == "unknown":
            detail["hexdump"] = format_hexdump_preview(path, 128)

        target = Target(text, kind, path, detail=detail)
        stem = re.sub(
            r"[-_ ]+(setup|install(er)?|x64|x86|win64|mac|macos|darwin|universal|arm64|latest|\d+(\.\d+)*)$",
            "",
            path.stem,
            flags=re.I,
        )
        if kind in {"windows_exe", "windows_msi", "macos_dmg", "macos_pkg", "appimage"} and stem:
            target.app = normalize_app(stem)
        return target

    m = re.search(r"(\S+\.(?:tar\.gz|tar\.bz2|tar\.xz|[A-Za-z0-9]{1,10}))\b", text)
    if m:
        cand_name = m.group(1)
        suf = ".tar.gz" if cand_name.lower().endswith(".tar.gz") else Path(cand_name).suffix.lower()
        if (suf in EXT_KIND or suf == ".tar.gz") and not text.lower().startswith(("i need", "i want")):
            return Target(text, "missing", None, app=cand_name)
    app = text
    for pattern in APP_PATTERNS:
        mm = re.match(pattern, text, re.I)
        if mm:
            app = mm.group(1)
            break
    app = re.sub(r"\b(on|for)\s+(linux|my computer|this computer)\b", "", app, flags=re.I)
    return Target(text, "app", None, app=normalize_app(app) or text)
