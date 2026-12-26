"""Modular Rewind Time-Machine, Workspaces/Focus Modes & Local Automations API (ADR 0081).

Security invariants:
- GET /api/rewind/timeline and POST /api/rewind/preview are strictly read-only
  (zero disk mutation; never create files, directories, or snapshots).
- POST /api/rewind/restore and POST /api/automations/run are fail-closed gated by
  PermissionBroker AND require explicit `confirmed: true`.
- Rewind restore always creates a `pre_rewind` safety snapshot before rolling back
  so even a restore can itself be undone cleanly.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sios.rewind.engine import RewindEngine
from sios.rewind.store import RewindStore, SnapshotMeta
from sios.security.broker import PermissionBroker
from sios.workspace.automations import AutomationEngine
from sios.workspace.modes import ModeController, WorkspaceStore

SUPPORTED_MODES = ("normal", "focus", "gaming")


def _get_broker(base_dir: Path, permission_broker: Any) -> PermissionBroker:
    if permission_broker is not None:
        return permission_broker
    return PermissionBroker(confirm=None, base_dir=base_dir)


def _roots_for_snapshot(base_dir: Path, snap: SnapshotMeta) -> dict[str, Path]:
    roots: dict[str, Path] = {}
    for scope_name, raw_path in (snap.roots or {}).items():
        if raw_path:
            roots[str(scope_name)] = Path(str(raw_path))
    if not roots:
        roots["home"] = base_dir / "workspace_files"
    return roots


def _serialize_checkpoint(snap: SnapshotMeta) -> dict[str, Any]:
    return {
        "id": snap.id,
        "timestamp": snap.timestamp,
        "epoch": float(snap.epoch),
        "trigger": snap.trigger,
        "label": snap.label or snap.trigger,
        "file_count": int(snap.file_count),
        "bytes_logical": int(snap.bytes_logical),
        "backend": snap.backend,
        "protected_core_ok": bool(snap.protected_core_ok),
        "pinned": bool(snap.pinned),
    }


def _format_automation(rule: dict[str, Any]) -> dict[str, Any]:
    trig_type = str(rule.get("trigger_type") or "")
    trig_cfg = rule.get("trigger_config") if isinstance(rule.get("trigger_config"), dict) else {}
    if trig_type == "folder_watch":
        folder = str(trig_cfg.get("folder") or "")
        ext = str(trig_cfg.get("ext") or "*")
        trigger_label = f"Folder watch: {folder} ({ext})"
    elif trig_type == "schedule":
        day = str(trig_cfg.get("day") or "")
        hhmm = str(trig_cfg.get("time") or "")
        trigger_label = f"Schedule: {day} {hhmm}".strip()
    else:
        trigger_label = trig_type or "manual"

    last_epoch = float(rule.get("last_run_at") or 0.0)
    last_run_iso = (
        datetime.fromtimestamp(last_epoch, tz=timezone.utc).isoformat(timespec="seconds")
        if last_epoch > 0.0
        else ""
    )
    return {
        "id": str(rule.get("id") or ""),
        "name": str(rule.get("name") or ""),
        "raw_text": str(rule.get("raw_text") or ""),
        "trigger": trigger_label,
        "trigger_type": trig_type,
        "trigger_config": trig_cfg,
        "action": str(rule.get("action") or ""),
        "action_config": rule.get("action_config") if isinstance(rule.get("action_config"), dict) else {},
        "enabled": bool(rule.get("enabled", True)),
        "run_count": int(rule.get("run_count") or 0),
        "last_run_at": last_epoch,
        "last_run": last_run_iso,
        "last_rewind_snapshot_id": str(rule.get("last_rewind_snapshot_id") or ""),
    }


# --- Rewind Time-Machine API ---


def get_rewind_timeline(base_dir: Path) -> tuple[int, dict[str, Any]]:
    """Return real chronological Rewind checkpoints without touching disk."""
    rewind_dir = base_dir / "rewind"
    if not (rewind_dir / "index.json").is_file():
        return 200, {
            "ok": True,
            "count": 0,
            "latest_id": "",
            "checkpoints": [],
        }

    store = RewindStore(rewind_dir)
    snaps = sorted(store.load_index(), key=lambda s: float(s.epoch))
    items = [_serialize_checkpoint(s) for s in snaps]
    return 200, {
        "ok": True,
        "count": len(items),
        "latest_id": items[-1]["id"] if items else "",
        "checkpoints": items,
    }


def preview_rewind_checkpoint(
    base_dir: Path,
    *,
    checkpoint_id: str,
    keep_newer_files: bool = True,
) -> tuple[int, dict[str, Any]]:
    """Strictly read-only dry-run preview of restoring a Rewind checkpoint."""
    cid = (checkpoint_id or "").strip()
    if not cid:
        return 400, {"ok": False, "error": "missing_checkpoint_id"}

    rewind_dir = base_dir / "rewind"
    if not (rewind_dir / "index.json").is_file():
        return 404, {"ok": False, "error": "checkpoint_not_found", "checkpoint_id": cid}

    store = RewindStore(rewind_dir)
    snap = store.get_snapshot(cid)
    if snap is None:
        return 404, {"ok": False, "error": "checkpoint_not_found", "checkpoint_id": cid}

    roots = _roots_for_snapshot(base_dir, snap)
    engine = RewindEngine(
        store,
        roots=roots,
        settings_file=base_dir / "config.json",
    )
    prev = engine.preview(
        cid,
        scope="whole_system",
        keep_newer_files=bool(keep_newer_files),
    )
    return 200, {
        "ok": True,
        "read_only": True,
        "checkpoint_id": snap.id,
        "timestamp": snap.timestamp,
        "label": snap.label or snap.trigger,
        "scope": prev.scope,
        "keep_newer_files": prev.keep_newer_files,
        "files_to_restore": list(prev.files_to_restore),
        "files_to_delete": list(prev.files_to_delete),
        "files_kept_newer": list(prev.files_kept_newer),
        "settings_changed": list(prev.settings_changed),
        "protected_core_untouched": bool(prev.protected_core_untouched),
        "summary": prev.summary,
    }


def restore_rewind_checkpoint_gated(
    base_dir: Path,
    *,
    checkpoint_id: str,
    confirmed: bool = False,
    keep_newer_files: bool = True,
    permission_broker: Any = None,
    approval_token: str | None = None,
    confirmation_store: Any = None,
) -> tuple[int, dict[str, Any]]:
    """Fail-closed PermissionBroker-gated Rewind restore with pre-restore safety snapshot."""
    cid = (checkpoint_id or "").strip()
    if not cid:
        return 400, {"ok": False, "error": "missing_checkpoint_id"}

    tok = (approval_token or "").strip()
    if not tok and not confirmed:
        return 403, {
            "ok": False,
            "error": "permission_denied",
            "reason": "Explicit confirmation (confirmed=true) is required before restoring a Rewind checkpoint.",
            "requires_confirm": True,
        }

    rewind_dir = base_dir / "rewind"
    if not (rewind_dir / "index.json").is_file():
        return 404, {"ok": False, "error": "checkpoint_not_found", "checkpoint_id": cid}

    store = RewindStore(rewind_dir)
    snap = store.get_snapshot(cid)
    if snap is None:
        return 404, {"ok": False, "error": "checkpoint_not_found", "checkpoint_id": cid}

    if tok:
        from sios.security.web_confirm import make_scoped_approval_broker

        if confirmation_store is None or not confirmation_store.consume_approval(
            tok, "rewind_restore", cid
        ):
            return 403, {
                "ok": False,
                "error": "invalid_approval_token",
                "reason": "Approval token is invalid, expired, already used, or bound to a different action/target.",
                "requires_confirm": True,
            }
        broker = make_scoped_approval_broker(base_dir, base_broker=permission_broker)
    else:
        broker = _get_broker(base_dir, permission_broker)
    decision = broker.authorize(
        "rewind_restore",
        "confirm",
        {"checkpoint_id": cid, "label": snap.label or snap.trigger},
        f"restore Rewind checkpoint {cid}",
    )
    if not decision.allowed:
        return 403, {
            "ok": False,
            "error": "permission_denied",
            "reason": decision.reason,
            "requires_confirm": decision.requires_confirm,
        }

    roots = _roots_for_snapshot(base_dir, snap)
    engine = RewindEngine(
        store,
        roots=roots,
        settings_file=base_dir / "config.json",
    )
    prev = engine.preview(
        cid,
        scope="whole_system",
        keep_newer_files=bool(keep_newer_files),
    )
    res = engine.execute(prev)
    status = 200 if res.ok else 500
    return status, {
        "ok": bool(res.ok),
        "checkpoint_id": snap.id,
        "pre_rewind_snapshot_id": res.pre_rewind_snapshot_id,
        "scope": res.scope,
        "files_restored": int(res.files_restored),
        "files_deleted": int(res.files_deleted),
        "files_kept_newer": int(res.files_kept_newer),
        "settings_restored": int(res.settings_restored),
        "protected_core_untouched": True,
        "message": res.message,
    }


# --- Workspaces & Focus / Gaming Mode API ---


def get_workspaces_state(base_dir: Path) -> tuple[int, dict[str, Any]]:
    """Return real saved workspaces, active workspace, and current Focus/Gaming mode."""
    ws_store = WorkspaceStore(base_dir=base_dir)
    raw = ws_store._load()
    active_ws = str(raw.get("active") or "")
    workspaces = list((raw.get("workspaces") or {}).values())

    mc = ModeController(base_dir=base_dir)
    mode_state = mc.current_state()
    active_mode = str(mode_state.get("active_mode") or "normal")

    return 200, {
        "ok": True,
        "active_workspace": active_ws,
        "workspaces": workspaces,
        "mode": active_mode,
        "mode_state": mode_state,
        "supported_modes": list(SUPPORTED_MODES),
    }


def switch_workspace_or_mode(
    base_dir: Path,
    *,
    workspace: str | None = None,
    mode: str | None = None,
    duration_minutes: int | None = None,
) -> tuple[int, dict[str, Any]]:
    """Switch active workspace and/or Focus/Gaming mode with strict input validation."""
    ws_name = (workspace or "").strip() if workspace is not None else ""
    mode_name = (mode or "").strip().lower() if mode is not None else ""

    if not ws_name and not mode_name:
        return 400, {
            "ok": False,
            "error": "missing_workspace_or_mode",
            "reason": "Provide a workspace name and/or a mode ('normal', 'focus', or 'gaming').",
        }

    if mode_name and mode_name not in SUPPORTED_MODES:
        return 400, {
            "ok": False,
            "error": "invalid_mode",
            "mode": mode_name,
            "supported_modes": list(SUPPORTED_MODES),
        }

    if duration_minutes is not None:
        if not isinstance(duration_minutes, int) or isinstance(duration_minutes, bool) or duration_minutes <= 0 or duration_minutes > 1440:
            return 400, {
                "ok": False,
                "error": "invalid_duration_minutes",
                "reason": "duration_minutes must be an integer between 1 and 1440.",
            }

    ws_store = WorkspaceStore(base_dir=base_dir)
    switched_ws: dict[str, Any] | None = None
    if ws_name:
        res_ws = ws_store.restore_workspace(ws_name)
        if not res_ws.get("ok"):
            return 404, {
                "ok": False,
                "error": "workspace_not_found",
                "workspace": ws_name,
            }
        switched_ws = res_ws.get("workspace")

    mc = ModeController(base_dir=base_dir)
    if mode_name:
        if mode_name == "normal":
            mc.deactivate_mode()
        else:
            mc.activate_mode(mode_name, duration_minutes=duration_minutes)

    _, state = get_workspaces_state(base_dir)
    if switched_ws is not None:
        state["workspace"] = switched_ws
    return 200, state


# --- Local Automations API ---


def get_automations_list(
    base_dir: Path,
    *,
    user_root: Path | None = None,
) -> tuple[int, dict[str, Any]]:
    """Return real saved local automations."""
    eng = AutomationEngine(base_dir=base_dir, user_root=user_root)
    raw_rules = eng.list_rules()
    items = [_format_automation(r) for r in raw_rules]
    return 200, {
        "ok": True,
        "count": len(items),
        "automations": items,
        "rules": items,
    }


def run_automation_gated(
    base_dir: Path,
    *,
    automation_id: str,
    confirmed: bool = False,
    permission_broker: Any = None,
    user_root: Path | None = None,
    approval_token: str | None = None,
    confirmation_store: Any = None,
) -> tuple[int, dict[str, Any]]:
    """Fail-closed PermissionBroker-gated local automation execution."""
    aid = (automation_id or "").strip()
    if not aid:
        return 400, {"ok": False, "error": "missing_automation_id"}

    tok = (approval_token or "").strip()
    if not tok and not confirmed:
        return 403, {
            "ok": False,
            "error": "permission_denied",
            "reason": "Explicit confirmation (confirmed=true) is required before running a local automation.",
            "requires_confirm": True,
        }

    eng = AutomationEngine(base_dir=base_dir, user_root=user_root)
    rules = eng.list_rules()
    target = next((r for r in rules if str(r.get("id") or "") == aid), None)
    if target is None:
        return 404, {"ok": False, "error": "automation_not_found", "automation_id": aid}

    if tok:
        from sios.security.web_confirm import make_scoped_approval_broker

        if confirmation_store is None or not confirmation_store.consume_approval(
            tok, "automation_run", aid
        ):
            return 403, {
                "ok": False,
                "error": "invalid_approval_token",
                "reason": "Approval token is invalid, expired, already used, or bound to a different action/target.",
                "requires_confirm": True,
            }
        broker = make_scoped_approval_broker(base_dir, base_broker=permission_broker)
    else:
        broker = _get_broker(base_dir, permission_broker)
    decision = broker.authorize(
        "automation_run",
        "confirm",
        {
            "automation_id": aid,
            "name": str(target.get("name") or ""),
            "action": str(target.get("action") or ""),
        },
        f"run local automation '{target.get('name') or aid}'",
    )
    if not decision.allowed:
        return 403, {
            "ok": False,
            "error": "permission_denied",
            "reason": decision.reason,
            "requires_confirm": decision.requires_confirm,
        }

    res = eng.run_rule(aid, dry_run=False)
    ok = bool(res.get("ok", False))
    status = 200 if ok else 400
    return status, {
        "ok": ok,
        "automation_id": aid,
        "name": str(target.get("name") or ""),
        "action": str(target.get("action") or ""),
        "result": res,
        "rewind_snapshot_id": str(res.get("rewind_snapshot_id") or ""),
        "reason": str(res.get("reason") or ""),
    }
