"""Copy-only, size-checked, resumable, undoable file transfer for Old-OS Import (ADR 0027)."""

from __future__ import annotations

import json
import shutil
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from sios import journal
from sios.importer.bookmarks import collect_bookmarks, export_bookmarks_html
from sios.paths import ensure_home, sios_home

DEFAULT_CATEGORIES: tuple[str, ...] = ("Documents", "Pictures", "Music", "Videos", "Desktop")


@dataclass
class SizeHeadsUp:
    categories: list[str]
    file_count: int
    total_bytes: int
    free_bytes: int
    fits_on_disk: bool
    bookmark_count: int
    human_summary: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ImportResult:
    ok: bool
    copied_count: int
    skipped_resumed_count: int
    copied_bytes: int
    bookmarks_imported: int
    manifest_path: str
    summary: str
    created_files: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _fmt_bytes(n: int) -> str:
    val = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024.0 or unit == "TB":
            return f"{val:.1f} {unit}" if unit != "B" else f"{int(val)} B"
        val /= 1024.0
    return f"{n} B"


def estimate_import_size(
    source_home: Path,
    dest_home: Path,
    categories: list[str] | None = None,
    *,
    include_bookmarks: bool = True,
) -> SizeHeadsUp:
    """Compute exact file count & byte size before copying, checking SiOS free disk space."""
    cats = list(categories) if categories is not None else list(DEFAULT_CATEGORIES)
    file_count = 0
    total_bytes = 0
    for cat in cats:
        src_dir = source_home / cat
        if not src_dir.is_dir():
            continue
        for p in src_dir.rglob("*"):
            if p.is_file():
                try:
                    total_bytes += p.stat().st_size
                    file_count += 1
                except OSError:
                    continue
    bm_count = len(collect_bookmarks(source_home)) if include_bookmarks else 0
    dest_home.mkdir(parents=True, exist_ok=True)
    free_bytes = shutil.disk_usage(str(dest_home)).free
    fits = free_bytes > int(total_bytes * 1.05)
    summary = (
        f"Ready to copy {file_count} file(s) ({_fmt_bytes(total_bytes)})"
        + (f" + {bm_count} browser bookmark(s)" if include_bookmarks else "")
        + f". Free space on SiOS: {_fmt_bytes(free_bytes)}."
    )
    if not fits:
        summary += " Warning: not enough free disk space for all selected folders."
    return SizeHeadsUp(
        categories=cats,
        file_count=file_count,
        total_bytes=total_bytes,
        free_bytes=free_bytes,
        fits_on_disk=fits,
        bookmark_count=bm_count,
        human_summary=summary,
    )


def run_file_import(
    source_home: Path,
    dest_home: Path,
    categories: list[str] | None = None,
    *,
    include_bookmarks: bool = True,
    manifest_path: Path | None = None,
) -> ImportResult:
    """Copy selected categories + bookmarks from old OS home to SiOS home.

    Guarantees:
    - Copy ONLY (never moves or alters source_home).
    - Resumable: skips destination files already copied with identical size & mtime.
    - Undoable: writes a manifest of created files and records a journal entry.
    """
    ensure_home()
    cats = list(categories) if categories is not None else list(DEFAULT_CATEGORIES)
    mpath = manifest_path or (sios_home() / "old_os_import_manifest.json")

    prev_created: set[str] = set()
    if mpath.is_file():
        try:
            prev_data = json.loads(mpath.read_text(encoding="utf-8"))
            prev_created = set(prev_data.get("created_files") or [])
        except json.JSONDecodeError:
            prev_created = set()

    copied_count = 0
    skipped_count = 0
    copied_bytes = 0
    created_files: set[str] = set(prev_created)

    for cat in cats:
        src_dir = source_home / cat
        if not src_dir.is_dir():
            continue
        dst_dir = dest_home / cat
        for src in sorted(src_dir.rglob("*")):
            if not src.is_file():
                continue
            rel = src.relative_to(src_dir)
            dst = dst_dir / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            try:
                st_src = src.stat()
            except OSError:
                continue
            # Resume check: if already copied with same size and mtime, skip!
            if dst.is_file():
                try:
                    st_dst = dst.stat()
                    if st_dst.st_size == st_src.st_size and int(st_dst.st_mtime) == int(st_src.st_mtime):
                        skipped_count += 1
                        continue
                except OSError:
                    pass
                # Never overwrite a pre-existing unrelated SiOS file; save with (imported) suffix
                dst = dst.with_name(f"{dst.stem} (from old OS){dst.suffix}")

            shutil.copy2(src, dst)
            copied_count += 1
            copied_bytes += st_src.st_size
            created_files.add(str(dst))

    bookmarks_imported = 0
    if include_bookmarks:
        bms = collect_bookmarks(source_home)
        if bms:
            bm_dest = dest_home / "Documents" / "Imported_Bookmarks.html"
            export_bookmarks_html(bms, bm_dest)
            bookmarks_imported = len(bms)
            created_files.add(str(bm_dest))

    manifest = {
        "source_home": str(source_home),
        "dest_home": str(dest_home),
        "categories": cats,
        "created_files": sorted(created_files),
    }
    mpath.parent.mkdir(parents=True, exist_ok=True)
    mpath.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

    journal.record(
        "old_os_import",
        f"Imported {copied_count} file(s) and {bookmarks_imported} bookmark(s) from {source_home}",
        undo={"type": "goal_step", "sim": False, "op": "remove_files", "files": sorted(created_files)},
    )

    summary = (
        f"Copied {copied_count} file(s) ({_fmt_bytes(copied_bytes)}), "
        f"resumed/skipped {skipped_count}, imported {bookmarks_imported} bookmark(s). "
        "Your old OS files were left untouched."
    )
    return ImportResult(
        ok=True,
        copied_count=copied_count,
        skipped_resumed_count=skipped_count,
        copied_bytes=copied_bytes,
        bookmarks_imported=bookmarks_imported,
        manifest_path=str(mpath),
        summary=summary,
        created_files=sorted(created_files),
    )


def undo_file_import(manifest_path: Path | None = None) -> tuple[int, str]:
    """Remove every file created by an old-OS import without touching pre-existing SiOS files."""
    ensure_home()
    mpath = manifest_path or (sios_home() / "old_os_import_manifest.json")
    if not mpath.is_file():
        return 0, "No old-OS file import manifest found to undo."
    try:
        data = json.loads(mpath.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return 0, "Could not read import manifest."
    removed = 0
    for fp in data.get("created_files") or []:
        p = Path(str(fp))
        if p.is_file():
            p.unlink(missing_ok=True)
            removed += 1
    mpath.unlink(missing_ok=True)
    return removed, f"Undid old-OS file import: removed {removed} imported file(s)."
