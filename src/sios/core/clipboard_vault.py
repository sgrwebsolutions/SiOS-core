"""Privacy-First Clipboard Helper (ADR 0116).

100%-local clipboard history stored under SIOS_HOME/clipboard_history.json
with 0o600 atomic writes, automatic sensitive-string filtering, pause/resume,
URL tracking-parameter cleaning, pinning, search, and two-step clear.

Invariants:
- Python 3.10+ AST compatible, 0 unused imports, every function <= 250 lines.
- Max 50 items, max 64 KiB (65,536 UTF-8 bytes) per item.
- Sensitive strings (PEM keys, bearer/access tokens, password=/passphrase= lines)
  are automatically skipped with skipped_sensitive=True.
- Zero network calls, zero sudo, zero shell=True.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

MAX_CLIPBOARD_ITEMS = 50
MAX_ITEM_BYTES = 64 * 1024  # 64 KiB
_TOKEN_TTL_SECONDS = 1800
_MAX_PENDING_TOKENS = 32
_PREVIEW_CHARS = 180

_PEM_RE = re.compile(r"-----BEGIN [A-Z0-9 ]{3,40}-----")
_TOKEN_PREFIX_RE = re.compile(
    r"(?:"
    r"\bBearer\s+[A-Za-z0-9._~+/=-]{20,}"
    r"|\bsk-[A-Za-z0-9_-]{20,}\b"
    r"|\bgh[pousr]_[A-Za-z0-9]{20,}\b"
    r"|\bgithub_pat_[A-Za-z0-9_]{20,}\b"
    r"|\bxox[baprs]-[A-Za-z0-9-]{10,}\b"
    r"|\bAKIA[0-9A-Z]{16}\b"
    r"|\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"
    r")",
    re.IGNORECASE,
)
_SECRET_ASSIGN_RE = re.compile(
    r"(?:^|[\s,;])(?:password|passphrase|passwd|api[_-]?key|access[_-]?token|secret[_-]?key|private[_-]?key)\s*[:=]\s*\S+",
    re.IGNORECASE,
)
_URL_RE = re.compile(r"https?://[^\s<>\"'\)\]]+")
_TRACKING_EXACT = frozenset({"fbclid", "gclid", "mc_cid", "mc_eid"})


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _resolve_base_dir(base_dir: Path | str | None = None) -> Path:
    if base_dir is not None:
        return Path(base_dir)
    env = os.environ.get("SIOS_HOME")
    if env:
        return Path(env)
    return Path.home() / ".sios"


def _history_path(base_dir: Path | str | None = None) -> Path:
    return _resolve_base_dir(base_dir) / "clipboard_history.json"


def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".{secrets.token_hex(4)}.tmp")
    raw = json.dumps(payload, indent=2, sort_keys=True).encode("utf-8")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, raw)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.chmod(str(tmp), 0o600)
    os.replace(str(tmp), str(path))
    os.chmod(str(path), 0o600)


def _load_state(base_dir: Path | str | None = None) -> dict[str, Any]:
    path = _history_path(base_dir)
    default: dict[str, Any] = {
        "version": 1,
        "paused": False,
        "items": [],
        "pending_clear_tokens": {},
    }
    if not path.exists():
        return default
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default
    if not isinstance(raw, dict):
        return default
    items = raw.get("items")
    pending = raw.get("pending_clear_tokens")
    return {
        "version": 1,
        "paused": bool(raw.get("paused", False)),
        "items": items if isinstance(items, list) else [],
        "pending_clear_tokens": pending if isinstance(pending, dict) else {},
    }


def _save_state(state: dict[str, Any], base_dir: Path | str | None = None) -> Path:
    path = _history_path(base_dir)
    _atomic_write_json(path, state)
    return path


def _prune_tokens(pending: dict[str, Any]) -> dict[str, Any]:
    now = time.time()
    kept = {
        tok: meta
        for tok, meta in pending.items()
        if isinstance(meta, dict) and float(meta.get("expires_at", 0)) > now
    }
    if len(kept) > _MAX_PENDING_TOKENS:
        ordered = sorted(
            kept.items(),
            key=lambda kv: float(kv[1].get("expires_at", 0)),
            reverse=True,
        )[:_MAX_PENDING_TOKENS]
        kept = dict(ordered)
    return kept


def _is_tracking_param(name: str) -> bool:
    low = name.strip().lower()
    return low.startswith("utm_") or low in _TRACKING_EXACT


def _strip_url_tracking(url: str) -> str:
    trailing = ""
    core = url
    while core and core[-1] in ".,;:!?":
        trailing = core[-1] + trailing
        core = core[:-1]
    try:
        parts = urlsplit(core)
    except ValueError:
        return url
    if not parts.query:
        return url
    pairs = parse_qsl(parts.query, keep_blank_values=True)
    kept = [(k, v) for (k, v) in pairs if not _is_tracking_param(k)]
    if len(kept) == len(pairs):
        return url
    new_query = urlencode(kept, doseq=True)
    rebuilt = urlunsplit((parts.scheme, parts.netloc, parts.path, new_query, parts.fragment))
    return rebuilt + trailing


def clean_paste_text(text: str) -> str:
    """Strip common URL tracking parameters and trim redundant blank lines/spaces."""
    raw = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    cleaned_urls = _URL_RE.sub(lambda m: _strip_url_tracking(m.group(0)), raw)
    lines = [line.rstrip() for line in cleaned_urls.split("\n")]
    out_lines: list[str] = []
    blank_run = 0
    for line in lines:
        if not line.strip():
            blank_run += 1
            if blank_run <= 1 and out_lines:
                out_lines.append("")
        else:
            blank_run = 0
            out_lines.append(line)
    while out_lines and not out_lines[-1].strip():
        out_lines.pop()
    return "\n".join(out_lines).strip()


def looks_sensitive(text: str) -> bool:
    """Return True if text looks like a private key, token, or password assignment."""
    sample = str(text or "")
    if not sample.strip():
        return False
    if _PEM_RE.search(sample):
        return True
    if _TOKEN_PREFIX_RE.search(sample):
        return True
    if _SECRET_ASSIGN_RE.search(sample):
        return True
    return False


def _make_preview(text: str) -> str:
    one_line = " ".join(text.split())
    if len(one_line) <= _PREVIEW_CHARS:
        return one_line
    return one_line[: _PREVIEW_CHARS - 1].rstrip() + "…"


def _format_item_public(item: dict[str, Any]) -> dict[str, Any]:
    text = str(item.get("text") or "")
    return {
        "id": str(item.get("id") or ""),
        "text": text,
        "preview": _make_preview(text),
        "char_count": len(text),
        "word_count": len(text.split()),
        "pinned": bool(item.get("pinned", False)),
        "source": str(item.get("source") or "manual"),
        "created_at": str(item.get("created_at") or ""),
        "updated_at": str(item.get("updated_at") or item.get("created_at") or ""),
    }


def _sort_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(
        items,
        key=lambda it: (
            1 if bool(it.get("pinned", False)) else 0,
            float(it.get("updated_ts", 0.0)),
        ),
        reverse=True,
    )


def _enforce_capacity(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if len(items) <= MAX_CLIPBOARD_ITEMS:
        return items
    pinned = [it for it in items if bool(it.get("pinned", False))]
    unpinned = [it for it in items if not bool(it.get("pinned", False))]
    pinned.sort(key=lambda it: float(it.get("updated_ts", 0.0)), reverse=True)
    unpinned.sort(key=lambda it: float(it.get("updated_ts", 0.0)), reverse=True)
    if len(pinned) >= MAX_CLIPBOARD_ITEMS:
        return pinned[:MAX_CLIPBOARD_ITEMS]
    room = MAX_CLIPBOARD_ITEMS - len(pinned)
    return pinned + unpinned[:room]


def set_clipboard_paused(
    paused: bool,
    *,
    base_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Pause or resume local clipboard history recording."""
    state = _load_state(base_dir)
    state["paused"] = bool(paused)
    _save_state(state, base_dir)
    notice = (
        "Clipboard history is paused. New copies will not be saved until you resume."
        if state["paused"]
        else "Clipboard history is active. Clean, non-sensitive clips will be saved locally."
    )
    return {
        "ok": True,
        "paused": state["paused"],
        "item_count": len(state["items"]),
        "summary": notice,
    }


def add_clipboard_item(
    text: str,
    clean: bool = False,
    source: str = "manual",
    *,
    base_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Record a deduplicated local clipboard item unless paused or sensitive."""
    state = _load_state(base_dir)
    if state["paused"]:
        return {
            "ok": True,
            "saved": False,
            "paused": True,
            "skipped_sensitive": False,
            "summary": "Clipboard history is paused, so this clip was not saved.",
        }

    raw = str(text or "")
    if looks_sensitive(raw):
        return {
            "ok": True,
            "saved": False,
            "paused": False,
            "skipped_sensitive": True,
            "summary": (
                "Skipped automatically for your privacy: this looks like a password, "
                "token, or private key."
            ),
        }

    final_text = clean_paste_text(raw) if clean else raw
    if not final_text.strip():
        return {
            "ok": False,
            "saved": False,
            "error": "Clipboard text is empty.",
        }

    if looks_sensitive(final_text):
        return {
            "ok": True,
            "saved": False,
            "paused": False,
            "skipped_sensitive": True,
            "summary": (
                "Skipped automatically for your privacy: this looks like a password, "
                "token, or private key."
            ),
        }

    encoded = final_text.encode("utf-8")
    if len(encoded) > MAX_ITEM_BYTES:
        return {
            "ok": False,
            "saved": False,
            "error": (
                f"Clip is too large ({len(encoded)} bytes). "
                f"Maximum size per clip is {MAX_ITEM_BYTES // 1024} KiB."
            ),
        }

    now_iso = _utc_now()
    now_ts = time.time()
    clean_source = str(source or "manual").strip()[:40] or "manual"
    items: list[dict[str, Any]] = list(state["items"])

    existing_idx = next(
        (i for i, it in enumerate(items) if str(it.get("text") or "") == final_text),
        None,
    )
    deduplicated = False
    if existing_idx is not None:
        entry = dict(items.pop(existing_idx))
        entry["updated_at"] = now_iso
        entry["updated_ts"] = now_ts
        entry["source"] = clean_source
        deduplicated = True
    else:
        entry = {
            "id": f"clip-{secrets.token_hex(6)}",
            "text": final_text,
            "pinned": False,
            "source": clean_source,
            "created_at": now_iso,
            "updated_at": now_iso,
            "updated_ts": now_ts,
        }

    items.insert(0, entry)
    items = _enforce_capacity(items)
    items = _sort_items(items)
    state["items"] = items
    _save_state(state, base_dir)

    pub = _format_item_public(entry)
    summary = (
        "Moved matching clip to the top of your local clipboard history."
        if deduplicated
        else "Saved clip to your local clipboard history."
    )
    return {
        "ok": True,
        "saved": True,
        "paused": False,
        "skipped_sensitive": False,
        "deduplicated": deduplicated,
        "cleaned": bool(clean),
        "item": pub,
        "item_count": len(items),
        "summary": summary,
    }


def list_clipboard_items(
    query: str = "",
    pinned_only: bool = False,
    *,
    base_dir: Path | str | None = None,
) -> dict[str, Any]:
    """List local clipboard items (pinned first, newest first) with optional search."""
    state = _load_state(base_dir)
    q = str(query or "").strip().lower()
    ordered = _sort_items(list(state["items"]))
    matched: list[dict[str, Any]] = []
    for item in ordered:
        if pinned_only and not bool(item.get("pinned", False)):
            continue
        text = str(item.get("text") or "")
        if q and q not in text.lower():
            continue
        matched.append(_format_item_public(item))

    total = len(ordered)
    paused = bool(state["paused"])
    if paused:
        summary = f"Clipboard history is paused ({total} saved clip{'s' if total != 1 else ''})."
    elif q:
        summary = f"Found {len(matched)} matching clip{'s' if len(matched) != 1 else ''} out of {total}."
    elif total == 0:
        summary = "Your local clipboard history is empty."
    else:
        pinned_n = sum(1 for it in ordered if bool(it.get("pinned", False)))
        summary = (
            f"{total} saved clip{'s' if total != 1 else ''} locally"
            + (f" ({pinned_n} pinned)" if pinned_n else "")
            + "."
        )

    return {
        "ok": True,
        "paused": paused,
        "query": str(query or ""),
        "pinned_only": bool(pinned_only),
        "total_count": total,
        "count": len(matched),
        "max_items": MAX_CLIPBOARD_ITEMS,
        "items": matched,
        "summary": summary,
    }


def toggle_pin_item(
    item_id: str,
    *,
    base_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Pin or unpin a saved clipboard item by ID."""
    target_id = str(item_id or "").strip()
    if not target_id:
        return {"ok": False, "error": "Missing clipboard item_id."}

    state = _load_state(base_dir)
    items: list[dict[str, Any]] = list(state["items"])
    found: dict[str, Any] | None = None
    for it in items:
        if str(it.get("id") or "") == target_id:
            it["pinned"] = not bool(it.get("pinned", False))
            found = it
            break

    if found is None:
        return {"ok": False, "error": f"Clipboard item '{target_id}' not found."}

    state["items"] = _sort_items(items)
    _save_state(state, base_dir)
    pub = _format_item_public(found)
    return {
        "ok": True,
        "item": pub,
        "pinned": pub["pinned"],
        "summary": "Pinned clip to the top." if pub["pinned"] else "Unpinned clip.",
    }


def delete_clipboard_item(
    item_id: str,
    *,
    base_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Delete a single clipboard item by ID."""
    target_id = str(item_id or "").strip()
    if not target_id:
        return {"ok": False, "error": "Missing clipboard item_id."}

    state = _load_state(base_dir)
    items: list[dict[str, Any]] = list(state["items"])
    kept = [it for it in items if str(it.get("id") or "") != target_id]
    if len(kept) == len(items):
        return {"ok": False, "error": f"Clipboard item '{target_id}' not found."}

    state["items"] = kept
    _save_state(state, base_dir)
    return {
        "ok": True,
        "deleted_id": target_id,
        "remaining_count": len(kept),
        "summary": "Removed clip from local clipboard history.",
    }


def preview_clear_clipboard(
    include_pinned: bool = False,
    *,
    base_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Preview clearing clipboard history and issue a single-use confirm_token."""
    state = _load_state(base_dir)
    items: list[dict[str, Any]] = list(state["items"])
    inc = bool(include_pinned)
    to_remove = items if inc else [it for it in items if not bool(it.get("pinned", False))]
    count = len(to_remove)
    remaining = len(items) - count

    pending = _prune_tokens(state.get("pending_clear_tokens", {}))
    token = f"clipclr-{secrets.token_urlsafe(18)}"
    pending[token] = {
        "include_pinned": inc,
        "created_at": _utc_now(),
        "expires_at": time.time() + _TOKEN_TTL_SECONDS,
    }
    state["pending_clear_tokens"] = pending
    _save_state(state, base_dir)

    scope = "all clips (including pinned)" if inc else "unpinned clips"
    summary = (
        f"Ready to clear {count} {scope}. {remaining} clip{'s' if remaining != 1 else ''} will remain."
        if count > 0
        else f"No {scope} to clear."
    )
    return {
        "ok": True,
        "include_pinned": inc,
        "count": count,
        "remaining_count": remaining,
        "confirm_token": token,
        "summary": summary,
    }


def execute_clear_clipboard(
    confirm_token: str,
    *,
    base_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Consume a single-use confirm_token and clear the previewed clipboard items."""
    tok = str(confirm_token or "").strip()
    if not tok:
        return {
            "ok": False,
            "refused": True,
            "error": "Preview the clipboard clear first to obtain a single-use confirm_token.",
        }

    state = _load_state(base_dir)
    pending = _prune_tokens(state.get("pending_clear_tokens", {}))
    meta = pending.pop(tok, None)
    state["pending_clear_tokens"] = pending
    if not isinstance(meta, dict):
        _save_state(state, base_dir)
        return {
            "ok": False,
            "refused": True,
            "error": "Clear confirmation token is invalid, expired, or already used.",
        }

    inc = bool(meta.get("include_pinned", False))
    items: list[dict[str, Any]] = list(state["items"])
    if inc:
        kept: list[dict[str, Any]] = []
    else:
        kept = [it for it in items if bool(it.get("pinned", False))]
    cleared = len(items) - len(kept)
    state["items"] = kept
    _save_state(state, base_dir)

    return {
        "ok": True,
        "include_pinned": inc,
        "cleared_count": cleared,
        "remaining_count": len(kept),
        "summary": (
            f"Cleared {cleared} clip{'s' if cleared != 1 else ''}. "
            f"{len(kept)} clip{'s' if len(kept) != 1 else ''} remaining."
        ),
    }
