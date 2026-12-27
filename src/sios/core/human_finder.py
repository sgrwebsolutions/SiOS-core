"""Natural-Language Everyday File Finder (ADR 0106).

Lets users find files by talking like a human instead of knowing paths or
'find' syntax:
- "find the PDF I downloaded this week"
- "photos from yesterday"
- "where is my budget spreadsheet?"
- "show my biggest videos"
- "recent documents"

Strict Audit 4 Security:
- Searches ONLY inside the 6 Audit 4 allowlisted user folders under home:
  Documents, Downloads, Pictures, Music, Videos, Desktop.
- Resolves symlinks with os.path.realpath and skips any file or directory whose
  real path escapes the allowlist or contains any hidden segment ('.' prefix).
- Bounded walk (max depth, max scanned entries, max returned matches) so even
  weak hardware responds in milliseconds.
- Strictly read-only: enriches matches with safe dry-run suggestions from
  drop_advisor.suggest_file_actions without executing anything.
"""

from __future__ import annotations

import os
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from sios.core.drop_advisor import suggest_file_actions
from sios.security.guard import (
    ALLOWED_USER_HOME_DIRS,
    has_hidden_component,
    is_secret_path,
)

SEARCH_FOLDER_ORDER: tuple[str, ...] = (
    "Documents",
    "Downloads",
    "Pictures",
    "Music",
    "Videos",
    "Desktop",
)

MAX_DEPTH = 5
MAX_SCANNED_ENTRIES = 5000
MAX_LIMIT = 50

CATEGORY_EXTS: dict[str, frozenset[str]] = {
    "pdf": frozenset({".pdf"}),
    "document": frozenset({".pdf", ".doc", ".docx", ".odt", ".rtf", ".txt", ".md", ".pages"}),
    "spreadsheet": frozenset({".xlsx", ".xls", ".ods", ".csv", ".tsv", ".numbers"}),
    "presentation": frozenset({".pptx", ".ppt", ".odp", ".key"}),
    "photo": frozenset({".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".heic", ".svg", ".tiff"}),
    "video": frozenset({".mp4", ".mkv", ".avi", ".mov", ".webm", ".m4v", ".wmv"}),
    "audio": frozenset({".mp3", ".flac", ".wav", ".ogg", ".m4a", ".opus", ".aac"}),
    "archive": frozenset({".zip", ".tar", ".gz", ".tgz", ".bz2", ".xz", ".7z", ".rar"}),
    "installer": frozenset({".exe", ".msi", ".dmg", ".pkg", ".appimage", ".deb", ".rpm"}),
}

_CATEGORY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("pdf", re.compile(r"\bpdfs?\b", re.I)),
    ("spreadsheet", re.compile(r"\b(?:spreadsheets?|excel|xlsx?|csv|sheets?)\b", re.I)),
    ("presentation", re.compile(r"\b(?:presentations?|slides?|decks?|powerpoints?|pptx?)\b", re.I)),
    ("photo", re.compile(r"\b(?:photos?|pictures?|images?|pics?|screenshots?|jpg|jpeg|png)\b", re.I)),
    ("video", re.compile(r"\b(?:videos?|movies?|clips?|recordings?|mp4|mkv|mov)\b", re.I)),
    ("audio", re.compile(r"\b(?:audio|music|songs?|tracks?|podcasts?|voice\s+memos?|mp3|wav|flac)\b", re.I)),
    ("archive", re.compile(r"\b(?:archives?|zips?|zip\s+files?|tarballs?|compressed)\b", re.I)),
    ("installer", re.compile(r"\b(?:installers?|setups?|dmg|exe|appimages?|deb\s+packages?)\b", re.I)),
    ("document", re.compile(r"\b(?:documents?|docs?|notes?|letters?|reports?|papers?|word\s+files?|docx?|txt)\b", re.I)),
)

_FOLDER_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("Downloads", re.compile(r"\b(?:downloads?|downloaded)\b", re.I)),
    ("Documents", re.compile(r"\b(?:in\s+documents|documents\s+folder)\b", re.I)),
    ("Pictures", re.compile(r"\b(?:in\s+pictures|pictures\s+folder)\b", re.I)),
    ("Music", re.compile(r"\b(?:in\s+music|music\s+folder)\b", re.I)),
    ("Videos", re.compile(r"\b(?:in\s+videos|videos\s+folder)\b", re.I)),
    ("Desktop", re.compile(r"\b(?:desktop|on\s+my\s+desktop)\b", re.I)),
)

_LARGEST_RE = re.compile(
    r"\b(?:biggest|largest|heaviest|heavy|huge|most\s+space|taking\s+up\s+space|large)\b",
    re.I,
)

_STOPWORDS: frozenset[str] = frozenset(
    {
        "find", "search", "locate", "show", "me", "my", "the", "a", "an", "i", "is",
        "are", "was", "were", "where", "what", "which", "for", "of", "in", "on", "at",
        "to", "from", "with", "about", "by", "this", "that", "these", "those", "all",
        "please", "can", "you", "get", "look", "up", "file", "files", "folder", "folders",
        "recent", "recently", "latest", "newest", "saved", "modified", "created",
        "today", "yesterday", "week", "month", "last", "past", "days",
        "biggest", "largest", "heaviest", "heavy", "huge", "large", "most", "space", "taking",
        "pdf", "pdfs", "document", "documents", "doc", "docs", "spreadsheet", "spreadsheets",
        "excel", "csv", "sheet", "sheets", "presentation", "presentations", "slide", "slides",
        "deck", "decks", "powerpoint", "photo", "photos", "picture", "pictures", "image",
        "images", "pic", "pics", "screenshot", "screenshots", "video", "videos", "movie",
        "movies", "clip", "clips", "audio", "music", "song", "songs", "track", "tracks",
        "archive", "archives", "zip", "installer", "installers", "setup", "setups",
        "download", "downloads", "downloaded", "desktop",
    }
)


def _human_size(num_bytes: int) -> str:
    val = float(max(0, int(num_bytes)))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024.0 or unit == "TB":
            return f"{int(val)} B" if unit == "B" else f"{val:.1f} {unit}"
        val /= 1024.0
    return f"{int(num_bytes)} B"


def _relative_time(mtime: float, now_ts: float) -> str:
    delta = max(0.0, now_ts - mtime)
    if delta < 60:
        return "just now"
    if delta < 3600:
        mins = int(delta // 60)
        return f"{mins} minute{'s' if mins != 1 else ''} ago"
    if delta < 86400:
        hrs = int(delta // 3600)
        return f"{hrs} hour{'s' if hrs != 1 else ''} ago"
    days = int(delta // 86400)
    if days == 1:
        return "yesterday"
    if days < 30:
        return f"{days} days ago"
    months = max(1, days // 30)
    return f"{months} month{'s' if months != 1 else ''} ago"


def _detect_file_category(ext: str) -> str:
    low = ext.lower()
    for cat in ("pdf", "spreadsheet", "presentation", "photo", "video", "audio", "archive", "installer", "document"):
        if low in CATEGORY_EXTS[cat]:
            return cat
    return "other"


def parse_file_query(query: str) -> dict[str, Any]:
    """Deterministically parse a plain-English file query into structured filters."""
    raw = str(query or "").strip()
    low = raw.lower()

    category = "any"
    for cat, pat in _CATEGORY_PATTERNS:
        if pat.search(low):
            category = cat
            break

    time_window = "any"
    if re.search(r"\byesterday\b", low):
        time_window = "yesterday"
    elif re.search(r"\btoday\b", low):
        time_window = "today"
    elif re.search(r"\b(?:this\s+week|past\s+week|last\s+week|last\s+7\s+days)\b", low):
        time_window = "this_week"
    elif re.search(r"\b(?:this\s+month|past\s+month|last\s+month|last\s+30\s+days)\b", low):
        time_window = "this_month"

    folder_hint: str | None = None
    for folder_name, pat in _FOLDER_PATTERNS:
        if pat.search(low):
            folder_hint = folder_name
            break

    sort_by = "largest" if _LARGEST_RE.search(low) else "recent"

    raw_tokens = re.findall(r"[a-z0-9][a-z0-9_-]*", low)
    keywords: list[str] = []
    for tok in raw_tokens:
        if tok in _STOPWORDS or len(tok) <= 1:
            continue
        if tok not in keywords:
            keywords.append(tok)

    return {
        "raw_query": raw,
        "category": category,
        "time_window": time_window,
        "folder_hint": folder_hint,
        "sort_by": sort_by,
        "keywords": keywords[:8],
    }


def _time_bounds(time_window: str, now_ts: float) -> tuple[float | None, float | None]:
    if time_window == "today":
        now_dt = datetime.fromtimestamp(now_ts)
        start = now_dt.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        return start, None
    if time_window == "yesterday":
        now_dt = datetime.fromtimestamp(now_ts)
        start_today = now_dt.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        return start_today - 86400.0, start_today
    if time_window == "this_week":
        return now_ts - (7.0 * 86400.0), None
    if time_window == "this_month":
        return now_ts - (30.0 * 86400.0), None
    return None, None


def _is_safe_real_path(real: Path, home: Path) -> tuple[bool, Path | None, str]:
    blocked, _ = is_secret_path(real)
    if blocked:
        return False, None, ""
    try:
        rel = real.relative_to(home)
    except ValueError:
        return False, None, ""
    if not rel.parts or rel.parts[0] not in ALLOWED_USER_HOME_DIRS:
        return False, None, ""
    if has_hidden_component(rel):
        return False, None, ""
    return True, rel, rel.parts[0]


def _enrich_match(
    item: dict[str, Any],
    *,
    now_ts: float,
    home: Path,
    base_dir: Path | str | None,
) -> dict[str, Any]:
    next_step = "Open with default app"
    next_step_detail = ""
    try:
        advice = suggest_file_actions(item["path"], base_dir=base_dir, home_dir=home)
        if advice.get("ok") and advice.get("actions"):
            first = advice["actions"][0]
            next_step = str(first.get("label") or next_step)
            next_step_detail = str(first.get("description") or "")
    except Exception:
        pass

    return {
        "name": item["name"],
        "path": item["path"],
        "relative_path": item["relative_path"],
        "folder": item["folder"],
        "category": item["category"],
        "size_bytes": item["size_bytes"],
        "size_human": _human_size(item["size_bytes"]),
        "mtime": item["mtime"],
        "modified_human": _relative_time(item["mtime"], now_ts),
        "next_step": next_step,
        "next_step_detail": next_step_detail,
    }


def find_human_files(
    query: str,
    *,
    limit: int = 10,
    home_dir: Path | str | None = None,
    base_dir: Path | str | None = None,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Search strictly inside the 6 Audit 4 allowlisted user folders using plain English."""
    clean_query = str(query or "").strip()
    if not clean_query:
        return {
            "ok": False,
            "error": "empty_query",
            "message": "Tell me what you are looking for (for example: 'find the PDF I downloaded this week').",
            "matches": [],
            "count": 0,
        }

    clamped_limit = max(1, min(MAX_LIMIT, int(limit or 10)))
    now = float(now_ts) if now_ts is not None else time.time()
    home = Path(os.path.realpath(str(Path(home_dir) if home_dir is not None else Path.home())))
    parsed = parse_file_query(clean_query)
    min_mtime, max_mtime = _time_bounds(parsed["time_window"], now)
    allowed_exts = CATEGORY_EXTS.get(parsed["category"]) if parsed["category"] != "any" else None
    keywords: list[str] = parsed["keywords"]

    folders_to_scan = (
        (parsed["folder_hint"],)
        if parsed["folder_hint"] in ALLOWED_USER_HOME_DIRS
        else SEARCH_FOLDER_ORDER
    )

    candidates: list[dict[str, Any]] = []
    scanned = 0
    truncated = False
    visited_dirs: set[tuple[int, int]] = set()

    for folder_name in folders_to_scan:
        root_dir = home / folder_name
        if not root_dir.exists():
            continue
        real_root = Path(os.path.realpath(str(root_dir)))
        ok_root, _, _ = _is_safe_real_path(real_root, home)
        if not ok_root or not real_root.is_dir():
            continue

        stack: list[tuple[Path, int]] = [(real_root, 0)]
        while stack:
            cur_dir, depth = stack.pop()
            try:
                st_dir = os.stat(cur_dir)
            except OSError:
                continue
            dir_key = (st_dir.st_dev, st_dir.st_ino)
            if dir_key in visited_dirs:
                continue
            visited_dirs.add(dir_key)

            try:
                entries = list(os.scandir(cur_dir))
            except OSError:
                continue

            for ent in entries:
                scanned += 1
                if scanned > MAX_SCANNED_ENTRIES:
                    truncated = True
                    break
                if ent.name.startswith("."):
                    continue

                raw_path = Path(ent.path)
                if is_secret_path(raw_path)[0]:
                    continue

                real_path = Path(os.path.realpath(ent.path))
                ok_safe, rel_path, top_folder = _is_safe_real_path(real_path, home)
                if not ok_safe or rel_path is None:
                    continue

                try:
                    st = os.stat(real_path)
                except OSError:
                    continue

                if real_path.is_dir():
                    if depth + 1 <= MAX_DEPTH:
                        stack.append((real_path, depth + 1))
                    continue

                if not real_path.is_file():
                    continue

                ext = real_path.suffix.lower()
                if allowed_exts is not None and ext not in allowed_exts:
                    continue

                mtime = float(st.st_mtime)
                if min_mtime is not None and mtime < min_mtime:
                    continue
                if max_mtime is not None and mtime >= max_mtime:
                    continue

                rel_str = rel_path.as_posix()
                haystack = rel_str.lower()
                if keywords and not all(kw in haystack for kw in keywords):
                    continue

                candidates.append(
                    {
                        "name": real_path.name,
                        "path": str(real_path),
                        "relative_path": rel_str,
                        "folder": top_folder,
                        "category": _detect_file_category(ext),
                        "size_bytes": int(st.st_size),
                        "mtime": mtime,
                    }
                )
            if truncated:
                break
        if truncated:
            break

    if parsed["sort_by"] == "largest":
        candidates.sort(key=lambda c: (-c["size_bytes"], -c["mtime"], c["name"].lower()))
    else:
        candidates.sort(key=lambda c: (-c["mtime"], c["name"].lower()))

    top = candidates[:clamped_limit]
    enriched = [
        _enrich_match(item, now_ts=now, home=home, base_dir=base_dir)
        for item in top
    ]

    if enriched:
        first = enriched[0]
        summary = (
            f"Found {len(enriched)} matching file{'s' if len(enriched) != 1 else ''} "
            f"(top match: {first['name']} in {first['folder']}, {first['size_human']}, {first['modified_human']})."
        )
    else:
        summary = (
            "No matching files found inside your safe folders "
            "(Documents, Downloads, Pictures, Music, Videos, Desktop)."
        )

    return {
        "ok": True,
        "query": clean_query,
        "parsed": parsed,
        "matches": enriched,
        "count": len(enriched),
        "total_matched": len(candidates),
        "scanned": scanned,
        "truncated": truncated,
        "summary": summary,
    }
