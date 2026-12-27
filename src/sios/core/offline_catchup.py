"""'Weeks Offline, Then Catch Up' Queue & Welcome-Back Briefing (ADR 0108).

Lets users queue safe, reviewable follow-ups while offline (or in Local-Only mode)
and review everything in one calm, plain-English Welcome-Back Catch-Up Briefing.

Strict Allowlist Security:
  - ONLY 4 safe local/reviewable catch-up kinds:
      1. check_health      (read-only PC health check via live_explainer.py)
      2. preview_cleanup   (read-only storage cleanup preview via storage_cleaner.py)
      3. preview_organize  (read-only folder organize preview via folder_organizer.py)
      4. saved_reminder    (plain-English local reminder note)
  - NEVER silently downloads files, executes URLs/scripts, deletes files, or installs packages.
  - Connectivity detection uses read-only local interface inspection (/sys/class/net)
    with zero outbound network calls (and supports online_override for deterministic tests).
  - 100% local persistence in SIOS_HOME/offline_catchup.json (0o600, atomic writes).
"""

from __future__ import annotations

import json
import os
import re
import secrets
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sios.ui.home_scope import HOME_LOCK
from sios.paths import sios_home as sios_home_dir

CATCHUP_FILENAME = "offline_catchup.json"
MAX_CATCHUP_ITEMS = 100
MAX_TEXT_LEN = 260

ALLOWED_CATCHUP_KINDS: tuple[str, ...] = (
    "check_health",
    "preview_cleanup",
    "preview_organize",
    "saved_reminder",
)

KIND_LABELS: dict[str, str] = {
    "check_health": "System Health Check",
    "preview_cleanup": "Storage Cleanup Preview",
    "preview_organize": "Folder Tidy Preview",
    "saved_reminder": "Saved Reminder",
}

ALLOWED_FOLDERS: tuple[str, ...] = (
    "Downloads",
    "Desktop",
    "Documents",
    "Pictures",
    "Music",
    "Videos",
)

_SHELL_META_RE = re.compile(r"(?:[;|\x60]|&&|\|\||\$\(|\n|\r|\x00)")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")
_UNSAFE_CATCHUP_RE = re.compile(
    r"(?:\brm\s+-|\bsudo\b|\bchmod\b|\bchown\b|\bcurl\b|\bwget\b|"
    r"\bbash\b|\bsh\s+-c\b|\bpython\s+-c\b|\beval\b|\bexec\b|"
    r"\bapt(?:-get)?\s+install\b|\bpip\s+install\b|\bnpm\s+install\b|"
    r"\bbrew\s+install\b|\bdownload\s+and\s+(?:run|execute|install)\b|"
    r"\bsilently\s+install\b|\bauto[- ]?install\b|/etc/|~/.ssh|\.ssh/)",
    re.I,
)
_URL_EXEC_RE = re.compile(r"(?:https?|ftp)://", re.I)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _resolve_root(base_dir: Path | str | None = None) -> Path:
    return Path(base_dir) if base_dir is not None else sios_home_dir()


def _catchup_path(base_dir: Path | str | None = None) -> Path:
    return _resolve_root(base_dir) / CATCHUP_FILENAME


def _write_private_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".catchup-", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, sort_keys=True)
            fh.write("\n")
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _default_store() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "items": [],
        "last_briefing_at": None,
        "last_briefing_summary": "",
    }


def _load_store(base_dir: Path | str | None = None) -> dict[str, Any]:
    path = _catchup_path(base_dir)
    if not path.is_file():
        return _default_store()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return _default_store()
        items = raw.get("items")
        return {
            "schema_version": 1,
            "items": items if isinstance(items, list) else [],
            "last_briefing_at": raw.get("last_briefing_at"),
            "last_briefing_summary": str(raw.get("last_briefing_summary") or ""),
        }
    except (OSError, ValueError):
        return _default_store()


def detect_connectivity(
    *,
    sys_net_root: Path = Path("/sys/class/net"),
    online_override: bool | None = None,
) -> dict[str, Any]:
    """Read-only local interface connectivity check (zero outbound network calls)."""
    if online_override is not None:
        is_online = bool(online_override)
        return {
            "online": is_online,
            "active_interfaces": ["local-override"] if is_online else [],
            "label": "Online" if is_online else "Offline / Local-Only",
            "source": "override",
        }

    active: list[str] = []
    if sys_net_root.is_dir():
        try:
            for iface in sorted(sys_net_root.iterdir(), key=lambda p: p.name):
                name = iface.name
                if name == "lo" or name.startswith("."):
                    continue
                oper_path = iface / "operstate"
                state = ""
                try:
                    if oper_path.is_file():
                        state = oper_path.read_text(encoding="utf-8", errors="replace").strip().lower()
                except OSError:
                    pass
                if state == "up":
                    active.append(name)
                elif state == "unknown":
                    carrier_path = iface / "carrier"
                    try:
                        if carrier_path.is_file() and carrier_path.read_text(encoding="utf-8").strip() == "1":
                            active.append(name)
                    except OSError:
                        pass
        except OSError:
            pass

    is_online = bool(active)
    return {
        "online": is_online,
        "active_interfaces": active,
        "label": "Online" if is_online else "Offline / Local-Only",
        "source": "sys_class_net",
    }


def _extract_folder(low: str) -> str:
    for folder in ALLOWED_FOLDERS:
        if re.search(rf"\b{folder.lower()}\b", low):
            return folder
    return "Downloads"


def _infer_kind(low: str) -> str:
    if re.search(r"\b(?:organize|tidy(?:\s+up)?|sort)\b", low):
        return "preview_organize"
    if re.search(
        r"\b(?:cleanup|clean\s+up|storage\s+scan|scan\s+storage|free\s+space|disk\s+cleanup|storage\s+cleanup)\b",
        low,
    ):
        return "preview_cleanup"
    if re.search(
        r"\b(?:health\s+check|system\s+health|check\s+(?:my\s+)?(?:pc|computer|system)|pc\s+health|diagnostics)\b",
        low,
    ):
        return "check_health"
    return "saved_reminder"


def queue_catchup_item(
    text: str,
    kind: str | None = None,
    *,
    base_dir: Path | str | None = None,
    online_override: bool | None = None,
    sys_net_root: Path = Path("/sys/class/net"),
) -> dict[str, Any]:
    """Queue a safe, reviewable catch-up item locally (zero downloads, zero installs)."""
    raw = str(text or "").strip()
    if not raw:
        return {
            "ok": False,
            "blocked": False,
            "error": "empty_text",
            "message": (
                "Tell me what to queue for your catch-up briefing, for example: "
                "'remember to check my system health when back online' or "
                "'save a note to review project docs when online'."
            ),
        }
    if len(raw) > MAX_TEXT_LEN:
        return {
            "ok": False,
            "blocked": True,
            "error": "text_too_long",
            "message": "Please keep your catch-up item under 260 characters.",
        }
    if _SHELL_META_RE.search(raw) or _UNSAFE_CATCHUP_RE.search(raw) or _URL_EXEC_RE.search(raw):
        return {
            "ok": False,
            "blocked": True,
            "error": "unsafe_catchup_rejected",
            "message": (
                "Offline Catch-Up only queues safe local checks, read-only previews, or plain-English reminders — "
                "it never downloads URLs, runs shell commands, or silently installs software."
            ),
        }

    clean = _CTRL_RE.sub(" ", raw)
    clean = re.sub(r"\s+", " ", clean).strip()
    low = clean.lower()

    if kind is not None and str(kind).strip() != "":
        resolved_kind = str(kind).strip().lower()
        if resolved_kind not in ALLOWED_CATCHUP_KINDS:
            return {
                "ok": False,
                "blocked": True,
                "error": "disallowed_catchup_kind",
                "message": (
                    f"Kind '{resolved_kind}' is not allowed. Allowed kinds: "
                    + ", ".join(ALLOWED_CATCHUP_KINDS)
                    + "."
                ),
            }
    else:
        resolved_kind = _infer_kind(low)

    meta: dict[str, Any] = {}
    if resolved_kind == "preview_organize":
        meta["folder"] = _extract_folder(low)

    conn = detect_connectivity(sys_net_root=sys_net_root, online_override=online_override)

    with HOME_LOCK:
        store = _load_store(base_dir)
        items = list(store.get("items") or [])
        if len(items) >= MAX_CATCHUP_ITEMS:
            # Trim oldest completed item if full
            completed_idx = next((i for i, it in enumerate(items) if it.get("status") == "completed"), None)
            if completed_idx is not None:
                items.pop(completed_idx)
            else:
                return {
                    "ok": False,
                    "blocked": False,
                    "error": "queue_full",
                    "message": f"Your catch-up queue already has {MAX_CATCHUP_ITEMS} pending items. Run your briefing first.",
                }

        item = {
            "id": f"cat-{secrets.token_hex(6)}",
            "text": clean,
            "kind": resolved_kind,
            "kind_label": KIND_LABELS[resolved_kind],
            "meta": meta,
            "status": "pending",
            "queued_while_offline": not bool(conn["online"]),
            "created_at": _now_iso(),
            "completed_at": None,
            "result_summary": "",
        }
        items.append(item)
        store["items"] = items
        _write_private_json(_catchup_path(base_dir), store)

    return {
        "ok": True,
        "item": item,
        "connectivity": conn,
        "message": f"Queued for your Catch-Up Briefing ({item['kind_label']}): {item['text']}",
    }


def get_catchup_status(
    *,
    base_dir: Path | str | None = None,
    online_override: bool | None = None,
    sys_net_root: Path = Path("/sys/class/net"),
) -> dict[str, Any]:
    """Return current local connectivity state and queued/completed catch-up items."""
    conn = detect_connectivity(sys_net_root=sys_net_root, online_override=online_override)
    with HOME_LOCK:
        store = _load_store(base_dir)
        items = list(store.get("items") or [])
        last_at = store.get("last_briefing_at")
        last_summary = str(store.get("last_briefing_summary") or "")

    pending = [it for it in items if isinstance(it, dict) and it.get("status") == "pending"]
    completed = [it for it in items if isinstance(it, dict) and it.get("status") == "completed"]

    if pending:
        plain = (
            f"Status: {conn['label']}. You have {len(pending)} item(s) waiting for your Catch-Up Briefing"
            + (f" and {len(completed)} reviewed." if completed else ".")
        )
    else:
        plain = (
            f"Status: {conn['label']}. Your catch-up queue is clear"
            + (f" ({len(completed)} past item(s) in history)." if completed else ".")
        )

    return {
        "ok": True,
        "connectivity": conn,
        "pending_count": len(pending),
        "completed_count": len(completed),
        "pending_items": pending,
        "completed_items": completed,
        "allowed_kinds": list(ALLOWED_CATCHUP_KINDS),
        "last_briefing_at": last_at,
        "last_briefing_summary": last_summary,
        "plain_status": plain,
    }


def _evaluate_catchup_item(
    item: dict[str, Any],
    *,
    base_dir: Path | str | None = None,
    home_dir: Path | str | None = None,
) -> str:
    """Safely evaluate one allowlisted catch-up item (read-only previews or reminder)."""
    kind = str(item.get("kind") or "saved_reminder")
    if kind == "check_health":
        from sios.core.live_explainer import explain_pc_now

        res = explain_pc_now(base_dir=base_dir, home_dir=home_dir)
        return str(res.get("summary") or "System health looks steady.")

    if kind == "preview_cleanup":
        from sios.core.storage_cleaner import scan_storage

        res = scan_storage(base_dir=base_dir, home_dir=home_dir)
        cands = res.get("candidates") or []
        return f"Safe storage preview: {len(cands)} candidate(s) ready to review (nothing deleted)."

    if kind == "preview_organize":
        from sios.core.folder_organizer import plan_organization

        folder = str((item.get("meta") or {}).get("folder") or "Downloads")
        res = plan_organization(folder, base_dir=base_dir, home_dir=home_dir)
        return str(res.get("summary") or res.get("message") or f"Previewed organizing {folder}.")

    return f"Reminder to review: {item.get('text', '')}"


def run_catchup_briefing(
    *,
    base_dir: Path | str | None = None,
    home_dir: Path | str | None = None,
    online_override: bool | None = None,
    sys_net_root: Path = Path("/sys/class/net"),
) -> dict[str, Any]:
    """Run a calm, plain-English Welcome Back — Catch-Up Briefing for all pending items."""
    conn = detect_connectivity(sys_net_root=sys_net_root, online_override=online_override)

    with HOME_LOCK:
        store = _load_store(base_dir)
        items = list(store.get("items") or [])

    pending_indices = [
        idx for idx, it in enumerate(items)
        if isinstance(it, dict) and it.get("status") == "pending"
    ]

    results: list[dict[str, Any]] = []
    now_iso = _now_iso()

    for idx in pending_indices:
        item = dict(items[idx])
        summary_line = _evaluate_catchup_item(item, base_dir=base_dir, home_dir=home_dir)
        item["status"] = "completed"
        item["completed_at"] = now_iso
        item["result_summary"] = summary_line
        items[idx] = item
        results.append({
            "id": item.get("id"),
            "kind": item.get("kind"),
            "kind_label": item.get("kind_label"),
            "text": item.get("text"),
            "result_summary": summary_line,
        })

    if results:
        headline = (
            f"Welcome Back — Catch-Up Briefing ({conn['label']}): "
            f"reviewed {len(results)} queued item(s). Nothing was downloaded, installed, or deleted automatically."
        )
    else:
        headline = (
            f"Welcome Back — Catch-Up Briefing ({conn['label']}): "
            "you're all caught up — no pending items in your queue."
        )

    with HOME_LOCK:
        store = _load_store(base_dir)
        # Re-apply completed updates by id to avoid clobbering concurrent additions
        updated_by_id = {str(it.get("id")): it for it in items if isinstance(it, dict) and it.get("id")}
        merged_items: list[dict[str, Any]] = []
        for existing in store.get("items") or []:
            if isinstance(existing, dict) and str(existing.get("id")) in updated_by_id:
                merged_items.append(updated_by_id[str(existing.get("id"))])
            elif isinstance(existing, dict):
                merged_items.append(existing)
        store["items"] = merged_items
        store["last_briefing_at"] = now_iso
        store["last_briefing_summary"] = headline
        _write_private_json(_catchup_path(base_dir), store)

    return {
        "ok": True,
        "title": "Welcome Back — Catch-Up Briefing",
        "headline": headline,
        "summary": headline,
        "connectivity": conn,
        "reviewed_count": len(results),
        "results": results,
        "ran_at": now_iso,
    }


def clear_completed_catchup(*, base_dir: Path | str | None = None) -> dict[str, Any]:
    """Remove completed catch-up history items while preserving all pending items."""
    with HOME_LOCK:
        store = _load_store(base_dir)
        items = list(store.get("items") or [])
        kept = [it for it in items if isinstance(it, dict) and it.get("status") != "completed"]
        removed_count = len(items) - len(kept)
        store["items"] = kept
        _write_private_json(_catchup_path(base_dir), store)

    return {
        "ok": True,
        "cleared_count": removed_count,
        "remaining_pending": len(kept),
        "message": (
            f"Cleared {removed_count} completed catch-up item(s)."
            if removed_count
            else "No completed catch-up items to clear."
        ),
    }
