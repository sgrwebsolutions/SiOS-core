"""Unified 'Rewind Anything' Timeline & Undo Hub (ADR 0110, expanded in ADR 0121).

Brings every reversible user action across SiOS into ONE calm, chronological,
plain-English timeline so users never have to remember which tool made a change:
  1.  human_settings   (SIOS_HOME/human_settings_history.json)
  2.  smart_resume     (SIOS_HOME/workspaces.json undo_state)
  3.  folder_organizer (SIOS_HOME/organize_history.json)
  4.  storage_cleaner  (SIOS_HOME/trash/ reversible batches)
  5.  old_os_import    (SIOS_HOME/old_os_import_history.json)
  6.  task_planner     (SIOS_HOME/plans_history.json reversible entries)
  7.  file_converter   (SIOS_HOME/convert_history.json)
  8.  quick_notes      (SIOS_HOME/quick_notes.json deleted buffer)
  9.  duplicate_finder (SIOS_HOME/duplicate_trash_history.json)
  10. archive_helper   (SIOS_HOME/archive_history.json)
  11. batch_renamer    (SIOS_HOME/rename_history.json)
  12. image_helper     (SIOS_HOME/image_history.json)
  13. pdf_toolkit      (SIOS_HOME/pdf_history.json)
  14. focus_shield     (SIOS_HOME/focus_state.json active session)
  15. session_continuity (SIOS_HOME/session_continuity.json undo history)
  16. trust_center (SIOS_HOME/trust_center.json offline lockdown undo history)
  17. local_ai_advisor (SIOS_HOME/local_ai_advisor.json AI profile undo history)
  18. personal_backup  (SIOS_HOME/personal_backup_state.json backup restore undo history)
  19. self_repair      (SIOS_HOME/self_repair_state.json safe local self-repair undo history)
  20. voice_comfort    (SIOS_HOME/voice_comfort.json voice, comfort & accessibility undo history)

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
    "file_converter": "File Converter",
    "quick_notes": "Quick Notes",
    "duplicate_finder": "Duplicate Finder",
    "archive_helper": "Archive Helper",
    "batch_renamer": "Batch Renamer",
    "image_helper": "Photo Quick-Fixer",
    "pdf_toolkit": "PDF Toolkit",
    "focus_shield": "Focus Shield",
    "session_continuity": "Session Continuity",
    "trust_center": "Trust & Lockdown",
    "local_ai_advisor": "Local AI Profile",
    "personal_backup": "Personal Backup",
    "self_repair": "Self-Repair",
    "voice_comfort": "Voice & Comfort",
    "file_snapshots": "File Snapshots",
    "mode_bridge": "Mode Switcher",
    "continuity_engine": "Continuity & Rhythm",
    "offline_catchup": "Offline Catch-Up Queue",
    "app_goal_concierge": "App & Game Goal Concierge",
    "model_lifecycle": "Local Model Lifecycle & Transfer",
    "old_os_migration": "Optional Old-OS Migration",
    "boot_safety_sentinel": "Boot-Safety Sentinel & Ledger",
    "everyday_file_actions": "Everyday File Actions",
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
    from sios.core.atomic import read_json_with_recovery

    if path.is_symlink():
        return None
    data, _ = read_json_with_recovery(path, default=None, auto_heal=False)
    return data


def _write_private_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    write_atomic_bytes(
        path,
        (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8"),
        keep_backup=True,
        mode=0o600,
    )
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


def _collect_file_converter(base: Path) -> list[dict[str, Any]]:
    raw = _read_json_safe(base / "convert_history.json")
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        uid = str(item.get("undo_id") or "").strip()
        if not uid:
            continue
        ts = str(item.get("created_at") or "")
        src_name = Path(str(item.get("source_path") or "file")).name
        dst_fmt = str(item.get("target_format") or "copy").upper()
        undone = bool(item.get("undone"))
        summary = f"Converted {src_name} to {dst_fmt}"
        if undone:
            summary += " (already undone)"
        out.append(
            {
                "entry_id": uid,
                "source": "file_converter",
                "source_label": SOURCE_LABELS["file_converter"],
                "summary": summary,
                "timestamp": ts,
                "reversible": not undone,
                "batch_id": uid,
            }
        )
    return out


def _collect_quick_notes(base: Path) -> list[dict[str, Any]]:
    raw = _read_json_safe(base / "quick_notes.json")
    if not isinstance(raw, dict):
        return []
    deleted = raw.get("deleted")
    if not isinstance(deleted, list):
        return []
    out: list[dict[str, Any]] = []
    for item in deleted:
        if not isinstance(item, dict):
            continue
        nid = str(item.get("id") or "").strip()
        if not nid:
            continue
        ts = str(item.get("deleted_at") or item.get("created_at") or "")
        snippet = str(item.get("text") or "note").strip()
        if len(snippet) > 48:
            snippet = snippet[:45] + "..."
        out.append(
            {
                "entry_id": nid,
                "source": "quick_notes",
                "source_label": SOURCE_LABELS["quick_notes"],
                "summary": f"Deleted note: {snippet}",
                "timestamp": ts,
                "reversible": True,
                "batch_id": nid,
            }
        )
    return out


def _collect_duplicate_finder(base: Path) -> list[dict[str, Any]]:
    raw = _read_json_safe(base / "duplicate_trash_history.json")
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
        files = batch.get("files") if isinstance(batch.get("files"), list) else []
        undone = bool(batch.get("undone"))
        noun = "duplicate" if len(files) == 1 else "duplicates"
        summary = f"Moved {len(files)} {noun} to reversible trash"
        if undone:
            summary += " (already undone)"
        out.append(
            {
                "entry_id": bid,
                "source": "duplicate_finder",
                "source_label": SOURCE_LABELS["duplicate_finder"],
                "summary": summary,
                "timestamp": ts,
                "reversible": not undone,
                "batch_id": bid,
            }
        )
    return out


def _collect_archive_helper(base: Path) -> list[dict[str, Any]]:
    raw = _read_json_safe(base / "archive_history.json")
    if not isinstance(raw, dict):
        return []
    entries = raw.get("entries")
    if not isinstance(entries, list):
        return []
    out: list[dict[str, Any]] = []
    for item in entries:
        if not isinstance(item, dict):
            continue
        uid = str(item.get("undo_id") or "").strip()
        if not uid:
            continue
        ts = str(item.get("created_at") or "")
        action = str(item.get("action") or "archive").strip()
        created_name = Path(str(item.get("created_path") or "archive")).name
        undone = bool(item.get("undone"))
        verb = "Extracted" if action == "extract" else "Created"
        summary = f"{verb} {created_name}"
        if undone:
            summary += " (already undone)"
        out.append(
            {
                "entry_id": uid,
                "source": "archive_helper",
                "source_label": SOURCE_LABELS["archive_helper"],
                "summary": summary,
                "timestamp": ts,
                "reversible": not undone,
                "batch_id": uid,
            }
        )
    return out


def _collect_batch_renamer(base: Path) -> list[dict[str, Any]]:
    raw = _read_json_safe(base / "rename_history.json")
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
        ts = str(batch.get("timestamp") or batch.get("created_at") or "")
        count = int(batch.get("renamed_count") or 0)
        rule = str(batch.get("rule") or "rename").strip()
        undone = bool(batch.get("undone"))
        noun = "file" if count == 1 else "files"
        summary = f"Renamed {count} {noun} ({rule})"
        if undone:
            summary += " (already undone)"
        out.append(
            {
                "entry_id": bid,
                "source": "batch_renamer",
                "source_label": SOURCE_LABELS["batch_renamer"],
                "summary": summary,
                "timestamp": ts,
                "reversible": not undone,
                "batch_id": bid,
            }
        )
    return out


def _collect_image_helper(base: Path) -> list[dict[str, Any]]:
    raw = _read_json_safe(base / "image_history.json")
    if not isinstance(raw, dict):
        return []
    entries = raw.get("entries")
    if not isinstance(entries, list):
        return []
    out: list[dict[str, Any]] = []
    for item in entries:
        if not isinstance(item, dict):
            continue
        uid = str(item.get("undo_id") or "").strip()
        if not uid:
            continue
        ts = str(item.get("timestamp") or item.get("created_at") or "")
        act = str(item.get("action") or "fix").strip()
        out_name = Path(str(item.get("output_path") or "image")).name
        undone = bool(item.get("undone"))
        summary = f"Image {act}: {out_name}"
        if undone:
            summary += " (already undone)"
        out.append(
            {
                "entry_id": uid,
                "source": "image_helper",
                "source_label": SOURCE_LABELS["image_helper"],
                "summary": summary,
                "timestamp": ts,
                "reversible": not undone,
                "batch_id": uid,
            }
        )
    return out


def _collect_pdf_toolkit(base: Path) -> list[dict[str, Any]]:
    raw = _read_json_safe(base / "pdf_history.json")
    if not isinstance(raw, dict):
        return []
    entries = raw.get("entries")
    if not isinstance(entries, list):
        return []
    out: list[dict[str, Any]] = []
    for item in entries:
        if not isinstance(item, dict):
            continue
        uid = str(item.get("undo_id") or "").strip()
        if not uid:
            continue
        ts = str(item.get("created_at") or "")
        op = str(item.get("op") or "pdf").strip()
        out_name = str(item.get("output_name") or Path(str(item.get("output_path") or "document.pdf")).name)
        undone = bool(item.get("undone"))
        summary = f"PDF {op}: {out_name}"
        if undone:
            summary += " (already undone)"
        out.append(
            {
                "entry_id": uid,
                "source": "pdf_toolkit",
                "source_label": SOURCE_LABELS["pdf_toolkit"],
                "summary": summary,
                "timestamp": ts,
                "reversible": not undone,
                "batch_id": uid,
            }
        )
    return out


def _collect_focus_shield(base: Path) -> list[dict[str, Any]]:
    raw = _read_json_safe(base / "focus_state.json")
    if not isinstance(raw, dict) or not raw.get("active"):
        return []
    sid = str(raw.get("session_id") or "active").strip()
    ts = str(raw.get("started_at") or "")
    label = str(raw.get("label") or raw.get("preset") or "Focus session").strip()
    mins = int(raw.get("minutes") or 0)
    dur_txt = f" ({mins} min)" if mins > 0 else ""
    return [
        {
            "entry_id": f"focus-{sid}",
            "source": "focus_shield",
            "source_label": SOURCE_LABELS["focus_shield"],
            "summary": f"Active focus session: {label}{dur_txt}",
            "timestamp": ts,
            "reversible": True,
            "batch_id": sid,
        }
    ]


def _collect_session_continuity(base: Path) -> list[dict[str, Any]]:
    raw = _read_json_safe(base / "session_continuity.json")
    if not isinstance(raw, dict):
        return []
    entries = raw.get("undo_history")
    if not isinstance(entries, list):
        return []
    out: list[dict[str, Any]] = []
    for item in entries:
        if not isinstance(item, dict) or item.get("undone"):
            continue
        uid = str(item.get("undo_id") or "").strip()
        if not uid:
            continue
        ts = str(item.get("timestamp") or "")
        label = str(item.get("moment_label") or "work moment").strip()
        out.append(
            {
                "entry_id": f"cont-{uid}",
                "source": "session_continuity",
                "source_label": SOURCE_LABELS["session_continuity"],
                "summary": f"Restored session moment '{label}'",
                "timestamp": ts,
                "reversible": True,
                "batch_id": uid,
            }
        )
    return out


def _collect_trust_center(base: Path) -> list[dict[str, Any]]:
    raw = _read_json_safe(base / "trust_center.json")
    if not isinstance(raw, dict):
        return []
    entries = raw.get("undo_records")
    if not isinstance(entries, list):
        return []
    out: list[dict[str, Any]] = []
    for item in entries:
        if not isinstance(item, dict) or item.get("undone"):
            continue
        uid = str(item.get("undo_id") or "").strip()
        if not uid:
            continue
        ts = str(item.get("timestamp") or "")
        summary = str(item.get("summary") or "Offline Lockdown toggle").strip()
        out.append(
            {
                "entry_id": f"trust-{uid}",
                "source": "trust_center",
                "source_label": SOURCE_LABELS["trust_center"],
                "summary": summary,
                "timestamp": ts,
                "reversible": True,
                "batch_id": uid,
            }
        )
    return out


def _collect_local_ai_advisor(base: Path) -> list[dict[str, Any]]:
    raw = _read_json_safe(base / "local_ai_advisor.json")
    if not isinstance(raw, dict):
        return []
    entries = raw.get("undo_records")
    if not isinstance(entries, list):
        return []
    out: list[dict[str, Any]] = []
    for item in entries:
        if not isinstance(item, dict) or item.get("undone"):
            continue
        uid = str(item.get("undo_id") or "").strip()
        if not uid:
            continue
        ts = str(item.get("timestamp") or "")
        summary = str(item.get("summary") or "Local AI profile change").strip()
        out.append(
            {
                "entry_id": f"ai-{uid}",
                "source": "local_ai_advisor",
                "source_label": SOURCE_LABELS["local_ai_advisor"],
                "summary": summary,
                "timestamp": ts,
                "reversible": True,
                "batch_id": uid,
            }
        )
    return out


def _collect_personal_backup(base: Path) -> list[dict[str, Any]]:
    raw = _read_json_safe(base / "personal_backup_state.json")
    if not isinstance(raw, dict):
        return []
    entries = raw.get("undo_records")
    if not isinstance(entries, list):
        return []
    out: list[dict[str, Any]] = []
    for item in entries:
        if not isinstance(item, dict) or item.get("undone"):
            continue
        uid = str(item.get("undo_id") or "").strip()
        if not uid:
            continue
        ts = str(item.get("timestamp") or "")
        summary = str(item.get("summary") or "Personal OS backup restore").strip()
        out.append(
            {
                "entry_id": f"bak-{uid}",
                "source": "personal_backup",
                "source_label": SOURCE_LABELS["personal_backup"],
                "summary": summary,
                "timestamp": ts,
                "reversible": True,
                "batch_id": uid,
            }
        )
    return out


def _collect_self_repair(base: Path) -> list[dict[str, Any]]:
    raw = _read_json_safe(base / "self_repair_state.json")
    if not isinstance(raw, dict):
        return []
    entries = raw.get("undo_records")
    if not isinstance(entries, list):
        return []
    out: list[dict[str, Any]] = []
    for item in entries:
        if not isinstance(item, dict) or item.get("undone"):
            continue
        uid = str(item.get("undo_id") or "").strip()
        if not uid:
            continue
        ts = str(item.get("timestamp") or "")
        summary = str(item.get("summary") or "Safe local self-repair").strip()
        out.append(
            {
                "entry_id": f"rep-{uid}",
                "source": "self_repair",
                "source_label": SOURCE_LABELS["self_repair"],
                "summary": summary,
                "timestamp": ts,
                "reversible": True,
                "batch_id": uid,
            }
        )
    return out


def _collect_voice_comfort(base: Path) -> list[dict[str, Any]]:
    raw = _read_json_safe(base / "voice_comfort.json")
    if not isinstance(raw, dict):
        return []
    entries = raw.get("undo_records")
    if not isinstance(entries, list):
        return []
    out: list[dict[str, Any]] = []
    for item in entries:
        if not isinstance(item, dict) or item.get("undone"):
            continue
        uid = str(item.get("undo_id") or "").strip()
        if not uid:
            continue
        ts = str(item.get("timestamp") or "")
        summary = str(item.get("summary") or "Voice & comfort profile update").strip()
        out.append(
            {
                "entry_id": f"vc-{uid}",
                "source": "voice_comfort",
                "source_label": SOURCE_LABELS["voice_comfort"],
                "summary": summary,
                "timestamp": ts,
                "reversible": True,
                "batch_id": uid,
            }
        )
    return out


def _collect_file_snapshots(base: Path) -> list[dict[str, Any]]:
    raw = _read_json_safe(base / "file_snapshots" / "index.json")
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict) or item.get("undone"):
            continue
        sid = str(item.get("id") or "").strip()
        fname = str(item.get("filename") or "").strip()
        if not sid or not fname:
            continue
        ts = str(item.get("created_at") or "")
        reason = str(item.get("reason") or "pre_change").replace("_", " ")
        out.append(
            {
                "entry_id": sid,
                "source": "file_snapshots",
                "source_label": SOURCE_LABELS["file_snapshots"],
                "summary": f"Earlier version of '{fname}' ({reason})",
                "timestamp": ts,
                "reversible": True,
                "batch_id": sid,
            }
        )
    return out


def _collect_mode_bridge(base: Path) -> list[dict[str, Any]]:
    raw = _read_json_safe(base / "mode_bridge.json")
    if not isinstance(raw, dict):
        return []
    history = raw.get("history")
    if not isinstance(history, list):
        return []
    out: list[dict[str, Any]] = []
    for item in history:
        if not isinstance(item, dict):
            continue
        uid = str(item.get("undo_id") or "").strip()
        if not uid:
            continue
        frm = str(item.get("from_mode") or "hybrid")
        to = str(item.get("to_mode") or "hybrid")
        ts = str(item.get("timestamp") or "")
        out.append(
            {
                "entry_id": uid,
                "source": "mode_bridge",
                "source_label": SOURCE_LABELS["mode_bridge"],
                "summary": f"Switched mode from {frm} to {to}",
                "timestamp": ts,
                "reversible": not bool(item.get("undone")),
                "batch_id": uid,
            }
        )
    return out


def _collect_continuity_engine(base: Path) -> list[dict[str, Any]]:
    raw = _read_json_safe(base / "continuity_state.json")
    if not isinstance(raw, dict):
        return []
    history = raw.get("undo_history")
    if not isinstance(history, list):
        return []
    out: list[dict[str, Any]] = []
    for item in history:
        if not isinstance(item, dict):
            continue
        uid = str(item.get("undo_id") or "").strip()
        if not uid:
            continue
        summary = str(item.get("summary") or "Continuity change")
        ts = str(item.get("timestamp") or "")
        out.append(
            {
                "entry_id": uid,
                "source": "continuity_engine",
                "source_label": SOURCE_LABELS["continuity_engine"],
                "summary": summary,
                "timestamp": ts,
                "reversible": not bool(item.get("undone")),
                "batch_id": uid,
            }
        )
    return out


def _collect_boot_safety_sentinel(base: Path) -> list[dict[str, Any]]:
    raw = _read_json_safe(base / "boot_safety_sentinel.json")
    if not isinstance(raw, dict):
        return []
    history = raw.get("undo_history")
    if not isinstance(history, list):
        return []
    out: list[dict[str, Any]] = []
    for item in history:
        if not isinstance(item, dict):
            continue
        uid = str(item.get("undo_id") or "").strip()
        if not uid:
            continue
        summary = str(item.get("summary") or "Boot-Safety Sentinel ledger action")
        ts = str(item.get("timestamp") or "")
        out.append(
            {
                "entry_id": uid,
                "source": "boot_safety_sentinel",
                "source_label": SOURCE_LABELS["boot_safety_sentinel"],
                "summary": summary,
                "timestamp": ts,
                "reversible": not bool(item.get("undone")),
                "batch_id": uid,
            }
        )
    return out


def _collect_old_os_migration(base: Path) -> list[dict[str, Any]]:
    raw = _read_json_safe(base / "old_os_migration.json")
    if not isinstance(raw, dict):
        return []
    history = raw.get("undo_history")
    if not isinstance(history, list):
        return []
    out: list[dict[str, Any]] = []
    for item in history:
        if not isinstance(item, dict):
            continue
        uid = str(item.get("undo_id") or "").strip()
        if not uid:
            continue
        summary = str(item.get("summary") or "Optional old-OS migration action")
        ts = str(item.get("timestamp") or "")
        out.append(
            {
                "entry_id": uid,
                "source": "old_os_migration",
                "source_label": SOURCE_LABELS["old_os_migration"],
                "summary": summary,
                "timestamp": ts,
                "reversible": not bool(item.get("undone")),
                "batch_id": uid,
            }
        )
    return out


def _collect_model_lifecycle(base: Path) -> list[dict[str, Any]]:
    raw = _read_json_safe(base / "model_lifecycle.json")
    if not isinstance(raw, dict):
        return []
    history = raw.get("undo_history")
    if not isinstance(history, list):
        return []
    out: list[dict[str, Any]] = []
    for item in history:
        if not isinstance(item, dict):
            continue
        uid = str(item.get("undo_id") or "").strip()
        if not uid:
            continue
        summary = str(item.get("summary") or "Model lifecycle action")
        ts = str(item.get("timestamp") or "")
        out.append(
            {
                "entry_id": uid,
                "source": "model_lifecycle",
                "source_label": SOURCE_LABELS["model_lifecycle"],
                "summary": summary,
                "timestamp": ts,
                "reversible": not bool(item.get("undone")),
                "batch_id": uid,
            }
        )
    return out


def _collect_app_goal_concierge(base: Path) -> list[dict[str, Any]]:
    raw = _read_json_safe(base / "app_goals.json")
    if not isinstance(raw, dict):
        return []
    history = raw.get("undo_history")
    if not isinstance(history, list):
        return []
    out: list[dict[str, Any]] = []
    for item in history:
        if not isinstance(item, dict):
            continue
        uid = str(item.get("id") or "").strip()
        if not uid:
            continue
        summary = str(item.get("summary") or "App goal concierge change")
        ts = str(item.get("timestamp") or "")
        out.append(
            {
                "entry_id": uid,
                "source": "app_goal_concierge",
                "source_label": SOURCE_LABELS["app_goal_concierge"],
                "summary": summary,
                "timestamp": ts,
                "reversible": not bool(item.get("undone")),
                "batch_id": uid,
            }
        )
    return out


def _collect_offline_catchup(base: Path) -> list[dict[str, Any]]:
    raw = _read_json_safe(base / "offline_catchup.json")
    if not isinstance(raw, dict):
        return []
    history = raw.get("undo_history")
    if not isinstance(history, list):
        return []
    out: list[dict[str, Any]] = []
    for item in history:
        if not isinstance(item, dict):
            continue
        uid = str(item.get("id") or "").strip()
        if not uid:
            continue
        summary = str(item.get("summary") or "Offline catch-up change")
        ts = str(item.get("timestamp") or "")
        out.append(
            {
                "entry_id": uid,
                "source": "offline_catchup",
                "source_label": SOURCE_LABELS["offline_catchup"],
                "summary": summary,
                "timestamp": ts,
                "reversible": not bool(item.get("undone")),
                "batch_id": uid,
            }
        )
    return out


def _collect_everyday_file_actions(base: Path) -> list[dict[str, Any]]:
    raw = _read_json_safe(base / "everyday_file_actions_history.json")
    if not isinstance(raw, dict):
        return []
    entries = raw.get("entries")
    if not isinstance(entries, list):
        return []
    out: list[dict[str, Any]] = []
    for item in entries:
        if not isinstance(item, dict):
            continue
        eid = str(item.get("id") or "").strip()
        if not eid:
            continue
        ts_val = item.get("ts")
        if isinstance(ts_val, (int, float)) and ts_val > 0:
            ts_str = datetime.fromtimestamp(float(ts_val), tz=timezone.utc).isoformat()
        else:
            ts_str = str(item.get("timestamp") or "")
        out.append(
            {
                "entry_id": eid,
                "source": "everyday_file_actions",
                "source_label": SOURCE_LABELS["everyday_file_actions"],
                "summary": str(item.get("summary") or "File action"),
                "timestamp": ts_str,
                "reversible": not bool(item.get("undone")),
                "batch_id": eid,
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

    collectors = (
        _collect_everyday_file_actions,
        _collect_boot_safety_sentinel,
        _collect_old_os_migration,
        _collect_model_lifecycle,
        _collect_app_goal_concierge,
        _collect_offline_catchup,
        _collect_continuity_engine,
        _collect_mode_bridge,
        _collect_file_snapshots,
        _collect_human_settings,
        _collect_smart_resume,
        _collect_folder_organizer,
        _collect_storage_cleaner,
        _collect_old_os_import,
        _collect_task_planner,
        _collect_file_converter,
        _collect_quick_notes,
        _collect_duplicate_finder,
        _collect_archive_helper,
        _collect_batch_renamer,
        _collect_image_helper,
        _collect_pdf_toolkit,
        _collect_focus_shield,
        _collect_session_continuity,
        _collect_trust_center,
        _collect_local_ai_advisor,
        _collect_personal_backup,
        _collect_self_repair,
        _collect_voice_comfort,
    )
    items: list[dict[str, Any]] = []
    for collect_fn in collectors:
        items.extend(collect_fn(base))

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
        summary = (
            "No reversible actions recorded yet. Changes to settings, workspaces, "
            "files, notes, PDFs, archives, focus sessions, and plans will appear here."
        )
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


def _dispatch_subsystem_undo(
    src: str,
    bid: str,
    base: Path,
    home_dir: Path | str | None,
    *,
    eid: str = "",
) -> dict[str, Any] | None:
    """Lazy-import and invoke the audited local undo function for one rewind source."""
    if src == "human_settings":
        from sios.core.human_settings import undo_last_setting

        return undo_last_setting(base_dir=base)
    if src == "smart_resume":
        from sios.core.smart_resume import undo_workspace_switch

        return undo_workspace_switch(base_dir=base)
    if src == "folder_organizer":
        from sios.core.folder_organizer import undo_organization

        return undo_organization(batch_id=bid or None, base_dir=base, home_dir=home_dir)
    if src == "storage_cleaner":
        from sios.core.storage_cleaner import undo_cleanup

        return undo_cleanup(batch_id=bid, base_dir=base, home_dir=home_dir)
    if src == "old_os_import":
        from sios.core.old_os_import import undo_old_os_import

        return undo_old_os_import(batch_id=bid or None, base_dir=base, home_dir=home_dir)
    if src == "task_planner":
        from sios.core.task_planner import undo_plan

        return undo_plan(plan_id=bid or None, base_dir=base, home_dir=home_dir)
    if src == "file_converter":
        from sios.core.file_converter import undo_conversion

        return undo_conversion(undo_id=bid, base_dir=base, home_dir=home_dir)
    if src == "quick_notes":
        from sios.core.quick_notes import undo_delete_note

        return undo_delete_note(note_id=bid or None, sios_home=base)
    if src == "duplicate_finder":
        from sios.core.duplicate_finder import undo_trash_duplicates

        return undo_trash_duplicates(batch_id=bid or None, sios_home=base, home_dir=home_dir)
    if src == "archive_helper":
        from sios.core.archive_helper import undo_archive_action

        return undo_archive_action(undo_id=bid or None, sios_home=base)
    if src == "batch_renamer":
        from sios.core.batch_renamer import undo_batch_rename

        return undo_batch_rename(batch_id=bid or None, sios_home=base, home_dir=home_dir)
    if src == "image_helper":
        from sios.core.image_helper import undo_image_fix

        return undo_image_fix(undo_id=bid or None, sios_home=base, home_dir=home_dir)
    if src == "pdf_toolkit":
        from sios.core.pdf_toolkit import undo_pdf_action

        return undo_pdf_action(undo_id=bid or None, sios_home=base)
    if src == "focus_shield":
        from sios.core.focus_shield import stop_focus_session

        return stop_focus_session(reason="rewind_hub", sios_home=base)
    if src == "session_continuity":
        from sios.core.session_continuity import undo_restore

        return undo_restore(undo_id=bid or None, sios_home=base)
    if src == "trust_center":
        from sios.core.trust_center import undo_lockdown

        return undo_lockdown(undo_id=bid or None, sios_home=base)
    if src == "local_ai_advisor":
        from sios.core.local_ai_advisor import undo_model_profile

        return undo_model_profile(undo_id=bid or None, sios_home=base)
    if src == "personal_backup":
        from sios.core.personal_backup import undo_restore_backup

        return undo_restore_backup(undo_id=bid or None, sios_home=base)
    if src == "self_repair":
        from sios.core.self_repair import undo_safe_repairs

        return undo_safe_repairs(undo_id=bid or None, sios_home=base)
    if src == "voice_comfort":
        from sios.core.voice_comfort import undo_comfort_update

        return undo_comfort_update(undo_id=bid or None, sios_home=base)
    if src == "file_snapshots":
        from sios.core.file_recovery import restore_file_snapshot_by_id

        return restore_file_snapshot_by_id(bid or eid, home_dir=home_dir, base_dir=base)
    if src == "mode_bridge":
        from sios.core.mode_bridge import undo_last_mode_switch

        return undo_last_mode_switch(undo_id=bid or eid or None, sios_home=base)
    if src == "continuity_engine":
        from sios.core.continuity_engine import undo_continuity_action

        return undo_continuity_action(undo_id=bid or eid or None, sios_home=base)
    if src == "offline_catchup":
        from sios.core.offline_catchup_receipt import undo_offline_catchup_action

        return undo_offline_catchup_action(bid or eid, sios_home=base)
    if src == "app_goal_concierge":
        from sios.core.app_goal_concierge import undo_app_goal_action

        return undo_app_goal_action(bid or eid, sios_home=base)
    if src == "model_lifecycle":
        from sios.core.model_lifecycle_transfer import undo_model_lifecycle_action

        return undo_model_lifecycle_action(bid or eid, sios_home=base)
    if src == "old_os_migration":
        from sios.core.old_os_migration import undo_old_os_migration_action

        return undo_old_os_migration_action(bid or eid, sios_home=base)
    if src == "boot_safety_sentinel":
        from sios.core.boot_safety_sentinel import undo_sentinel_action

        return undo_sentinel_action(bid or eid, sios_home=base)
    if src == "everyday_file_actions":
        from sios.core.everyday_file_actions import undo_everyday_file_action

        return undo_everyday_file_action(bid or eid, sios_home=base)
    return None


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

    res = _dispatch_subsystem_undo(src, bid, base, home_dir, eid=eid)
    if res is None:
        return {
            "ok": False,
            "error": "unsupported_source",
            "message": f"Unsupported rewind source '{src}'.",
        }

    msg = str(res.get("message") or res.get("summary") or res.get("error") or "Rewound the selected change.")
    return {
        "ok": bool(res.get("ok")),
        "source": src,
        "source_label": SOURCE_LABELS.get(src, src),
        "entry_id": eid,
        "batch_id": bid,
        "message": msg,
        "result": res,
    }


def preview_rewind_entry(
    entry_id: str | None = None,
    *,
    source: str | None = None,
    base_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Alias for request_rewind_undo(source=source, entry_id=entry_id, base_dir=base_dir)."""
    return request_rewind_undo(source=source, entry_id=entry_id, base_dir=base_dir)


def execute_rewind_entry(
    confirm_token: str,
    *,
    base_dir: Path | str | None = None,
    home_dir: Path | str | None = None,
    expected_source: str | None = None,
    expected_entry_id: str | None = None,
) -> dict[str, Any]:
    """Alias for apply_rewind_undo(...)."""
    return apply_rewind_undo(
        confirm_token,
        base_dir=base_dir,
        home_dir=home_dir,
        expected_source=expected_source,
        expected_entry_id=expected_entry_id,
    )


def preview_undo_last(
    *,
    base_dir: Path | str | None = None,
    home_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Preview the single most recent reversible file snapshot or OS action in plain English.

    Read-only with respect to user files and OS state; issues a single-use 15-minute
    confirm_token inside SIOS_HOME for one-click confirmation.
    """
    _ = home_dir  # reserved for callers passing user_root consistently
    base = _resolve_base(base_dir)
    req = request_rewind_undo(base_dir=base)
    if not req.get("ok"):
        return {
            "ok": True,
            "has_undo": False,
            "needs_confirm": False,
            "confirm_token": "",
            "entry": None,
            "what_changed": "",
            "when": "",
            "what_restore_will_do": "",
            "plain_english": (
                "Nothing to undo right now — no recent reversible file or setting changes are waiting."
            ),
            "message": (
                "Nothing to undo right now — no recent reversible file or setting changes are waiting."
            ),
            "confirm_command": "",
            "expires_in_seconds": 0,
        }

    entry = dict(req.get("entry") or {})
    token = str(req.get("confirm_token") or "")
    src = str(entry.get("source") or "")
    label = str(entry.get("source_label") or src or "SiOS action")
    summary = str(entry.get("summary") or "Recent change")
    when = str(entry.get("timestamp") or "")

    if src == "file_snapshots":
        what_restore = (
            "Restores the saved pre-change copy of your file safely without clobbering any newer file."
        )
    else:
        what_restore = f"Safely reverses this {label} change and restores your previous state."

    when_clause = f" ({when})" if when else ""
    plain = (
        f"Last change{when_clause}: {label} — {summary}. "
        f"{what_restore} Nothing has been changed yet."
    )
    return {
        "ok": True,
        "has_undo": True,
        "needs_confirm": True,
        "confirm_token": token,
        "expires_in_seconds": int(req.get("expires_in_seconds") or TOKEN_TTL_SECONDS),
        "entry": entry,
        "what_changed": f"{label}: {summary}",
        "when": when,
        "what_restore_will_do": what_restore,
        "plain_english": plain,
        "message": plain,
        "confirm_command": f"sios undo --apply --confirm {token}",
    }


def apply_undo_last(
    confirm_token: str,
    *,
    base_dir: Path | str | None = None,
    home_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Consume a single-use confirm_token from preview_undo_last() and restore cleanly."""
    return apply_rewind_undo(
        confirm_token,
        base_dir=base_dir,
        home_dir=home_dir,
    )
