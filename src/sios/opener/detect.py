"""Work out what the user wants to open: a file (by magic bytes and
extension) or an app name."""

from __future__ import annotations

import os
import re
import struct
from dataclasses import dataclass, field
from pathlib import Path

from sios.toolkit import resolve_path, user_home

# kind -> human label
LABELS = {
    "windows_exe": "a Windows program",
    "windows_msi": "a Windows installer",
    "windows_dll": "a Windows library",
    "macos_dmg": "a Mac disk image",
    "macos_pkg": "a Mac installer",
    "macos_app": "a Mac app",
    "appimage": "a Linux AppImage program",
    "deb": "a Debian software package",
    "rpm": "an RPM software package",
    "flatpakref": "a Flatpak app reference",
    "android_apk": "an Android app package (.apk)",
    "java_jar": "a Java application (.jar)",
    "linux_elf": "a Linux program",
    "shell_script": "a script",
    "pdf": "a PDF document",
    "text": "a text file",
    "office": "an office document",
    "image": "an image",
    "audio": "an audio file",
    "video": "a video",
    "archive": "an archive",
    "folder": "a folder",
    "web_link": "a web link",
    "unknown": "a file of unknown type",
    "app": "an app",
}

EXT_KIND = {
    ".exe": "windows_exe", ".msi": "windows_msi", ".dll": "windows_dll", ".bat": "windows_exe",
    ".dmg": "macos_dmg", ".pkg": "macos_pkg", ".app": "macos_app",
    ".appimage": "appimage", ".deb": "deb", ".rpm": "rpm", ".flatpakref": "flatpakref",
    ".apk": "android_apk", ".jar": "java_jar",
    ".sh": "shell_script", ".run": "linux_elf",
    ".pdf": "pdf",
    ".txt": "text", ".md": "text", ".log": "text", ".csv": "text", ".json": "text", ".py": "text",
    ".ini": "text", ".cfg": "text", ".yml": "text", ".yaml": "text", ".xml": "text", ".html": "text",
    ".doc": "office", ".docx": "office", ".odt": "office", ".rtf": "office", ".xls": "office",
    ".xlsx": "office", ".ods": "office", ".ppt": "office", ".pptx": "office", ".odp": "office",
    ".jpg": "image", ".jpeg": "image", ".png": "image", ".gif": "image", ".bmp": "image",
    ".webp": "image", ".svg": "image", ".tif": "image", ".tiff": "image", ".heic": "image",
    ".mp3": "audio", ".wav": "audio", ".flac": "audio", ".ogg": "audio", ".m4a": "audio", ".aac": "audio",
    ".mp4": "video", ".mkv": "video", ".avi": "video", ".mov": "video", ".webm": "video", ".wmv": "video",
    ".zip": "archive", ".tar": "archive", ".gz": "archive", ".tgz": "archive", ".bz2": "archive",
    ".xz": "archive", ".7z": "archive", ".rar": "archive",
    ".url": "web_link", ".desktop": "linux_elf",
}

EXECUTABLE_KINDS = {"windows_exe", "windows_msi", "appimage", "linux_elf", "shell_script", "deb", "rpm", "flatpakref", "android_apk", "java_jar"}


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
            subsystem = struct.unpack_from("<H", data, offset + 24 + 68)[0]
            info["subsystem"] = "console" if subsystem == 3 else "gui"
    except (struct.error, IndexError):
        pass
    return info


def sniff(path: Path) -> tuple[str | None, dict[str, str]]:
    """Return (kind from magic bytes or None, details)."""
    try:
        with path.open("rb") as fh:
            head = fh.read(4096)
            size = path.stat().st_size
            tail = b""
            if size >= 512:
                fh.seek(-512, os.SEEK_END)
                tail = fh.read(512)
    except OSError:
        return None, {}
    ext = path.suffix.lower()
    if head.startswith(b"MZ"):
        info = _pe_info(head)
        return ("windows_msi" if ext == ".msi" else "windows_dll" if ext == ".dll" else "windows_exe"), info
    if head.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1") and ext == ".msi":
        return "windows_msi", {}
    if tail.startswith(b"koly") or head.startswith(b"koly"):
        return "macos_dmg", {}
    if head.startswith(b"xar!"):
        return "macos_pkg", {}
    if head.startswith(b"\x7fELF"):
        if len(head) > 10 and head[8:11] == b"AI\x02" or (len(head) > 10 and head[8:10] == b"AI"):
            return "appimage", {}
        return "linux_elf", {}
    if head.startswith(b"!<arch>"):
        return ("deb" if ext == ".deb" or b"debian" in head[:80] else "archive"), {}
    if head.startswith(b"\xed\xab\xee\xdb"):
        return "rpm", {}
    if head.startswith(b"%PDF"):
        return "pdf", {}
    if head.startswith(b"\x89PNG") or head.startswith(b"\xff\xd8\xff") or head[:6] in (b"GIF87a", b"GIF89a") or head.startswith(b"BM"):
        return "image", {}
    if head.startswith(b"ID3") or (len(head) > 1 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0):
        return "audio", {}
    if head.startswith(b"fLaC") or (head.startswith(b"RIFF") and head[8:12] == b"WAVE"):
        return "audio", {}
    if head.startswith(b"OggS"):
        return ("video" if ext in {".ogv"} else "audio"), {}
    if head[4:8] == b"ftyp":
        return ("audio" if ext in {".m4a", ".m4b"} else "video"), {}
    if head.startswith(b"\x1aE\xdf\xa3"):
        return ("audio" if ext == ".weba" else "video"), {}
    if head.startswith(b"RIFF") and head[8:12] == b"AVI ":
        return "video", {}
    if head.startswith(b"7z\xbc\xaf\x27\x1c") or head.startswith(b"Rar!"):
        return "archive", {}
    if head.startswith(b"PK\x03\x04"):
        if ext == ".apk":
            return "android_apk", {}
        if ext == ".jar":
            return "java_jar", {}
        if ext in {".docx", ".xlsx", ".pptx", ".odt", ".ods", ".odp"}:
            return "office", {}
        return "archive", {}
    if head.startswith(b"\x1f\x8b") or head.startswith(b"BZh") or head.startswith(b"\xfd7zXZ"):
        return "archive", {}
    if len(head) > 262 and head[257:262] == b"ustar":
        return "archive", {}
    if head.startswith(b"#!"):
        return "shell_script", {}
    if ext == ".flatpakref" and b"[Flatpak Ref]" in head:
        return "flatpakref", {}
    if head and b"\0" not in head:
        try:
            head.decode("utf-8")
            if ext in EXT_KIND and EXT_KIND[ext] not in {"text"}:
                return EXT_KIND[ext] if EXT_KIND[ext] in {"office", "web_link"} else "text", {}
            return "text", {}
        except UnicodeDecodeError:
            pass
    return None, {}


def _find_file(text: str) -> Path | None:
    """Find an existing file mentioned in the request."""
    candidates = [text.strip().strip("'\"")]
    candidates += re.findall(r"['\"]([^'\"]+)['\"]", text)
    candidates += [tok.strip("'\",?!()") for tok in text.split()]
    for cand in candidates:
        if not cand or cand.lower() in {"this", "that", "it", "open", "run"}:
            continue
        try:
            p = resolve_path(cand)
        except (OSError, RuntimeError):
            continue
        if p.exists():
            return p
        # bare file name: look in common folders
        if "/" not in cand:
            for folder in (Path.cwd(), user_home() / "Downloads", user_home() / "Documents", user_home() / "Desktop"):
                q = folder / cand
                if q.exists():
                    return q.resolve()
    return None


APP_PATTERNS = [
    r"^(?:please\s+)?(?:can you\s+)?(?:open|launch|start|run)\s+(?:the\s+)?(?:app\s+|application\s+|program\s+)?(.+?)[?.!]*$",
    r"^(?:i\s+)?(?:need|want)\s+(?:to\s+(?:use|have|install)\s+)?(.+?)[?.!]*$",
    r"^(?:install|get)\s+(?:me\s+)?(.+?)[?.!]*$",
]


def detect(request: str) -> Target:
    text = (request or "").strip()
    path = _find_file(text)
    if path is not None:
        if path.is_dir():
            kind = "macos_app" if path.suffix.lower() == ".app" else "folder"
            return Target(text, kind, path)
        kind, detail = sniff(path)
        ext_kind = EXT_KIND.get(path.suffix.lower())
        if kind is None:
            kind = ext_kind or "unknown"
        elif ext_kind in {"macos_dmg", "macos_pkg", "appimage", "flatpakref"} and kind in {"archive", "unknown", "text"}:
            kind = ext_kind  # compressed dmgs and text refs: trust the extension
        elif ext_kind == "windows_msi" and kind == "archive":
            kind = "windows_msi"
        target = Target(text, kind, path, detail=detail)
        stem = re.sub(r"[-_ ]+(setup|install(er)?|x64|x86|win64|latest|\d+(\.\d+)*)$", "", path.stem, flags=re.I)
        if kind in {"windows_exe", "windows_msi", "macos_dmg", "macos_pkg", "appimage"} and stem:
            target.app = normalize_app(stem)
        return target
    # Not a file: maybe a missing file name with a known extension.
    m = re.search(r"(\S+\.[A-Za-z0-9]{1,9})\b", text)
    if m and Path(m.group(1)).suffix.lower() in EXT_KIND and not text.lower().startswith(("i need", "i want")):
        return Target(text, "missing", None, app=m.group(1))
    app = text
    for pattern in APP_PATTERNS:
        mm = re.match(pattern, text, re.I)
        if mm:
            app = mm.group(1)
            break
    app = re.sub(r"\b(on|for)\s+(linux|my computer|this computer)\b", "", app, flags=re.I)
    return Target(text, "app", None, app=normalize_app(app) or text)
