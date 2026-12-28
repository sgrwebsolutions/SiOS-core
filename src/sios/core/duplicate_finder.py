"""Smart Duplicate File Finder with Reversible Cleanup (ADR 0117).

Two-phase local duplicate detector (exact byte-size bucketing -> streamed 64 KiB
SHA-256 hashing) with strict Audit 4 user-folder allowlist enforcement,
last-copy protection, single-use confirm tokens, and reversible move-to-trash
with one-click undo.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sios.security.guard import (
    ALLOWED_USER_HOME_DIRS,
    check_user_file_access,
    has_hidden_component,
    is_secret_path,
)

_SHELL_META_RE = re.compile(r"(?:[;|\x60]|&&|\|\||\$\(|\n|\r)")
MAX_SCAN_FILES = 2000
MAX_HASH_FILE_BYTES = 256 * 1024 * 1024  # 256 MiB
HASH_CHUNK_BYTES = 64 * 1024  # 64 KiB
_TOKEN_TTL_SECONDS = 1800
_MAX_PENDING_TOKENS = 64
_MAX_HISTORY_BATCHES = 50


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _human_size(num_bytes: int) -> str:
    size = float(max(0, int(num_bytes)))
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024.0 or unit == "GB":
            if unit == "B":
                return f"{int(size)} B"
            return f"{size:.1f} {unit}"
        size /= 1024.0
    return f"{int(num_bytes)} B"


def _resolve_sios_home(sios_home: Path | str | None = None) -> Path:
    if sios_home is not None:
        return Path(sios_home)
    env = os.environ.get("SIOS_HOME")
    if env:
        return Path(env)
    return Path.home() / ".sios"


def _resolve_home_dir(home_dir: Path | str | None = None) -> Path:
    if home_dir is not None:
        return Path(home_dir)
    return Path.home()


def _tokens_path(sios_home: Path | str | None = None) -> Path:
    return _resolve_sios_home(sios_home) / "duplicate_trash_tokens.json"


def _history_path(sios_home: Path | str | None = None) -> Path:
    return _resolve_sios_home(sios_home) / "duplicate_trash_history.json"


def _trash_root(sios_home: Path | str | None = None) -> Path:
    return _resolve_sios_home(sios_home) / "trash"


def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    tmp = path.with_suffix(path.suffix + f".{secrets.token_hex(4)}.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, raw)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.chmod(str(tmp), 0o600)
    os.replace(str(tmp), str(path))
    os.chmod(str(path), 0o600)


def _load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def _has_symlink_component(path: Path, stop_at: Path) -> bool:
    cur = path
    stop_real = os.path.realpath(str(stop_at))
    for _ in range(64):
        try:
            st = os.lstat(str(cur))
        except OSError:
            return False
        if stat.S_ISLNK(st.st_mode):
            return True
        if os.path.realpath(str(cur)) == stop_real:
            return False
        parent = cur.parent
        if parent == cur:
            return False
        cur = parent
    return False


def _is_within(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def _validate_allowlisted_path(
    raw_path: str | Path,
    *,
    sios_home: Path | str | None = None,
    home_dir: Path | str | None = None,
    require_existing_dir: bool = False,
    require_existing_file: bool = False,
) -> tuple[bool, str, Path | None]:
    raw_str = str(raw_path or "").strip()
    if not raw_str:
        return False, "Refused: path is required.", None
    if _SHELL_META_RE.search(raw_str) or "\x00" in raw_str:
        return False, "Refused: path contains unsafe control characters.", None

    expanded = os.path.expanduser(raw_str)
    p_raw = Path(expanded)
    if ".." in p_raw.parts:
        return False, "Refused: path traversal ('..') is not allowed.", None

    home_real = Path(os.path.realpath(str(_resolve_home_dir(home_dir))))
    sios_real = Path(os.path.realpath(str(_resolve_sios_home(sios_home))))

    if not p_raw.is_absolute():
        p_raw = home_real / p_raw

    if is_secret_path(p_raw)[0]:
        return False, "Refused: secret or credential paths cannot be accessed.", None

    real = Path(os.path.realpath(str(p_raw)))
    if is_secret_path(real)[0]:
        return False, "Refused: secret or credential paths cannot be accessed.", None

    in_sios_home = _is_within(real, sios_real)
    if in_sios_home:
        if _has_symlink_component(p_raw, sios_real):
            return False, "Refused: symlinks are not allowed.", None
        rel_sios = real.relative_to(sios_real)
        if has_hidden_component(rel_sios):
            return False, "Refused: hidden files and hidden folders cannot be accessed.", None
        trash_real = Path(os.path.realpath(str(_trash_root(sios_real))))
        if _is_within(real, trash_real):
            return False, "Refused: internal trash folder cannot be scanned or re-trashed.", None
    else:
        if _has_symlink_component(p_raw, home_real):
            return False, "Refused: symlinks are not allowed.", None
        allowed, req_confirm, access_why = check_user_file_access(
            p_raw,
            operation="read",
            confirmed=False,
            home_dir=home_real,
        )
        if not allowed or req_confirm:
            return False, f"Refused: {access_why}", None
        try:
            rel_home = real.relative_to(home_real)
        except ValueError:
            return (
                False,
                "Refused: Duplicate Finder only works inside Desktop, Documents, Downloads, Pictures, Music, Videos, or SIOS_HOME.",
                None,
            )
        if not rel_home.parts or rel_home.parts[0] not in ALLOWED_USER_HOME_DIRS:
            return (
                False,
                "Refused: Duplicate Finder only works inside Desktop, Documents, Downloads, Pictures, Music, Videos, or SIOS_HOME.",
                None,
            )
        if has_hidden_component(rel_home):
            return False, "Refused: hidden files and hidden folders cannot be accessed.", None

    if require_existing_dir:
        if not real.exists() or not real.is_dir() or real.is_symlink():
            return False, "Refused: folder must be an existing allowlisted directory.", None
        return True, "ok", real

    if require_existing_file:
        if not real.exists():
            return False, "File not found inside your allowed user folders.", None
        try:
            st = os.lstat(str(real))
        except OSError:
            return False, "Refused: could not inspect file safely.", None
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            return False, "Refused: Duplicate Finder only operates on regular files.", None
        if st.st_size > MAX_HASH_FILE_BYTES:
            return (
                False,
                f"Refused: file exceeds the {_human_size(MAX_HASH_FILE_BYTES)} safety limit.",
                None,
            )
        return True, "ok", real

    return True, "ok", real


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(HASH_CHUNK_BYTES)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _default_scan_roots(home_dir: Path) -> list[Path]:
    roots: list[Path] = []
    for name in sorted(ALLOWED_USER_HOME_DIRS):
        cand = home_dir / name
        try:
            st = os.lstat(str(cand))
        except OSError:
            continue
        if stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode):
            roots.append(Path(os.path.realpath(str(cand))))
    return roots


def _collect_regular_files(
    roots: list[Path],
    *,
    max_files: int,
    trash_real: Path,
) -> tuple[list[tuple[Path, int, float]], int, bool]:
    collected: list[tuple[Path, int, float]] = []
    skipped = 0
    capped = False
    seen: set[str] = set()

    for root in roots:
        if capped:
            break
        for dirpath, dirnames, filenames in os.walk(str(root), followlinks=False):
            cur_dir = Path(dirpath)
            if _is_within(cur_dir, trash_real):
                dirnames[:] = []
                continue
            kept_dirs: list[str] = []
            for dname in sorted(dirnames):
                if dname.startswith("."):
                    skipped += 1
                    continue
                dpath = cur_dir / dname
                if is_secret_path(dpath)[0] or _is_within(dpath, trash_real):
                    skipped += 1
                    continue
                try:
                    dst = os.lstat(str(dpath))
                except OSError:
                    skipped += 1
                    continue
                if stat.S_ISLNK(dst.st_mode) or not stat.S_ISDIR(dst.st_mode):
                    skipped += 1
                    continue
                kept_dirs.append(dname)
            dirnames[:] = kept_dirs

            for fname in sorted(filenames):
                if len(collected) >= max_files:
                    capped = True
                    break
                if fname.startswith("."):
                    skipped += 1
                    continue
                fpath = cur_dir / fname
                if is_secret_path(fpath)[0]:
                    skipped += 1
                    continue
                try:
                    st = os.lstat(str(fpath))
                except OSError:
                    skipped += 1
                    continue
                if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                    skipped += 1
                    continue
                if st.st_size <= 0 or st.st_size > MAX_HASH_FILE_BYTES:
                    skipped += 1
                    continue
                key = str(fpath)
                if key in seen:
                    continue
                seen.add(key)
                collected.append((fpath, int(st.st_size), float(st.st_mtime)))
            if capped:
                break

    return collected, skipped, capped


def scan_duplicates(
    folder_path: str | Path | None = None,
    max_files: int = MAX_SCAN_FILES,
    sios_home: Path | str | None = None,
    home_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Read-only two-phase duplicate scan (size bucket -> streamed 64 KiB SHA-256)."""
    home_real = Path(os.path.realpath(str(_resolve_home_dir(home_dir))))
    sios_real = Path(os.path.realpath(str(_resolve_sios_home(sios_home))))
    trash_real = Path(os.path.realpath(str(_trash_root(sios_real))))

    try:
        cap = max(1, min(MAX_SCAN_FILES, int(max_files)))
    except (TypeError, ValueError):
        cap = MAX_SCAN_FILES

    if folder_path is not None and str(folder_path).strip():
        ok, why, validated = _validate_allowlisted_path(
            folder_path,
            sios_home=sios_real,
            home_dir=home_real,
            require_existing_dir=True,
        )
        if not ok or validated is None:
            return {"ok": False, "refused": True, "error": why}
        roots = [validated]
    else:
        roots = _default_scan_roots(home_real)

    collected, skipped, capped = _collect_regular_files(
        roots, max_files=cap, trash_real=trash_real
    )

    by_size: dict[int, list[tuple[Path, float]]] = {}
    for fpath, size, mtime in collected:
        by_size.setdefault(size, []).append((fpath, mtime))

    by_hash: dict[tuple[int, str], list[tuple[Path, float]]] = {}
    files_hashed = 0
    for size, candidates in by_size.items():
        if len(candidates) < 2:
            continue
        for fpath, mtime in candidates:
            try:
                digest = _sha256_file(fpath)
                files_hashed += 1
            except OSError:
                skipped += 1
                continue
            by_hash.setdefault((size, digest), []).append((fpath, mtime))

    groups: list[dict[str, Any]] = []
    total_wasted = 0
    dup_file_count = 0
    for (size, digest), members in by_hash.items():
        if len(members) < 2:
            continue
        # Keep the oldest file; tie-break by shortest path then lexicographical order
        ordered = sorted(
            members,
            key=lambda item: (item[1], len(str(item[0])), str(item[0])),
        )
        keep_path = str(ordered[0][0])
        dup_paths = [str(p) for p, _ in ordered[1:]]
        wasted = size * len(dup_paths)
        total_wasted += wasted
        dup_file_count += len(dup_paths)
        groups.append(
            {
                "sha256": digest,
                "size_bytes": size,
                "size_human": _human_size(size),
                "keep_path": keep_path,
                "duplicate_paths": dup_paths,
                "all_paths": [keep_path, *dup_paths],
                "count": len(ordered),
                "wasted_bytes": wasted,
                "wasted_human": _human_size(wasted),
            }
        )

    groups.sort(key=lambda g: (-int(g["wasted_bytes"]), str(g["keep_path"])))
    if groups:
        summary = (
            f"Found {len(groups)} duplicate group(s) ({dup_file_count} extra file(s), "
            f"{_human_size(total_wasted)} reclaimable) across {len(collected)} scanned file(s)."
        )
    else:
        summary = f"No duplicate files found across {len(collected)} scanned file(s)."

    return {
        "ok": True,
        "groups": groups,
        "group_count": len(groups),
        "duplicate_file_count": dup_file_count,
        "files_scanned": len(collected),
        "files_hashed": files_hashed,
        "skipped_count": skipped,
        "capped": capped,
        "wasted_bytes": total_wasted,
        "wasted_human": _human_size(total_wasted),
        "scanned_roots": [str(r) for r in roots],
        "summary": summary,
    }


def _find_survivor_for_hashes(
    target_sizes: set[int],
    requested_set: set[str],
    search_roots: list[Path],
    trash_real: Path,
) -> dict[tuple[int, str], str]:
    """Find at least one untouched identical file outside requested_set for each (size, sha256)."""
    survivors: dict[tuple[int, str], str] = {}
    collected, _, _ = _collect_regular_files(
        search_roots, max_files=MAX_SCAN_FILES, trash_real=trash_real
    )
    for fpath, size, _ in collected:
        if size not in target_sizes:
            continue
        p_str = str(fpath)
        if p_str in requested_set:
            continue
        try:
            digest = _sha256_file(fpath)
        except OSError:
            continue
        key = (size, digest)
        if key not in survivors:
            survivors[key] = p_str
    return survivors


def _prune_tokens(tokens: dict[str, Any], now: float) -> dict[str, Any]:
    fresh = {
        k: v
        for k, v in tokens.items()
        if isinstance(v, dict) and float(v.get("expires_at") or 0) > now
    }
    if len(fresh) > _MAX_PENDING_TOKENS:
        ordered = sorted(
            fresh.items(), key=lambda kv: float(kv[1].get("created_at_ts") or 0), reverse=True
        )
        fresh = dict(ordered[:_MAX_PENDING_TOKENS])
    return fresh


def preview_trash_duplicates(
    paths: list[str | Path],
    sios_home: Path | str | None = None,
    home_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Validate duplicate cleanup selection, enforce last-copy protection, issue single-use token."""
    if not isinstance(paths, (list, tuple)) or not paths:
        return {"ok": False, "refused": True, "error": "Select at least one duplicate file to preview."}

    home_real = Path(os.path.realpath(str(_resolve_home_dir(home_dir))))
    sios_real = Path(os.path.realpath(str(_resolve_sios_home(sios_home))))
    trash_real = Path(os.path.realpath(str(_trash_root(sios_real))))

    validated_files: list[dict[str, Any]] = []
    seen_real: set[str] = set()
    include_sios_root = False
    for raw in paths:
        ok, why, real = _validate_allowlisted_path(
            raw,
            sios_home=sios_real,
            home_dir=home_real,
            require_existing_file=True,
        )
        if not ok or real is None:
            return {"ok": False, "refused": True, "error": why}
        key = str(real)
        if key in seen_real:
            continue
        seen_real.add(key)
        if _is_within(real, sios_real):
            include_sios_root = True
        try:
            size = int(os.lstat(key).st_size)
            digest = _sha256_file(real)
        except OSError:
            return {"ok": False, "refused": True, "error": f"Refused: could not hash {real.name}."}
        if size <= 0:
            return {"ok": False, "refused": True, "error": f"Refused: {real.name} is empty (0 bytes)."}
        validated_files.append({"path": key, "size_bytes": size, "sha256": digest})

    search_roots = _default_scan_roots(home_real)
    if include_sios_root and sios_real.is_dir():
        search_roots.append(sios_real)

    target_sizes = {int(f["size_bytes"]) for f in validated_files}
    survivors = _find_survivor_for_hashes(target_sizes, seen_real, search_roots, trash_real)

    survivor_map: dict[str, str] = {}
    for entry in validated_files:
        key = (int(entry["size_bytes"]), str(entry["sha256"]))
        survivor = survivors.get(key)
        if not survivor:
            return {
                "ok": False,
                "refused": True,
                "error": (
                    f"Refused by last-copy protection: no untouched identical copy of "
                    f"'{Path(entry['path']).name}' would remain outside your selection."
                ),
            }
        entry["survivor_path"] = survivor
        survivor_map[entry["path"]] = survivor

    reclaimable = sum(int(f["size_bytes"]) for f in validated_files)
    now = time.time()
    token = f"dupetrash-{secrets.token_hex(12)}"
    tpath = _tokens_path(sios_real)
    tokens = _prune_tokens(_load_json(tpath, {}), now)
    tokens[token] = {
        "created_at": _utc_now(),
        "created_at_ts": now,
        "expires_at": now + _TOKEN_TTL_SECONDS,
        "files": validated_files,
        "reclaimable_bytes": reclaimable,
    }
    _atomic_write_json(tpath, tokens)

    return {
        "ok": True,
        "confirm_token": token,
        "paths": [f["path"] for f in validated_files],
        "survivor_map": survivor_map,
        "file_count": len(validated_files),
        "reclaimable_bytes": reclaimable,
        "reclaimable_human": _human_size(reclaimable),
        "summary": (
            f"Ready to move {len(validated_files)} duplicate file(s) ({_human_size(reclaimable)}) "
            "to reversible SiOS trash. At least one identical copy of every file remains untouched."
        ),
    }


def execute_trash_duplicates(
    confirm_token: str,
    sios_home: Path | str | None = None,
    home_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Consume single-use token and reversibly move selected duplicates to SIOS_HOME/trash/dupes-<batch_id>/."""
    tok = str(confirm_token or "").strip()
    if not tok:
        return {"ok": False, "refused": True, "error": "Preview duplicate cleanup first to obtain a confirm_token."}

    home_real = Path(os.path.realpath(str(_resolve_home_dir(home_dir))))
    sios_real = Path(os.path.realpath(str(_resolve_sios_home(sios_home))))
    tpath = _tokens_path(sios_real)
    now = time.time()
    tokens = _prune_tokens(_load_json(tpath, {}), now)
    record = tokens.pop(tok, None)
    _atomic_write_json(tpath, tokens)
    if not isinstance(record, dict):
        return {"ok": False, "refused": True, "error": "Invalid, expired, or already-used confirm_token."}

    files = record.get("files") or []
    if not isinstance(files, list) or not files:
        return {"ok": False, "refused": True, "error": "Token contained no files to move."}

    # Re-verify every file AND its untouched survivor before moving anything
    requested_set = {str(item.get("path") or "") for item in files if isinstance(item, dict)}
    for item in files:
        ok, why, real = _validate_allowlisted_path(
            item.get("path"),
            sios_home=sios_real,
            home_dir=home_real,
            require_existing_file=True,
        )
        if not ok or real is None:
            return {"ok": False, "refused": True, "error": why}
        if _sha256_file(real) != str(item.get("sha256") or ""):
            return {"ok": False, "refused": True, "error": f"Refused: {real.name} changed since preview."}

        surv_raw = str(item.get("survivor_path") or "")
        ok_s, why_s, surv_real = _validate_allowlisted_path(
            surv_raw,
            sios_home=sios_real,
            home_dir=home_real,
            require_existing_file=True,
        )
        if not ok_s or surv_real is None or str(surv_real) in requested_set:
            return {
                "ok": False,
                "refused": True,
                "error": f"Refused by last-copy protection: surviving copy is no longer intact ({why_s}).",
            }
        if _sha256_file(surv_real) != str(item.get("sha256") or ""):
            return {
                "ok": False,
                "refused": True,
                "error": "Refused by last-copy protection: surviving copy changed since preview.",
            }

    batch_id = f"{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}-{secrets.token_hex(4)}"
    trash_dir = _trash_root(sios_real) / f"dupes-{batch_id}"
    trash_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(str(trash_dir), 0o700)

    moved_entries: list[dict[str, Any]] = []
    reclaimed = 0
    for idx, item in enumerate(files):
        src = Path(str(item["path"]))
        dest_name = f"{idx:03d}_{src.name}"
        dest = trash_dir / dest_name
        from sios.core.file_recovery import snapshot_before_change

        snapshot_before_change(
            src,
            reason="duplicate_trash",
            moved_to=dest,
            home_dir=home_real,
            base_dir=sios_real,
        )
        shutil.move(str(src), str(dest))
        size_b = int(item["size_bytes"])
        reclaimed += size_b
        moved_entries.append(
            {
                "original_path": str(src),
                "trash_path": str(dest),
                "sha256": str(item["sha256"]),
                "size_bytes": size_b,
                "survivor_path": str(item["survivor_path"]),
            }
        )

    hpath = _history_path(sios_real)
    history = _load_json(hpath, {"version": 1, "batches": []})
    batches = history.get("batches") if isinstance(history, dict) else []
    if not isinstance(batches, list):
        batches = []
    batches.insert(
        0,
        {
            "batch_id": batch_id,
            "created_at": _utc_now(),
            "trash_dir": str(trash_dir),
            "reclaimed_bytes": reclaimed,
            "undone": False,
            "files": moved_entries,
        },
    )
    _atomic_write_json(hpath, {"version": 1, "batches": batches[:_MAX_HISTORY_BATCHES]})

    return {
        "ok": True,
        "batch_id": batch_id,
        "moved_count": len(moved_entries),
        "reclaimed_bytes": reclaimed,
        "reclaimed_human": _human_size(reclaimed),
        "trash_dir": str(trash_dir),
        "summary": (
            f"Moved {len(moved_entries)} duplicate file(s) ({_human_size(reclaimed)}) "
            f"to reversible trash (batch {batch_id}). You can restore them anytime with Undo."
        ),
    }


def _collision_safe_restore_path(original: Path) -> Path:
    if not original.exists():
        return original
    stem = original.stem
    suffix = original.suffix
    parent = original.parent
    for idx in range(1, 1000):
        cand = parent / f"{stem}_restored_{idx}{suffix}"
        if not cand.exists():
            return cand
    return parent / f"{stem}_restored_{secrets.token_hex(4)}{suffix}"


def undo_trash_duplicates(
    batch_id: str | None = None,
    sios_home: Path | str | None = None,
    home_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Restore moved duplicate files from SIOS_HOME/trash/dupes-<batch_id>/ back to their original paths."""
    home_real = Path(os.path.realpath(str(_resolve_home_dir(home_dir))))
    sios_real = Path(os.path.realpath(str(_resolve_sios_home(sios_home))))
    hpath = _history_path(sios_real)
    history = _load_json(hpath, {"version": 1, "batches": []})
    batches = history.get("batches") if isinstance(history, dict) else []
    if not isinstance(batches, list) or not batches:
        return {"ok": False, "error": "No duplicate cleanup batches found to undo."}

    bid = str(batch_id or "").strip()
    target: dict[str, Any] | None = None
    if bid:
        for b in batches:
            if isinstance(b, dict) and str(b.get("batch_id") or "") == bid:
                target = b
                break
        if target is None:
            return {"ok": False, "error": f"Duplicate cleanup batch '{bid}' not found."}
        if bool(target.get("undone")):
            return {"ok": False, "error": f"Batch '{bid}' has already been undone."}
    else:
        for b in batches:
            if isinstance(b, dict) and not bool(b.get("undone")):
                target = b
                break
        if target is None:
            return {"ok": False, "error": "All duplicate cleanup batches have already been undone."}

    restored_files: list[dict[str, str]] = []
    for entry in target.get("files") or []:
        if not isinstance(entry, dict):
            continue
        t_file = Path(str(entry.get("trash_path") or ""))
        orig = Path(str(entry.get("original_path") or ""))
        if not t_file.exists():
            continue
        ok_dest, _, _ = _validate_allowlisted_path(
            orig.parent,
            sios_home=sios_real,
            home_dir=home_real,
            require_existing_dir=False,
        )
        if not ok_dest:
            continue
        orig.parent.mkdir(parents=True, exist_ok=True)
        dest = _collision_safe_restore_path(orig)
        shutil.move(str(t_file), str(dest))
        restored_files.append({"original_path": str(orig), "restored_path": str(dest)})

    target["undone"] = True
    target["undone_at"] = _utc_now()
    _atomic_write_json(hpath, {"version": 1, "batches": batches})

    tdir = Path(str(target.get("trash_dir") or ""))
    try:
        if tdir.is_dir() and not any(tdir.iterdir()):
            tdir.rmdir()
    except OSError:
        pass

    final_bid = str(target.get("batch_id") or "")
    return {
        "ok": True,
        "batch_id": final_bid,
        "restored_count": len(restored_files),
        "restored_files": restored_files,
        "summary": f"Restored {len(restored_files)} file(s) from duplicate cleanup batch {final_bid}.",
    }
