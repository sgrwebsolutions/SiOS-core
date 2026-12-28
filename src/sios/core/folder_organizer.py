"""Reversible Smart Folder Organizer (ADR 0107).

Tidies messy user folders (Downloads, Desktop, Documents, Pictures, Music, Videos)
in plain English with zero risk of losing files:
- Strict Audit 4 Security: accepts ONLY the 6 allowlisted folder names (or exact
  resolved paths inside them), resolves symlinks via os.path.realpath, refuses
  hidden files ('.' prefix), refuses symlinks, and refuses anything outside the
  allowlist (e.g. ~/.ssh, /etc, '..' traversal).
- Dry-run preview (plan_organization): scans top-level regular files only,
  groups them into human-friendly subfolders (Documents, Spreadsheets, Images,
  Videos, Audio, Archives, Installers, Other), skips files already in subfolders,
  and issues a short-lived single-use confirm_token bound to (folder, move_plan_hash).
- Confirmed apply (apply_organization): validates confirm_token, executes
  collision-safe moves (never overwrites — appends ' (2)', ' (3)' if needed),
  and writes a reversible batch receipt to SIOS_HOME/organize_history.json (0o600).
- One-click Undo (undo_organization): reverts the specified or most recent batch,
  restoring files to their exact original paths (never overwriting occupied paths)
  and removing empty subfolders created by that batch.
- Zero sudo, zero silent deletions.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sios.core.atomic import write_atomic_json
from sios.paths import sios_home
from sios.security.guard import (
    ALLOWED_USER_HOME_DIRS,
    has_hidden_component,
    is_secret_path,
)

ALLOWED_FOLDER_ORDER: tuple[str, ...] = (
    "Downloads",
    "Desktop",
    "Documents",
    "Pictures",
    "Music",
    "Videos",
)
_ALLOWED_FOLDER_MAP: dict[str, str] = {name.lower(): name for name in ALLOWED_FOLDER_ORDER}

HISTORY_FILENAME = "organize_history.json"
PENDING_FILENAME = "organize_pending.json"
CONFIRM_TOKEN_TTL_SEC = 900.0
MAX_PENDING_TOKENS = 25
MAX_HISTORY_BATCHES = 30

_SHELL_META_RE = re.compile(r"(?:[;|\x60]|&&|\|\||\$\(|\n|\r|\x00)")

CATEGORY_ORDER: tuple[str, ...] = (
    "Documents",
    "Spreadsheets",
    "Images",
    "Videos",
    "Audio",
    "Archives",
    "Installers",
    "Other",
)

_EXT_TO_CATEGORY: dict[str, str] = {}
for _cat, _exts in (
    (
        "Documents",
        (
            ".pdf", ".doc", ".docx", ".odt", ".rtf", ".txt", ".md",
            ".epub", ".pages", ".tex", ".ppt", ".pptx", ".odp", ".key",
        ),
    ),
    ("Spreadsheets", (".xls", ".xlsx", ".ods", ".csv", ".tsv", ".numbers")),
    (
        "Images",
        (
            ".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp",
            ".svg", ".heic", ".tiff", ".tif", ".ico", ".raw",
        ),
    ),
    ("Videos", (".mp4", ".mkv", ".avi", ".mov", ".webm", ".m4v", ".wmv", ".flv")),
    ("Audio", (".mp3", ".flac", ".wav", ".ogg", ".m4a", ".opus", ".aac", ".wma")),
    ("Archives", (".zip", ".tar", ".gz", ".tgz", ".bz2", ".xz", ".7z", ".rar", ".zst")),
    (
        "Installers",
        (
            ".deb", ".rpm", ".appimage", ".exe", ".msi", ".dmg",
            ".pkg", ".flatpakref", ".apk", ".iso", ".snap",
        ),
    ),
):
    for _ext in _exts:
        _EXT_TO_CATEGORY[_ext] = _cat


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _resolve_base(base_dir: Path | str | None = None) -> Path:
    return Path(base_dir).resolve() if base_dir is not None else sios_home()


def _resolve_home(home_dir: Path | str | None = None) -> Path:
    return Path(os.path.realpath(str(home_dir))) if home_dir is not None else Path(os.path.realpath(str(Path.home())))


def _write_private_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    write_atomic_json(path, payload)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _load_json_dict(path: Path, default: dict[str, Any]) -> dict[str, Any]:
    if not path.is_file():
        return dict(default)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            merged = dict(default)
            merged.update(raw)
            return merged
    except (OSError, ValueError):
        pass
    return dict(default)


def classify_filename(name: str) -> str:
    """Map a filename to one of the 8 human-friendly organizer categories."""
    low = str(name or "").lower()
    if low.endswith((".tar.gz", ".tar.bz2", ".tar.xz", ".tar.zst")):
        return "Archives"
    ext = os.path.splitext(low)[1]
    return _EXT_TO_CATEGORY.get(ext, "Other")


def _allowed_roots(home_real: Path) -> list[tuple[str, Path]]:
    roots: list[tuple[str, Path]] = []
    for name in ALLOWED_FOLDER_ORDER:
        if name not in ALLOWED_USER_HOME_DIRS:
            continue
        roots.append((name, Path(os.path.realpath(str(home_real / name)))))
    return roots


def _is_within(path_real: Path, root_real: Path) -> bool:
    try:
        path_real.relative_to(root_real)
        return True
    except ValueError:
        return False


def _has_symlink_component(candidate: Path, stop_at: Path) -> bool:
    cur = candidate
    stop_str = str(stop_at)
    while True:
        if cur.is_symlink():
            return True
        if str(cur) == stop_str or cur == cur.parent:
            break
        cur = cur.parent
    return False


def validate_organize_folder(
    folder_name: str,
    *,
    home_dir: Path | str | None = None,
) -> tuple[bool, dict[str, Any]]:
    """Strictly validate target folder against Audit 4 allowlist and symlink/hidden rules."""
    raw = str(folder_name or "").strip()
    if not raw:
        return False, {
            "ok": False,
            "blocked": False,
            "error": "missing_folder",
            "message": "Choose one of your safe folders to tidy: Downloads, Desktop, Documents, Pictures, Music, or Videos.",
        }
    if _SHELL_META_RE.search(raw):
        return False, {
            "ok": False,
            "blocked": True,
            "error": "blocked_path",
            "message": "Blocked for your safety: folder names cannot contain shell operators or control characters.",
        }
    if ".." in raw.replace("\\", "/").split("/"):
        return False, {
            "ok": False,
            "blocked": True,
            "error": "blocked_path",
            "message": "Blocked for your safety: path traversal ('..') is not allowed.",
        }
    secret, why = is_secret_path(raw)
    if secret:
        return False, {
            "ok": False,
            "blocked": True,
            "error": "blocked_path",
            "message": f"Blocked for your safety: protected secret path ({why}).",
        }

    home_real = _resolve_home(home_dir)
    roots = _allowed_roots(home_real)

    # Plain allowlisted folder name (case-insensitive)
    if "/" not in raw and "\\" not in raw and not raw.startswith("~"):
        canonical = _ALLOWED_FOLDER_MAP.get(raw.lower())
        if not canonical:
            return False, {
                "ok": False,
                "blocked": True,
                "error": "blocked_path",
                "message": (
                    f"Blocked for your safety: '{raw}' is not in the safe folder allowlist "
                    "(Downloads, Desktop, Documents, Pictures, Music, Videos)."
                ),
            }
        candidate = home_real / canonical
    else:
        expanded = raw
        if expanded == "~":
            expanded = str(home_real)
        elif expanded.startswith("~/"):
            expanded = str(home_real / expanded[2:])
        candidate = Path(expanded)
        if not candidate.is_absolute():
            candidate = home_real / candidate

    # Refuse hidden segments relative to home (or anywhere in raw path)
    try:
        rel_to_home = candidate.relative_to(home_real)
        if any(part.startswith(".") for part in rel_to_home.parts):
            return False, {
                "ok": False,
                "blocked": True,
                "error": "blocked_path",
                "message": "Blocked for your safety: hidden folders (starting with '.') cannot be organized.",
            }
    except ValueError:
        if has_hidden_component(str(candidate)):
            return False, {
                "ok": False,
                "blocked": True,
                "error": "blocked_path",
                "message": "Blocked for your safety: hidden folders (starting with '.') cannot be organized.",
            }

    if _has_symlink_component(candidate, home_real):
        return False, {
            "ok": False,
            "blocked": True,
            "error": "blocked_symlink",
            "message": "Blocked for your safety: symlinked folders are not allowed.",
        }

    target_real = Path(os.path.realpath(str(candidate)))
    secret_real, why_real = is_secret_path(str(target_real))
    if secret_real:
        return False, {
            "ok": False,
            "blocked": True,
            "error": "blocked_path",
            "message": f"Blocked for your safety: protected secret path ({why_real}).",
        }

    matched_label = ""
    for label, root_real in roots:
        if _is_within(target_real, root_real):
            matched_label = label
            break

    if not matched_label:
        return False, {
            "ok": False,
            "blocked": True,
            "error": "blocked_path",
            "message": (
                "Blocked for your safety: SiOS can only organize inside your 6 safe folders "
                "(Downloads, Desktop, Documents, Pictures, Music, Videos)."
            ),
        }

    if not target_real.exists() or not target_real.is_dir():
        return False, {
            "ok": False,
            "blocked": False,
            "error": "folder_not_found",
            "message": f"The {matched_label} folder does not exist yet on this PC.",
        }

    return True, {
        "folder": matched_label,
        "target_path": str(target_real),
        "home_real": str(home_real),
    }


def _collision_safe_path(dest: Path, reserved: set[str]) -> Path:
    """Return a non-colliding destination path using ' (2)', ' (3)', ... never overwriting."""
    if not dest.exists() and str(dest) not in reserved:
        return dest
    stem = dest.stem
    suffix = dest.suffix
    parent = dest.parent
    idx = 2
    while True:
        cand = parent / f"{stem} ({idx}){suffix}"
        if not cand.exists() and str(cand) not in reserved:
            return cand
        idx += 1


def _compute_plan_hash(target_real: str, moves: list[dict[str, Any]]) -> str:
    canonical = json.dumps(
        {
            "target": target_real,
            "moves": [[m["src"], m["dst"]] for m in moves],
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _prune_pending(pending: dict[str, Any], now: float) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for tok, rec in pending.items():
        if not isinstance(rec, dict):
            continue
        exp = float(rec.get("expires_at", 0.0) or 0.0)
        if exp > now:
            out[tok] = rec
    if len(out) > MAX_PENDING_TOKENS:
        items = sorted(out.items(), key=lambda kv: float(kv[1].get("expires_at", 0.0)))
        out = dict(items[-MAX_PENDING_TOKENS:])
    return out


def plan_organization(
    folder_name: str,
    *,
    base_dir: Path | str | None = None,
    home_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Dry-run preview: plan top-level regular file organization and issue a single-use confirm_token."""
    ok, info = validate_organize_folder(folder_name, home_dir=home_dir)
    if not ok:
        return info

    folder_label = str(info["folder"])
    target_real = Path(str(info["target_path"]))
    skipped_hidden = 0
    skipped_symlinks = 0
    skipped_dirs = 0
    moves: list[dict[str, Any]] = []
    by_category: dict[str, int] = {}
    reserved_dsts: set[str] = set()

    entries = sorted(target_real.iterdir(), key=lambda p: p.name.lower())
    for entry in entries:
        name = entry.name
        if name.startswith("."):
            skipped_hidden += 1
            continue
        if entry.is_symlink():
            skipped_symlinks += 1
            continue
        if entry.is_dir():
            skipped_dirs += 1
            continue
        if not entry.is_file():
            continue

        entry_real = Path(os.path.realpath(str(entry)))
        if not _is_within(entry_real, target_real):
            skipped_symlinks += 1
            continue
        sec, _ = is_secret_path(str(entry_real))
        if sec:
            skipped_hidden += 1
            continue

        category = classify_filename(name)
        raw_dest = target_real / category / name
        safe_dest = _collision_safe_path(raw_dest, reserved_dsts)
        reserved_dsts.add(str(safe_dest))
        by_category[category] = by_category.get(category, 0) + 1
        moves.append(
            {
                "name": name,
                "final_name": safe_dest.name,
                "category": category,
                "src": str(entry_real),
                "dst": str(safe_dest),
                "relative_dst": f"{category}/{safe_dest.name}",
            }
        )

    file_count = len(moves)
    folder_count = len(by_category)
    if file_count == 0:
        return {
            "ok": True,
            "dry_run": True,
            "folder": folder_label,
            "target_path": str(target_real),
            "file_count": 0,
            "folder_count": 0,
            "by_category": {},
            "moves": [],
            "skipped_hidden": skipped_hidden,
            "skipped_symlinks": skipped_symlinks,
            "skipped_subfolders": skipped_dirs,
            "move_plan_hash": _compute_plan_hash(str(target_real), []),
            "confirm_token": None,
            "summary": f"{folder_label} is already tidy — no loose files to organize.",
        }

    plan_hash = _compute_plan_hash(str(target_real), moves)
    token = secrets.token_urlsafe(24)
    now = time.time()

    base = _resolve_base(base_dir)
    pending_path = base / PENDING_FILENAME
    pending_store = _load_json_dict(pending_path, {"version": 1, "tokens": {}})
    tokens = _prune_pending(dict(pending_store.get("tokens") or {}), now)
    tokens[token] = {
        "folder": folder_label,
        "target_path": str(target_real),
        "home_real": str(info["home_real"]),
        "move_plan_hash": plan_hash,
        "moves": moves,
        "created_at": _now_iso(),
        "expires_at": now + CONFIRM_TOKEN_TTL_SEC,
    }
    _write_private_json(pending_path, {"version": 1, "tokens": tokens})

    f_word = "file" if file_count == 1 else "files"
    d_word = "folder" if folder_count == 1 else "folders"
    summary = f"Ready to tidy {file_count} {f_word} into {folder_count} {d_word} in {folder_label}."
    return {
        "ok": True,
        "dry_run": True,
        "folder": folder_label,
        "target_path": str(target_real),
        "file_count": file_count,
        "folder_count": folder_count,
        "by_category": by_category,
        "moves": moves,
        "skipped_hidden": skipped_hidden,
        "skipped_symlinks": skipped_symlinks,
        "skipped_subfolders": skipped_dirs,
        "move_plan_hash": plan_hash,
        "confirm_token": token,
        "summary": summary,
    }


def apply_organization(
    confirm_token: str,
    *,
    base_dir: Path | str | None = None,
    home_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Validate single-use confirm_token, execute collision-safe moves, and save reversible receipt."""
    tok = str(confirm_token or "").strip()
    if not tok:
        return {
            "ok": False,
            "error": "missing_confirm_token",
            "message": "Preview the folder first and pass its confirm_token to apply.",
        }

    base = _resolve_base(base_dir)
    pending_path = base / PENDING_FILENAME
    pending_store = _load_json_dict(pending_path, {"version": 1, "tokens": {}})
    now = time.time()
    tokens = _prune_pending(dict(pending_store.get("tokens") or {}), now)
    record = tokens.pop(tok, None)
    # Consume token immediately so it can never be replayed
    _write_private_json(pending_path, {"version": 1, "tokens": tokens})

    if not isinstance(record, dict):
        return {
            "ok": False,
            "error": "invalid_or_expired_token",
            "message": "That confirmation token is invalid, expired, or was already used. Run a fresh preview first.",
        }

    effective_home = home_dir if home_dir is not None else record.get("home_real")
    target_path_str = str(record.get("target_path") or "")
    ok, info = validate_organize_folder(target_path_str, home_dir=effective_home)
    if not ok:
        return info

    folder_label = str(info["folder"])
    target_real = Path(str(info["target_path"]))
    planned_moves = list(record.get("moves") or [])
    expected_hash = str(record.get("move_plan_hash") or "")
    if expected_hash != _compute_plan_hash(str(target_real), planned_moves):
        return {
            "ok": False,
            "error": "plan_mismatch",
            "message": "The planned move list changed or did not match the confirmation token. Run a fresh preview.",
        }

    created_dirs: list[str] = []
    created_dir_set: set[str] = set()
    executed_moves: list[dict[str, Any]] = []
    skipped: list[dict[str, str]] = []
    folders_used: set[str] = set()

    for m in planned_moves:
        src = Path(str(m.get("src") or ""))
        category = str(m.get("category") or "Other")
        if category not in CATEGORY_ORDER:
            category = "Other"

        if src.name.startswith(".") or src.is_symlink() or not src.is_file():
            skipped.append({"src": str(src), "reason": "missing_or_ineligible"})
            continue

        src_real = Path(os.path.realpath(str(src)))
        if not _is_within(src_real, target_real):
            skipped.append({"src": str(src), "reason": "outside_target"})
            continue

        cat_dir = target_real / category
        if cat_dir.is_symlink():
            skipped.append({"src": str(src), "reason": "symlink_category_dir"})
            continue
        if not cat_dir.exists():
            cat_dir.mkdir(parents=False, exist_ok=True)
            cat_real = os.path.realpath(str(cat_dir))
            if cat_real not in created_dir_set:
                created_dir_set.add(cat_real)
                created_dirs.append(cat_real)

        desired_dst = cat_dir / src.name
        final_dst = _collision_safe_path(desired_dst, set())
        from sios.core.file_recovery import snapshot_before_change

        snapshot_before_change(
            src_real,
            reason="folder_organize",
            moved_to=final_dst,
            home_dir=info["home_real"],
            base_dir=base,
        )
        shutil.move(str(src_real), str(final_dst))
        folders_used.add(category)
        executed_moves.append(
            {
                "src": str(src_real),
                "dst": str(Path(os.path.realpath(str(final_dst)))),
                "category": category,
                "original_name": src.name,
                "final_name": final_dst.name,
            }
        )

    batch_id = f"org_{int(now)}_{secrets.token_hex(4)}"
    receipt = {
        "batch_id": batch_id,
        "created_at": _now_iso(),
        "folder": folder_label,
        "target_path": str(target_real),
        "home_real": str(info["home_real"]),
        "move_plan_hash": expected_hash,
        "moves": executed_moves,
        "created_dirs": created_dirs,
        "undone": False,
        "undone_at": None,
    }

    history_path = base / HISTORY_FILENAME
    history = _load_json_dict(history_path, {"version": 1, "batches": []})
    batches = [b for b in list(history.get("batches") or []) if isinstance(b, dict)]
    batches.append(receipt)
    if len(batches) > MAX_HISTORY_BATCHES:
        batches = batches[-MAX_HISTORY_BATCHES:]
    _write_private_json(history_path, {"version": 1, "batches": batches})

    moved_count = len(executed_moves)
    f_word = "file" if moved_count == 1 else "files"
    d_word = "folder" if len(folders_used) == 1 else "folders"
    summary = (
        f"Tidied {moved_count} {f_word} into {len(folders_used)} {d_word} in {folder_label}. "
        "You can undo this anytime with one click."
    )
    try:
        from sios.core.continuity_engine import record_activity_safe

        record_activity_safe(
            "file",
            f"Organized {folder_label} ({moved_count} {f_word})",
            target=str(target_real),
            intent="folder_organize",
            sios_home=base,
        )
    except Exception:
        pass

    return {
        "ok": True,
        "batch_id": batch_id,
        "folder": folder_label,
        "target_path": str(target_real),
        "moved_count": moved_count,
        "folders_used": sorted(folders_used),
        "created_dirs": created_dirs,
        "moves": executed_moves,
        "skipped": skipped,
        "summary": summary,
    }


def undo_organization(
    batch_id: str | None = None,
    *,
    base_dir: Path | str | None = None,
    home_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Revert the specified (or most recent) organization batch safely without overwriting."""
    base = _resolve_base(base_dir)
    history_path = base / HISTORY_FILENAME
    history = _load_json_dict(history_path, {"version": 1, "batches": []})
    batches = [b for b in list(history.get("batches") or []) if isinstance(b, dict)]

    target_idx = -1
    wanted = str(batch_id or "").strip()
    if wanted:
        for idx, b in enumerate(batches):
            if str(b.get("batch_id") or "") == wanted:
                if bool(b.get("undone")):
                    return {
                        "ok": False,
                        "error": "already_undone",
                        "message": f"Batch '{wanted}' was already undone.",
                    }
                target_idx = idx
                break
    else:
        for idx in range(len(batches) - 1, -1, -1):
            if not bool(batches[idx].get("undone")):
                target_idx = idx
                break

    if target_idx < 0:
        return {
            "ok": False,
            "error": "nothing_to_undo",
            "message": "There is no recent folder organization to undo.",
        }

    batch = batches[target_idx]
    effective_home = home_dir if home_dir is not None else batch.get("home_real")
    ok, info = validate_organize_folder(str(batch.get("target_path") or ""), home_dir=effective_home)
    if not ok:
        return info

    folder_label = str(info["folder"])
    target_real = Path(str(info["target_path"]))
    restored: list[dict[str, str]] = []
    skipped: list[dict[str, str]] = []

    for m in reversed(list(batch.get("moves") or [])):
        src = Path(str(m.get("src") or ""))
        dst = Path(str(m.get("dst") or ""))
        if dst.is_symlink() or src.is_symlink():
            skipped.append({"src": str(src), "dst": str(dst), "reason": "symlink_refused"})
            continue
        if not dst.exists() or not dst.is_file():
            skipped.append({"src": str(src), "dst": str(dst), "reason": "missing_at_destination"})
            continue
        dst_real = Path(os.path.realpath(str(dst)))
        src_parent_real = Path(os.path.realpath(str(src.parent)))
        if not _is_within(dst_real, target_real) or not _is_within(src_parent_real, target_real):
            skipped.append({"src": str(src), "dst": str(dst), "reason": "outside_allowlist"})
            continue
        if src.exists():
            skipped.append({"src": str(src), "dst": str(dst), "reason": "original_path_occupied"})
            continue
        shutil.move(str(dst_real), str(src))
        restored.append({"src": str(src), "dst": str(dst_real)})

    removed_dirs: list[str] = []
    for d_str in reversed(list(batch.get("created_dirs") or [])):
        d_path = Path(str(d_str))
        if not d_path.exists() or d_path.is_symlink() or not d_path.is_dir():
            continue
        d_real = Path(os.path.realpath(str(d_path)))
        if not _is_within(d_real, target_real) or d_real == target_real:
            continue
        try:
            if not any(d_real.iterdir()):
                os.rmdir(str(d_real))
                removed_dirs.append(str(d_real))
        except OSError:
            pass

    batch["undone"] = True
    batch["undone_at"] = _now_iso()
    batches[target_idx] = batch
    _write_private_json(history_path, {"version": 1, "batches": batches})

    restored_count = len(restored)
    f_word = "file" if restored_count == 1 else "files"
    summary = (
        f"Undid folder tidy in {folder_label}: restored {restored_count} {f_word} to their original spots"
        + (f" and removed {len(removed_dirs)} empty folder(s)." if removed_dirs else ".")
    )
    return {
        "ok": True,
        "batch_id": str(batch.get("batch_id") or ""),
        "folder": folder_label,
        "restored_count": restored_count,
        "skipped_count": len(skipped),
        "restored": restored,
        "skipped": skipped,
        "removed_dirs": removed_dirs,
        "summary": summary,
    }


def get_organize_history(
    *,
    base_dir: Path | str | None = None,
    limit: int = 10,
) -> dict[str, Any]:
    """Return recent organization receipts so UI/CLI can show Undo availability."""
    base = _resolve_base(base_dir)
    history = _load_json_dict(base / HISTORY_FILENAME, {"version": 1, "batches": []})
    batches = [b for b in list(history.get("batches") or []) if isinstance(b, dict)]
    active = [b for b in batches if not bool(b.get("undone"))]
    cap = max(1, min(int(limit or 10), MAX_HISTORY_BATCHES))
    return {
        "ok": True,
        "can_undo": bool(active),
        "latest_batch_id": str(active[-1].get("batch_id")) if active else None,
        "batches": list(reversed(batches[-cap:])),
    }
