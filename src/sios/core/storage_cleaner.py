"""Plain-English Safe Storage Cleanup Assistant with Reversible Trash Staging (ADR 0103).

Security & safety invariants:
- Scans ONLY allowlisted user folders (Documents, Downloads, Pictures, Music, Videos, Desktop)
  validated via sios.security.guard, plus safe non-secret temp/cache paths
  (SIOS_HOME/cache and ~/.cache/thumbnails when present).
- NEVER touches hidden folders, dotfiles, symlinks, .ssh, .gnupg, .config, SIOS_HOME/security,
  or any path blocked by is_secret_path / check_user_file_access.
- NEVER permanently unlinks user files: clean_items() stages selected items into
  SIOS_HOME/trash/<batch_id>/ with an atomic manifest.json for one-click undo.
- undo_cleanup() restores files to their exact original paths and refuses to overwrite
  any newer file that already exists at the destination.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sios.core.atomic import write_atomic_json
from sios.paths import sios_home
from sios.security.guard import (
    ALLOWED_USER_HOME_DIRS,
    check_user_file_access,
    has_hidden_component,
    is_secret_path,
)

DEFAULT_LARGE_THRESHOLD_BYTES = 50 * 1024 * 1024  # 50 MB
_SAFE_TEMP_EXTENSIONS = frozenset({".tmp", ".bak", ".part", ".crdownload", ".download"})
_BATCH_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{2,80}$")
_MAX_SCAN_FILES = 5000
_MAX_CANDIDATES = 200


def format_bytes(num_bytes: int) -> str:
    """Format a byte count in plain, human-friendly units."""
    value = max(0, int(num_bytes))
    if value < 1024:
        return f"{value} B"
    for unit in ("KB", "MB", "GB", "TB"):
        value_f = value / 1024.0
        if value_f < 1024.0 or unit == "TB":
            return f"{value_f:.1f} {unit}"
        value = int(value_f)
    return f"{num_bytes} B"


def _human_size(num_bytes: int) -> str:
    val = float(max(0, int(num_bytes)))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024.0 or unit == "TB":
            return f"{int(val)} B" if unit == "B" else f"{val:.1f} {unit}"
        val /= 1024.0
    return f"{int(num_bytes)} B"


def _resolve_base_and_home(
    base_dir: Path | str | None,
    home_dir: Path | str | None,
) -> tuple[Path, Path]:
    base = Path(base_dir).resolve() if base_dir is not None else sios_home().resolve()
    home = Path(home_dir).resolve() if home_dir is not None else Path.home().resolve()
    return base, home


def _trash_root(base_dir: Path) -> Path:
    return base_dir / "trash"


def _last_scan_path(base_dir: Path) -> Path:
    return _trash_root(base_dir) / "last_scan.json"


def _safe_cache_roots(base_dir: Path, home_dir: Path) -> list[tuple[str, Path]]:
    roots: list[tuple[str, Path]] = []
    sios_cache = (base_dir / "cache").resolve()
    roots.append(("SiOS cache", sios_cache))
    thumbs = home_dir / ".cache" / "thumbnails"
    try:
        if thumbs.exists() and thumbs.is_dir() and not thumbs.is_symlink():
            roots.append(("Thumbnails cache", thumbs.resolve()))
    except OSError:
        pass
    return roots


def _is_under_root(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _validate_cleanable_path(
    raw_path: Path | str,
    *,
    base_dir: Path,
    home_dir: Path,
) -> tuple[bool, bool, str, Path | None]:
    """Validate whether a file path is strictly safe to scan/stage for cleanup.

    Returns (ok, blocked_secret_or_policy, reason, resolved_path).
    """
    text = str(raw_path or "").strip()
    if not text:
        return False, True, "Empty file path.", None

    p_raw = Path(os.path.expanduser(text))
    if p_raw.is_symlink():
        return False, True, "Refused: symbolic links are never touched by Safe Storage Cleanup.", None

    blocked_secret, secret_why = is_secret_path(p_raw)
    if blocked_secret:
        return False, True, f"Refused: {secret_why}.", None

    try:
        resolved = p_raw.resolve(strict=False)
        real = Path(os.path.realpath(str(p_raw)))
    except OSError:
        return False, True, "Refused: path could not be resolved safely.", None

    if resolved != real:
        return False, True, "Refused: symlinked path component is not allowed in Safe Storage Cleanup.", None

    blocked_real, real_why = is_secret_path(real)
    if blocked_real:
        return False, True, f"Refused: {real_why}.", None

    # Check if inside one of the two explicit safe non-secret cache roots
    for _label, cache_root in _safe_cache_roots(base_dir, home_dir):
        if _is_under_root(real, cache_root) and real != cache_root:
            # Ensure no symlink in parent chain inside cache_root
            rel = real.relative_to(cache_root)
            if has_hidden_component(rel):
                return False, True, "Refused: hidden files inside cache folders are skipped.", None
            return True, False, "ok", real

    # Otherwise MUST pass allowlist-first user file access unprompted
    allowed, req_confirm, why = check_user_file_access(
        p_raw,
        operation="move",
        confirmed=False,
        home_dir=home_dir,
    )
    if not allowed or req_confirm:
        return False, True, f"Refused: {why}", None

    # Double-check relative to home_dir: must be inside ALLOWED_USER_HOME_DIRS and no hidden parts
    try:
        rel_home = real.relative_to(home_dir)
    except ValueError:
        return (
            False,
            True,
            "Refused: Safe Storage Cleanup only touches your standard user folders and safe cache.",
            None,
        )
    if not rel_home.parts or rel_home.parts[0] not in ALLOWED_USER_HOME_DIRS:
        return False, True, "Refused: folder is outside the standard user folders.", None
    if has_hidden_component(rel_home):
        return False, True, "Refused: hidden files and folders are never touched by Safe Storage Cleanup.", None

    return True, False, "ok", real


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _make_item_id(resolved_path: Path) -> str:
    digest = hashlib.sha256(str(resolved_path).encode("utf-8")).hexdigest()[:12]
    return f"item-{digest}"


def _walk_safe_files(
    root: Path,
    *,
    base_dir: Path,
    home_dir: Path,
    folder_label: str,
    is_cache: bool,
    limit: int,
) -> list[dict[str, Any]]:
    collected: list[dict[str, Any]] = []
    if not root.exists() or not root.is_dir() or root.is_symlink():
        return collected

    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        cur_dir = Path(dirpath)
        # Prune hidden directories and symlinks in-place
        kept_dirs: list[str] = []
        for dname in sorted(dirnames):
            if dname.startswith("."):
                continue
            cand_dir = cur_dir / dname
            if cand_dir.is_symlink():
                continue
            blocked, _ = is_secret_path(cand_dir)
            if blocked:
                continue
            kept_dirs.append(dname)
        dirnames[:] = kept_dirs

        for fname in sorted(filenames):
            if len(collected) >= limit:
                return collected
            if fname.startswith("."):
                continue
            cand = cur_dir / fname
            if cand.is_symlink():
                continue
            ok, _blocked, _why, resolved = _validate_cleanable_path(
                cand,
                base_dir=base_dir,
                home_dir=home_dir,
            )
            if not ok or resolved is None:
                continue
            try:
                st = resolved.stat()
            except OSError:
                continue
            if not os.path.isfile(resolved):
                continue
            collected.append(
                {
                    "path": resolved,
                    "name": resolved.name,
                    "folder": folder_label,
                    "size_bytes": int(st.st_size),
                    "mtime": float(st.st_mtime),
                    "is_cache": is_cache,
                }
            )
    return collected


def _disk_usage_summary(home_dir: Path) -> dict[str, Any]:
    target = home_dir if home_dir.exists() else Path("/")
    try:
        usage = shutil.disk_usage(str(target))
    except OSError:
        usage = shutil.disk_usage("/")
    total = max(1, int(usage.total))
    used = max(0, int(usage.used))
    free = max(0, int(usage.free))
    used_pct = round((used / total) * 100.0, 1)
    summary = (
        f"Your disk is {used_pct:.1f}% full "
        f"({_human_size(free)} free out of {_human_size(total)})."
    )
    return {
        "total_bytes": total,
        "used_bytes": used,
        "free_bytes": free,
        "used_percent": used_pct,
        "total_human": _human_size(total),
        "used_human": _human_size(used),
        "free_human": _human_size(free),
        "summary": summary,
    }


def list_trash_batches(base_dir: Path | str | None = None) -> list[dict[str, Any]]:
    """List reversible cleanup trash batches available for one-click undo."""
    base = Path(base_dir).resolve() if base_dir is not None else sios_home().resolve()
    troot = _trash_root(base)
    if not troot.exists() or not troot.is_dir():
        return []

    batches: list[dict[str, Any]] = []
    for child in sorted(troot.iterdir(), reverse=True):
        if not child.is_dir() or child.is_symlink():
            continue
        manifest_file = child / "manifest.json"
        if not manifest_file.is_file():
            continue
        try:
            data = json.loads(manifest_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        items = data.get("items") if isinstance(data.get("items"), list) else []
        status = str(data.get("status") or "staged")
        total_bytes = int(data.get("total_bytes") or 0)
        restorable_count = sum(
            1
            for it in items
            if isinstance(it, dict)
            and it.get("staged_name")
            and (child / str(it["staged_name"])).exists()
        )
        batches.append(
            {
                "batch_id": str(data.get("batch_id") or child.name),
                "created_at": str(data.get("created_at") or ""),
                "restored_at": str(data.get("restored_at") or ""),
                "status": status,
                "item_count": len(items),
                "restorable_count": restorable_count,
                "restorable": restorable_count > 0 and status in ("staged", "partial"),
                "total_bytes": total_bytes,
                "total_human": _human_size(total_bytes),
            }
        )
    batches.sort(key=lambda b: b.get("created_at", ""), reverse=True)
    return batches


def scan_storage(
    *,
    base_dir: Path | str | None = None,
    home_dir: Path | str | None = None,
    large_threshold_bytes: int = DEFAULT_LARGE_THRESHOLD_BYTES,
) -> dict[str, Any]:
    """Scan disk usage and safe cleanup candidates strictly inside allowed user folders & safe cache."""
    base, home = _resolve_base_and_home(base_dir, home_dir)
    threshold = max(1, int(large_threshold_bytes))
    disk = _disk_usage_summary(home)

    user_files: list[dict[str, Any]] = []
    cache_files: list[dict[str, Any]] = []

    remaining = _MAX_SCAN_FILES
    for folder_name in sorted(ALLOWED_USER_HOME_DIRS):
        if remaining <= 0:
            break
        folder_path = home / folder_name
        found = _walk_safe_files(
            folder_path,
            base_dir=base,
            home_dir=home,
            folder_label=folder_name,
            is_cache=False,
            limit=remaining,
        )
        user_files.extend(found)
        remaining -= len(found)

    for label, cache_root in _safe_cache_roots(base, home):
        if remaining <= 0:
            break
        found = _walk_safe_files(
            cache_root,
            base_dir=base,
            home_dir=home,
            folder_label=label,
            is_cache=True,
            limit=remaining,
        )
        cache_files.extend(found)
        remaining -= len(found)

    candidates_by_path: dict[str, dict[str, Any]] = {}

    # 1. Safe temporary & cache files
    for entry in cache_files:
        p = entry["path"]
        key = str(p)
        candidates_by_path[key] = {
            "id": _make_item_id(p),
            "path": key,
            "name": entry["name"],
            "folder": entry["folder"],
            "category": "temp_cache",
            "size_bytes": entry["size_bytes"],
            "size_human": _human_size(entry["size_bytes"]),
            "reason": f"Safe temporary file in {entry['folder']} ({_human_size(entry['size_bytes'])}).",
        }

    for entry in user_files:
        p = entry["path"]
        if entry["folder"] == "Downloads" and p.suffix.lower() in _SAFE_TEMP_EXTENSIONS:
            key = str(p)
            candidates_by_path[key] = {
                "id": _make_item_id(p),
                "path": key,
                "name": entry["name"],
                "folder": entry["folder"],
                "category": "temp_cache",
                "size_bytes": entry["size_bytes"],
                "size_human": _human_size(entry["size_bytes"]),
                "reason": f"Temporary download file in Downloads ({_human_size(entry['size_bytes'])}).",
            }

    # 2. Exact duplicates inside allowed user folders (size + SHA-256)
    by_size: dict[int, list[dict[str, Any]]] = {}
    for entry in user_files:
        if entry["size_bytes"] > 0:
            by_size.setdefault(entry["size_bytes"], []).append(entry)

    for size_val, group in by_size.items():
        if len(group) < 2:
            continue
        by_hash: dict[str, list[dict[str, Any]]] = {}
        for entry in group:
            try:
                digest = _sha256_file(entry["path"])
            except OSError:
                continue
            by_hash.setdefault(digest, []).append(entry)
        for _digest, dupes in by_hash.items():
            if len(dupes) < 2:
                continue
            # Keep the earliest-modified / lexicographically first file as the original
            ordered = sorted(dupes, key=lambda e: (e["mtime"], str(e["path"])))
            original = ordered[0]
            for extra in ordered[1:]:
                key = str(extra["path"])
                if key in candidates_by_path:
                    continue
                candidates_by_path[key] = {
                    "id": _make_item_id(extra["path"]),
                    "path": key,
                    "name": extra["name"],
                    "folder": extra["folder"],
                    "category": "duplicate",
                    "size_bytes": size_val,
                    "size_human": _human_size(size_val),
                    "duplicate_of": str(original["path"]),
                    "reason": (
                        f"Exact copy of {original['name']} in {original['folder']} "
                        f"(saves {_human_size(size_val)})."
                    ),
                }

    # 3. Large files inside allowed user folders
    for entry in user_files:
        if entry["size_bytes"] < threshold:
            continue
        key = str(entry["path"])
        if key in candidates_by_path:
            continue
        candidates_by_path[key] = {
            "id": _make_item_id(entry["path"]),
            "path": key,
            "name": entry["name"],
            "folder": entry["folder"],
            "category": "large_file",
            "size_bytes": entry["size_bytes"],
            "size_human": _human_size(entry["size_bytes"]),
            "reason": f"Large file in {entry['folder']} ({_human_size(entry['size_bytes'])}).",
        }

    candidates = sorted(
        candidates_by_path.values(),
        key=lambda c: (-int(c["size_bytes"]), str(c["path"])),
    )[:_MAX_CANDIDATES]

    reclaimable_bytes = sum(int(c["size_bytes"]) for c in candidates)
    counts = {
        "large_file": sum(1 for c in candidates if c["category"] == "large_file"),
        "duplicate": sum(1 for c in candidates if c["category"] == "duplicate"),
        "temp_cache": sum(1 for c in candidates if c["category"] == "temp_cache"),
        "total": len(candidates),
    }

    if candidates:
        plain_summary = (
            f"{disk['summary']} Found {len(candidates)} safe item(s) you could move to "
            f"reversible trash to free {_human_size(reclaimable_bytes)} "
            f"({counts['large_file']} large, {counts['duplicate']} duplicate, {counts['temp_cache']} temporary)."
        )
    else:
        plain_summary = (
            f"{disk['summary']} Your standard folders look tidy — no large, duplicate, or temporary files found."
        )

    # Save lookup index atomically so clean_items() can resolve item_ids cleanly
    scan_index = {
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "items": {c["id"]: c for c in candidates},
    }
    try:
        write_atomic_json(_last_scan_path(base), scan_index)
    except OSError:
        pass

    return {
        "ok": True,
        "disk": disk,
        "candidates": candidates,
        "counts": counts,
        "reclaimable_bytes": reclaimable_bytes,
        "reclaimable_human": _human_size(reclaimable_bytes),
        "summary": plain_summary,
        "trash_batches": list_trash_batches(base),
    }


def _load_last_scan_items(base_dir: Path) -> dict[str, dict[str, Any]]:
    path = _last_scan_path(base_dir)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    items = data.get("items") if isinstance(data, dict) else None
    return items if isinstance(items, dict) else {}


def clean_items(
    item_ids: list[str],
    *,
    base_dir: Path | str | None = None,
    home_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Stage selected items into SIOS_HOME/trash/<batch_id>/ with an atomic manifest (never unlinks!)."""
    base, home = _resolve_base_and_home(base_dir, home_dir)
    requested = [str(x).strip() for x in (item_ids or []) if str(x).strip()]
    if not requested:
        return {
            "ok": False,
            "blocked": False,
            "error": "Select at least one safe item to move to reversible trash.",
            "moved_count": 0,
            "freed_bytes": 0,
        }

    scan_map = _load_last_scan_items(base)
    resolved_targets: list[tuple[str, Path, str]] = []
    blocked_entries: list[dict[str, str]] = []
    skipped_entries: list[dict[str, str]] = []
    seen_paths: set[str] = set()

    for raw_ref in requested:
        meta = scan_map.get(raw_ref)
        if meta and isinstance(meta, dict) and meta.get("path"):
            cand_str = str(meta["path"])
            category = str(meta.get("category") or "unknown")
            item_id = raw_ref
        else:
            cand_str = raw_ref
            category = "direct"
            item_id = _make_item_id(Path(os.path.expanduser(raw_ref)))

        ok, is_blocked, why, resolved = _validate_cleanable_path(
            cand_str,
            base_dir=base,
            home_dir=home,
        )
        if not ok or resolved is None:
            if is_blocked:
                blocked_entries.append({"ref": raw_ref, "reason": why})
            else:
                skipped_entries.append({"ref": raw_ref, "reason": why})
            continue

        key = str(resolved)
        if key in seen_paths:
            continue
        if not resolved.exists() or not resolved.is_file():
            skipped_entries.append({"ref": raw_ref, "reason": "File no longer exists."})
            continue
        seen_paths.add(key)
        resolved_targets.append((item_id, resolved, category))

    if blocked_entries:
        first_reason = blocked_entries[0]["reason"]
        return {
            "ok": False,
            "blocked": True,
            "error": first_reason,
            "blocked_items": blocked_entries,
            "moved_count": 0,
            "freed_bytes": 0,
        }

    if not resolved_targets:
        return {
            "ok": False,
            "blocked": False,
            "error": "No valid files were available to move to trash.",
            "skipped": skipped_entries,
            "moved_count": 0,
            "freed_bytes": 0,
        }

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    batch_id = f"batch-{stamp}-{uuid.uuid4().hex[:6]}"
    batch_dir = _trash_root(base) / batch_id
    batch_dir.mkdir(parents=True, exist_ok=True)

    manifest_items: list[dict[str, Any]] = []
    freed_bytes = 0

    for idx, (item_id, src_path, category) in enumerate(resolved_targets, start=1):
        try:
            size_bytes = int(src_path.stat().st_size)
            sha = _sha256_file(src_path)
        except OSError as exc:
            skipped_entries.append({"ref": item_id, "reason": f"Could not read file: {exc}"})
            continue

        safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", src_path.name).strip("._") or "file"
        staged_name = f"{idx:03d}_{safe_name}"
        staged_path = batch_dir / staged_name
        from sios.core.file_recovery import snapshot_before_change

        snapshot_before_change(
            src_path,
            reason="storage_clean",
            moved_to=staged_path,
            home_dir=home,
            base_dir=base,
        )
        try:
            shutil.move(str(src_path), str(staged_path))
        except OSError as exc:
            skipped_entries.append({"ref": item_id, "reason": f"Could not move file: {exc}"})
            continue

        freed_bytes += size_bytes
        manifest_items.append(
            {
                "id": item_id,
                "original_path": str(src_path),
                "staged_name": staged_name,
                "size_bytes": size_bytes,
                "size_human": _human_size(size_bytes),
                "category": category,
                "sha256": sha,
            }
        )

    if not manifest_items:
        return {
            "ok": False,
            "blocked": False,
            "error": "No files could be moved to reversible trash.",
            "skipped": skipped_entries,
            "moved_count": 0,
            "freed_bytes": 0,
        }

    manifest = {
        "batch_id": batch_id,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "status": "staged",
        "total_bytes": freed_bytes,
        "items": manifest_items,
    }
    write_atomic_json(batch_dir / "manifest.json", manifest)

    summary = (
        f"Moved {len(manifest_items)} file(s) to reversible trash ({_human_size(freed_bytes)} freed). "
        f"You can restore everything in one click with batch {batch_id}."
    )
    return {
        "ok": True,
        "blocked": False,
        "batch_id": batch_id,
        "moved_count": len(manifest_items),
        "freed_bytes": freed_bytes,
        "freed_human": _human_size(freed_bytes),
        "moved": manifest_items,
        "skipped": skipped_entries,
        "summary": summary,
        "trash_batches": list_trash_batches(base),
    }


def undo_cleanup(
    batch_id: str,
    *,
    base_dir: Path | str | None = None,
    home_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Restore every file in a trash batch back to its original path without overwriting newer files."""
    base, _home = _resolve_base_and_home(base_dir, home_dir)
    clean_id = str(batch_id or "").strip()
    if not clean_id or not _BATCH_ID_RE.match(clean_id):
        return {"ok": False, "error": "Invalid cleanup batch id."}

    batch_dir = _trash_root(base) / clean_id
    manifest_file = batch_dir / "manifest.json"
    if not batch_dir.is_dir() or not manifest_file.is_file():
        return {"ok": False, "error": f"Cleanup batch '{clean_id}' was not found."}

    try:
        manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"ok": False, "error": f"Cleanup batch '{clean_id}' manifest could not be read."}

    items = manifest.get("items") if isinstance(manifest.get("items"), list) else []
    restored: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []
    restored_bytes = 0

    for item in items:
        if not isinstance(item, dict):
            continue
        orig_str = str(item.get("original_path") or "").strip()
        staged_name = str(item.get("staged_name") or "").strip()
        if not orig_str or not staged_name or "/" in staged_name or "\\" in staged_name or ".." in staged_name:
            conflicts.append({"original_path": orig_str, "reason": "Invalid staged entry."})
            continue

        blocked, why = is_secret_path(orig_str)
        if blocked:
            conflicts.append({"original_path": orig_str, "reason": f"Refused: {why}."})
            continue

        staged_path = batch_dir / staged_name
        if not staged_path.exists():
            continue

        orig_path = Path(orig_str)
        if orig_path.exists() or orig_path.is_symlink():
            conflicts.append(
                {
                    "original_path": orig_str,
                    "staged_path": str(staged_path),
                    "reason": (
                        f"A newer file already exists at {orig_path.name}; "
                        "kept your backup safely in trash instead of overwriting it."
                    ),
                }
            )
            continue

        try:
            orig_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(staged_path), str(orig_path))
        except OSError as exc:
            conflicts.append({"original_path": orig_str, "reason": f"Could not restore file: {exc}"})
            continue

        size_bytes = int(item.get("size_bytes") or 0)
        restored_bytes += size_bytes
        restored.append({"original_path": orig_str, "size_bytes": size_bytes})

    manifest["status"] = "restored" if not conflicts else "partial"
    manifest["restored_at"] = datetime.now(timezone.utc).isoformat()
    write_atomic_json(manifest_file, manifest)

    if conflicts and not restored:
        summary = (
            f"Could not restore {len(conflicts)} file(s) from {clean_id} because newer files already exist "
            "at those locations. Your backups are still safe in trash."
        )
    elif conflicts:
        summary = (
            f"Restored {len(restored)} file(s) ({_human_size(restored_bytes)}). "
            f"{len(conflicts)} file(s) were skipped to avoid overwriting newer files."
        )
    else:
        summary = (
            f"Restored {len(restored)} file(s) ({_human_size(restored_bytes)}) back to their original folders."
        )

    return {
        "ok": True,
        "batch_id": clean_id,
        "status": manifest["status"],
        "restored_count": len(restored),
        "restored_bytes": restored_bytes,
        "restored_human": _human_size(restored_bytes),
        "restored": restored,
        "conflicts": conflicts,
        "summary": summary,
        "trash_batches": list_trash_batches(base),
    }
