"""Pick Up Where I Left Off session continuity API for Breath Evolved (ADR 0090).

Endpoints:
- GET  /api/resume/live     real saved session snapshots (zero fake entries)
- POST /api/resume/capture  records a real local session snapshot (secret paths excluded)
- POST /api/resume/restore  PermissionBroker + WebConfirmationStore gated restore

Invariants:
- Blind confirmed=true calls without a valid single-use action-bound approval_token
  are rejected with HTTP 403.
- Secret-folder paths (.ssh, .gnupg, .aws, .kube, key stores, credential files) and
  private/incognito windows are never returned or newly captured.
- The web restore never launches desktop processes from the HTTP server; it marks
  the chosen session as the active resumed session and returns the exact item list.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from sios.resume.adapters import (
    collect_libreoffice_docs,
    collect_terminal_cwds,
    collect_wine_sessions,
    collect_x11_windows,
)
from sios.resume.models import (
    BrowserTab,
    DocumentEntry,
    SessionSnapshot,
    TerminalEntry,
    WindowEntry,
    is_private_or_excluded,
)
from sios.resume.store import SessionStore, build_human_summary, cluster_topic
from sios.security.web_confirm import make_scoped_approval_broker
from sios.ui.files_api import is_forbidden_secret_path

RESUME_RESTORE_ACTION = "resume_restore"
_SESSION_ID_RE = re.compile(r"^ses-[A-Za-z0-9]{1,32}$")
_MAX_LISTED = 20


def resume_store(base_dir: Path) -> SessionStore:
    """Session store shared with Workspaces (base_dir/resume)."""
    return SessionStore(Path(base_dir) / "resume")


def _secret(path: str, base_dir: Path) -> bool:
    text = (path or "").strip()
    if not text:
        return False
    if text.startswith("file://"):
        text = unquote(urlparse(text).path)
    if not text.startswith(("/", "~")):
        return False
    blocked, _reason = is_forbidden_secret_path(text, base_dir=base_dir)
    return bool(blocked)


def _workspace_context(base_dir: Path) -> tuple[str, str, dict[str, dict[str, Any]]]:
    """Return (active workspace, active mode, workspaces keyed by resume snapshot id)."""
    from sios.workspace.modes import ModeController, WorkspaceStore

    raw = WorkspaceStore(base_dir=base_dir)._load()
    active_ws = str(raw.get("active") or "")
    linked: dict[str, dict[str, Any]] = {}
    for entry in (raw.get("workspaces") or {}).values():
        if isinstance(entry, dict) and entry.get("resume_snapshot_id"):
            linked[str(entry["resume_snapshot_id"])] = entry
    mode = str(ModeController(base_dir=base_dir).current_state().get("active_mode") or "normal")
    return active_ws, mode, linked


def _serialize(snap: SessionSnapshot, base_dir: Path, linked: dict[str, dict[str, Any]], mode: str) -> dict[str, Any]:
    excluded = 0
    documents = []
    for d in snap.documents:
        if _secret(d.path, base_dir):
            excluded += 1
            continue
        documents.append({"name": Path(d.path).name, "path": d.path, "app": d.app, "page": d.page})
    terminals = []
    for t in snap.terminals:
        if _secret(t.cwd, base_dir):
            excluded += 1
            continue
        terminals.append({"cwd": t.cwd, "title": t.title})
    tabs = []
    for t in snap.browser_tabs:
        if is_private_or_excluded(t.title, t.browser) or _secret(t.url, base_dir):
            excluded += 1
            continue
        tabs.append({"title": t.title, "url": t.url, "browser": t.browser})
    windows = []
    for w in snap.windows:
        if is_private_or_excluded(w.title, w.app_id):
            excluded += 1
            continue
        windows.append({"app_id": w.app_id, "title": w.title, "workspace": w.workspace})
    wine = []
    for w in snap.wine_sessions:
        if _secret(w.prefix, base_dir):
            excluded += 1
            continue
        wine.append({"title": w.title, "prefix": w.prefix})
    goals = [
        {"prompt": g.prompt, "status": g.status, "step_hint": g.step_hint}
        for g in snap.goals_in_progress
    ]
    ws_entry = linked.get(snap.session_id) or {}
    summary = snap.summary_prompt or build_human_summary(snap)
    topic = snap.topic
    if excluded:
        # Rebuild text from the filtered view so excluded secret/private names never leak.
        safe = SessionSnapshot(
            session_id=snap.session_id,
            timestamp=snap.timestamp,
            crash_recovery=snap.crash_recovery,
            documents=[DocumentEntry(path=d["path"], app=d["app"], page=d["page"]) for d in documents],
            browser_tabs=[BrowserTab(url=t["url"], title=t["title"], browser=t["browser"]) for t in tabs],
            terminals=[TerminalEntry(cwd=t["cwd"], title=t["title"]) for t in terminals],
            windows=[WindowEntry(app_id=w["app_id"], title=w["title"]) for w in windows],
        )
        summary = build_human_summary(safe)
        topic = cluster_topic(safe)
    return {
        "snapshot_id": snap.session_id,
        "timestamp": snap.timestamp,
        "topic": topic,
        "summary": summary,
        "sios_screen": snap.sios_screen,
        "workspace": str(ws_entry.get("name") or ""),
        "mode": mode,
        "notes": str(ws_entry.get("notes") or ""),
        "clean_shutdown": bool(snap.clean_shutdown),
        "crash_recovery": bool(snap.crash_recovery),
        "rewind_snapshot_id": snap.rewind_snapshot_id,
        "windows": windows,
        "documents": documents,
        "browser_tabs": tabs,
        "terminals": terminals,
        "wine_sessions": wine,
        "goals_in_progress": goals,
        "counts": {
            "windows": len(windows),
            "documents": len(documents),
            "browser_tabs": len(tabs),
            "terminals": len(terminals),
            "wine_sessions": len(wine),
            "goals_in_progress": len(goals),
        },
        "secret_or_private_items_excluded": excluded,
    }


def _last_restored(base_dir: Path) -> dict[str, Any] | None:
    p = Path(base_dir) / "resume" / "last_restored.json"
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def get_resume_live(base_dir: Path) -> tuple[int, dict[str, Any]]:
    """GET /api/resume/live — real saved session snapshots, newest first."""
    base = Path(base_dir)
    store = resume_store(base)
    sessions = list(reversed(store.load_all()))
    unclean = store.detect_unclean_shutdown()
    active_ws, mode, linked = _workspace_context(base)
    items = [_serialize(s, base, linked, mode) for s in sessions[:_MAX_LISTED]]
    if items and unclean and not sessions[0].clean_shutdown:
        items[0]["crash_recovery"] = True
    latest = items[0] if items else None
    st = store.settings()
    return 200, {
        "ok": True,
        "count": len(sessions),
        "latest": latest,
        "sessions": items,
        "active_workspace": active_ws,
        "active_mode": mode,
        "recording_enabled": bool(st.enabled),
        "recording_paused": bool(st.paused),
        "unclean_shutdown": bool(unclean),
        "last_restored": _last_restored(base),
        "message": (
            f"{len(sessions)} saved session(s). Latest: {latest['summary']}"
            if latest
            else "No saved sessions yet."
        ),
    }


def _libreoffice_user_dir() -> Path | None:
    cand = Path.home() / ".config" / "libreoffice" / "4" / "user"
    return cand if cand.is_dir() else None


def capture_resume_snapshot(base_dir: Path) -> tuple[int, dict[str, Any]]:
    """POST /api/resume/capture — record the real current local session."""
    base = Path(base_dir)
    store = resume_store(base)
    st = store.settings()
    if not st.enabled or st.paused:
        return 409, {
            "ok": False,
            "recorded": False,
            "error": "recording_paused" if st.paused else "recording_disabled",
            "reason": "Session recording is paused or disabled, so nothing was saved.",
        }
    windows = collect_x11_windows(excluded_apps=st.excluded_apps)
    terminals = [t for t in collect_terminal_cwds() if not _secret(t.cwd, base)]
    wine = [w for w in collect_wine_sessions() if not _secret(w.prefix, base)]
    documents = []
    lo_dir = _libreoffice_user_dir()
    if lo_dir is not None:
        documents = [d for d in collect_libreoffice_docs(lo_dir) if not _secret(d.path, base)]
    _ws, mode, _linked = _workspace_context(base)
    snap = store.record_snapshot(
        windows=windows,
        documents=documents,
        terminals=terminals,
        wine_sessions=wine,
        sios_screen="mode:" + mode,
        collect_live=False,
    )
    if snap is None:
        return 409, {"ok": False, "recorded": False, "error": "recording_unavailable"}
    _active, mode_now, linked = _workspace_context(base)
    item = _serialize(snap, base, linked, mode_now)
    total = sum(item["counts"].values())
    return 200, {
        "ok": True,
        "recorded": True,
        "snapshot": item,
        "snapshot_id": snap.session_id,
        "items_captured": total,
        "message": f"Saved session {snap.session_id} with {total} item(s).",
    }


def _deny(error: str, reason: str) -> tuple[int, dict[str, Any]]:
    return 403, {"ok": False, "error": error, "reason": reason, "requires_confirm": True}


def restore_resume_snapshot_gated(
    base_dir: Path,
    *,
    snapshot_id: str,
    confirmed: bool = False,
    approval_token: str | None = None,
    confirmation_store: Any = None,
    permission_broker: Any = None,
) -> tuple[int, dict[str, Any]]:
    """POST /api/resume/restore — fail-closed two-step confirmed session restore."""
    sid = (snapshot_id or "").strip()
    tok = (approval_token or "").strip()
    if not tok:
        return _deny(
            "approval_token_required",
            "Blind confirmed=true calls are rejected. Complete interactive two-step "
            "confirmation to obtain a single-use approval_token for resume_restore.",
        )
    if not confirmed:
        return _deny("permission_denied", "Explicit confirmation (confirmed=true) is required for resume_restore.")
    if not sid:
        return 400, {"ok": False, "error": "missing_snapshot_id"}
    if not _SESSION_ID_RE.match(sid):
        return 400, {"ok": False, "error": "invalid_snapshot_id"}
    if confirmation_store is None or not confirmation_store.consume_approval(tok, RESUME_RESTORE_ACTION, sid):
        return _deny(
            "invalid_approval_token",
            "Approval token is invalid, expired, already used, or bound to a different action/target.",
        )
    base = Path(base_dir)
    broker = make_scoped_approval_broker(base, base_broker=permission_broker)
    decision = broker.authorize(
        RESUME_RESTORE_ACTION,
        "confirm",
        {"snapshot_id": sid},
        "resume saved session " + sid,
    )
    if not decision.allowed:
        return _deny("permission_denied", str(decision.reason))

    store = resume_store(base)
    snap = store.get(sid)
    if snap is None:
        return 404, {"ok": False, "error": "snapshot_not_found", "snapshot_id": sid}

    report = store.restore_session(snap, dry_run=True)
    _active, mode, linked = _workspace_context(base)
    item = _serialize(snap, base, linked, mode)
    safe_items = [
        s for s in report.restored_items
        if not any(_secret(p, base) for p in re.findall(r"(/[^\s()]+)", s))
    ]
    marker = {
        "snapshot_id": sid,
        "topic": snap.topic,
        "restored_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "items": safe_items,
    }
    root = base / "resume"
    root.mkdir(parents=True, exist_ok=True)
    tmp = root / "last_restored.json.tmp"
    with tmp.open("w", encoding="utf-8") as fh:
        fh.write(json.dumps(marker, indent=2, sort_keys=True) + "\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, root / "last_restored.json")
    return 200, {
        "ok": True,
        "snapshot_id": sid,
        "snapshot": item,
        "restored_items": safe_items,
        "skipped_heavy": list(report.skipped_heavy),
        "recovery_hints": list(report.recovery_hints),
        "apps_launched": [],
        "last_restored": marker,
        "message": (
            f"Resumed session {sid} ('{snap.topic}') with {len(safe_items)} item(s). "
            "Desktop apps were not launched automatically from the web shell."
        ),
    }
