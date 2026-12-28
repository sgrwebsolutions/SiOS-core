"""Offline Catch-Up Queue ('Weeks offline, then catch up') & Verifiable Weekly Privacy Receipt (ADR 0144).

Provides 100% local, privacy-first offline deferral and cryptographically verifiable
weekly privacy receipts:
- Persists strictly in SIOS_HOME/offline_catchup.json (0o600 permissions, atomic
  tempfile + os.replace, bounded to max 30 queued items and max 20 undo records).
- Hard secret-path blocking via sios.security.guard.is_secret_path() and secret-token
  scrubbing before anything is stored (refuses with queued=False, reason="secret_path_blocked").
- Preview-only Catch-Up Plan: groups queued items by priority with plain-English
  preview steps and never auto-executes network or install mutations behind the user's back.
- Verifiable Weekly Privacy Receipt: collects strictly real local facts from SIOS_HOME
  (never fabricated numbers) and computes a deterministic SHA-256 digest over canonical JSON.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import stat
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sios.paths import sios_home as default_sios_home
from sios.security.guard import is_secret_path

STATE_FILENAME = "offline_catchup.json"
RECEIPT_VERSION = 1
MAX_QUEUED_ITEMS = 30
MAX_UNDO_HISTORY = 20

ALLOWED_KINDS: tuple[str, ...] = (
    "app_install",
    "model_refresh",
    "improvement_check",
    "hive_sync",
    "custom",
)

KIND_LABELS: dict[str, str] = {
    "improvement_check": "Safe Update & Improvement Check",
    "app_install": "App Install Request",
    "model_refresh": "Local AI Model Refresh",
    "hive_sync": "Ants / Hive Optional Sync",
    "custom": "Custom Catch-Up Item",
}

KIND_PRIORITIES: dict[str, int] = {
    "improvement_check": 1,
    "app_install": 2,
    "model_refresh": 3,
    "hive_sync": 4,
    "custom": 5,
}

_PREVIEW_STEPS: dict[str, str] = {
    "improvement_check": "Preview signed local update notes first; nothing installs without your confirmation.",
    "app_install": "Inspect native Linux package options first; nothing downloads or installs until you approve.",
    "model_refresh": "Check local AI model availability and disk space first; no download starts automatically.",
    "hive_sync": "Review optional Ants P2P / Hive settings first; stays off unless you explicitly enable it.",
    "custom": "Review this saved note and decide whether to run a local action or dismiss it.",
}

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"ghp_[A-Za-z0-9]{10,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{10,}"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{12,}"),
    re.compile(r"Bearer\s+[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"(?i)\b(?:password|passwd|pwd)\s*[:=]\s*\S+"),
    re.compile(r"(?i)\b(?:api[_-]?key|access[_-]?token|auth[_-]?token|token|secret)\s*[:=]\s*\S+"),
    re.compile(r"xox[baprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"),
)

_SECRET_FILENAME_HINTS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)(?:^|[/\\])\.env(?:\.[A-Za-z0-9_-]+)?$"),
    re.compile(r"(?i)(?:^|[/\\])passwords?\.(?:txt|csv|json|md|ya?ml|ini|cfg)$"),
    re.compile(r"(?i)(?:^|[/\\])secrets?\.(?:txt|csv|json|md|ya?ml|ini|cfg)$"),
    re.compile(r"(?i)(?:^|[/\\])credentials?\.(?:txt|csv|json|md|ya?ml|ini|cfg)$"),
    re.compile(r"(?i)\.(?:kdbx|pem|p12|pfx|key|jks|keystore)$"),
    re.compile(r"(?i)(?:^|[/\\])\.(?:ssh|gnupg|aws|kube)(?:[/\\]|$)"),
)

_PATH_TOKEN_RE = re.compile(r'(?:~[/\\][^\s"<>]+|/[A-Za-z0-9._~+/-]+|[A-Za-z0-9._-]+[/\\][A-Za-z0-9._~+/-]+)')

_RECEIPT_DIGEST_EXCLUDED: frozenset[str] = frozenset({"digest_sha256", "plain_text", "ok"})

_STATE_FILE_SUFFIXES: frozenset[str] = frozenset({".json", ".jsonl", ".key", ".seal", ".db", ".sqlite", ".sqlite3"})


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _now_iso() -> str:
    return _now_utc().isoformat()


def _parse_iso(value: str | None) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _resolve_home(sios_home: Path | str | None = None) -> Path:
    if sios_home is not None:
        return Path(sios_home).expanduser().resolve()
    return default_sios_home().resolve()


def _state_path(sios_home: Path | str | None = None) -> Path:
    return _resolve_home(sios_home) / STATE_FILENAME


def _scrub_text(value: Any, max_len: int = 200) -> str:
    text = str(value or "").strip()
    text = re.sub(r"[\r\n\t]+", " ", text)
    text = re.sub(r"\s{2,}", " ", text)
    for pat in _SECRET_PATTERNS:
        text = pat.sub("[REDACTED]", text)
    if len(text) > max_len:
        text = text[: max_len - 1].rstrip() + "…"
    return text


def _contains_secret_path(value: str) -> tuple[bool, str]:
    raw = str(value or "").strip()
    if not raw:
        return False, ""
    candidates: list[str] = [raw]
    for match in _PATH_TOKEN_RE.findall(raw):
        cleaned = match.strip('.,;:()[]{}"\x27')
        if cleaned and cleaned not in candidates:
            candidates.append(cleaned)
    for cand in candidates:
        for hint in _SECRET_FILENAME_HINTS:
            if hint.search(cand):
                return True, f"secret path pattern matched ({cand})"
        if "/" in cand or "\\" in cand or cand.startswith("~") or cand.startswith("."):
            blocked, why = is_secret_path(cand)
            if blocked:
                return True, why
    return False, ""


def _read_json_safe(path: Path) -> dict[str, Any]:
    if not path.is_file() or path.is_symlink():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return {}


def _load_state(sios_home: Path | str | None = None) -> dict[str, Any]:
    path = _state_path(sios_home)
    data = _read_json_safe(path)
    if not isinstance(data.get("queued_items"), list):
        data["queued_items"] = []
    if not isinstance(data.get("undo_history"), list):
        data["undo_history"] = []
    if "offline_since" not in data:
        data["offline_since"] = None
    if "last_online" not in data:
        data["last_online"] = None
    if not isinstance(data.get("blocked_secret_count"), int):
        data["blocked_secret_count"] = 0
    return data


def _save_state(state: dict[str, Any], sios_home: Path | str | None = None) -> Path:
    base = _resolve_home(sios_home)
    base.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(base, 0o700)
    except OSError:
        pass
    path = base / STATE_FILENAME
    state["updated_at"] = _now_iso()
    if isinstance(state.get("queued_items"), list) and len(state["queued_items"]) > MAX_QUEUED_ITEMS:
        state["queued_items"] = state["queued_items"][-MAX_QUEUED_ITEMS:]
    if isinstance(state.get("undo_history"), list) and len(state["undo_history"]) > MAX_UNDO_HISTORY:
        state["undo_history"] = state["undo_history"][-MAX_UNDO_HISTORY:]

    payload = (json.dumps(state, indent=2, ensure_ascii=True, sort_keys=True) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=".offline_catchup_", suffix=".tmp", dir=str(base))
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(str(tmp_path), str(path))
        os.chmod(path, 0o600)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return path


def _record_undo(state: dict[str, Any], action: str, summary: str, snapshot: dict[str, Any]) -> None:
    history = state.setdefault("undo_history", [])
    if not isinstance(history, list):
        history = []
        state["undo_history"] = history
    history.append(
        {
            "id": f"ocu_{secrets.token_hex(6)}",
            "action": action,
            "summary": _scrub_text(summary, max_len=160),
            "timestamp": _now_iso(),
            "reversible": True,
            "undone": False,
            "snapshot": snapshot,
        }
    )
    if len(history) > MAX_UNDO_HISTORY:
        state["undo_history"] = history[-MAX_UNDO_HISTORY:]


def _compute_days_offline(offline_since: str | None) -> float:
    dt = _parse_iso(offline_since)
    if dt is None:
        return 0.0
    delta_sec = max(0.0, (_now_utc() - dt).total_seconds())
    return round(delta_sec / 86400.0, 2)


def _normalize_kind(kind: str | None) -> str:
    cleaned = str(kind or "custom").strip().lower().replace("-", "_").replace(" ", "_")
    if cleaned in ALLOWED_KINDS:
        return cleaned
    return "custom"


def queue_offline_item(
    kind: str,
    title: str,
    action_hint: str = "",
    target: str = "",
    *,
    sios_home: Path | str | None = None,
) -> dict[str, Any]:
    """Queue a deferred offline request with secret-path blocking, deduplication, and 30-item cap."""
    raw_title = str(title or "").strip()
    raw_hint = str(action_hint or "").strip()
    raw_target = str(target or "").strip()

    if not raw_title:
        return {
            "ok": False,
            "queued": False,
            "reason": "empty_title",
            "message": "Please provide a short title for the offline catch-up item.",
        }

    for field_val in (raw_target, raw_title, raw_hint):
        blocked, why = _contains_secret_path(field_val)
        if blocked:
            state = _load_state(sios_home)
            state["blocked_secret_count"] = int(state.get("blocked_secret_count") or 0) + 1
            _save_state(state, sios_home)
            return {
                "ok": False,
                "queued": False,
                "blocked": True,
                "reason": "secret_path_blocked",
                "detail": why,
                "message": "Refused to queue this item because it references a protected secret or credential path.",
            }

    norm_kind = _normalize_kind(kind)
    clean_title = _scrub_text(raw_title, max_len=180)
    clean_hint = _scrub_text(raw_hint, max_len=200)
    clean_target = _scrub_text(raw_target, max_len=200)

    state = _load_state(sios_home)
    items: list[dict[str, Any]] = [
        it for it in state.get("queued_items", []) if isinstance(it, dict)
    ]

    dedupe_key = (norm_kind, clean_title.lower(), clean_target.lower())
    for existing in items:
        ex_key = (
            str(existing.get("kind") or "custom"),
            str(existing.get("title") or "").strip().lower(),
            str(existing.get("target") or "").strip().lower(),
        )
        if ex_key == dedupe_key:
            return {
                "ok": True,
                "queued": False,
                "deduplicated": True,
                "item": existing,
                "queue_count": len(items),
                "message": f"Already in your offline catch-up queue: {clean_title}.",
            }

    item = {
        "id": f"oc_{secrets.token_hex(6)}",
        "kind": norm_kind,
        "kind_label": KIND_LABELS.get(norm_kind, "Custom Catch-Up Item"),
        "priority": KIND_PRIORITIES.get(norm_kind, 5),
        "title": clean_title,
        "action_hint": clean_hint,
        "target": clean_target,
        "queued_at": _now_iso(),
    }
    items.append(item)
    capped = False
    if len(items) > MAX_QUEUED_ITEMS:
        items = items[-MAX_QUEUED_ITEMS:]
        capped = True
    state["queued_items"] = items
    _record_undo(
        state,
        "queue_item",
        f"Queued offline item: {clean_title}",
        {"item_id": item["id"]},
    )
    _save_state(state, sios_home)

    return {
        "ok": True,
        "queued": True,
        "deduplicated": False,
        "capped": capped,
        "item": item,
        "queue_count": len(items),
        "message": f"Saved '{clean_title}' to your offline catch-up queue. Nothing will run until you review the plan.",
    }


def mark_offline_since(
    iso_ts: str | None = None,
    *,
    sios_home: Path | str | None = None,
) -> dict[str, Any]:
    """Record when the PC went offline so SiOS can report an honest offline span."""
    if iso_ts is not None:
        parsed = _parse_iso(iso_ts)
        if parsed is None:
            return {
                "ok": False,
                "error": "invalid_timestamp",
                "message": "Timestamp must be a valid ISO-8601 date/time string.",
            }
        stamp = parsed.isoformat()
    else:
        stamp = _now_iso()

    state = _load_state(sios_home)
    state["offline_since"] = stamp
    _save_state(state, sios_home)
    days_off = _compute_days_offline(stamp)
    return {
        "ok": True,
        "offline_since": stamp,
        "last_online": state.get("last_online"),
        "days_offline": days_off,
        "message": f"Marked offline since {stamp} ({days_off} day(s) offline).",
    }


def mark_online_now(*, sios_home: Path | str | None = None) -> dict[str, Any]:
    """Mark the PC back online, recording last_online and clearing offline_since."""
    state = _load_state(sios_home)
    prev_days = _compute_days_offline(state.get("offline_since"))
    now_stamp = _now_iso()
    state["last_online"] = now_stamp
    state["offline_since"] = None
    _save_state(state, sios_home)
    return {
        "ok": True,
        "offline_since": None,
        "last_online": now_stamp,
        "days_offline": 0.0,
        "previous_days_offline": prev_days,
        "message": f"Welcome back online. Previous offline span: {prev_days} day(s).",
    }


def _preview_step_for(item: dict[str, Any]) -> str:
    kind = str(item.get("kind") or "custom")
    base_step = _PREVIEW_STEPS.get(kind, _PREVIEW_STEPS["custom"])
    hint = str(item.get("action_hint") or "").strip()
    target = str(item.get("target") or "").strip()
    parts = [base_step]
    if target:
        parts.append(f"Target: {target}.")
    if hint:
        parts.append(f"Note: {hint}.")
    return " ".join(parts)


def get_catchup_plan(*, sios_home: Path | str | None = None) -> dict[str, Any]:
    """Return a calm, preview-only Catch-Up Plan grouped by priority (never auto-executes)."""
    state = _load_state(sios_home)
    raw_items = [it for it in state.get("queued_items", []) if isinstance(it, dict)]
    days_off = _compute_days_offline(state.get("offline_since"))

    enriched: list[dict[str, Any]] = []
    for it in raw_items:
        kind = _normalize_kind(str(it.get("kind") or "custom"))
        entry = {
            "id": str(it.get("id") or ""),
            "kind": kind,
            "kind_label": KIND_LABELS.get(kind, "Custom Catch-Up Item"),
            "priority": KIND_PRIORITIES.get(kind, 5),
            "title": str(it.get("title") or ""),
            "action_hint": str(it.get("action_hint") or ""),
            "target": str(it.get("target") or ""),
            "queued_at": str(it.get("queued_at") or ""),
            "preview_step": _preview_step_for(it),
        }
        enriched.append(entry)

    enriched.sort(key=lambda x: (int(x["priority"]), str(x["queued_at"])))

    groups_map: dict[str, list[dict[str, Any]]] = {}
    for entry in enriched:
        groups_map.setdefault(entry["kind"], []).append(entry)

    groups: list[dict[str, Any]] = []
    for kind in sorted(groups_map.keys(), key=lambda k: KIND_PRIORITIES.get(k, 5)):
        g_items = groups_map[kind]
        groups.append(
            {
                "kind": kind,
                "kind_label": KIND_LABELS.get(kind, "Custom Catch-Up Item"),
                "priority": KIND_PRIORITIES.get(kind, 5),
                "count": len(g_items),
                "items": g_items,
            }
        )

    count = len(enriched)
    if count == 0:
        if days_off > 0:
            summary = (
                f"You have been offline for {days_off} day(s) with 0 queued catch-up items. "
                "Preview-only mode: nothing runs in the background without your approval."
            )
        else:
            summary = (
                "Your offline catch-up queue is clear (0 items). "
                "Queue requests while offline and review them calmly when you reconnect."
            )
    else:
        span_note = f" after {days_off} day(s) offline" if days_off > 0 else ""
        summary = (
            f"Catch-Up Plan ready{span_note}: {count} item(s) across {len(groups)} priority group(s). "
            "Preview only — review each step below; SiOS never auto-installs or auto-syncs without your confirmation."
        )

    return {
        "ok": True,
        "preview_only": True,
        "offline_since": state.get("offline_since"),
        "last_online": state.get("last_online"),
        "days_offline": days_off,
        "queue_count": count,
        "max_items": MAX_QUEUED_ITEMS,
        "groups": groups,
        "items": enriched,
        "summary": summary,
    }


def dismiss_catchup_item(
    item_id: str,
    *,
    sios_home: Path | str | None = None,
) -> dict[str, Any]:
    """Remove a single item from the offline catch-up queue (reversible via Rewind Hub)."""
    target_id = str(item_id or "").strip()
    if not target_id:
        return {"ok": False, "error": "missing_item_id", "message": "Please specify an item_id to dismiss."}

    state = _load_state(sios_home)
    items = [it for it in state.get("queued_items", []) if isinstance(it, dict)]
    removed: dict[str, Any] | None = None
    kept: list[dict[str, Any]] = []
    for it in items:
        if str(it.get("id") or "") == target_id and removed is None:
            removed = it
        else:
            kept.append(it)

    if removed is None:
        return {
            "ok": False,
            "error": "item_not_found",
            "message": f"No queued catch-up item found with id '{target_id}'.",
        }

    state["queued_items"] = kept
    _record_undo(
        state,
        "dismiss_item",
        f"Dismissed offline item: {removed.get('title', '')}",
        {"item": removed},
    )
    _save_state(state, sios_home)
    return {
        "ok": True,
        "dismissed_id": target_id,
        "queue_count": len(kept),
        "message": f"Dismissed '{removed.get('title', target_id)}' from your catch-up queue.",
    }


def clear_catchup_queue(*, sios_home: Path | str | None = None) -> dict[str, Any]:
    """Clear all items from the offline catch-up queue (reversible via Rewind Hub)."""
    state = _load_state(sios_home)
    items = [it for it in state.get("queued_items", []) if isinstance(it, dict)]
    cleared = len(items)
    if cleared > 0:
        _record_undo(
            state,
            "clear_queue",
            f"Cleared {cleared} offline catch-up item(s)",
            {"items": items},
        )
    state["queued_items"] = []
    _save_state(state, sios_home)
    return {
        "ok": True,
        "cleared_count": cleared,
        "queue_count": 0,
        "message": f"Cleared {cleared} item(s) from your offline catch-up queue.",
    }


def undo_offline_catchup_action(
    entry_id: str,
    *,
    sios_home: Path | str | None = None,
) -> dict[str, Any]:
    """Rewind Hub undo handler for offline_catchup subsystem."""
    target_id = str(entry_id or "").strip()
    state = _load_state(sios_home)
    history = [h for h in state.get("undo_history", []) if isinstance(h, dict)]
    target_entry: dict[str, Any] | None = None
    for entry in history:
        if str(entry.get("id") or "") == target_id:
            target_entry = entry
            break

    if target_entry is None:
        return {"ok": False, "error": "undo_entry_not_found", "message": "Offline catch-up undo entry not found."}
    if target_entry.get("undone"):
        return {"ok": False, "error": "already_undone", "message": "That offline catch-up action was already undone."}

    action = str(target_entry.get("action") or "")
    snap = target_entry.get("snapshot") if isinstance(target_entry.get("snapshot"), dict) else {}
    items = [it for it in state.get("queued_items", []) if isinstance(it, dict)]

    if action == "dismiss_item":
        restored = snap.get("item")
        if isinstance(restored, dict):
            existing_ids = {str(it.get("id") or "") for it in items}
            if str(restored.get("id") or "") not in existing_ids:
                items.append(restored)
            state["queued_items"] = items[-MAX_QUEUED_ITEMS:]
    elif action == "clear_queue":
        prev_items = snap.get("items")
        if isinstance(prev_items, list):
            existing_ids = {str(it.get("id") or "") for it in items}
            for it in prev_items:
                if isinstance(it, dict) and str(it.get("id") or "") not in existing_ids:
                    items.append(it)
            state["queued_items"] = items[-MAX_QUEUED_ITEMS:]
    elif action == "queue_item":
        rm_id = str(snap.get("item_id") or "")
        state["queued_items"] = [it for it in items if str(it.get("id") or "") != rm_id]
    else:
        return {"ok": False, "error": "unsupported_undo_action", "message": f"Unsupported undo action: {action}"}

    target_entry["undone"] = True
    state["undo_history"] = history
    _save_state(state, sios_home)
    return {
        "ok": True,
        "undone_id": target_id,
        "action": action,
        "queue_count": len(state["queued_items"]),
        "message": f"Undid offline catch-up action: {target_entry.get('summary', action)}.",
    }


def _inspect_ants_p2p(base: Path) -> dict[str, Any]:
    from sios.core.privacy_receipt import _inspect_ants_status

    cfg = _read_json_safe(base / "config.json")
    mode = str(cfg.get("mode") or "local").strip().lower()
    local_only_mode = mode == "local"
    ants = _inspect_ants_status(base)
    return {
        "enabled": bool(ants["enabled"]),
        "status": str(ants["status"]),
        "local_only_mode": local_only_mode,
        "level": str(ants["level"]),
        "borrow_power_enabled": bool(ants.get("borrow_power_enabled", False)),
        "lend_power_enabled": bool(ants.get("lend_power_enabled", False)),
        "borrow_power_status": str(ants.get("borrow_power_status") or "disabled"),
        "outbound_packets": int(ants.get("outbound_packets", 0) or 0),
        "outbound_bytes": int(ants.get("outbound_bytes", 0) or 0),
        "ledger_clean": bool(ants.get("ledger_clean", True)),
    }


def _inspect_local_inventory(base: Path) -> dict[str, int]:
    cont_data = _read_json_safe(base / "continuity_state.json")
    cont_items = cont_data.get("recent_items")
    cont_traits = cont_data.get("learned_traits")

    snap_data = _read_json_safe(base / "file_snapshots" / "index.json")
    snap_entries = snap_data.get("snapshots") if isinstance(snap_data.get("snapshots"), list) else snap_data.get("items")
    snap_count = len(snap_entries) if isinstance(snap_entries, list) else 0

    catchup_data = _read_json_safe(base / STATE_FILENAME)
    queued = catchup_data.get("queued_items")
    queued_count = len(queued) if isinstance(queued, list) else 0

    from sios.core.personal_backup import ALLOWLISTED_PERSONAL_STORES
    from sios.core.rewind_hub import SOURCE_LABELS

    return {
        "continuity_items": len(cont_items) if isinstance(cont_items, list) else 0,
        "continuity_traits": len(cont_traits) if isinstance(cont_traits, list) else 0,
        "file_snapshots": snap_count,
        "rewind_hub_sources": len(SOURCE_LABELS),
        "personal_backup_stores": len(ALLOWLISTED_PERSONAL_STORES),
        "offline_catchup_queued": queued_count,
    }


def _count_guard_checks(base: Path) -> int:
    total = 0
    catchup_data = _read_json_safe(base / STATE_FILENAME)
    if isinstance(catchup_data.get("blocked_secret_count"), int):
        total += max(0, int(catchup_data["blocked_secret_count"]))

    for log_name in ("guard_audit.jsonl", "security_audit.jsonl", "audit.jsonl"):
        log_path = base / log_name
        if not log_path.is_file() or log_path.is_symlink():
            continue
        try:
            with log_path.open("r", encoding="utf-8", errors="ignore") as fh:
                for line in fh:
                    if line.strip():
                        total += 1
        except OSError:
            continue
    return total


def _all_local_state_chmod_600(base: Path) -> bool:
    if not base.is_dir():
        return True
    try:
        entries = list(base.iterdir())
    except OSError:
        return True
    for child in entries:
        if child.is_symlink() or not child.is_file():
            continue
        if child.suffix.lower() not in _STATE_FILE_SUFFIXES:
            continue
        try:
            mode = stat.S_IMODE(child.stat().st_mode)
            if (mode & 0o077) != 0:
                return False
        except OSError:
            continue
    return True


def _canonical_receipt_digest(receipt_dict: dict[str, Any]) -> str:
    payload = {
        k: v
        for k, v in receipt_dict.items()
        if k not in _RECEIPT_DIGEST_EXCLUDED
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _format_plain_text_receipt(receipt: dict[str, Any]) -> str:
    ants = receipt["ants_p2p"]
    inv = receipt["local_inventory"]
    guar = receipt["guarantees"]
    lines = [
        f"SiOS Verifiable Weekly Privacy Receipt (v{receipt['receipt_version']})",
        f"Period: last {receipt['period_days']} day(s)",
        f"Generated (UTC): {receipt['generated_at']}",
        "",
        f"Ants P2P: {ants['status']} (local_only_mode={ants['local_only_mode']}, level={ants['level']})",
        "Local Inventory (real on-disk counts):",
        f"  - Continuity items: {inv['continuity_items']} (learned traits: {inv['continuity_traits']})",
        f"  - File snapshots: {inv['file_snapshots']}",
        f"  - Rewind Hub sources: {inv['rewind_hub_sources']}",
        f"  - Personal Backup stores: {inv['personal_backup_stores']}",
        f"  - Offline catch-up queued: {inv['offline_catchup_queued']}",
        f"Guard checks / secret-path blocks recorded: {receipt['guard_checks']}",
        "",
        "Verifiable Guarantees:",
        f"  - Zero cloud telemetry: {'YES' if guar['zero_cloud_telemetry'] else 'NO'}",
        f"  - Local state chmod 0600: {'YES' if guar['local_state_chmod_600'] else 'WARN'}",
        f"  - Secret paths never indexed: {'YES' if guar['secret_paths_never_indexed'] else 'NO'}",
        f"  - Manual approval required for network catch-up: {'YES' if guar['manual_approval_required_for_network_catchup'] else 'NO'}",
        "",
        f"SHA-256 Digest: {receipt['digest_sha256']}",
    ]
    return "\n".join(lines)


def _check_zero_cloud_telemetry(base: Path, ants: dict[str, Any]) -> bool:
    """Verify no cloud telemetry or remote telemetry endpoint is configured locally."""
    cfg = _read_json_safe(base / "config.json")
    if cfg.get("telemetry_enabled") is True or cfg.get("cloud_telemetry") is True:
        return False
    if str(cfg.get("telemetry_url") or "").strip():
        return False
    backend = str(cfg.get("llm_backend") or "").strip().lower()
    base_url = str(cfg.get("llm_base_url") or "").strip().lower()
    if backend == "openai" and base_url and not base_url.startswith(("http://127.0.0.1", "http://localhost")):
        return False
    if ants.get("enabled") and not ants.get("local_only_mode"):
        return False
    return True


def _check_secret_paths_never_indexed(base: Path) -> bool:
    """Scan local continuity/catch-up/goal/model JSON stores to verify zero secret paths are indexed."""
    stores_and_keys = (
        ("continuity_state.json", "items", ("target", "title")),
        (STATE_FILENAME, "queued_items", ("target", "title", "action_hint")),
        ("app_goal_concierge.json", "goals", ("request_text", "package_hint")),
    )
    for fname, list_key, fields in stores_and_keys:
        data = _read_json_safe(base / fname)
        rows = data.get(list_key)
        if not isinstance(rows, list):
            continue
        for row in rows:
            if not isinstance(row, dict):
                continue
            for fk in fields:
                val = str(row.get(fk) or "").strip()
                if not val:
                    continue
                blocked, _why = is_secret_path(val)
                if blocked:
                    return False
    return True


def _check_manual_approval_required(base: Path) -> bool:
    """Verify network catch-up is not configured for unattended auto-execution."""
    cfg = _read_json_safe(base / "config.json")
    if cfg.get("auto_run_catchup") is True:
        return False
    if cfg.get("confirm_risky") is False:
        return False
    st = _read_json_safe(base / STATE_FILENAME)
    if st.get("auto_run") is True:
        return False
    return True


def sync_connectivity_state(
    *,
    online_override: bool | None = None,
    sios_home: Path | str | None = None,
) -> dict[str, Any]:
    """Track real offline/online transitions from detect_connectivity without auto-running anything."""
    base = _resolve_home(sios_home)
    from sios.core.offline_catchup import detect_connectivity

    conn = detect_connectivity(online_override=online_override)
    state = _load_state(base)
    was_offline = bool(state.get("offline_since"))
    transition = "unchanged"
    if not conn.get("online") and not was_offline:
        mark_offline_since(sios_home=base)
        transition = "went_offline"
    elif conn.get("online") and was_offline:
        mark_online_now(sios_home=base)
        transition = "came_online"
    return {
        "ok": True,
        "online": bool(conn.get("online")),
        "connectivity": conn,
        "transition": transition,
    }


def execute_catchup_item(
    item_id: str,
    *,
    confirm: bool = False,
    online_override: bool | None = None,
    sios_home: Path | str | None = None,
    executors: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Execute one confirmed catch-up item through the existing runtime pipelines.

    Nothing runs automatically: confirm=True is strictly required and the machine must be online.
    """
    base = _resolve_home(sios_home)
    iid = str(item_id or "").strip()
    state = _load_state(base)
    target_item: dict[str, Any] | None = None
    for it in state.get("queued_items") or []:
        if str(it.get("id") or "") == iid:
            target_item = dict(it)
            break
    if target_item is None:
        return {"ok": False, "executed": False, "error": "item_not_found", "message": f"Catch-up item '{iid}' was not found."}

    if not confirm:
        return {
            "ok": False,
            "executed": False,
            "requires_confirm": True,
            "item_id": iid,
            "item": target_item,
            "message": f"Confirmation is required before running '{target_item.get('title', 'catch-up item')}'.",
        }

    conn_sync = sync_connectivity_state(online_override=online_override, sios_home=base)
    if not conn_sync["online"]:
        return {
            "ok": False,
            "executed": False,
            "offline": True,
            "item_id": iid,
            "message": "Still offline — keeping this item in your catch-up queue until you are back online.",
        }

    kind = str(target_item.get("kind") or "custom")
    title = str(target_item.get("title") or "")
    target = str(target_item.get("target") or "").strip()
    if target:
        blocked, why = _contains_secret_path(target)
        if not blocked:
            from sios.security.guard import is_secret_path

            blocked, why = is_secret_path(target)
        if blocked:
            return {
                "ok": False,
                "executed": False,
                "error": "secret_path_blocked",
                "message": f"Blocked catch-up item touching a secret path ({why}).",
            }
    ex = executors or {}
    outcome: dict[str, Any] = {}
    ok = False
    msg = ""

    try:
        if kind in ex and callable(ex[kind]):
            res = ex[kind](target_item)
            ok = bool(res.get("ok", True)) if isinstance(res, dict) else bool(res)
            msg = str(res.get("message") or res.get("reply") or f"Completed '{title}'.") if isinstance(res, dict) else f"Completed '{title}'."
            outcome = res if isinstance(res, dict) else {"result": res}
        elif kind == "app_install":
            from sios.core.app_goal_concierge import execute_app_goal, plan_app_goal

            if target and target.startswith("ag-"):
                res = execute_app_goal(target, confirm=True, acknowledge_heavy=True, online_override=True, sios_home=base)
            else:
                res = plan_app_goal(title, save=True, sios_home=base)
            ok = bool(res.get("ok"))
            msg = str(res.get("message") or res.get("handoff_prompt") or f"Handled app goal '{title}'.")
            outcome = res
        elif kind == "model_upgrade":
            from sios.core.model_lifecycle_transfer import plan_model_swap

            res = plan_model_swap(target or title, save=True, sios_home=base)
            ok = bool(res.get("ok"))
            msg = str(res.get("summary") or res.get("message") or f"Prepared model upgrade '{title}'.")
            outcome = res
        elif kind == "backup_sync":
            from sios.core.personal_backup import preview_backup

            res = preview_backup(sios_home=base)
            ok = bool(res.get("ok", True))
            msg = str(res.get("plain_summary") or res.get("message") or f"Prepared backup check for '{title}'.")
            outcome = res
        elif kind == "update_check":
            from sios.core.offline_catchup import run_catchup_briefing

            res = run_catchup_briefing(base_dir=base, online_override=True)
            ok = bool(res.get("ok", True))
            msg = str(res.get("headline") or res.get("summary") or f"Ran update briefing for '{title}'.")
            outcome = res
        else:
            from sios.core.chat_router import route_chat_message

            r_res = route_chat_message(title, base_dir=base)
            ok = True
            msg = str(getattr(r_res, "reply", "") or f"Processed '{title}'.")
            outcome = {"handled": bool(getattr(r_res, "handled", False)), "intent": str(getattr(r_res, "intent", "") or ""), "reply": msg}
    except Exception as exc:
        from sios.core.human_errors import record_friendly_error

        friendly = record_friendly_error(exc, context=title, source="offline_catchup", sios_home=base)
        return {
            "ok": False,
            "executed": False,
            "item_id": iid,
            "friendly_error": friendly,
            "message": str(friendly.get("human_message") or f"Could not run '{title}'."),
        }

    if ok:
        dismiss_catchup_item(iid, sios_home=base)

    return {
        "ok": ok,
        "executed": ok,
        "item_id": iid,
        "kind": kind,
        "title": title,
        "message": msg,
        "outcome": outcome,
    }


def build_weekly_privacy_receipt(
    days: int = 7,
    *,
    sios_home: Path | str | None = None,
) -> dict[str, Any]:
    """Build a SHA-256 verifiable Weekly Privacy Receipt strictly from real local data."""
    base = _resolve_home(sios_home)
    period_days = max(1, min(int(days), 365))
    ants = _inspect_ants_p2p(base)
    receipt: dict[str, Any] = {
        "receipt_version": RECEIPT_VERSION,
        "period_days": period_days,
        "generated_at": _now_iso(),
        "ants_p2p": ants,
        "local_inventory": _inspect_local_inventory(base),
        "guard_checks": _count_guard_checks(base),
        "guarantees": {
            "zero_cloud_telemetry": _check_zero_cloud_telemetry(base, ants),
            "local_state_chmod_600": _all_local_state_chmod_600(base),
            "secret_paths_never_indexed": _check_secret_paths_never_indexed(base),
            "manual_approval_required_for_network_catchup": _check_manual_approval_required(base),
        },
    }
    digest = _canonical_receipt_digest(receipt)
    receipt["digest_sha256"] = digest
    receipt["plain_text"] = _format_plain_text_receipt(receipt)
    receipt["ok"] = True
    return receipt


def verify_privacy_receipt(receipt_dict: dict[str, Any]) -> dict[str, Any]:
    """Recompute canonical SHA-256 over a Weekly Privacy Receipt and verify integrity."""
    if not isinstance(receipt_dict, dict):
        return {
            "ok": False,
            "valid": False,
            "expected_digest": "",
            "actual_digest": "",
            "message": "Invalid receipt payload: expected a JSON object.",
        }
    expected = str(receipt_dict.get("digest_sha256") or "").strip().lower()
    actual = _canonical_receipt_digest(receipt_dict)
    valid = bool(expected) and secrets.compare_digest(expected, actual)
    return {
        "ok": True,
        "valid": valid,
        "expected_digest": expected,
        "actual_digest": actual,
        "message": (
            "Verified: SHA-256 digest matches the canonical receipt payload."
            if valid
            else "Tamper detected or digest mismatch: canonical SHA-256 does not match."
        ),
    }


def _next_collision_safe_markdown_path(docs_dir: Path, date_str: str) -> Path:
    stem = f"SiOS-Privacy-Receipt-{date_str}"
    cand = docs_dir / f"{stem}.md"
    if not cand.exists() and not cand.is_symlink():
        return cand
    for idx in range(2, 1000):
        alt = docs_dir / f"{stem}-{idx}.md"
        if not alt.exists() and not alt.is_symlink():
            return alt
    return docs_dir / f"{stem}-{secrets.token_hex(4)}.md"


def format_weekly_privacy_receipt_markdown(
    weekly: dict[str, Any],
    verification: dict[str, Any],
    live_receipt: dict[str, Any],
) -> str:
    """Format a clean, human-readable Markdown Weekly Privacy Receipt."""
    ants = weekly.get("ants_p2p") if isinstance(weekly.get("ants_p2p"), dict) else {}
    inv = weekly.get("local_inventory") if isinstance(weekly.get("local_inventory"), dict) else {}
    guar = weekly.get("guarantees") if isinstance(weekly.get("guarantees"), dict) else {}
    pkts = int(ants.get("outbound_packets", 0) or 0)
    nbytes = int(ants.get("outbound_bytes", 0) or 0)
    ants_on = bool(ants.get("enabled"))
    borrow_on = bool(ants.get("borrow_power_enabled") or ants.get("lend_power_enabled"))
    verified = bool(verification.get("valid")) and bool(ants.get("ledger_clean", True))
    overall = str(live_receipt.get("overall_status") or "PASS")
    status_line = "Verified clean" if (verified and overall == "PASS") else "Needs review"
    local_only = "Yes — all personal data stays on this PC" if guar.get("zero_cloud_telemetry") else "Review recommended"
    lines = [
        f"# SiOS Weekly Privacy Receipt ({weekly.get('period_days', 7)} days)",
        "",
        f"- **Generated:** {weekly.get('generated_at', '')}",
        f"- **Verification status:** {status_line}",
        f"- **Outbound packets / bytes:** {pkts} packet(s), {nbytes} byte(s)",
        f"- **Cloud telemetry sent:** {int(live_receipt.get('telemetry_bytes_sent', 0) or 0)} bytes",
        f"- **Ants community sharing:** {'Enabled (' + str(ants.get('level', 'off')) + ')' if ants_on else 'Off'}",
        f"- **Borrow Power:** {'Enabled' if borrow_on else 'Off'}",
        f"- **Local-only data guarantee:** {local_only}",
        f"- **Offline catch-up items waiting:** {int(inv.get('offline_catchup_queued', 0) or 0)}",
        "",
        "## Guarantees",
        f"- Zero cloud telemetry: {'PASS' if guar.get('zero_cloud_telemetry') else 'WARN'}",
        f"- Private state file permissions (0600): {'PASS' if guar.get('local_state_chmod_600') else 'WARN'}",
        f"- Secret paths never indexed: {'PASS' if guar.get('secret_paths_never_indexed') else 'WARN'}",
        f"- Manual approval required for network catch-up: {'PASS' if guar.get('manual_approval_required_for_network_catchup') else 'WARN'}",
        "",
        "## Verification Fingerprint",
        f"- Weekly receipt SHA-256: `{weekly.get('digest_sha256', '')}`",
        f"- Live proof SHA-256: `{live_receipt.get('receipt_sha256', '')}`",
        "",
    ]
    return "\n".join(lines)


def export_weekly_privacy_receipt_markdown(
    *,
    days: int = 7,
    sios_home: Path | str | None = None,
    home_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Export a human-readable Markdown Weekly Privacy Receipt into ~/Documents."""
    from sios.core.privacy_receipt import (
        _is_within,
        _resolve_documents_dir,
        _resolve_home as _resolve_user_home,
        generate_privacy_receipt,
    )

    base = _resolve_home(sios_home)
    docs_dir, err = _resolve_documents_dir(home_dir)
    if docs_dir is None:
        return {"ok": False, "blocked": True, "error": "unsafe_documents_dir", "message": err}

    docs_dir.mkdir(parents=True, exist_ok=True)
    home_root = _resolve_user_home(home_dir)
    if docs_dir.is_symlink() or Path(os.path.realpath(str(docs_dir))) != home_root / "Documents":
        return {
            "ok": False,
            "blocked": True,
            "error": "unsafe_documents_dir",
            "message": "Documents folder failed symlink safety verification.",
        }

    weekly = build_weekly_privacy_receipt(days=days, sios_home=base)
    ver = verify_privacy_receipt(weekly)
    live = generate_privacy_receipt(base_dir=base, home_dir=home_dir)
    date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    dest = _next_collision_safe_markdown_path(docs_dir, date_str)
    if not _is_within(Path(os.path.realpath(str(dest.parent))), home_root / "Documents"):
        return {
            "ok": False,
            "blocked": True,
            "error": "unsafe_export_path",
            "message": "Export destination is outside your Documents folder.",
        }

    from sios.core.atomic import write_atomic_bytes

    md = format_weekly_privacy_receipt_markdown(weekly, ver, live)
    raw_bytes = md.encode("utf-8")
    write_atomic_bytes(dest, raw_bytes, keep_backup=False, mode=0o600)
    return {
        "ok": True,
        "exported_path": str(dest),
        "filename": dest.name,
        "bytes_written": len(raw_bytes),
        "verified": bool(ver.get("valid")),
        "weekly_receipt": weekly,
        "verification": ver,
        "privacy_receipt": live,
        "message": f"Saved your weekly privacy receipt to {dest}.",
    }
