"""'Drop Anything' Smart File Action Advisor (ADR 0103).

Given any file path inside allowed user folders (Documents, Downloads, Pictures,
Music, Videos, Desktop), strictly validates through sios.security.guard and returns
2-4 jargon-free 1-click suggested actions backed by sios.core.compat_runner.

Security invariants:
- Strictly dry-run suggestions: NEVER mutates files, installs packages, or runs commands.
- Immediately refuses secret paths, hidden files/folders (.ssh, .config, .env, etc.),
  symlinks to disallowed/secret locations, and paths outside allowed user folders.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

from sios.core.compat_runner import check_compatibility
from sios.security.guard import (
    ALLOWED_USER_HOME_DIRS,
    check_user_file_access,
    has_hidden_component,
    is_secret_path,
)

_SHELL_META_RE = re.compile(r"(?:[;|\x60]|&&|\|\||\$\(|\n|\r)")

_DOCUMENT_EXTS = frozenset({".pdf", ".docx", ".doc", ".odt", ".rtf", ".txt", ".md"})
_DATA_EXTS = frozenset({".csv", ".tsv", ".xlsx", ".xls", ".ods", ".json"})
_ARCHIVE_EXTS = frozenset({".zip", ".tar", ".gz", ".tgz", ".bz2", ".xz", ".7z", ".rar"})
_INSTALLER_EXTS = frozenset({".exe", ".msi", ".dmg", ".pkg", ".appimage", ".deb"})
_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".svg"})
_AUDIO_EXTS = frozenset({".mp3", ".flac", ".wav", ".ogg", ".m4a", ".opus"})
_VIDEO_EXTS = frozenset({".mp4", ".mkv", ".avi", ".mov", ".webm", ".m4v"})


def _human_size(num_bytes: int) -> str:
    val = float(max(0, int(num_bytes)))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024.0 or unit == "TB":
            return f"{int(val)} B" if unit == "B" else f"{val:.1f} {unit}"
        val /= 1024.0
    return f"{int(num_bytes)} B"


def _validate_drop_path(
    raw_path: str,
    *,
    home_dir: Path,
) -> tuple[bool, str, Path | None, str]:
    clean = str(raw_path or "").strip()
    if not clean:
        return False, "Provide a file path inside your standard folders.", None, ""
    if _SHELL_META_RE.search(clean):
        return False, "Refused: file paths cannot contain shell operators.", None, ""

    p_raw = Path(os.path.expanduser(clean))
    blocked, why = is_secret_path(p_raw)
    if blocked:
        return False, f"Refused: {why}.", None, ""

    allowed, req_confirm, access_why = check_user_file_access(
        p_raw,
        operation="read",
        confirmed=False,
        home_dir=home_dir,
    )
    if not allowed or req_confirm:
        return False, f"Refused: {access_why}", None, ""

    try:
        resolved = p_raw.resolve(strict=False)
        real = Path(os.path.realpath(str(p_raw)))
    except OSError:
        return False, "Refused: path could not be resolved safely.", None, ""

    for cand in (resolved, real):
        b2, w2 = is_secret_path(cand)
        if b2:
            return False, f"Refused: {w2}.", None, ""
        try:
            rel = cand.relative_to(home_dir)
        except ValueError:
            return (
                False,
                "Refused: Drop Anything only inspects files inside Documents, Downloads, Pictures, Music, Videos, or Desktop.",
                None,
                "",
            )
        if not rel.parts or rel.parts[0] not in ALLOWED_USER_HOME_DIRS:
            return (
                False,
                "Refused: Drop Anything only inspects files inside Documents, Downloads, Pictures, Music, Videos, or Desktop.",
                None,
                "",
            )
        if has_hidden_component(rel):
            return False, "Refused: hidden files and folders are not allowed here.", None, ""

    current_folder = real.relative_to(home_dir).parts[0]
    return True, "ok", real, current_folder


def _build_actions(
    *,
    ext: str,
    name: str,
    current_folder: str,
    compat_dict: dict[str, Any],
) -> tuple[str, list[dict[str, Any]]]:
    actions: list[dict[str, Any]] = []
    compat_summary = str(compat_dict.get("plain_summary") or "Check the best way to open this file.")
    compat_strategy = str(compat_dict.get("strategy") or "native")

    if ext in _ARCHIVE_EXTS:
        file_kind = "archive"
        actions.append(
            {
                "id": "extract_subfolder",
                "label": "Extract safely into a new subfolder",
                "description": f"Unpack {name} into its own clean folder without cluttering {current_folder}.",
                "kind": "extract",
                "dry_run": True,
            }
        )
        actions.append(
            {
                "id": "inspect_contents",
                "label": "Inspect contents before unpacking",
                "description": "Preview what is inside the archive safely without running anything.",
                "kind": "inspect",
                "dry_run": True,
            }
        )
        if current_folder != "Documents":
            actions.append(
                {
                    "id": "move_documents",
                    "label": "Move to Documents",
                    "description": "Keep this archive organized in your Documents folder.",
                    "kind": "move",
                    "target_folder": "Documents",
                    "dry_run": True,
                }
            )
        return file_kind, actions

    if ext in _INSTALLER_EXTS:
        file_kind = "installer"
        actions.append(
            {
                "id": "open_best_app",
                "label": "Check how to run safely",
                "description": compat_summary,
                "kind": "open",
                "compat_strategy": compat_strategy,
                "dry_run": True,
            }
        )
        actions.append(
            {
                "id": "inspect_contents",
                "label": "Inspect file safety first",
                "description": f"Check real file type and compatibility for {name} before launching.",
                "kind": "inspect",
                "dry_run": True,
            }
        )
        if current_folder != "Downloads":
            actions.append(
                {
                    "id": "move_downloads",
                    "label": "Keep in Downloads",
                    "description": "Store installers neatly in your Downloads folder.",
                    "kind": "move",
                    "target_folder": "Downloads",
                    "dry_run": True,
                }
            )
        return file_kind, actions

    if ext in _IMAGE_EXTS:
        file_kind = "image"
        dest_folder = "Pictures"
    elif ext in _AUDIO_EXTS:
        file_kind = "audio"
        dest_folder = "Music"
    elif ext in _VIDEO_EXTS:
        file_kind = "video"
        dest_folder = "Videos"
    elif ext in _DATA_EXTS:
        file_kind = "spreadsheet_data"
        dest_folder = "Documents"
    elif ext in _DOCUMENT_EXTS:
        file_kind = "document"
        dest_folder = "Documents"
    else:
        file_kind = "file"
        dest_folder = "Documents"

    actions.append(
        {
            "id": "open_best_app",
            "label": "Open with best app",
            "description": compat_summary,
            "kind": "open",
            "compat_strategy": compat_strategy,
            "dry_run": True,
        }
    )
    if current_folder != dest_folder:
        actions.append(
            {
                "id": f"move_{dest_folder.lower()}",
                "label": f"Move to {dest_folder}",
                "description": f"Keep {name} organized inside your {dest_folder} folder.",
                "kind": "move",
                "target_folder": dest_folder,
                "dry_run": True,
            }
        )
    actions.append(
        {
            "id": "inspect_contents",
            "label": "Inspect contents / summary",
            "description": f"View safe details and metadata for {name} without changing anything.",
            "kind": "inspect",
            "dry_run": True,
        }
    )
    return file_kind, actions


def suggest_file_actions(
    path: Path | str,
    *,
    base_dir: Path | str | None = None,
    home_dir: Path | str | None = None,
    hardware: Any | None = None,
    runtimes_override: dict[str, bool] | None = None,
) -> dict[str, Any]:
    """Return 2-4 plain-English dry-run action suggestions for an allowed user file."""
    home = Path(home_dir).resolve() if home_dir is not None else Path.home().resolve()
    raw = str(path or "").strip()
    ok, why, resolved, current_folder = _validate_drop_path(raw, home_dir=home)
    if not ok or resolved is None:
        return {
            "ok": False,
            "blocked": True,
            "dry_run": True,
            "error": why,
            "actions": [],
        }

    ext = resolved.suffix.lower()
    exists = resolved.exists() and resolved.is_file()
    size_bytes = int(resolved.stat().st_size) if exists else 0

    advice = check_compatibility(
        str(resolved),
        base_dir=base_dir,
        home_dir=home,
        hardware=hardware,
        runtimes_override=runtimes_override,
    )
    compat_dict = advice.to_dict() if hasattr(advice, "to_dict") else dict(advice)
    if compat_dict.get("strategy") == "blocked":
        return {
            "ok": False,
            "blocked": True,
            "dry_run": True,
            "error": str(compat_dict.get("plain_summary") or "Refused by security guard."),
            "actions": [],
        }

    file_kind, actions = _build_actions(
        ext=ext,
        name=resolved.name,
        current_folder=current_folder,
        compat_dict=compat_dict,
    )

    size_note = f" ({_human_size(size_bytes)})" if exists else ""
    plain_summary = (
        f"{resolved.name}{size_note} is in {current_folder}. "
        f"Here are {len(actions)} safe things you can do next (nothing was changed)."
    )

    return {
        "ok": True,
        "blocked": False,
        "dry_run": True,
        "path": str(resolved),
        "name": resolved.name,
        "extension": ext,
        "folder": current_folder,
        "exists": exists,
        "size_bytes": size_bytes,
        "size_human": _human_size(size_bytes),
        "file_kind": file_kind,
        "plain_summary": plain_summary,
        "actions": actions[:4],
        "compat": {
            "strategy": compat_dict.get("strategy"),
            "hardware_tier": compat_dict.get("hardware_tier"),
            "hardware_fit": compat_dict.get("hardware_fit"),
            "plain_summary": compat_dict.get("plain_summary"),
            "missing_runtimes": compat_dict.get("missing_runtimes") or [],
        },
    }
