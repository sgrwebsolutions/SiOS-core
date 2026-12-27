"""Optional, Read-Only-First Old-OS File Importer with One-Click Undo (ADR 0109).

100% optional, never automatic, read-only by default:
- preview_old_os_import(source_root, categories=None):
  - Resolves source_root via os.path.realpath; refuses '/', '/etc', '/proc',
    '/sys', system dirs, and the user's live home directory itself.
  - Walks ONLY the 6 standard user subfolders inside source_root:
    Documents, Downloads, Pictures, Music, Videos, Desktop.
  - Skips all symlinks (zero symlink escape), skips all hidden files/dirs
    ('.' prefix), and explicitly refuses sensitive old-OS paths (AppData,
    Keychains, NTUSER.DAT, .ssh, .gnupg, .aws, .env, Cookies, Login Data, etc.).
  - Returns exact file counts, total bytes per category, a plain-English
    summary, and a short-lived single-use confirm_token bound to
    (source_root, selected_categories, plan_hash).
- apply_old_os_import(confirm_token):
  - Validates & consumes the single-use confirm_token, copies ONLY regular files
    into the matching Audit 4 allowlisted destination folder under a tidy
    'Imported-From-Old-OS/' subfolder (collision-safe naming, NEVER overwrites
    existing files, NEVER modifies or deletes anything in the old OS), and
    records a complete reversible receipt in SIOS_HOME/old_os_import_history.json
    (0o600, atomic writes).
- undo_old_os_import(batch_id=None):
  - Safely removes ONLY the newly copied files recorded in the batch (verifying
    each path is still inside the Audit 4 allowlisted 'Imported-From-Old-OS/'
    folder and symlink-safe) and cleans up empty created directories.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import secrets
import shutil
import stat
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sios.core.atomic import write_atomic_json
from sios.paths import sios_home

STANDARD_USER_FOLDERS: tuple[str, ...] = (
    "Documents",
    "Downloads",
    "Pictures",
    "Music",
    "Videos",
    "Desktop",
)
_FOLDER_MAP: dict[str, str] = {name.lower(): name for name in STANDARD_USER_FOLDERS}

IMPORT_SUBFOLDER_NAME = "Imported-From-Old-OS"
PENDING_FILENAME = "old_os_import_pending.json"
HISTORY_FILENAME = "old_os_import_history.json"
CONFIRM_TOKEN_TTL_SEC = 900.0
MAX_PENDING_TOKENS = 25
MAX_HISTORY_BATCHES = 30
MAX_SCAN_FILES = 100_000
MAX_SKIPPED_REPORTED = 100

_FORBIDDEN_SYSTEM_ROOTS: tuple[Path, ...] = (
    Path("/etc"),
    Path("/proc"),
    Path("/sys"),
    Path("/dev"),
    Path("/boot"),
    Path("/root"),
    Path("/run"),
    Path("/usr"),
    Path("/bin"),
    Path("/sbin"),
    Path("/lib"),
    Path("/lib64"),
)

_SENSITIVE_EXACT: frozenset[str] = frozenset(
    {
        "appdata",
        "keychains",
        "ntuser.dat",
        "ntuser.dat.log",
        "ntuser.dat.log1",
        "ntuser.dat.log2",
        ".ssh",
        ".gnupg",
        ".aws",
        ".kube",
        ".env",
        "cookies",
        "login data",
        "id_rsa",
        "id_ed25519",
        "credentials",
        "secrets",
        "shadow",
        "passwd",
        "sam",
    }
)

_SENSITIVE_GLOBS: tuple[str, ...] = (
    "*.pem",
    "*.key",
    ".env.*",
    "ntuser.dat*",
    "id_rsa*",
    "id_ed25519*",
    "credentials*",
    "secrets*",
    "cookies*",
    "login data*",
)


def _resolve_base(base_dir: Path | str | None) -> Path:
    if base_dir is not None:
        return Path(base_dir).expanduser().resolve()
    return sios_home().resolve()


def _resolve_home(home_dir: Path | str | None) -> Path:
    raw = Path(home_dir).expanduser() if home_dir is not None else Path.home()
    return Path(os.path.realpath(str(raw)))


def _is_within(child: Path, root: Path) -> bool:
    try:
        child.relative_to(root)
        return True
    except ValueError:
        return False


def _human_bytes(n: int) -> str:
    val = float(max(0, int(n)))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024.0 or unit == "TB":
            if unit == "B":
                return f"{int(val)} B"
            return f"{val:.1f} {unit}"
        val /= 1024.0
    return f"{int(n)} B"


def _is_sensitive_name(name: str) -> bool:
    low = name.strip().lower()
    if low in _SENSITIVE_EXACT:
        return True
    return any(fnmatch.fnmatchcase(low, pat) for pat in _SENSITIVE_GLOBS)


def _validate_source_root(
    source_root: Path | str,
    *,
    home_dir: Path | str | None = None,
) -> tuple[Path | None, str]:
    """Validate source_root strictly; refuse system roots, live home, traversal, symlinks, sensitive dirs."""
    if not isinstance(source_root, (str, Path)):
        return None, "Please provide a folder path on your old OS."
    text = str(source_root).strip()
    if not text or "\x00" in text or len(text) > 4096:
        return None, "Invalid folder path."
    expanded = os.path.expanduser(text)
    if ".." in Path(expanded).parts:
        return None, "Path traversal ('..') is not allowed in the source folder."
    if not os.path.isabs(expanded):
        return None, "Please provide an absolute path to the old-OS user folder."
    cand = Path(expanded)
    if cand.is_symlink():
        return None, "Refusing symlink as source folder for safety."
    if not cand.exists():
        return None, "That source folder does not exist."
    if not cand.is_dir():
        return None, "Source path must be a folder, not a file."

    real = Path(os.path.realpath(str(cand)))
    if real == Path("/") or real == Path("/var"):
        return None, "Refusing to scan a system root directory."
    for forbidden in _FORBIDDEN_SYSTEM_ROOTS:
        if real == forbidden or _is_within(real, forbidden):
            return None, f"Refusing to scan protected system directory ({forbidden})."

    home_root = _resolve_home(home_dir)
    if real == home_root or _is_within(home_root, real):
        return None, "Refusing to import from your live SiOS home directory."

    for part in real.parts[1:]:
        if part.startswith(".") or _is_sensitive_name(part):
            return None, f"Refusing sensitive or hidden source path ('{part}')."

    return real, ""


def _normalize_categories(categories: list[str] | tuple[str, ...] | None) -> tuple[list[str] | None, str]:
    if categories is None:
        return list(STANDARD_USER_FOLDERS), ""
    if isinstance(categories, str):
        raw_items = [c.strip() for c in categories.split(",") if c.strip()]
    elif isinstance(categories, (list, tuple)):
        raw_items = [str(c).strip() for c in categories if str(c).strip()]
    else:
        return None, "Categories must be a list of standard user folders."
    if not raw_items:
        return None, "Please pick at least one standard folder (Documents, Downloads, Pictures, Music, Videos, Desktop)."
    out: list[str] = []
    for item in raw_items:
        canon = _FOLDER_MAP.get(item.lower())
        if canon is None:
            return None, (
                f"Unsupported folder '{item[:40]}'. "
                f"Only {', '.join(STANDARD_USER_FOLDERS)} can be imported."
            )
        if canon not in out:
            out.append(canon)
    return out, ""


def _find_category_subdir(real_source: Path, category: str) -> tuple[Path | None, str | None]:
    """Find a direct child directory matching category (case-insensitive); reject symlinks."""
    try:
        entries = sorted(os.scandir(real_source), key=lambda e: e.name)
    except OSError:
        return None, None
    for entry in entries:
        if entry.name.lower() == category.lower():
            if entry.is_symlink():
                return None, "symlink_skipped"
            if entry.is_dir(follow_symlinks=False):
                return Path(entry.path), None
    return None, None


def _scan_category(
    real_source: Path,
    cat_dir: Path,
    category: str,
    planned: list[dict[str, Any]],
    skipped: list[dict[str, str]],
) -> tuple[int, int]:
    """Walk one standard user subfolder without following symlinks; skip hidden/sensitive."""
    file_count = 0
    total_bytes = 0
    stack: list[Path] = [cat_dir]

    while stack and len(planned) < MAX_SCAN_FILES:
        cur = stack.pop()
        try:
            entries = sorted(os.scandir(cur), key=lambda e: e.name)
        except OSError:
            continue
        for entry in entries:
            p = Path(entry.path)
            rel_from_cat = p.relative_to(cat_dir).as_posix()
            label = f"{category}/{rel_from_cat}"

            if entry.is_symlink():
                if len(skipped) < MAX_SKIPPED_REPORTED:
                    skipped.append({"path": label, "reason": "symlink_skipped"})
                continue
            if _is_sensitive_name(entry.name):
                if len(skipped) < MAX_SKIPPED_REPORTED:
                    skipped.append({"path": label, "reason": "sensitive_refused"})
                continue
            if entry.name.startswith("."):
                if len(skipped) < MAX_SKIPPED_REPORTED:
                    skipped.append({"path": label, "reason": "hidden_skipped"})
                continue

            if entry.is_dir(follow_symlinks=False):
                stack.append(p)
                continue
            if not entry.is_file(follow_symlinks=False):
                continue

            real_file = Path(os.path.realpath(str(p)))
            if not _is_within(real_file, real_source):
                if len(skipped) < MAX_SKIPPED_REPORTED:
                    skipped.append({"path": label, "reason": "symlink_escape_refused"})
                continue

            try:
                st = os.lstat(p)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue

            size = int(st.st_size)
            file_count += 1
            total_bytes += size
            planned.append(
                {
                    "category": category,
                    "rel_path": rel_from_cat,
                    "source_path": str(real_file),
                    "size_bytes": size,
                }
            )
            if len(planned) >= MAX_SCAN_FILES:
                break

    return file_count, total_bytes


def _note_top_level_sensitive(real_source: Path, skipped: list[dict[str, str]]) -> None:
    """Report sensitive/hidden top-level entries as refused without entering them."""
    try:
        entries = sorted(os.scandir(real_source), key=lambda e: e.name)
    except OSError:
        return
    for entry in entries:
        if len(skipped) >= MAX_SKIPPED_REPORTED:
            break
        if entry.name.lower() in _FOLDER_MAP:
            continue
        if _is_sensitive_name(entry.name):
            skipped.append({"path": entry.name, "reason": "sensitive_refused"})
        elif entry.name.startswith("."):
            skipped.append({"path": entry.name, "reason": "hidden_skipped"})
        elif entry.is_symlink():
            skipped.append({"path": entry.name, "reason": "symlink_skipped"})


def _read_json_dict(path: Path) -> dict[str, Any]:
    if not path.is_file() or path.is_symlink():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return {}


def _load_pending(base: Path) -> dict[str, Any]:
    data = _read_json_dict(base / PENDING_FILENAME)
    tokens = data.get("tokens")
    if not isinstance(tokens, dict):
        return {"tokens": {}}
    now = time.time()
    fresh = {
        k: v
        for k, v in tokens.items()
        if isinstance(v, dict) and float(v.get("expires_at") or 0.0) > now
    }
    return {"tokens": fresh}


def _save_pending(base: Path, data: dict[str, Any]) -> None:
    tokens = data.get("tokens") or {}
    if len(tokens) > MAX_PENDING_TOKENS:
        items = sorted(tokens.items(), key=lambda kv: float(kv[1].get("created_at") or 0.0))
        tokens = dict(items[-MAX_PENDING_TOKENS:])
    write_atomic_json(base / PENDING_FILENAME, {"tokens": tokens}, keep_backup=False, mode=0o600)


def _load_history(base: Path) -> list[dict[str, Any]]:
    data = _read_json_dict(base / HISTORY_FILENAME)
    batches = data.get("batches")
    return [b for b in batches if isinstance(b, dict)] if isinstance(batches, list) else []


def _save_history(base: Path, batches: list[dict[str, Any]]) -> None:
    trimmed = batches[-MAX_HISTORY_BATCHES:]
    write_atomic_json(base / HISTORY_FILENAME, {"batches": trimmed}, keep_backup=True, mode=0o600)


def _build_preview_summary(total_files: int, total_bytes: int, by_category: dict[str, dict[str, int]]) -> str:
    if total_files == 0:
        return "No eligible files found across the selected folders — nothing has been copied yet."
    active = [cat for cat, stats in by_category.items() if stats["file_count"] > 0]
    if len(active) == 1:
        cats_text = active[0]
    elif len(active) == 2:
        cats_text = f"{active[0]} and {active[1]}"
    else:
        cats_text = ", ".join(active[:-1]) + f", and {active[-1]}"
    noun = "file" if total_files == 1 else "files"
    return f"Found {total_files} {noun} ({_human_bytes(total_bytes)}) across {cats_text} — nothing has been copied yet."


def preview_old_os_import(
    source_root: Path | str,
    categories: list[str] | tuple[str, ...] | None = None,
    *,
    base_dir: Path | str | None = None,
    home_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Read-only preview of an optional old-OS user folder; issues single-use confirm_token."""
    base = _resolve_base(base_dir)
    real_source, err = _validate_source_root(source_root, home_dir=home_dir)
    if real_source is None:
        return {"ok": False, "blocked": True, "error": "invalid_source_root", "message": err}

    selected, cat_err = _normalize_categories(categories)
    if selected is None:
        return {"ok": False, "error": "invalid_category", "message": cat_err}

    planned: list[dict[str, Any]] = []
    skipped: list[dict[str, str]] = []
    by_category: dict[str, dict[str, int]] = {}
    total_files = 0
    total_bytes = 0

    _note_top_level_sensitive(real_source, skipped)

    for cat in selected:
        cat_dir, skip_reason = _find_category_subdir(real_source, cat)
        if skip_reason is not None:
            if len(skipped) < MAX_SKIPPED_REPORTED:
                skipped.append({"path": cat, "reason": skip_reason})
            by_category[cat] = {"file_count": 0, "total_bytes": 0}
            continue
        if cat_dir is None:
            by_category[cat] = {"file_count": 0, "total_bytes": 0}
            continue
        fc, tb = _scan_category(real_source, cat_dir, cat, planned, skipped)
        by_category[cat] = {"file_count": fc, "total_bytes": tb}
        total_files += fc
        total_bytes += tb

    planned.sort(key=lambda item: (item["category"], item["rel_path"]))
    canonical_plan = {
        "source_root": str(real_source),
        "categories": selected,
        "entries": [[p["category"], p["rel_path"], p["size_bytes"]] for p in planned],
    }
    plan_hash = hashlib.sha256(
        json.dumps(canonical_plan, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    ).hexdigest()

    token = secrets.token_urlsafe(24)
    now = time.time()
    pending = _load_pending(base)
    pending["tokens"][token] = {
        "created_at": now,
        "expires_at": now + CONFIRM_TOKEN_TTL_SEC,
        "source_root": str(real_source),
        "selected_categories": selected,
        "plan_hash": plan_hash,
        "entries": planned,
    }
    _save_pending(base, pending)

    summary = _build_preview_summary(total_files, total_bytes, by_category)
    return {
        "ok": True,
        "dry_run": True,
        "optional": True,
        "source_root": str(real_source),
        "selected_categories": selected,
        "by_category": by_category,
        "total_files": total_files,
        "total_bytes": total_bytes,
        "total_human": _human_bytes(total_bytes),
        "skipped": skipped,
        "skipped_count": len(skipped),
        "sample_files": [f"{p['category']}/{p['rel_path']}" for p in planned[:20]],
        "plan_hash": plan_hash,
        "confirm_token": token,
        "summary": summary,
    }


def _collision_safe_dest(path: Path) -> Path:
    if not path.exists() and not path.is_symlink():
        return path
    stem = path.stem
    suffix = path.suffix
    for idx in range(2, 10_000):
        alt = path.with_name(f"{stem} ({idx}){suffix}")
        if not alt.exists() and not alt.is_symlink():
            return alt
    return path.with_name(f"{stem} ({secrets.token_hex(4)}){suffix}")


def _ensure_import_dest_dir(home_root: Path, category: str, created_dirs: list[str]) -> tuple[Path | None, str]:
    """Ensure ~/Category/Imported-From-Old-OS exists strictly inside the Audit 4 allowlist."""
    if category not in STANDARD_USER_FOLDERS:
        return None, f"Category '{category}' is not in the allowlist."
    cat_root = home_root / category
    if cat_root.is_symlink():
        return None, f"Destination folder '{category}' is a symlink; refusing copy."
    cat_root.mkdir(parents=True, exist_ok=True)
    if Path(os.path.realpath(str(cat_root))) != home_root / category:
        return None, f"Destination folder '{category}' failed realpath check."

    import_dir = cat_root / IMPORT_SUBFOLDER_NAME
    if import_dir.is_symlink():
        return None, f"Destination subfolder '{IMPORT_SUBFOLDER_NAME}' is a symlink; refusing copy."
    if not import_dir.exists():
        import_dir.mkdir(parents=False, exist_ok=True)
        created_dirs.append(str(import_dir))
    if Path(os.path.realpath(str(import_dir))) != home_root / category / IMPORT_SUBFOLDER_NAME:
        return None, f"Destination subfolder '{IMPORT_SUBFOLDER_NAME}' escaped allowlist."
    return import_dir, ""


def _mkdir_tracked(target_dir: Path, stop_at: Path, created_dirs: list[str]) -> None:
    missing: list[Path] = []
    cur = target_dir
    while cur != stop_at and not cur.exists():
        missing.append(cur)
        cur = cur.parent
    for d in reversed(missing):
        d.mkdir(parents=False, exist_ok=True)
        s = str(d)
        if s not in created_dirs:
            created_dirs.append(s)


def apply_old_os_import(
    confirm_token: str,
    *,
    base_dir: Path | str | None = None,
    home_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Consume single-use confirm_token and copy regular files into allowlisted Imported-From-Old-OS/."""
    token = str(confirm_token or "").strip()
    if not token:
        return {
            "ok": False,
            "blocked": True,
            "error": "missing_confirm_token",
            "message": "A confirmation token from preview_old_os_import is required before copying.",
        }

    base = _resolve_base(base_dir)
    pending = _load_pending(base)
    plan = pending["tokens"].pop(token, None)
    _save_pending(base, pending)
    if not isinstance(plan, dict):
        return {
            "ok": False,
            "blocked": True,
            "error": "invalid_or_expired_token",
            "message": "That import confirmation token is invalid, expired, or already used.",
        }

    source_root_str = str(plan.get("source_root") or "")
    real_source, err = _validate_source_root(source_root_str, home_dir=home_dir)
    if real_source is None:
        return {"ok": False, "blocked": True, "error": "invalid_source_root", "message": err}

    home_root = _resolve_home(home_dir)
    entries = plan.get("entries") or []
    copied_files: list[dict[str, Any]] = []
    created_dirs: list[str] = []
    dest_folders: list[str] = []
    total_bytes = 0

    for item in entries:
        if not isinstance(item, dict):
            continue
        cat = str(item.get("category") or "")
        rel_path = str(item.get("rel_path") or "")
        src_str = str(item.get("source_path") or "")
        if cat not in STANDARD_USER_FOLDERS or not rel_path or ".." in Path(rel_path).parts:
            continue
        src = Path(src_str)
        if src.is_symlink() or not src.is_file():
            continue
        real_src = Path(os.path.realpath(str(src)))
        if not _is_within(real_src, real_source):
            continue
        if any(part.startswith(".") or _is_sensitive_name(part) for part in Path(rel_path).parts):
            continue

        import_dir, derr = _ensure_import_dest_dir(home_root, cat, created_dirs)
        if import_dir is None:
            return {"ok": False, "blocked": True, "error": "unsafe_destination", "message": derr}
        if str(import_dir) not in dest_folders:
            dest_folders.append(str(import_dir))

        raw_dest = import_dir / Path(rel_path)
        if raw_dest.parent != import_dir:
            _mkdir_tracked(raw_dest.parent, import_dir, created_dirs)
        real_parent = Path(os.path.realpath(str(raw_dest.parent)))
        if not _is_within(real_parent, import_dir):
            continue

        dest = _collision_safe_dest(raw_dest)
        shutil.copy2(real_src, dest)
        size = int(dest.stat().st_size)
        total_bytes += size
        copied_files.append(
            {
                "category": cat,
                "source_rel": rel_path,
                "dest_path": str(dest),
                "size_bytes": size,
            }
        )

    batch_id = f"imp-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(3)}"
    batch = {
        "batch_id": batch_id,
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source_root": str(real_source),
        "categories": list(plan.get("selected_categories") or []),
        "plan_hash": str(plan.get("plan_hash") or ""),
        "copied_count": len(copied_files),
        "total_bytes": total_bytes,
        "copied_files": copied_files,
        "created_dirs": created_dirs,
        "undone": False,
    }
    history = _load_history(base)
    history.append(batch)
    _save_history(base, history)

    noun = "file" if len(copied_files) == 1 else "files"
    return {
        "ok": True,
        "batch_id": batch_id,
        "copied_count": len(copied_files),
        "total_bytes": total_bytes,
        "total_human": _human_bytes(total_bytes),
        "destination_folders": dest_folders,
        "copied_files": copied_files,
        "message": (
            f"Copied {len(copied_files)} {noun} ({_human_bytes(total_bytes)}) into "
            f"{IMPORT_SUBFOLDER_NAME}/. Your old OS files were not modified, and you can undo this anytime."
        ),
    }


def _is_safe_import_child(path: Path, home_root: Path, category: str) -> bool:
    if category not in STANDARD_USER_FOLDERS:
        return False
    allowed_root = home_root / category / IMPORT_SUBFOLDER_NAME
    if path.is_symlink():
        return False
    real_target = Path(os.path.realpath(str(path)))
    real_allowed = Path(os.path.realpath(str(allowed_root)))
    return _is_within(real_target, real_allowed)


def undo_old_os_import(
    batch_id: str | None = None,
    *,
    base_dir: Path | str | None = None,
    home_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Safely remove ONLY the newly copied files from a batch and clean up empty created dirs."""
    base = _resolve_base(base_dir)
    home_root = _resolve_home(home_dir)
    history = _load_history(base)

    target_batch: dict[str, Any] | None = None
    want_id = str(batch_id or "").strip()
    if want_id:
        for b in reversed(history):
            if str(b.get("batch_id") or "") == want_id:
                target_batch = b
                break
    else:
        for b in reversed(history):
            if not b.get("undone"):
                target_batch = b
                break

    if target_batch is None:
        return {
            "ok": False,
            "error": "batch_not_found",
            "message": "There is no active Old-OS import batch to undo.",
        }
    if target_batch.get("undone"):
        return {
            "ok": False,
            "error": "already_undone",
            "message": f"Import batch {target_batch['batch_id']} was already undone.",
        }

    removed_count = 0
    skipped_count = 0
    for rec in target_batch.get("copied_files") or []:
        if not isinstance(rec, dict):
            continue
        cat = str(rec.get("category") or "")
        dest = Path(str(rec.get("dest_path") or ""))
        if not dest.exists() and not dest.is_symlink():
            skipped_count += 1
            continue
        if dest.is_symlink() or not dest.is_file():
            skipped_count += 1
            continue
        if not _is_safe_import_child(dest, home_root, cat):
            skipped_count += 1
            continue
        try:
            dest.unlink()
            removed_count += 1
        except OSError:
            skipped_count += 1

    # Clean up empty created directories deepest-first, strictly inside Imported-From-Old-OS/
    removed_dirs = 0
    created_dirs = sorted(
        {str(d) for d in (target_batch.get("created_dirs") or []) if d},
        key=lambda s: len(Path(s).parts),
        reverse=True,
    )
    allowed_import_roots = {
        Path(os.path.realpath(str(home_root / cat / IMPORT_SUBFOLDER_NAME)))
        for cat in STANDARD_USER_FOLDERS
    }
    for d_str in created_dirs:
        d = Path(d_str)
        if not d.exists() or d.is_symlink() or not d.is_dir():
            continue
        real_d = Path(os.path.realpath(str(d)))
        if not any(_is_within(real_d, root) for root in allowed_import_roots):
            continue
        try:
            d.rmdir()
            removed_dirs += 1
        except OSError:
            # Non-empty (e.g., user added files) — leave untouched safely
            pass

    target_batch["undone"] = True
    target_batch["undone_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    _save_history(base, history)

    noun = "file" if removed_count == 1 else "files"
    return {
        "ok": True,
        "batch_id": str(target_batch["batch_id"]),
        "removed_count": removed_count,
        "skipped_count": skipped_count,
        "removed_dirs": removed_dirs,
        "message": f"Undid import {target_batch['batch_id']}: removed {removed_count} copied {noun} and kept your old OS untouched.",
    }
