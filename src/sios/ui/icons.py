"""SiOS Breath evolved custom SVG icon registry."""

from __future__ import annotations

from pathlib import Path

ICONS_DIR = Path(__file__).resolve().parent / "assets" / "icons"

FOLDER_ICONS: dict[str, str] = {
    "Documents": "folder-documents.svg",
    "Photos": "folder-photos.svg",
    "Music": "folder-music.svg",
    "Downloads": "folder-downloads.svg",
    "Videos": "folder-videos.svg",
    "Games": "folder-games.svg",
}

EXTRA_FOLDER_ICONS: dict[str, str] = {
    "Home": "folder-home.svg",
    "Generic": "folder-generic.svg",
}

FILE_ICONS: dict[str, str] = {
    "pdf": "file-pdf.svg",
    "image": "file-image.svg",
    "app": "file-app.svg",
    "audio": "file-audio.svg",
    "video": "file-video.svg",
    "archive": "file-archive.svg",
    "doc": "file-doc.svg",
    "code": "file-code.svg",
    "generic": "file-generic.svg",
}

SYSTEM_ICONS: dict[str, str] = {
    "wifi": "icon-wifi.svg",
    "bluetooth": "icon-bluetooth.svg",
    "sound": "icon-sound.svg",
    "brightness": "icon-brightness.svg",
    "display": "icon-display.svg",
    "keyboard": "icon-keyboard.svg",
    "search": "icon-search.svg",
    "windows": "icon-windows.svg",
    "notifications": "icon-notifications.svg",
    "apps": "icon-apps.svg",
    "settings": "icon-settings.svg",
    "terminal": "icon-terminal.svg",
}

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".svg"}
APP_EXTS = {".exe", ".msi", ".appimage", ".deb", ".rpm", ".dmg", ".apk", ".jar", ".desktop", ".sh"}
AUDIO_EXTS = {".mp3", ".flac", ".wav", ".ogg", ".opus", ".m4a", ".aac"}
VIDEO_EXTS = {".mp4", ".mkv", ".mov", ".webm", ".avi", ".m4v"}
ARCHIVE_EXTS = {".zip", ".7z", ".rar", ".tar", ".gz", ".xz", ".bz2", ".zst"}
DOC_EXTS = {".docx", ".doc", ".odt", ".rtf", ".xlsx", ".ods", ".pptx", ".odp"}
CODE_EXTS = {".py", ".js", ".ts", ".json", ".yaml", ".yml", ".toml", ".c", ".cpp", ".go", ".rs", ".html", ".css"}


def icon_path(name: str) -> Path:
    return ICONS_DIR / name


def folder_icon_path(folder_label: str) -> Path:
    if folder_label in FOLDER_ICONS:
        return icon_path(FOLDER_ICONS[folder_label])
    if folder_label in EXTRA_FOLDER_ICONS:
        return icon_path(EXTRA_FOLDER_ICONS[folder_label])
    return icon_path(EXTRA_FOLDER_ICONS["Generic"])


def system_icon_path(key: str) -> Path:
    return icon_path(SYSTEM_ICONS.get(key, SYSTEM_ICONS["settings"]))


def file_icon_path(path: Path | str) -> Path:
    p = Path(path)
    if p.is_dir():
        return folder_icon_path(p.name)
    ext = p.suffix.lower()
    if ext == ".pdf":
        return icon_path(FILE_ICONS["pdf"])
    if ext in IMAGE_EXTS:
        return icon_path(FILE_ICONS["image"])
    if ext in APP_EXTS:
        return icon_path(FILE_ICONS["app"])
    if ext in AUDIO_EXTS:
        return icon_path(FILE_ICONS["audio"])
    if ext in VIDEO_EXTS:
        return icon_path(FILE_ICONS["video"])
    if ext in ARCHIVE_EXTS:
        return icon_path(FILE_ICONS["archive"])
    if ext in DOC_EXTS:
        return icon_path(FILE_ICONS["doc"])
    if ext in CODE_EXTS:
        return icon_path(FILE_ICONS["code"])
    return icon_path(FILE_ICONS["generic"])
