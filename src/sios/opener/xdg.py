"""XDG MIME associations and .desktop launcher for 'Any app from a double-click' (ADR 0024)."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

SIOS_OPEN_MIME_TYPES: tuple[str, ...] = (
    "application/x-ms-dos-executable",
    "application/vnd.microsoft.portable-executable",
    "application/x-msi",
    "application/x-iso9660-appimage",
    "application/vnd.appimage",
    "application/vnd.debian.binary-package",
    "application/x-rpm",
    "application/vnd.flatpak.ref",
    "application/x-apple-diskimage",
    "application/vnd.android.package-archive",
    "application/java-archive",
)

DESKTOP_FILENAME = "sios-open.desktop"


def render_desktop_entry(exec_cmd: str = "sios open --yes %f") -> str:
    mimes = ";".join(SIOS_OPEN_MIME_TYPES) + ";"
    return (
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=SiOS Open Anything\n"
        "Comment=Open any app or file automatically on SiOS\n"
        f"Exec={exec_cmd}\n"
        "Icon=sios\n"
        "Terminal=false\n"
        "NoDisplay=true\n"
        f"MimeType={mimes}\n"
        "Categories=System;Utility;\n"
    )


def install_xdg_associations(
    *,
    applications_dir: Path | None = None,
    config_dir: Path | None = None,
    exec_cmd: str = "sios open --yes %f",
) -> dict[str, str]:
    """Install sios-open.desktop and register default MIME associations in mimeapps.list."""
    apps_dir = applications_dir or (Path.home() / ".local" / "share" / "applications")
    cfg_dir = config_dir or (Path.home() / ".config")
    apps_dir.mkdir(parents=True, exist_ok=True)
    cfg_dir.mkdir(parents=True, exist_ok=True)

    desktop_path = apps_dir / DESKTOP_FILENAME
    desktop_path.write_text(render_desktop_entry(exec_cmd=exec_cmd), encoding="utf-8")

    mimeapps = cfg_dir / "mimeapps.list"
    existing_lines: list[str] = []
    if mimeapps.is_file():
        existing_lines = mimeapps.read_text(encoding="utf-8", errors="ignore").splitlines()

    # Ensure [Default Applications] section has all SiOS double-click MIME types
    in_default = False
    has_default_header = False
    seen: set[str] = set()
    out_lines: list[str] = []
    for line in existing_lines:
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            if in_default:
                for mt in SIOS_OPEN_MIME_TYPES:
                    if mt not in seen:
                        out_lines.append(f"{mt}={DESKTOP_FILENAME}")
                        seen.add(mt)
            in_default = stripped == "[Default Applications]"
            if in_default:
                has_default_header = True
            out_lines.append(line)
            continue
        if in_default and "=" in stripped:
            k = stripped.split("=", 1)[0].strip()
            if k in SIOS_OPEN_MIME_TYPES:
                out_lines.append(f"{k}={DESKTOP_FILENAME}")
                seen.add(k)
                continue
        out_lines.append(line)

    if not has_default_header:
        if out_lines and out_lines[-1].strip():
            out_lines.append("")
        out_lines.append("[Default Applications]")
    if not has_default_header or in_default:
        for mt in SIOS_OPEN_MIME_TYPES:
            if mt not in seen:
                out_lines.append(f"{mt}={DESKTOP_FILENAME}")
                seen.add(mt)

    mimeapps.write_text("\n".join(out_lines) + "\n", encoding="utf-8")

    if shutil.which("update-desktop-database") and applications_dir is None:
        subprocess.run(["update-desktop-database", str(apps_dir)], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    return {
        "desktop_file": str(desktop_path),
        "mimeapps_file": str(mimeapps),
        "mime_count": str(len(SIOS_OPEN_MIME_TYPES)),
    }
