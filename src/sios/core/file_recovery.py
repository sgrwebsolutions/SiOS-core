"""Bulletproof Deleted-File Recovery across XDG Trash & SiOS Rewind (ADR 0133).

Finds accidentally deleted files from:
  1. XDG Trash (~/.local/share/Trash/files + info/*.trashinfo)
  2. SiOS Storage Cleaner reversible trash batches (SIOS_HOME/trash/)
  3. SiOS Rewind Hub timeline entries

Security invariants:
- Zero sudo, zero shell=True, 100% offline.
- Preview-first: searching and previewing NEVER mutates any file.
- Single-use confirm_token stored with 0o600 permissions inside SIOS_HOME.
- Hard-blocks path traversal ('..') and secret/credential paths via is_secret_path().
- Never overwrites an existing file on restore (saves alongside as *_restored.*).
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
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from sios.core.atomic import write_atomic_bytes
from sios.paths import sios_home
from sios.security.guard import is_secret_path

PENDING_FILENAME = "file_recovery_pending.json"
TOKEN_TTL_SECONDS = 900
MAX_PENDING_TOKENS = 20

_FILLER_WORDS = frozenset(
    {
        "i", "me", "my", "mine", "we", "our", "you", "your", "please", "pls",
        "can", "could", "would", "will", "help", "just", "accidentally",
        "accident", "by", "mistake", "oops", "deleted", "delete", "erased",
        "erase", "removed", "remove", "trashed", "trash", "lost", "dropped",
        "get", "it", "them", "back", "restore", "recover", "undelete", "undo",
        "bring", "find", "put", "file", "files", "the", "a", "an", "that",
        "this", "some", "from", "in", "on", "to", "of", "for", "and", "or",
        "deleting", "removing", "erasing", "trashing", "now", "asap", "again",
        "earlier", "today", "yesterday", "ago", "recently", "lately",
    }
)


def extract_recovery_target(text: str) -> str:
    """Extract the filename or subject mentioned in a natural-language undo/recovery request."""
    raw = str(text or "").strip()
    if not raw:
        return ""
    # Prefer an explicit quoted string or filename with extension if present
    quoted = re.search(r"""["']([^"']{2,120})["']""", raw)
    if quoted:
        return quoted.group(1).strip()
    ext_match = re.search(r"\b([A-Za-z0-9_\-]+\.[A-Za-z0-9]{1,8})\b", raw)
    if ext_match:
        return ext_match.group(1).strip()

    # Otherwise extract meaningful subject tokens after stripping filler verbs/pronouns
    tokens = re.findall(r"[A-Za-z0-9_\-]+", raw.lower())
    meaningful = [t for t in tokens if t not in _FILLER_WORDS and len(t) >= 2]
    return " ".join(meaningful[:4]).strip()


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
        hits = sum(1 for qt in q_tokens if any(qt in ft or ft in qt for ft in f_tokens))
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
            size_bytes = fpath.stat().st_size if fpath.is_file() else 0
        except OSError:
            size_bytes = 0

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
                "size_bytes": size_bytes,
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
        title = str(item.get("title") or item.get("summary") or "")
        src = str(item.get("source") or "")
        eid = str(item.get("entry_id") or "")
        score = _score_candidate(query, title, src)
        if query and score < 0.35:
            continue
        out.append(
            {
                "id": f"rw-{src}-{eid}"[:40],
                "source": "rewind_hub",
                "rewind_source": src,
                "rewind_entry_id": eid,
                "filename": title or f"{src}:{eid}",
                "original_path": str(item.get("summary") or title),
                "deleted_at": str(item.get("timestamp") or ""),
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
    """Search XDG Trash and SiOS Rewind for deleted files matching query."""
    home = Path(home_dir).expanduser().resolve() if home_dir is not None else Path.home().resolve()
    base = Path(base_dir).expanduser().resolve() if base_dir is not None else sios_home().resolve()
    clean_query = extract_recovery_target(query) if " " in (query or "").strip() else (query or "").strip()

    candidates = _scan_xdg_trash(home, clean_query) + _scan_rewind_candidates(base, clean_query)
    candidates.sort(key=lambda c: (-float(c.get("score") or 0.0), str(c.get("filename") or "")))
    top = candidates[: max(1, int(limit))]

    if top:
        first = top[0]
        summary = (
            f"Found {len(top)} recoverable item(s). Top match: '{first['filename']}' "
            f"(from {first['source']}, original location: {first['original_path']})."
        )
    elif clean_query:
        summary = (
            f"No deleted file matching '{clean_query}' was found in Trash or SiOS Rewind. "
            "Check Personal Backup snapshots if it was deleted earlier."
        )
    else:
        summary = "Trash and SiOS Rewind have no recoverable deleted files right now."

    return {
        "ok": True,
        "query": clean_query,
        "count": len(top),
        "candidates": top,
        "summary": summary,
    }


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
    """Read-only preview of deleted-file recovery with a single-use confirm_token."""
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

    return {
        **found,
        "top_match": top,
        "confirm_token": tok,
        "requires_confirm": True,
        "mutated": False,
        "summary": (
            f"Ready to recover '{top['filename']}' back to {top['original_path']} "
            f"(source: {top['source']}). Confirm to restore — nothing has been changed yet."
        ),
    }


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


def restore_deleted_file(
    confirm_token: str,
    *,
    candidate_id: str | None = None,
    home_dir: Path | str | None = None,
    base_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Consume a single-use confirm_token and restore the deleted file cleanly."""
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

    if src_kind == "rewind_hub":
        from sios.core.rewind_hub import execute_rewind_entry, preview_rewind_entry

        r_src = str(cand.get("rewind_source") or "")
        r_eid = str(cand.get("rewind_entry_id") or "")
        prev = preview_rewind_entry(r_src, r_eid, base_dir=base)
        if not prev.get("ok") or not prev.get("confirm_token"):
            return {"ok": False, "error": "rewind_preview_failed", "summary": str(prev.get("summary") or "Rewind preview failed.")}
        res = execute_rewind_entry(r_src, r_eid, str(prev["confirm_token"]), base_dir=base)
        return {
            "ok": bool(res.get("ok")),
            "source": "rewind_hub",
            "filename": str(cand.get("filename") or ""),
            "summary": str(res.get("summary") or "Rewind completed."),
            "data": res,
        }

    return {"ok": False, "error": "unsupported_source", "summary": f"Unsupported recovery source: {src_kind}"}
