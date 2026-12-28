"""Plain-English Safe Batch File Renamer (ADR 0119).

Stdlib-only batch file renamer with strict Audit 4 user-folder allowlist
enforcement (Desktop, Documents, Downloads, Pictures, Music, Videos, and
SIOS_HOME), refusing symlinks, traversal, hidden/secret paths, and non-regular
files. Supports plain-English rules (clean_names, find_replace, prefix, suffix,
number_sequence), deterministic collision resolution (never overwrites existing
files), single-use confirmation tokens, two-phase swap-safe renaming, and 0o600
reversible undo history.
"""

from __future__ import annotations

import json
import os
import re
import secrets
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
_CLEAN_SEP_RE = re.compile(r"[\s_]+")
_CLEAN_STRIP_RE = re.compile(r"[^A-Za-z0-9-]+")
_MULTI_DASH_RE = re.compile(r"-{2,}")
_SAFE_PART_RE = re.compile(r"[^A-Za-z0-9._\- ]+")

VALID_RULES = ("clean_names", "find_replace", "prefix", "suffix", "number_sequence")
DEFAULT_MAX_FILES = 200
MAX_FILES_HARD_CAP = 200
_TOKEN_TTL_SECONDS = 1800
_MAX_PENDING_TOKENS = 64
_MAX_HISTORY_ENTRIES = 50
_PUBLIC_HISTORY_LIMIT = 20


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _resolve_sios_home(sios_home: Path | str | None = None) -> Path:
    if sios_home is not None:
        return Path(sios_home).expanduser().resolve()
    env = os.environ.get("SIOS_HOME")
    if env:
        return Path(env).expanduser().resolve()
    return (Path.home() / ".sios").resolve()


def _resolve_home_dir(home_dir: Path | str | None = None) -> Path:
    if home_dir is not None:
        return Path(home_dir).expanduser().resolve()
    return Path.home().resolve()


def _is_within(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def _has_symlink_component(raw_path: Path, stop_at: Path) -> bool:
    cur = raw_path
    stop_real = Path(os.path.realpath(str(stop_at)))
    seen: set[str] = set()
    while True:
        key = str(cur)
        if key in seen:
            break
        seen.add(key)
        try:
            if cur.is_symlink():
                return True
        except OSError:
            return True
        try:
            if Path(os.path.realpath(str(cur))) == stop_real:
                break
        except OSError:
            pass
        if cur.parent == cur:
            break
        cur = cur.parent
    return False


def _history_path(sios_home: Path) -> Path:
    return sios_home / "rename_history.json"


def _tokens_path(sios_home: Path) -> Path:
    return sios_home / "rename_tokens.json"


def _write_json_0600(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(6)}.tmp")
    raw = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(raw)
        os.chmod(str(tmp), 0o600)
        os.replace(str(tmp), str(path))
        os.chmod(str(path), 0o600)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _read_json(path: Path, default: dict[str, Any]) -> dict[str, Any]:
    if not path.exists():
        return dict(default)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else dict(default)
    except Exception:
        return dict(default)


def _validate_allowlisted_folder(
    raw: str | Path,
    *,
    sios_home: Path | str | None = None,
    home_dir: Path | str | None = None,
) -> tuple[bool, str, Path | None]:
    raw_str = str(raw or "").strip()
    if not raw_str:
        return False, "Please provide a folder path inside your user folders.", None
    if "\x00" in raw_str or _SHELL_META_RE.search(raw_str):
        return False, "Refused: path contains unsafe control or shell characters.", None

    p_raw = Path(raw_str).expanduser()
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
            return False, "Refused: hidden folders cannot be accessed.", None
        trash_real = Path(os.path.realpath(str(sios_real / "trash")))
        if _is_within(real, trash_real):
            return False, "Refused: internal trash folder cannot be targeted.", None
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
                "Refused: Batch Renamer only works inside Desktop, Documents, Downloads, Pictures, Music, Videos, or SIOS_HOME.",
                None,
            )
        if not rel_home.parts or rel_home.parts[0] not in ALLOWED_USER_HOME_DIRS:
            return (
                False,
                "Refused: Batch Renamer only works inside Desktop, Documents, Downloads, Pictures, Music, Videos, or SIOS_HOME.",
                None,
            )
        if has_hidden_component(rel_home):
            return False, "Refused: hidden folders cannot be accessed.", None

    if not real.exists() or not real.is_dir() or real.is_symlink():
        return False, "Folder not found inside your allowed user folders.", None
    return True, "ok", real


def _sanitize_stem(raw_stem: str, fallback: str = "file") -> str:
    cleaned = _SAFE_PART_RE.sub("", str(raw_stem or "")).strip().strip(".")
    cleaned = cleaned.replace("..", "")
    if not cleaned:
        return fallback
    return cleaned[:180]


def _sanitize_token_text(raw_text: str) -> str:
    cleaned = _SAFE_PART_RE.sub("", str(raw_text or "")).strip()
    cleaned = cleaned.replace("..", "").lstrip(".")
    return cleaned[:80]


def _apply_rule_to_stem(
    stem: str,
    rule: str,
    *,
    index: int,
    find: str,
    replace: str,
    case_sensitive: bool,
    prefix: str,
    suffix: str,
    base: str,
    start: int,
    pad: int,
) -> str:
    if rule == "clean_names":
        s = _CLEAN_SEP_RE.sub("-", stem.strip())
        s = _CLEAN_STRIP_RE.sub("", s)
        s = _MULTI_DASH_RE.sub("-", s).strip("-").lower()
        return s or "file"

    if rule == "find_replace":
        if case_sensitive:
            new_s = stem.replace(find, replace)
        else:
            new_s = re.sub(re.escape(find), lambda _m: replace, stem, flags=re.IGNORECASE)
        return _sanitize_stem(new_s, fallback=stem or "file")

    if rule == "prefix":
        return _sanitize_stem(f"{prefix}{stem}", fallback=stem or "file")

    if rule == "suffix":
        return _sanitize_stem(f"{stem}{suffix}", fallback=stem or "file")

    if rule == "number_sequence":
        seq_num = start + index
        return _sanitize_stem(f"{base}-{seq_num:0{pad}d}", fallback=f"file-{seq_num:0{pad}d}")

    return stem


def _store_token(sios_home: Path, payload: dict[str, Any]) -> str:
    tpath = _tokens_path(sios_home)
    data = _read_json(tpath, {"tokens": {}})
    tokens = data.get("tokens")
    if not isinstance(tokens, dict):
        tokens = {}
    now = time.time()
    fresh: dict[str, Any] = {}
    for k, v in tokens.items():
        if isinstance(v, dict) and float(v.get("expires_at", 0)) > now:
            fresh[k] = v
    if len(fresh) >= _MAX_PENDING_TOKENS:
        oldest = sorted(fresh.items(), key=lambda kv: float(kv[1].get("created_at", 0)))
        for k, _ in oldest[: len(fresh) - _MAX_PENDING_TOKENS + 1]:
            fresh.pop(k, None)
    token = f"rn_{secrets.token_urlsafe(18)}"
    fresh[token] = {
        **payload,
        "created_at": now,
        "expires_at": now + _TOKEN_TTL_SECONDS,
    }
    _write_json_0600(tpath, {"tokens": fresh})
    return token


def _consume_token(sios_home: Path, confirm_token: str) -> dict[str, Any] | None:
    tok = str(confirm_token or "").strip()
    if not tok:
        return None
    tpath = _tokens_path(sios_home)
    data = _read_json(tpath, {"tokens": {}})
    tokens = data.get("tokens")
    if not isinstance(tokens, dict) or tok not in tokens:
        return None
    entry = tokens.pop(tok, None)
    _write_json_0600(tpath, {"tokens": tokens})
    if not isinstance(entry, dict):
        return None
    if float(entry.get("expires_at", 0)) <= time.time():
        return None
    return entry


def preview_batch_rename(
    folder_path: str | Path,
    rule: str,
    *,
    find: str = "",
    replace: str = "",
    case_sensitive: bool = False,
    prefix: str = "",
    suffix: str = "",
    base: str = "",
    start: int = 1,
    pad: int = 2,
    max_files: int = DEFAULT_MAX_FILES,
    sios_home: Path | str | None = None,
    home_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Preview a collision-safe, plain-English batch rename without modifying files."""
    rule_clean = str(rule or "").strip().lower()
    if rule_clean not in VALID_RULES:
        return {
            "ok": False,
            "error": f"Unknown rename rule '{rule_clean}'. Choose one of: {', '.join(VALID_RULES)}.",
        }

    ok, msg, folder = _validate_allowlisted_folder(
        folder_path, sios_home=sios_home, home_dir=home_dir
    )
    if not ok or folder is None:
        return {"ok": False, "error": msg}

    try:
        cap = max(1, min(int(max_files), MAX_FILES_HARD_CAP))
    except (TypeError, ValueError):
        cap = DEFAULT_MAX_FILES

    try:
        start_int = max(0, min(int(start), 999999))
    except (TypeError, ValueError):
        start_int = 1
    try:
        pad_int = max(1, min(int(pad), 6))
    except (TypeError, ValueError):
        pad_int = 2

    safe_prefix = _sanitize_token_text(prefix)
    safe_suffix = _sanitize_token_text(suffix)
    safe_base = _sanitize_token_text(base) or "item"
    find_str = str(find or "")
    replace_str = str(replace or "")

    if rule_clean == "find_replace" and not find_str:
        return {"ok": False, "error": "Please provide text to find for find_replace."}
    if rule_clean == "prefix" and not safe_prefix:
        return {"ok": False, "error": "Please provide a valid prefix to add."}
    if rule_clean == "suffix" and not safe_suffix:
        return {"ok": False, "error": "Please provide a valid suffix to add."}

    all_existing_names: set[str] = set()
    candidates: list[Path] = []
    skipped_count = 0

    try:
        entries = sorted(folder.iterdir(), key=lambda p: p.name.lower())
    except OSError as exc:
        return {"ok": False, "error": f"Could not read folder: {exc}"}

    for entry in entries:
        all_existing_names.add(entry.name)
        if entry.name.startswith("."):
            skipped_count += 1
            continue
        try:
            st = os.lstat(str(entry))
        except OSError:
            skipped_count += 1
            continue
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            skipped_count += 1
            continue
        if is_secret_path(entry)[0]:
            skipped_count += 1
            continue
        candidates.append(entry)

    truncated = len(candidates) > cap
    if truncated:
        candidates = candidates[:cap]

    desired: list[tuple[Path, str, str]] = []
    for idx, fpath in enumerate(candidates):
        ext = fpath.suffix
        stem = fpath.stem
        new_stem = _apply_rule_to_stem(
            stem,
            rule_clean,
            index=idx,
            find=find_str,
            replace=replace_str,
            case_sensitive=bool(case_sensitive),
            prefix=safe_prefix,
            suffix=safe_suffix,
            base=safe_base,
            start=start_int,
            pad=pad_int,
        )
        raw_new_name = f"{new_stem}{ext}"
        desired.append((fpath, new_stem, raw_new_name))

    changing_old_names = {
        fpath.name for fpath, _ns, raw_name in desired if raw_name != fpath.name
    }
    occupied = set(all_existing_names) - changing_old_names

    changes: list[dict[str, str]] = []
    unchanged_count = 0
    for fpath, new_stem, raw_new_name in desired:
        if raw_new_name == fpath.name:
            unchanged_count += 1
            continue
        ext = fpath.suffix
        final_name = raw_new_name
        counter = 2
        while final_name in occupied or final_name.startswith("."):
            final_name = f"{new_stem}-{counter}{ext}"
            counter += 1
        occupied.add(final_name)
        changes.append(
            {
                "old_path": str(fpath),
                "new_path": str(folder / final_name),
                "old_name": fpath.name,
                "new_name": final_name,
            }
        )

    sios_root = _resolve_sios_home(sios_home)
    confirm_token = ""
    if changes:
        confirm_token = _store_token(
            sios_root,
            {
                "folder_path": str(folder),
                "rule": rule_clean,
                "changes": changes,
            },
        )
        summary = (
            f"Ready to rename {len(changes)} file(s) in {folder.name} using '{rule_clean}' "
            f"({unchanged_count} unchanged, 0 overwrites). Confirm to apply — 100% undoable."
        )
    else:
        summary = f"No filenames in {folder.name} need changes for rule '{rule_clean}'."

    return {
        "ok": True,
        "folder_path": str(folder),
        "rule": rule_clean,
        "total_scanned": len(candidates),
        "changed_count": len(changes),
        "unchanged_count": unchanged_count,
        "skipped_count": skipped_count,
        "truncated": truncated,
        "changes": changes,
        "confirm_token": confirm_token,
        "summary": summary,
    }


def _two_phase_rename(
    folder: Path, pairs: list[tuple[Path, Path]], tag: str
) -> tuple[bool, str]:
    """Perform a collision-safe, swap-safe two-phase rename inside one folder."""
    if not pairs:
        return True, "ok"

    src_set = {src.name for src, _dst in pairs}
    dst_set = {dst.name for _src, dst in pairs}
    if len(src_set) != len(pairs) or len(dst_set) != len(pairs):
        return False, "Refused: duplicate source or destination names in rename plan."

    for src, dst in pairs:
        if src.parent != folder or dst.parent != folder:
            return False, "Refused: rename targets must stay inside the same folder."
        try:
            st = os.lstat(str(src))
        except OSError:
            return False, f"File no longer exists: {src.name}"
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            return False, f"Refused: '{src.name}' is not a regular file."
        if dst.name not in src_set and dst.exists():
            return False, f"Refused: destination '{dst.name}' already exists."

    temps: list[tuple[Path, Path, Path]] = []
    phase1_done: list[tuple[Path, Path]] = []
    try:
        for idx, (src, dst) in enumerate(pairs):
            tmp_name = f".sios-rn-{tag}-{idx}-{secrets.token_hex(4)}.tmp"
            tmp_path = folder / tmp_name
            while tmp_path.exists():
                tmp_path = folder / f".sios-rn-{tag}-{idx}-{secrets.token_hex(6)}.tmp"
            os.rename(str(src), str(tmp_path))
            phase1_done.append((src, tmp_path))
            temps.append((src, tmp_path, dst))
    except OSError as exc:
        for orig_src, tmp_path in reversed(phase1_done):
            try:
                if tmp_path.exists() and not orig_src.exists():
                    os.rename(str(tmp_path), str(orig_src))
            except OSError:
                pass
        return False, f"Rename paused safely (no files lost): {exc}"

    phase2_done: list[tuple[Path, Path, Path]] = []
    try:
        for src, tmp_path, dst in temps:
            os.rename(str(tmp_path), str(dst))
            phase2_done.append((src, tmp_path, dst))
    except OSError as exc:
        for _src, tmp_path, dst in reversed(phase2_done):
            try:
                if dst.exists() and not tmp_path.exists():
                    os.rename(str(dst), str(tmp_path))
            except OSError:
                pass
        for orig_src, tmp_path, _dst in reversed(temps):
            try:
                if tmp_path.exists() and not orig_src.exists():
                    os.rename(str(tmp_path), str(orig_src))
            except OSError:
                pass
        return False, f"Rename rolled back safely: {exc}"

    return True, "ok"


def execute_batch_rename(
    confirm_token: str,
    *,
    sios_home: Path | str | None = None,
    home_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Consume a single-use confirm_token and execute the previewed batch rename."""
    sios_root = _resolve_sios_home(sios_home)
    entry = _consume_token(sios_root, confirm_token)
    if entry is None:
        return {
            "ok": False,
            "error": "Invalid, expired, or already-used confirmation token. Please run preview again.",
        }

    folder_str = str(entry.get("folder_path") or "")
    rule_clean = str(entry.get("rule") or "clean_names")
    raw_changes = entry.get("changes")
    if not isinstance(raw_changes, list) or not raw_changes:
        return {"ok": False, "error": "Nothing to rename in this preview."}

    ok, msg, folder = _validate_allowlisted_folder(
        folder_str, sios_home=sios_root, home_dir=home_dir
    )
    if not ok or folder is None:
        return {"ok": False, "error": msg}

    pairs: list[tuple[Path, Path]] = []
    changes: list[dict[str, str]] = []
    for item in raw_changes:
        if not isinstance(item, dict):
            continue
        old_name = str(item.get("old_name") or "").strip()
        new_name = str(item.get("new_name") or "").strip()
        if not old_name or not new_name or "/" in old_name or "/" in new_name or "\\" in old_name or "\\" in new_name:
            return {"ok": False, "error": "Refused: invalid filename in rename plan."}
        src = folder / old_name
        dst = folder / new_name
        pairs.append((src, dst))
        changes.append(
            {
                "old_path": str(src),
                "new_path": str(dst),
                "old_name": old_name,
                "new_name": new_name,
            }
        )

    from sios.core.file_recovery import snapshot_before_change

    for snap_src, snap_dst in pairs:
        snapshot_before_change(
            snap_src,
            reason="batch_rename",
            moved_to=snap_dst,
            home_dir=home_dir,
            base_dir=sios_root,
        )

    batch_id = f"rn-{secrets.token_hex(6)}"
    ok_rn, err_rn = _two_phase_rename(folder, pairs, batch_id)
    if not ok_rn:
        return {"ok": False, "error": err_rn}

    hpath = _history_path(sios_root)
    hist = _read_json(hpath, {"batches": []})
    batches = hist.get("batches")
    if not isinstance(batches, list):
        batches = []
    record = {
        "batch_id": batch_id,
        "timestamp": _utc_now(),
        "folder_path": str(folder),
        "rule": rule_clean,
        "renamed_count": len(changes),
        "changes": changes,
        "undone": False,
        "undone_at": None,
    }
    batches.append(record)
    batches = batches[-_MAX_HISTORY_ENTRIES:]
    _write_json_0600(hpath, {"batches": batches})

    return {
        "ok": True,
        "batch_id": batch_id,
        "folder_path": str(folder),
        "rule": rule_clean,
        "renamed_count": len(changes),
        "changes": changes,
        "summary": f"Renamed {len(changes)} file(s) in {folder.name}. Batch ID: {batch_id} (undo anytime).",
    }


def undo_batch_rename(
    batch_id: str | None = None,
    *,
    sios_home: Path | str | None = None,
    home_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Restore every renamed file in a batch back to its original filename."""
    sios_root = _resolve_sios_home(sios_home)
    hpath = _history_path(sios_root)
    hist = _read_json(hpath, {"batches": []})
    batches = hist.get("batches")
    if not isinstance(batches, list) or not batches:
        return {"ok": False, "error": "No batch rename history found to undo."}

    target_idx: int | None = None
    wanted = str(batch_id or "").strip()
    if wanted:
        for i in range(len(batches) - 1, -1, -1):
            b = batches[i]
            if isinstance(b, dict) and str(b.get("batch_id")) == wanted:
                target_idx = i
                break
        if target_idx is None:
            return {"ok": False, "error": f"Batch '{wanted}' was not found in rename history."}
    else:
        for i in range(len(batches) - 1, -1, -1):
            b = batches[i]
            if isinstance(b, dict) and not b.get("undone"):
                target_idx = i
                break
        if target_idx is None:
            return {"ok": False, "error": "All previous rename batches have already been undone."}

    record = batches[target_idx]
    if record.get("undone"):
        return {"ok": False, "error": f"Batch '{record.get('batch_id')}' was already undone."}

    ok, msg, folder = _validate_allowlisted_folder(
        str(record.get("folder_path") or ""), sios_home=sios_root, home_dir=home_dir
    )
    if not ok or folder is None:
        return {"ok": False, "error": msg}

    raw_changes = record.get("changes")
    if not isinstance(raw_changes, list) or not raw_changes:
        return {"ok": False, "error": "Batch record has no changes to restore."}

    reverse_pairs: list[tuple[Path, Path]] = []
    for item in raw_changes:
        if not isinstance(item, dict):
            continue
        old_name = str(item.get("old_name") or "").strip()
        new_name = str(item.get("new_name") or "").strip()
        if not old_name or not new_name:
            return {"ok": False, "error": "Corrupted rename history entry."}
        reverse_pairs.append((folder / new_name, folder / old_name))

    bid = str(record.get("batch_id") or "undo")
    ok_rn, err_rn = _two_phase_rename(folder, reverse_pairs, f"undo-{bid}")
    if not ok_rn:
        return {"ok": False, "error": err_rn}

    record["undone"] = True
    record["undone_at"] = _utc_now()
    batches[target_idx] = record
    _write_json_0600(hpath, {"batches": batches})

    return {
        "ok": True,
        "batch_id": bid,
        "folder_path": str(folder),
        "restored_count": len(reverse_pairs),
        "summary": f"Restored {len(reverse_pairs)} file(s) in {folder.name} back to their original names.",
    }


def get_rename_history(
    *, sios_home: Path | str | None = None
) -> dict[str, Any]:
    """Return the last 20 batch rename records."""
    sios_root = _resolve_sios_home(sios_home)
    hist = _read_json(_history_path(sios_root), {"batches": []})
    batches = hist.get("batches")
    if not isinstance(batches, list):
        batches = []
    recent = [b for b in batches if isinstance(b, dict)][-_PUBLIC_HISTORY_LIMIT:]
    recent.reverse()
    return {
        "ok": True,
        "count": len(recent),
        "batches": recent,
    }
