"""Bulletproof 'Undo Anything' File & OS Recovery (ADR 0133, expanded in ADR 0135).

Finds and safely recovers:
  1. Accidentally deleted files in XDG Trash (~/.local/share/Trash/files + info/*.trashinfo)
  2. Overwritten, edited, or moved/renamed user files via lightweight local pre-change
     snapshots (SIOS_HOME/file_snapshots/, 0o700 dir, 0o600 files, bounded size & count)
  3. Recent OS/settings/workspace/lockdown actions in SiOS Rewind Hub

Security & safety invariants:
- Zero sudo, zero shell=True, 100% offline.
- Preview-first: searching and previewing NEVER mutates any file.
- Single-use confirm_token stored with 0o600 permissions inside SIOS_HOME.
- Hard-blocks path traversal ('..'), symlinks, and secret/credential paths via is_secret_path()
  — secret files are NEVER snapshotted, NEVER listed, and NEVER leaked.
- Strictly non-clobbering restore: when restoring over an existing file, either saves a
  pre-restore safety snapshot first (making the undo itself undoable) or writes alongside
  as *_restored_N.* so user data is NEVER lost during undo.
"""

from __future__ import annotations

import difflib
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from sios.core.atomic import write_atomic_bytes
from sios.paths import sios_home
from sios.security.guard import is_secret_path

PENDING_FILENAME = "file_recovery_pending.json"
SNAPSHOTS_DIRNAME = "file_snapshots"
SNAPSHOT_INDEX_FILENAME = "index.json"
TOKEN_TTL_SECONDS = 900
MAX_PENDING_TOKENS = 20

# Weak-PC friendly storage caps for local pre-change file snapshots
MAX_FILE_SNAPSHOT_BYTES = 10 * 1024 * 1024   # 10 MiB per file
MAX_FILE_SNAPSHOTS = 40
MAX_TOTAL_SNAPSHOT_BYTES = 64 * 1024 * 1024  # 64 MiB total

_FILLER_WORDS = frozenset(
    {
        "i", "me", "my", "mine", "we", "our", "you", "your", "please", "pls",
        "can", "could", "would", "will", "help", "just", "accidentally",
        "accidntally", "accident", "by", "mistake", "oops", "deleted", "delted",
        "delete", "erased", "erase", "removed", "remove", "trashed", "trash",
        "lost", "dropped", "get", "it", "them", "back", "restore", "recover",
        "undelete", "undo", "bring", "find", "put", "file", "files", "the", "a",
        "an", "that", "this", "some", "from", "in", "on", "to", "of", "for",
        "and", "or", "deleting", "removing", "erasing", "trashing", "now", "asap",
        "again", "earlier", "today", "yesterday", "ago", "recently", "lately",
        "messed", "mess", "up", "old", "version", "previous", "prev", "original",
        "overwrote", "overwritten", "overwrite", "changed", "change", "changes",
        "renamed", "rename", "moved", "move", "where", "did", "go", "went",
        "what", "everything", "how", "was", "last", "action", "revert", "rewind",
        "rollback", "s",
    }
)

_OVERWRITE_HINT_RE = re.compile(
    r"\b(?:old\s+version|previous\s+version|earlier\s+version|yesterday|messed\s+up|overwrote|overwritten|overwrite|renamed|moved)\b",
    re.IGNORECASE,
)

_GENERAL_UNDO_RE = re.compile(
    r"\b(?:undo\s+(?:what\s+i\s+just\s+did|my\s+last|last)|revert\s+(?:my\s+)?last\s+change|put\s+everything\s+back|how\s+it\s+was|undo\s+everything)\b",
    re.IGNORECASE,
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _parse_ts_epoch(ts: str) -> float:
    raw = str(ts or "").strip()
    if not raw:
        return 0.0
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return 0.0


def extract_recovery_target(text: str) -> str:
    """Extract the filename or subject mentioned in a natural-language undo/recovery request."""
    raw = str(text or "").strip()
    if not raw or _GENERAL_UNDO_RE.search(raw):
        return ""
    quoted = re.search(r"""["']([^"']{2,120})["']""", raw)
    if quoted:
        return quoted.group(1).strip()
    ext_match = re.search(r"\b([A-Za-z0-9_\-]+\.[A-Za-z0-9]{1,8})\b", raw)
    if ext_match:
        return ext_match.group(1).strip()

    tokens = re.findall(r"[A-Za-z0-9_\-]+", raw.lower())
    meaningful = [t for t in tokens if t not in _FILLER_WORDS and len(t) >= 2]
    return " ".join(meaningful[:4]).strip()


def _ensure_snapshot_dir(base: Path) -> Path:
    sdir = base / SNAPSHOTS_DIRNAME
    sdir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(sdir, 0o700)
    except OSError:
        pass
    return sdir


def _load_snapshot_index(base: Path) -> list[dict[str, Any]]:
    idx_path = base / SNAPSHOTS_DIRNAME / SNAPSHOT_INDEX_FILENAME
    if not idx_path.is_file():
        return []
    try:
        raw = json.loads(idx_path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, list) else []
    except (OSError, json.JSONDecodeError):
        return []


def _save_snapshot_index(base: Path, entries: list[dict[str, Any]]) -> None:
    sdir = _ensure_snapshot_dir(base)
    idx_path = sdir / SNAPSHOT_INDEX_FILENAME
    write_atomic_bytes(idx_path, (json.dumps(entries, indent=2) + "\n").encode("utf-8"), mode=0o600)


def _prune_snapshots(base: Path, entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Enforce weak-PC friendly count and total byte budgets, pruning oldest snapshots first."""
    sdir = base / SNAPSHOTS_DIRNAME
    kept = list(entries)
    while len(kept) > MAX_FILE_SNAPSHOTS:
        oldest = kept.pop(0)
        blob = sdir / str(oldest.get("blob_name") or "")
        try:
            if blob.is_file():
                blob.unlink(missing_ok=True)
        except OSError:
            pass
    total_bytes = sum(int(e.get("size_bytes") or 0) for e in kept)
    while kept and total_bytes > MAX_TOTAL_SNAPSHOT_BYTES:
        oldest = kept.pop(0)
        total_bytes -= int(oldest.get("size_bytes") or 0)
        blob = sdir / str(oldest.get("blob_name") or "")
        try:
            if blob.is_file():
                blob.unlink(missing_ok=True)
        except OSError:
            pass
    return kept


def snapshot_user_file(
    path: Path | str,
    *,
    reason: str = "pre_change",
    moved_to: Path | str | None = None,
    home_dir: Path | str | None = None,
    base_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Capture a bounded, private pre-change snapshot of a user file before overwrite/rename/move."""
    base = Path(base_dir).expanduser().resolve() if base_dir is not None else sios_home().resolve()
    raw_path = Path(path).expanduser()
    if ".." in raw_path.parts:
        return {"ok": False, "error": "path_traversal", "summary": "Path traversal rejected."}
    if raw_path.is_symlink():
        return {"ok": False, "error": "symlink_rejected", "summary": "Symlinks are not snapshotted."}
    resolved = raw_path.resolve(strict=False)
    blocked, why = is_secret_path(resolved)
    if blocked:
        return {"ok": False, "error": "secret_path_blocked", "summary": why}
    if home_dir is not None:
        home = Path(home_dir).expanduser().resolve()
        try:
            resolved.relative_to(home)
        except ValueError:
            return {"ok": False, "error": "outside_home", "summary": "Only files inside your home folder are snapshotted."}
    if not resolved.is_file():
        return {"ok": False, "error": "file_not_found", "summary": f"File not found: {resolved.name}"}

    try:
        size = resolved.stat().st_size
    except OSError as exc:
        return {"ok": False, "error": "stat_failed", "summary": str(exc)}
    if size > MAX_FILE_SNAPSHOT_BYTES:
        return {
            "ok": False,
            "error": "file_too_large",
            "summary": f"Skipped snapshot for '{resolved.name}' (exceeds 10 MiB lightweight cap).",
        }

    try:
        data = resolved.read_bytes()
    except OSError as exc:
        return {"ok": False, "error": "read_failed", "summary": str(exc)}

    moved_str = ""
    if moved_to is not None:
        mp = Path(moved_to).expanduser().resolve(strict=False)
        m_blocked, _ = is_secret_path(mp)
        if not m_blocked:
            moved_str = str(mp)

    sdir = _ensure_snapshot_dir(base)
    snap_id = "fsnap-" + secrets.token_hex(6)
    blob_name = f"{snap_id}.bin"
    write_atomic_bytes(sdir / blob_name, data, mode=0o600)

    now_iso = _now_iso()
    record = {
        "id": snap_id,
        "blob_name": blob_name,
        "filename": resolved.name,
        "original_path": str(resolved),
        "moved_to": moved_str,
        "reason": str(reason or "pre_change")[:40],
        "sha256": hashlib.sha256(data).hexdigest(),
        "size_bytes": len(data),
        "created_at": now_iso,
        "created_epoch": time.time(),
        "undone": False,
    }
    entries = _load_snapshot_index(base)
    entries.append(record)
    entries = _prune_snapshots(base, entries)
    _save_snapshot_index(base, entries)

    return {
        "ok": True,
        "snapshot_id": snap_id,
        "filename": resolved.name,
        "original_path": str(resolved),
        "size_bytes": len(data),
        "created_at": now_iso,
        "summary": f"Saved a safety snapshot of '{resolved.name}' ({len(data)} bytes) before changes.",
    }


def snapshot_before_change(
    path: Path | str,
    *,
    reason: str = "pre_change",
    moved_to: Path | str | None = None,
    home_dir: Path | str | None = None,
    base_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Fail-safe automatic pre-change snapshot helper for SiOS file tools.

    - Strictly skips secret/credential paths via is_secret_path() (never snapshots passwords/keys).
    - Silently skips missing paths (e.g. brand-new files being created for the first time).
    - Respects the 10 MiB per-file and 64 MiB total lightweight caps.
    - Never raises so the calling file operation is never broken by snapshot bookkeeping.
    """
    try:
        raw = Path(path).expanduser()
        if raw.is_symlink() or not raw.is_file():
            return {"ok": False, "skipped": True, "error": "file_not_found"}
        res = snapshot_user_file(
            raw,
            reason=reason,
            moved_to=moved_to,
            home_dir=home_dir,
            base_dir=base_dir,
        )
        if not res.get("ok"):
            res["skipped"] = True
        return res
    except Exception as exc:
        return {"ok": False, "skipped": True, "error": "snapshot_failed", "summary": str(exc)}


def list_file_snapshots(
    *,
    query: str = "",
    home_dir: Path | str | None = None,
    base_dir: Path | str | None = None,
    limit: int = 20,
) -> dict[str, Any]:
    """List recoverable pre-change file snapshots (strictly filtering out secret paths)."""
    _ = home_dir
    base = Path(base_dir).expanduser().resolve() if base_dir is not None else sios_home().resolve()
    items = _scan_file_snapshots(base, query.strip())
    items.sort(key=lambda c: (-float(c.get("timestamp_epoch") or 0.0), str(c.get("filename") or "")))
    top = items[: max(1, int(limit))]
    return {
        "ok": True,
        "count": len(top),
        "snapshots": top,
        "summary": f"{len(top)} file snapshot(s) ready to restore." if top else "No file snapshots saved yet.",
    }


def _parse_trashinfo(info_path: Path) -> tuple[str, str]:
    """Parse XDG .trashinfo file for (Path, DeletionDate)."""
    orig_path = ""
    deleted_at = ""
    try:
        for line in info_path.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("Path="):
                orig_path = unquote(line[5:].strip())
            elif line.startswith("DeletionDate="):
                deleted_at = line[13:].strip()
    except OSError:
        pass
    return orig_path, deleted_at


def _score_candidate(query: str, filename: str, original_path: str) -> float:
    """Return a [0.0, 1.0] fuzzy relevance score for a candidate against query."""
    q = (query or "").strip().lower()
    if not q:
        return 0.5
    fname = filename.lower()
    stem = Path(filename).stem.lower()
    full = f"{fname} {original_path.lower()}"

    if q == fname or q == stem:
        return 1.0
    if q in fname or q in stem:
        return 0.92
    q_tokens = [t for t in re.findall(r"[a-z0-9]+", q) if len(t) >= 2]
    f_tokens = [t for t in re.findall(r"[a-z0-9]+", full) if len(t) >= 2]
    if q_tokens and f_tokens:
        hits = 0
        for qt in q_tokens:
            if any(
                qt in ft or ft in qt or (len(qt) >= 4 and difflib.SequenceMatcher(None, qt, ft).ratio() >= 0.78)
                for ft in f_tokens
            ):
                hits += 1
        if hits > 0:
            return round(0.75 + 0.2 * (hits / len(q_tokens)), 3)
    ratio = max(
        difflib.SequenceMatcher(None, q, fname).ratio(),
        difflib.SequenceMatcher(None, q, stem).ratio(),
    )
    return round(ratio, 3)


def _scan_xdg_trash(home: Path, query: str) -> list[dict[str, Any]]:
    trash_dir = home / ".local" / "share" / "Trash"
    files_dir = trash_dir / "files"
    info_dir = trash_dir / "info"
    if not files_dir.is_dir():
        return []

    out: list[dict[str, Any]] = []
    try:
        entries = sorted(files_dir.iterdir(), key=lambda p: p.stat().st_mtime if p.exists() else 0.0, reverse=True)
    except OSError:
        return []

    for fpath in entries:
        if fpath.is_symlink():
            continue
        name = fpath.name
        info_path = info_dir / f"{name}.trashinfo"
        orig_raw, deleted_at = _parse_trashinfo(info_path) if info_path.is_file() else ("", "")
        if orig_raw:
            orig_path = Path(orig_raw) if os.path.isabs(orig_raw) else (home / orig_raw)
        else:
            orig_path = home / "Documents" / name

        blocked, _ = is_secret_path(orig_path)
        if blocked:
            continue

        score = _score_candidate(query, name, str(orig_path))
        if query and score < 0.35:
            continue

        try:
            st = fpath.stat()
            size_bytes = st.st_size if fpath.is_file() else 0
            mtime = st.st_mtime
        except OSError:
            size_bytes = 0
            mtime = 0.0

        ts_epoch = _parse_ts_epoch(deleted_at) or mtime
        cid = "xdg-" + hashlib.sha256(f"{name}|{orig_path}".encode("utf-8")).hexdigest()[:12]
        out.append(
            {
                "id": cid,
                "source": "xdg_trash",
                "filename": name,
                "trash_path": str(fpath),
                "info_path": str(info_path) if info_path.is_file() else "",
                "original_path": str(orig_path),
                "deleted_at": deleted_at,
                "timestamp_epoch": ts_epoch,
                "size_bytes": size_bytes,
                "score": score,
            }
        )
    return out


def _scan_file_snapshots(base: Path, query: str) -> list[dict[str, Any]]:
    sdir = base / SNAPSHOTS_DIRNAME
    if not sdir.is_dir():
        return []
    entries = _load_snapshot_index(base)
    out: list[dict[str, Any]] = []
    for rec in reversed(entries):
        if not isinstance(rec, dict) or rec.get("undone"):
            continue
        blob = sdir / str(rec.get("blob_name") or "")
        if not blob.is_file() or blob.is_symlink():
            continue
        orig_str = str(rec.get("original_path") or "")
        if not orig_str:
            continue
        orig_path = Path(orig_str)
        blocked, _ = is_secret_path(orig_path)
        if blocked:
            continue
        name = str(rec.get("filename") or orig_path.name)
        moved_to = str(rec.get("moved_to") or "")
        match_path = f"{orig_str} {moved_to}".strip()
        score = _score_candidate(query, name, match_path)
        if query and score < 0.35:
            continue
        ts = str(rec.get("created_at") or "")
        ts_epoch = float(rec.get("created_epoch") or 0.0) or _parse_ts_epoch(ts)
        out.append(
            {
                "id": str(rec.get("id") or ""),
                "source": "file_snapshot",
                "snapshot_id": str(rec.get("id") or ""),
                "blob_path": str(blob),
                "filename": name,
                "original_path": orig_str,
                "moved_to": moved_to,
                "reason": str(rec.get("reason") or "pre_change"),
                "deleted_at": ts,
                "timestamp_epoch": ts_epoch,
                "size_bytes": int(rec.get("size_bytes") or 0),
                "score": score,
            }
        )
    return out


def _scan_rewind_candidates(base: Path, query: str) -> list[dict[str, Any]]:
    try:
        from sios.core.rewind_hub import list_rewind_timeline

        tl = list_rewind_timeline(base_dir=base, limit=25)
    except Exception:
        return []
    out: list[dict[str, Any]] = []
    for item in tl.get("entries") or []:
        src = str(item.get("source") or "")
        if src == "file_snapshots":
            # Already covered directly with richer metadata by _scan_file_snapshots
            continue
        if not item.get("reversible", True):
            continue
        title = str(item.get("title") or item.get("summary") or "")
        eid = str(item.get("entry_id") or "")
        score = _score_candidate(query, title, src)
        if query and score < 0.35:
            continue
        ts = str(item.get("timestamp") or "")
        out.append(
            {
                "id": f"rw-{src}-{eid}"[:40],
                "source": "rewind_hub",
                "rewind_source": src,
                "rewind_entry_id": eid,
                "filename": title or f"{src}:{eid}",
                "original_path": str(item.get("summary") or title),
                "deleted_at": ts,
                "timestamp_epoch": _parse_ts_epoch(ts),
                "size_bytes": 0,
                "score": round(score * 0.9, 3),
            }
        )
    return out


def find_deleted_files(
    query: str = "",
    *,
    home_dir: Path | str | None = None,
    base_dir: Path | str | None = None,
    limit: int = 10,
) -> dict[str, Any]:
    """Search XDG Trash, local File Snapshots, and SiOS Rewind for recoverable items."""
    home = Path(home_dir).expanduser().resolve() if home_dir is not None else Path.home().resolve()
    base = Path(base_dir).expanduser().resolve() if base_dir is not None else sios_home().resolve()
    raw_query = (query or "").strip()
    prefer_snapshot = bool(_OVERWRITE_HINT_RE.search(raw_query))
    clean_query = extract_recovery_target(raw_query) if " " in raw_query else raw_query

    candidates = (
        _scan_xdg_trash(home, clean_query)
        + _scan_file_snapshots(base, clean_query)
        + _scan_rewind_candidates(base, clean_query)
    )

    if clean_query:
        def _rank_key(c: dict[str, Any]) -> tuple[float, float, float, str]:
            src = str(c.get("source") or "")
            src_bonus = 0.0
            if prefer_snapshot and src == "file_snapshot":
                src_bonus = 0.06
            elif not prefer_snapshot and src == "xdg_trash":
                src_bonus = 0.03
            return (
                -(float(c.get("score") or 0.0) + src_bonus),
                -float(c.get("timestamp_epoch") or 0.0),
                0.0,
                str(c.get("filename") or ""),
            )
        candidates.sort(key=_rank_key)
    else:
        # General undo ("undo what I just did"): newest reversible change across files & OS first
        candidates.sort(
            key=lambda c: (-float(c.get("timestamp_epoch") or 0.0), -float(c.get("score") or 0.0), str(c.get("filename") or ""))
        )

    top = candidates[: max(1, int(limit))]

    if top:
        first = top[0]
        src = str(first.get("source") or "")
        if src == "file_snapshot":
            summary = (
                f"Found {len(top)} recoverable item(s). Top match: earlier version of '{first['filename']}' "
                f"(saved before changes, location: {first['original_path']})."
            )
        elif src == "rewind_hub":
            summary = (
                f"Found {len(top)} reversible action(s). Most recent change: {first['filename']} "
                "(from SiOS Rewind Hub)."
            )
        else:
            summary = (
                f"Found {len(top)} recoverable item(s). Top match: '{first['filename']}' "
                f"(from Trash, original location: {first['original_path']})."
            )
    elif clean_query:
        summary = (
            f"No recoverable file matching '{clean_query}' was found in Trash, File Snapshots, or SiOS Rewind. "
            "Check Personal Backup snapshots if it was changed earlier."
        )
    else:
        summary = "No deleted files, file snapshots, or recent reversible OS changes were found right now."

    return {
        "ok": True,
        "query": clean_query,
        "count": len(top),
        "candidates": top,
        "summary": summary,
    }


find_recoverable_items = find_deleted_files


def _load_pending(base: Path) -> list[dict[str, Any]]:
    p = base / PENDING_FILENAME
    if not p.is_file():
        return []
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        return raw if isinstance(raw, list) else []
    except (OSError, json.JSONDecodeError):
        return []


def _save_pending(base: Path, items: list[dict[str, Any]]) -> None:
    now = time.time()
    fresh = [it for it in items if float(it.get("expires_at") or 0.0) > now][-MAX_PENDING_TOKENS:]
    p = base / PENDING_FILENAME
    p.parent.mkdir(parents=True, exist_ok=True)
    write_atomic_bytes(p, (json.dumps(fresh, indent=2) + "\n").encode("utf-8"), mode=0o600)


def preview_file_recovery(
    query: str = "",
    *,
    home_dir: Path | str | None = None,
    base_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Read-only preview of file or OS undo with a single-use confirm_token."""
    home = Path(home_dir).expanduser().resolve() if home_dir is not None else Path.home().resolve()
    base = Path(base_dir).expanduser().resolve() if base_dir is not None else sios_home().resolve()
    found = find_deleted_files(query, home_dir=home, base_dir=base, limit=8)
    candidates = found["candidates"]
    if not candidates:
        return {
            **found,
            "confirm_token": "",
            "requires_confirm": False,
            "mutated": False,
        }

    top = candidates[0]
    tok = "frec-" + secrets.token_urlsafe(24)
    pending = _load_pending(base)
    pending.append(
        {
            "token": tok,
            "candidate": top,
            "candidates": candidates,
            "expires_at": time.time() + TOKEN_TTL_SECONDS,
        }
    )
    _save_pending(base, pending)

    src = str(top.get("source") or "")
    if src == "file_snapshot":
        preview_summary = (
            f"Ready to restore the earlier version of '{top['filename']}' back to {top['original_path']} "
            "(your current copy will be saved first so nothing is lost). Confirm to restore — nothing has been changed yet."
        )
    elif src == "rewind_hub":
        preview_summary = (
            f"Ready to undo your most recent system change: {top['filename']}. "
            "Confirm to revert — nothing has been changed yet."
        )
    else:
        preview_summary = (
            f"Ready to recover '{top['filename']}' from Trash back to {top['original_path']}. "
            "Confirm to restore — nothing has been changed yet."
        )

    return {
        **found,
        "top_match": top,
        "confirm_token": tok,
        "requires_confirm": True,
        "mutated": False,
        "summary": preview_summary,
    }


preview_undo_anything = preview_file_recovery


def _safe_restore_destination(dest: Path, home: Path) -> Path:
    resolved = dest.resolve(strict=False)
    if ".." in dest.parts:
        raise ValueError("Path traversal rejected")
    blocked, why = is_secret_path(resolved)
    if blocked:
        raise ValueError(why)
    try:
        resolved.relative_to(home)
    except ValueError as exc:
        raise ValueError("Restore destination must stay inside your home folder") from exc
    if not resolved.exists():
        return resolved
    stem = resolved.stem
    suffix = resolved.suffix
    for idx in range(1, 100):
        alt = resolved.with_name(f"{stem}_restored_{idx}{suffix}")
        if not alt.exists():
            return alt
    raise ValueError("Could not pick a non-clobbering restore filename")


def restore_file_snapshot_by_id(
    snapshot_id: str,
    *,
    home_dir: Path | str | None = None,
    base_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Restore a saved file snapshot non-clobberingly (saving a safety snapshot if destination exists)."""
    home = Path(home_dir).expanduser().resolve() if home_dir is not None else Path.home().resolve()
    base = Path(base_dir).expanduser().resolve() if base_dir is not None else sios_home().resolve()
    sdir = base / SNAPSHOTS_DIRNAME
    entries = _load_snapshot_index(base)
    rec = next((e for e in entries if str(e.get("id") or "") == str(snapshot_id or "").strip()), None)
    if rec is None:
        return {"ok": False, "error": "snapshot_not_found", "summary": "That file snapshot was not found."}
    blob = sdir / str(rec.get("blob_name") or "")
    if not blob.is_file() or blob.is_symlink():
        return {"ok": False, "error": "snapshot_blob_missing", "summary": "Snapshot data file is missing."}

    orig = Path(str(rec.get("original_path") or "")).resolve(strict=False)
    blocked, why = is_secret_path(orig)
    if blocked:
        return {"ok": False, "error": "secret_path_blocked", "summary": why}
    try:
        orig.relative_to(home)
    except ValueError:
        return {"ok": False, "error": "outside_home", "summary": "Restore destination must stay inside your home folder."}

    safety_id = ""
    dest = orig
    if orig.exists() and orig.is_file() and not orig.is_symlink():
        safety = snapshot_user_file(orig, reason="pre_restore_safety", home_dir=home, base_dir=base)
        if safety.get("ok"):
            safety_id = str(safety.get("snapshot_id") or "")
        else:
            try:
                dest = _safe_restore_destination(orig, home)
            except ValueError as exc:
                return {"ok": False, "error": "unsafe_destination", "summary": str(exc)}
    elif orig.exists():
        try:
            dest = _safe_restore_destination(orig, home)
        except ValueError as exc:
            return {"ok": False, "error": "unsafe_destination", "summary": str(exc)}

    data = blob.read_bytes()
    dest.parent.mkdir(parents=True, exist_ok=True)
    write_atomic_bytes(dest, data)

    # Reload index because safety snapshot may have appended to it
    fresh_entries = _load_snapshot_index(base)
    for item in fresh_entries:
        if str(item.get("id") or "") == str(snapshot_id):
            item["undone"] = True
            item["restored_at"] = _now_iso()
            break
    _save_snapshot_index(base, fresh_entries)

    if safety_id:
        msg = (
            f"Restored '{dest.name}' back to its earlier version at {dest} "
            f"(saved a safety copy '{safety_id}' of the previous file first so nothing was lost)."
        )
    elif dest != orig:
        msg = f"Restored '{orig.name}' safely alongside the existing file as {dest} so nothing was overwritten."
    else:
        msg = f"Restored '{dest.name}' back to {dest}."

    return {
        "ok": True,
        "source": "file_snapshot",
        "snapshot_id": snapshot_id,
        "safety_snapshot_id": safety_id,
        "filename": dest.name,
        "restored_path": str(dest),
        "summary": msg,
    }


def restore_deleted_file(
    confirm_token: str,
    *,
    candidate_id: str | None = None,
    home_dir: Path | str | None = None,
    base_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Consume a single-use confirm_token and restore the file or OS change cleanly."""
    tok = str(confirm_token or "").strip()
    if not tok:
        return {"ok": False, "error": "missing_confirm_token", "summary": "Confirmation token is required."}
    home = Path(home_dir).expanduser().resolve() if home_dir is not None else Path.home().resolve()
    base = Path(base_dir).expanduser().resolve() if base_dir is not None else sios_home().resolve()

    pending = _load_pending(base)
    now = time.time()
    matched_idx: int | None = None
    for idx, rec in enumerate(pending):
        rec_tok = str(rec.get("token") or "")
        if rec_tok and hmac.compare_digest(rec_tok, tok) and float(rec.get("expires_at") or 0.0) > now:
            matched_idx = idx
            break

    if matched_idx is None:
        return {
            "ok": False,
            "error": "invalid_or_expired_token",
            "summary": "Recovery confirmation token is invalid, expired, or already used.",
        }

    rec = pending.pop(matched_idx)
    _save_pending(base, pending)

    cand = rec.get("candidate") or {}
    if candidate_id:
        for c in rec.get("candidates") or []:
            if str(c.get("id") or "") == candidate_id:
                cand = c
                break

    src_kind = str(cand.get("source") or "")
    if src_kind == "xdg_trash":
        trash_path = Path(str(cand.get("trash_path") or ""))
        if not trash_path.exists() or trash_path.is_symlink():
            return {"ok": False, "error": "missing_trash_file", "summary": "Deleted file is no longer in Trash."}
        try:
            dest = _safe_restore_destination(Path(str(cand.get("original_path") or "")), home)
        except ValueError as exc:
            return {"ok": False, "error": "unsafe_destination", "summary": str(exc)}
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(trash_path), str(dest))
        info_str = str(cand.get("info_path") or "")
        if info_str:
            try:
                Path(info_str).unlink(missing_ok=True)
            except OSError:
                pass
        return {
            "ok": True,
            "source": "xdg_trash",
            "filename": dest.name,
            "restored_path": str(dest),
            "summary": f"Restored '{dest.name}' back to {dest}.",
        }

    if src_kind == "file_snapshot":
        snap_id = str(cand.get("snapshot_id") or cand.get("id") or "")
        return restore_file_snapshot_by_id(snap_id, home_dir=home, base_dir=base)

    if src_kind == "rewind_hub":
        from sios.core.rewind_hub import execute_rewind_entry, preview_rewind_entry

        r_src = str(cand.get("rewind_source") or "")
        r_eid = str(cand.get("rewind_entry_id") or "")
        prev = preview_rewind_entry(entry_id=r_eid, source=r_src, base_dir=base)
        if not prev.get("ok") or not prev.get("confirm_token"):
            return {"ok": False, "error": "rewind_preview_failed", "summary": str(prev.get("summary") or prev.get("message") or "Rewind preview failed.")}
        res = execute_rewind_entry(
            str(prev["confirm_token"]),
            base_dir=base,
            home_dir=home,
            expected_source=r_src,
            expected_entry_id=r_eid,
        )
        return {
            "ok": bool(res.get("ok")),
            "source": "rewind_hub",
            "filename": str(cand.get("filename") or ""),
            "summary": str(res.get("summary") or "Rewind completed."),
            "data": res,
        }

    return {"ok": False, "error": "unsupported_source", "summary": f"Unsupported recovery source: {src_kind}"}


apply_undo_anything = restore_deleted_file
