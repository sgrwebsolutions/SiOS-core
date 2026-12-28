"""Everyday File Organizer Autopilot (ADR 0071).

Smart folder cleanup, fast 3-stage duplicate finder, EXIF/mtime batch rename,
and safe archive compression — all symlink-safe, path-traversal guarded, and
backed by Rewind checkpoints before moving a single byte.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import tarfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sios.core.atomic import write_atomic_json
from sios.files.index import _classify_ext, _extract_image_meta
from sios.paths import sios_home
from sios.rewind.engine import RewindEngine
from sios.rewind.store import RewindStore


def _safe_within(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def _unique_dest(dest: Path) -> Path:
    if not dest.exists():
        return dest
    stem, suf = dest.stem, dest.suffix
    i = 2
    while True:
        cand = dest.with_name(f"{stem}_{i}{suf}")
        if not cand.exists():
            return cand
        i += 1


def plan_folder_cleanup(folder: Path | str) -> dict[str, Any]:
    """Dry-run plan categorizing top-level files in folder by type (symlink-safe)."""
    from sios.security.guard import is_secret_path

    if is_secret_path(folder)[0]:
        return {"ok": False, "error": "secret_path_blocked", "moves": [], "categories": {}}
    root = Path(folder).resolve()
    if not root.is_dir() or is_secret_path(root)[0]:
        return {"ok": False, "moves": [], "categories": {}}
    moves: list[dict[str, str]] = []
    cats: dict[str, int] = {}
    for item in sorted(root.iterdir()):
        if item.is_symlink() or not item.is_file() or item.name.startswith("."):
            continue
        if is_secret_path(item)[0]:
            continue
        cat = _classify_ext(item.suffix)
        target = root / cat / item.name
        moves.append({"src": str(item), "dst": str(target), "category": cat})
        cats[cat] = cats.get(cat, 0) + 1
    return {"ok": True, "folder": str(root), "count": len(moves), "categories": cats, "moves": moves}


def apply_folder_cleanup(folder: Path | str, *, base_dir: Path | None = None) -> dict[str, Any]:
    """Create a Rewind checkpoint, then organize folder according to plan_folder_cleanup."""
    root = Path(folder).resolve()
    home = Path(base_dir) if base_dir is not None else sios_home()
    plan = plan_folder_cleanup(root)
    if not plan["ok"] or not plan["moves"]:
        return {"ok": True, "moved": 0, "rewind_snapshot_id": "", "moves": []}

    rw = RewindStore(home / "rewind")
    snap = rw.create_snapshot({"folder": root}, trigger="manual", label=f"Clean up {root.name}")

    applied: list[dict[str, str]] = []
    for m in plan["moves"]:
        src = Path(m["src"])
        dst = Path(m["dst"])
        if src.is_symlink() or not src.is_file() or not _safe_within(src, root) or not _safe_within(dst, root):
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        final_dst = _unique_dest(dst)
        from sios.core.file_recovery import snapshot_before_change

        snapshot_before_change(src, reason="folder_cleanup", moved_to=final_dst, base_dir=home)
        shutil.move(str(src), str(final_dst))
        applied.append({"src": str(src), "dst": str(final_dst), "category": m["category"]})

    write_atomic_json(
        home / "files" / "last_cleanup.json",
        {"folder": str(root), "rewind_snapshot_id": snap.id, "moves": applied},
        keep_backup=True,
    )
    return {"ok": True, "moved": len(applied), "rewind_snapshot_id": snap.id, "moves": applied}


def undo_folder_cleanup(folder: Path | str, snapshot_id: str, *, base_dir: Path | None = None) -> dict[str, Any]:
    """Undo a folder cleanup cleanly via SiOS RewindEngine."""
    root = Path(folder).resolve()
    home = Path(base_dir) if base_dir is not None else sios_home()
    rw = RewindStore(home / "rewind")
    eng = RewindEngine(store=rw, roots={"folder": root})
    prev = eng.preview(snapshot_id, scope="folder")
    res = eng.execute(prev)
    # Remove any empty category directories left behind
    for sub in list(root.iterdir()):
        if sub.is_dir() and not sub.is_symlink():
            try:
                if not any(sub.iterdir()):
                    sub.rmdir()
            except OSError:
                pass
    return {"ok": res.ok, "files_restored": res.files_restored, "files_deleted": res.files_deleted, "message": res.message}


def find_duplicates(folder: Path | str) -> dict[str, Any]:
    """Fast 3-stage duplicate finder: size -> 4KB partial SHA-256 -> full SHA-256."""
    root = Path(folder).resolve()
    if not root.is_dir():
        return {"ok": False, "groups": [], "wasted_bytes": 0}

    by_size: dict[int, list[Path]] = {}
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = [d for d in dirnames if not (Path(dirpath) / d).is_symlink() and not d.startswith(".")]
        for fn in filenames:
            fp = Path(dirpath) / fn
            if fp.is_symlink() or not fp.is_file():
                continue
            try:
                sz = fp.stat().st_size
            except OSError:
                continue
            if sz > 0:
                by_size.setdefault(sz, []).append(fp)

    by_partial: dict[tuple[int, str], list[Path]] = {}
    for sz, paths in by_size.items():
        if len(paths) < 2:
            continue
        for fp in paths:
            try:
                with open(fp, "rb") as fh:
                    ph = hashlib.sha256(fh.read(4096)).hexdigest()
                by_partial.setdefault((sz, ph), []).append(fp)
            except OSError:
                continue

    groups: list[dict[str, Any]] = []
    wasted = 0
    for (sz, _), paths in by_partial.items():
        if len(paths) < 2:
            continue
        by_full: dict[str, list[Path]] = {}
        for fp in paths:
            try:
                h = hashlib.sha256()
                with open(fp, "rb") as fh:
                    for chunk in iter(lambda: fh.read(65536), b""):
                        h.update(chunk)
                by_full.setdefault(h.hexdigest(), []).append(fp)
            except OSError:
                continue
        for digest, dups in by_full.items():
            if len(dups) >= 2:
                ordered = sorted(str(p) for p in dups)
                wasted += sz * (len(ordered) - 1)
                groups.append({"sha256": digest, "size": sz, "keep": ordered[0], "duplicates": ordered[1:]})

    return {
        "ok": True,
        "groups": groups,
        "duplicate_count": sum(len(g["duplicates"]) for g in groups),
        "wasted_bytes": wasted,
        "wasted_mb": round(wasted / (1024 * 1024), 4),
    }


def deduplicate_to_trash(
    folder: Path | str,
    *,
    confirm: bool = False,
    base_dir: Path | None = None,
) -> dict[str, Any]:
    """Move confirmed duplicates to a Rewind-recoverable trash directory (never deletes without confirm=True)."""
    root = Path(folder).resolve()
    home = Path(base_dir) if base_dir is not None else sios_home()
    report = find_duplicates(root)
    if not confirm:
        return {"ok": True, "dry_run": True, "moved": 0, **report}

    rw = RewindStore(home / "rewind")
    snap = rw.create_snapshot({"folder": root}, trigger="manual", label=f"Deduplicate {root.name}")
    trash = root / ".sios_trash"
    trash.mkdir(parents=True, exist_ok=True)

    moved: list[dict[str, str]] = []
    for grp in report["groups"]:
        for dup_str in grp["duplicates"]:
            dup = Path(dup_str)
            if dup.is_symlink() or not dup.is_file() or not _safe_within(dup, root):
                continue
            dst = _unique_dest(trash / dup.name)
            from sios.core.file_recovery import snapshot_before_change

            snapshot_before_change(dup, reason="deduplicate_trash", moved_to=dst, base_dir=home)
            shutil.move(str(dup), str(dst))
            moved.append({"src": str(dup), "trash": str(dst)})
    return {"ok": True, "dry_run": False, "moved": len(moved), "rewind_snapshot_id": snap.id, "moved_files": moved}


def plan_batch_rename_by_date(folder: Path | str) -> list[dict[str, str]]:
    """Build collision-safe YYYY-MM-DD_<name> rename plan from EXIF date or mtime."""
    root = Path(folder).resolve()
    if not root.is_dir():
        return []
    plan: list[dict[str, str]] = []
    used: set[str] = set()
    for item in sorted(root.iterdir()):
        if item.is_symlink() or not item.is_file() or item.name.startswith("."):
            continue
        _, _, exif_date = _extract_image_meta(item)
        if not exif_date:
            exif_date = datetime.fromtimestamp(item.stat().st_mtime, tz=timezone.utc).strftime("%Y-%m-%d")
        base_name = item.name if item.name.startswith(exif_date + "_") else f"{exif_date}_{item.name}"
        cand = root / base_name
        i = 2
        while str(cand) in used or (cand.exists() and cand != item):
            cand = root / f"{Path(base_name).stem}_{i}{item.suffix}"
            i += 1
        used.add(str(cand))
        if cand != item:
            plan.append({"src": str(item), "dst": str(cand)})
    return plan


def apply_batch_rename_by_date(folder: Path | str, *, base_dir: Path | None = None) -> dict[str, Any]:
    root = Path(folder).resolve()
    home = Path(base_dir) if base_dir is not None else sios_home()
    plan = plan_batch_rename_by_date(root)
    if not plan:
        return {"ok": True, "renamed": 0, "rewind_snapshot_id": "", "renames": []}
    rw = RewindStore(home / "rewind")
    snap = rw.create_snapshot({"folder": root}, trigger="manual", label=f"Rename by date {root.name}")
    done: list[dict[str, str]] = []
    for entry in plan:
        src, dst = Path(entry["src"]), Path(entry["dst"])
        if src.is_symlink() or not src.is_file() or not _safe_within(src, root) or not _safe_within(dst, root):
            continue
        from sios.core.file_recovery import snapshot_before_change

        snapshot_before_change(src, reason="batch_rename_date", moved_to=dst, base_dir=home)
        src.rename(dst)
        done.append(entry)
    return {"ok": True, "renamed": len(done), "rewind_snapshot_id": snap.id, "renames": done}


def compress_folder_safe(folder: Path | str, output_path: Path | str, *, fmt: str = "zip") -> dict[str, Any]:
    """Safely compress folder into zip or tar.gz, skipping symlinks and enforcing root containment."""
    root = Path(folder).resolve()
    out = Path(output_path).resolve()
    if not root.is_dir():
        return {"ok": False, "reason": "folder_not_found"}
    out.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    if fmt == "tar.gz":
        with tarfile.open(out, "w:gz") as tf:
            for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
                dirnames[:] = [d for d in dirnames if not (Path(dirpath) / d).is_symlink()]
                for fn in filenames:
                    fp = Path(dirpath) / fn
                    if fp.is_symlink() or not fp.is_file() or fp.resolve() == out or not _safe_within(fp, root):
                        continue
                    tf.add(fp, arcname=str(fp.relative_to(root)))
                    count += 1
    else:
        with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
                dirnames[:] = [d for d in dirnames if not (Path(dirpath) / d).is_symlink()]
                for fn in filenames:
                    fp = Path(dirpath) / fn
                    if fp.is_symlink() or not fp.is_file() or fp.resolve() == out or not _safe_within(fp, root):
                        continue
                    zf.write(fp, arcname=str(fp.relative_to(root)))
                    count += 1
    return {"ok": True, "output": str(out), "files": count, "bytes": out.stat().st_size}
