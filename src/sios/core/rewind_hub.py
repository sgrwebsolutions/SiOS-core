"""Unified 'Rewind Anything' Timeline & Undo Hub (ADR 0110).

Brings every reversible user action across SiOS into ONE calm, chronological,
plain-English timeline so users never have to remember which tool made a change:
  1. human_settings   (SIOS_HOME/human_settings_history.json)
  2. smart_resume     (SIOS_HOME/workspaces.json undo_state)
  3. folder_organizer (SIOS_HOME/organize_history.json)
  4. storage_cleaner  (SIOS_HOME/trash/ reversible batches)
  5. old_os_import    (SIOS_HOME/old_os_import_history.json)
  6. task_planner     (SIOS_HOME/plans_history.json reversible entries)

Security invariants:
- Strictly read-only timeline listing (never creates files or fabricates items).
- Two-step single-use confirm_token bound to (source, entry_id) before any undo.
- Dispatches only to audited local subsystem undo functions (zero sudo, zero shell).
- Pending confirmation state stored with 0o600 permissions inside SIOS_HOME.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sios.core.atomic import write_atomic_bytes
from sios.paths import sios_home

PENDING_FILENAME = "rewind_hub_pending.json"
TOKEN_TTL_SECONDS = 900
MAX_PENDING_TOKENS = 20

SOURCE_LABELS: dict[str, str] = {
    "human_settings": "Settings",
    "smart_resume": "Workspace",
    "folder_organizer": "Folder Tidy",
    "storage_cleaner": "Storage Cleanup",
    "old_os_import": "Old-OS Import",
    "task_planner": "Task Plan",
}
VALID_REWIND_SOURCES: tuple[str, ...] = tuple(SOURCE_LABELS.keys())


def _resolve_base(base_dir: Path | str | None = None) -> Path:
    return Path(base_dir).resolve() if base_dir is not None else sios_home().resolve()


def _short_hash(*parts: str) -> str:
    raw = "|".join(str(p or "") for p in parts).encode("utf-8", errors="replace")
    return hashlib.sha256(raw).hexdigest()[:10]


def _parse_iso_epoch(ts: str) -> float:
    text = str(ts or "").strip()
    if not text:
        return 0.0
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return float(dt.timestamp())
    except ValueError:
        return 0.0


def _read_json_safe(path: Path) -> Any:
    if not path.is_file() or path.is_symlink():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _write_private_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    write_atomic_bytes(path, (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8"), keep_backup=False, mode=0o600)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _collect_human_settings(base: Path) -> list[dict[str, Any]]:
    raw = _read_json_safe(base / "human_settings_history.json")
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for idx, item in enumerate(raw):
        if not isinstance(item, dict):
            continue
        ts = str(item.get("timestamp") or "")
        label = str(item.get("label") or "Changed a setting").strip()
        entry_id = f"hs-{idx}-{_short_hash(ts, label)}"
        out.append(
            {
                "entry_id": entry_id,
                "source": "human_settings",
                "source_label": SOURCE_LABELS["human_settings"],
                "summary": label,
                "timestamp": ts,
                "reversible": True,
                "batch_id": "",
            }
        )
    return out


def _collect_smart_resume(base: Path) -> list[dict[str, Any]]:
    raw = _read_json_safe(base / "workspaces.json")
    if not isinstance(raw, dict):
        return []
    undo_state = raw.get("undo_state")
    if not isinstance(undo_state, dict) or not isinstance(undo_state.get("state"), dict):
        return []
    ts = str(undo_state.get("captured_at") or "")
    switched = str(undo_state.get("switched_to") or "").strip()
    summary = f"Switched to workspace '{switched}'" if switched else "Switched workspace"
    return [
        {
            "entry_id": f"ws-{_short_hash(ts, switched)}",
            "source": "smart_resume",
            "source_label": SOURCE_LABELS["smart_resume"],
            "summary": summary,
            "timestamp": ts,
            "reversible": True,
            "batch_id": "",
        }
    ]


def _collect_folder_organizer(base: Path) -> list[dict[str, Any]]:
    raw = _read_json_safe(base / "organize_history.json")
    if not isinstance(raw, dict):
        return []
    batches = raw.get("batches")
    if not isinstance(batches, list):
        return []
    out: list[dict[str, Any]] = []
    for batch in batches:
        if not isinstance(batch, dict):
            continue
        bid = str(batch.get("batch_id") or "").strip()
        if not bid:
            continue
        ts = str(batch.get("created_at") or "")
        folder = str(batch.get("folder") or "folder")
        moves = batch.get("moves") if isinstance(batch.get("moves"), list) else []
        undone = bool(batch.get("undone"))
        noun = "file" if len(moves) == 1 else "files"
        summary = f"Tidied {len(moves)} {noun} in {folder}"
        if undone:
            summary += " (already undone)"
        out.append(
            {
                "entry_id": bid,
                "source": "folder_organizer",
                "source_label": SOURCE_LABELS["folder_organizer"],
                "summary": summary,
                "timestamp": ts,
                "reversible": not undone,
                "batch_id": bid,
            }
        )
    return out


def _collect_storage_cleaner(base: Path) -> list[dict[str, Any]]:
    from sios.core.storage_cleaner import list_trash_batches

    batches = list_trash_batches(base_dir=base)
    out: list[dict[str, Any]] = []
    for batch in batches:
        bid = str(batch.get("batch_id") or "").strip()
        if not bid:
            continue
        ts = str(batch.get("created_at") or "")
        count = int(batch.get("item_count") or 0)
        size_txt = str(batch.get("total_human") or "0 B")
        restorable = bool(batch.get("restorable"))
        status = str(batch.get("status") or "staged")
        noun = "item" if count == 1 else "items"
        summary = f"Moved {count} {noun} ({size_txt}) to reversible trash"
        if not restorable and status == "restored":
            summary += " (restored)"
        out.append(
            {
                "entry_id": bid,
                "source": "storage_cleaner",
                "source_label": SOURCE_LABELS["storage_cleaner"],
                "summary": summary,
                "timestamp": ts,
                "reversible": restorable,
                "batch_id": bid,
            }
        )
    return out


def _collect_old_os_import(base: Path) -> list[dict[str, Any]]:
    raw = _read_json_safe(base / "old_os_import_history.json")
    if isinstance(raw, dict):
        batches = raw.get("batches")
    elif isinstance(raw, list):
        batches = raw
    else:
        return []
    if not isinstance(batches, list):
        return []
    out: list[dict[str, Any]] = []
    for batch in batches:
        if not isinstance(batch, dict):
            continue
        bid = str(batch.get("batch_id") or "").strip()
        if not bid:
            continue
        ts = str(batch.get("created_at") or "")
        count = int(batch.get("copied_count") or 0)
        cats = [str(c) for c in (batch.get("categories") or []) if c]
        undone = bool(batch.get("undone"))
        noun = "file" if count == 1 else "files"
        cat_txt = f" ({', '.join(cats)})" if cats else ""
        summary = f"Imported {count} {noun}{cat_txt}"
        if undone:
            summary += " (already undone)"
        out.append(
            {
                "entry_id": bid,
                "source": "old_os_import",
                "source_label": SOURCE_LABELS["old_os_import"],
                "summary": summary,
                "timestamp": ts,
                "reversible": not undone,
                "batch_id": bid,
            }
        )
    return out


def _collect_task_planner(base: Path) -> list[dict[str, Any]]:
    raw = _read_json_safe(base / "plans_history.json")
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        pid = str(item.get("plan_id") or "").strip()
        if not pid:
            continue
        undo_avail = bool(item.get("undo_available"))
        status = str(item.get("status") or "")
        if not undo_avail and status != "undone":
            continue
        ts = str(item.get("created_at") or "")
        goal = str(item.get("goal") or "Task plan").strip()
        summary = f"Ran plan: {goal}"
        if status == "undone":
            summary += " (undone)"
        out.append(
            {
                "entry_id": pid,
                "source": "task_planner",
                "source_label": SOURCE_LABELS["task_planner"],
                "summary": summary,
                "timestamp": ts,
                "reversible": undo_avail,
                "batch_id": pid,
            }
        )
    return out


def list_rewind_timeline(
    limit: int = 25,
    *,
    base_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Return a unified, newest-first timeline of real local reversible actions."""
    base = _resolve_base(base_dir)
    cap = max(1, min(int(limit or 25), 200))

    items: list[dict[str, Any]] = []
    items.extend(_collect_human_settings(base))
    items.extend(_collect_smart_resume(base))
    items.extend(_collect_folder_organizer(base))
    items.extend(_collect_storage_cleaner(base))
    items.extend(_collect_old_os_import(base))
    items.extend(_collect_task_planner(base))

    indexed = list(enumerate(items))
    indexed.sort(
        key=lambda pair: (_parse_iso_epoch(pair[1].get("timestamp", "")), pair[0]),
        reverse=True,
    )
    ordered = [pair[1] for pair in indexed]
    sliced = ordered[:cap]

    source_counts: dict[str, int] = {}
    for entry in ordered:
        src = str(entry["source"])
        source_counts[src] = source_counts.get(src, 0) + 1

    reversible_total = sum(1 for e in ordered if e.get("reversible"))
    if reversible_total == 0:
        summary = "No reversible actions recorded yet. Changes to settings, workspaces, folders, cleanup, imports, and plans will appear here."
    else:
        latest_rev = next((e for e in ordered if e.get("reversible")), None)
        noun = "action" if reversible_total == 1 else "actions"
        latest_txt = f" Latest: {latest_rev['source_label']} — {latest_rev['summary']}." if latest_rev else ""
        summary = f"{reversible_total} reversible {noun} ready to rewind in one click.{latest_txt}"

    return {
        "ok": True,
        "entries": sliced,
        "total_count": len(ordered),
        "reversible_count": reversible_total,
        "sources": source_counts,
        "summary": summary,
    }


def _load_pending_tokens(base: Path) -> dict[str, dict[str, Any]]:
    raw = _read_json_safe(base / PENDING_FILENAME)
    if not isinstance(raw, dict):
        return {}
    tokens = raw.get("tokens")
    if not isinstance(tokens, dict):
        return {}
    now = time.time()
    return {
        str(k): v
        for k, v in tokens.items()
        if isinstance(v, dict) and float(v.get("expires_at") or 0.0) > now
    }


def _save_pending_tokens(base: Path, tokens: dict[str, dict[str, Any]]) -> None:
    if len(tokens) > MAX_PENDING_TOKENS:
        ordered = sorted(
            tokens.items(),
            key=lambda kv: float(kv[1].get("created_at") or 0.0),
            reverse=True,
        )
        tokens = dict(ordered[:MAX_PENDING_TOKENS])
    _write_private_json(base / PENDING_FILENAME, {"version": 1, "tokens": tokens})


def request_rewind_undo(
    source: str | None = None,
    entry_id: str | None = None,
    *,
    base_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Preview an undo target and issue a single-use confirm_token bound to (source, entry_id)."""
    base = _resolve_base(base_dir)
    norm_source = str(source or "").strip().lower() or None
    norm_entry = str(entry_id or "").strip() or None

    if norm_source is not None and norm_source not in VALID_REWIND_SOURCES:
        return {
            "ok": False,
            "error": "invalid_source",
            "message": f"Unknown rewind source '{norm_source}'. Valid sources: {', '.join(VALID_REWIND_SOURCES)}.",
        }

    timeline = list_rewind_timeline(limit=200, base_dir=base)
    reversible_entries = [e for e in timeline["entries"] if e.get("reversible")]

    target: dict[str, Any] | None = None
    for entry in reversible_entries:
        if norm_source and entry["source"] != norm_source:
            continue
        if norm_entry and entry["entry_id"] != norm_entry:
            continue
        target = entry
        break

    if target is None:
        return {
            "ok": False,
            "error": "nothing_to_undo",
            "message": "There is no matching reversible action to undo right now.",
        }

    token = f"rwd_{secrets.token_urlsafe(18)}"
    now = time.time()
    tokens = _load_pending_tokens(base)
    tokens[token] = {
        "source": target["source"],
        "entry_id": target["entry_id"],
        "batch_id": target.get("batch_id", ""),
        "summary": target["summary"],
        "source_label": target["source_label"],
        "created_at": now,
        "expires_at": now + TOKEN_TTL_SECONDS,
    }
    _save_pending_tokens(base, tokens)

    desc = (
        f"Ready to rewind {target['source_label']}: {target['summary']}. "
        "Nothing has been changed yet — confirm to undo."
    )
    return {
        "ok": True,
        "needs_confirm": True,
        "confirm_token": token,
        "entry": target,
        "description": desc,
        "message": desc,
        "expires_in_seconds": TOKEN_TTL_SECONDS,
    }


def apply_rewind_undo(
    confirm_token: str,
    *,
    base_dir: Path | str | None = None,
    home_dir: Path | str | None = None,
    expected_source: str | None = None,
    expected_entry_id: str | None = None,
) -> dict[str, Any]:
    """Validate a single-use confirm_token and dispatch to the real subsystem undo function."""
    base = _resolve_base(base_dir)
    token = str(confirm_token or "").strip()
    if not token:
        return {
            "ok": False,
            "error": "missing_confirm_token",
            "message": "Confirmation token is required before undoing. Request a preview first.",
        }

    tokens = _load_pending_tokens(base)
    record = tokens.get(token)
    if not isinstance(record, dict):
        return {
            "ok": False,
            "error": "invalid_or_expired_token",
            "message": "This rewind confirmation token is invalid, expired, or has already been used.",
        }

    src = str(record.get("source") or "")
    eid = str(record.get("entry_id") or "")
    bid = str(record.get("batch_id") or "")

    norm_exp_src = str(expected_source or "").strip().lower() or None
    norm_exp_eid = str(expected_entry_id or "").strip() or None
    if (norm_exp_src and norm_exp_src != src) or (norm_exp_eid and norm_exp_eid != eid):
        return {
            "ok": False,
            "error": "token_target_mismatch",
            "message": "Confirmation token does not match the requested rewind item. Please preview again.",
        }

    # Consume token immediately so it is strictly single-use
    tokens.pop(token, None)
    _save_pending_tokens(base, tokens)

    res: dict[str, Any]
    if src == "human_settings":
        from sios.core.human_settings import undo_last_setting

        res = undo_last_setting(base_dir=base)
    elif src == "smart_resume":
        from sios.core.smart_resume import undo_workspace_switch

        res = undo_workspace_switch(base_dir=base)
    elif src == "folder_organizer":
        from sios.core.folder_organizer import undo_organization

        res = undo_organization(batch_id=bid or None, base_dir=base, home_dir=home_dir)
    elif src == "storage_cleaner":
        from sios.core.storage_cleaner import undo_cleanup

        res = undo_cleanup(batch_id=bid, base_dir=base, home_dir=home_dir)
    elif src == "old_os_import":
        from sios.core.old_os_import import undo_old_os_import

        res = undo_old_os_import(batch_id=bid or None, base_dir=base, home_dir=home_dir)
    elif src == "task_planner":
        from sios.core.task_planner import undo_plan

        res = undo_plan(plan_id=bid or None, base_dir=base, home_dir=home_dir)
    else:
        return {
            "ok": False,
            "error": "unsupported_source",
            "message": f"Unsupported rewind source '{src}'.",
        }

    msg = str(res.get("message") or res.get("summary") or "Rewound the selected change.")
    return {
        "ok": bool(res.get("ok")),
        "source": src,
        "source_label": SOURCE_LABELS.get(src, src),
        "entry_id": eid,
        "batch_id": bid,
        "message": msg,
        "result": res,
    }
