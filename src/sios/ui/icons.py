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

FILE_ICONS: dict[str, str] = {
    "pdf": "file-pdf.svg",
    "image": "file-image.svg",
    "app": "file-app.svg",
    "generic": "file-generic.svg",
}

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".svg"}
APP_EXTS = {".exe", ".msi", ".appimage", ".deb", ".dmg", ".desktop", ".sh"}


def icon_path(name: str) -> Path:
    return ICONS_DIR / name


def folder_icon_path(folder_label: str) -> Path:
    return icon_path(FOLDER_ICONS.get(folder_label, "folder-documents.svg"))


def file_icon_path(path: Path | str) -> Path:
    ext = Path(path).suffix.lower()
    if ext == ".pdf":
        return icon_path(FILE_ICONS["pdf"])
    if ext in IMAGE_EXTS:
        return icon_path(FILE_ICONS["image"])
    if ext in APP_EXTS:
        return icon_path(FILE_ICONS["app"])
    return icon_path(FILE_ICONS["generic"])
