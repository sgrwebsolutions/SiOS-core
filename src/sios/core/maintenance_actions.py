"""Actionable maintenance & recovery confirmations for chat (Upgrade 81, ADR 0157).

Turns read-only maintenance and recovery previews into real yes/no actions
backed by existing SiOS machinery:
- Strictly non-mutating preview on the first turn.
- Single-use, expiring pending confirmation bound to a SHA-256 fingerprint of
  the exact previewed state (files, checkpoint, app, plan, queue, clipboard).
- If the underlying state changes before the user says yes, refuses to mutate
  and returns an updated preview.
- Destructive / irreversible actions (memory wipe, Rewind restore,
  self-improvement rollback, app uninstall) also require out-of-band native
  GTK4 approval via NativeConfirmBridge / NativeApprovalVerifier and fail
  closed when no UI is available.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any, Callable

from sios.core.pending_confirm import PendingProposal, set_pending_proposal, strip_internal_ids


def _hash_payload(payload: Any) -> str:
    raw = json.dumps(payload, sort_keys=True, default=str, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:24]


def _plural(n: int, singular: str, plural: str | None = None) -> str:
    word = singular if n == 1 else (plural or f"{singular}s")
    return f"{n} {word}"


def _verify_destructive_approval(
    action: str,
    target: str,
    summary: str,
    confirm_fn: Callable[[str], bool] | None,
) -> tuple[bool, str]:
    """Require out-of-band native approval for destructive actions; fail closed."""
    prompt = f"{summary} ({action}: {target})"
    if confirm_fn is not None:
        bridge = getattr(confirm_fn, "__self__", None)
        try:
            if bridge is not None and callable(getattr(bridge, "_verify_high_risk", None)):
                approved = bool(bridge._verify_high_risk(prompt))
            else:
                approved = bool(confirm_fn(prompt))
        except Exception:
            approved = False
        if not approved:
            return (
                False,
                "That action wasn't approved in the confirmation dialog, so nothing was changed.",
            )
        return True, ""

    try:
        from sios.ui.approval_dialog import NativeApprovalVerifier

        verifier = NativeApprovalVerifier(allow_tty_fallback=False)
        decision = verifier.verify(action=action, target=target, summary=summary)
        if bool(getattr(decision, "approved", False)):
            return True, ""
        reason = str(getattr(decision, "reason", "") or "").strip()
        if reason:
            return False, f"Confirmation dialog did not approve this ({reason}), so nothing was changed."
    except Exception:
        pass
    return (
        False,
        "This sensitive action requires the native confirmation dialog, which isn't available right now. Nothing was changed.",
    )


def _issue_scoped_token(base_dir: Path, action: str, target: str) -> tuple[Any, str, Any]:
    """Create a fresh single-use WebConfirmationStore token and scoped broker."""
    from sios.security.broker import PermissionBroker
    from sios.security.web_confirm import WebConfirmationStore, make_scoped_approval_broker

    store = WebConfirmationStore(base_dir=base_dir)
    ch = store.issue_challenge(action, target, f"Confirmed chat action: {action}")
    tok = store.approve_challenge(ch.challenge_id)
    broker = make_scoped_approval_broker(base_dir, base_broker=PermissionBroker())
    return store, str(tok or ""), broker


def _stale_response(intent: str, tab: str, fresh_reply: str, extra: dict[str, Any] | None = None) -> dict[str, Any]:
    data = {"read_only": True, "mutated": False, "stale": True, **(extra or {})}
    return {
        "ok": False,
        "intent": intent,
        "tab": tab,
        "reply": f"Things changed since I showed you that preview, so I didn't touch anything. {fresh_reply}",
        "data": data,
    }


# ---------------------------------------------------------------------------
# 1. Memory wipe (destructive -> native approval + Rewind checkpoint)
# ---------------------------------------------------------------------------


def _memory_state_fingerprint(base_dir: Path) -> tuple[str, int, dict[str, Any]]:
    from sios.memory.adaptive import AdaptiveMemoryStore
    from sios.ui.memory_api import get_memory_live

    _, live = get_memory_live(base_dir)
    store = AdaptiveMemoryStore(base_dir=base_dir)
    items = store.list_items(limit=500)
    total = int((live.get("stats") or {}).get("total_items", len(items)) or 0)
    sig = [(str(getattr(i, "id", "")), str(getattr(i, "updated_at", getattr(i, "created_at", "")))) for i in items]
    return _hash_payload({"total": total, "items": sorted(sig)}), total, live


def preview_memory_wipe_action(base_dir: Path) -> tuple[str, dict[str, Any]]:
    state_hash, total, live = _memory_state_fingerprint(base_dir)
    data: dict[str, Any] = {"read_only": True, "mutated": False, "memory": live}
    if total == 0:
        reply = "Your saved memory is already empty, so there's nothing to clear. Nothing has been changed yet."
        return reply, data
    set_pending_proposal(
        base_dir,
        action="maintenance_memory_wipe",
        target_id="adaptive_memory",
        summary=f"clear {_plural(total, 'saved memory item')}",
        meta={"state_hash": state_hash, "total_items": total},
    )
    data["proposed"] = True
    reply = (
        f"I found {_plural(total, 'saved memory item')} that would be cleared. "
        "I'll save a Rewind snapshot first so you can undo it if you change your mind. "
        "Nothing has been changed yet — say yes to clear them (you'll see a confirmation dialog) or no to cancel."
    )
    return reply, data


def execute_memory_wipe_action(
    proposal: PendingProposal,
    base_dir: Path,
    *,
    confirm_fn: Callable[[str], bool] | None = None,
) -> dict[str, Any]:
    cur_hash, total, _ = _memory_state_fingerprint(base_dir)
    if cur_hash != str(proposal.meta.get("state_hash") or ""):
        fresh_reply, fresh_data = preview_memory_wipe_action(base_dir)
        return _stale_response("memory_wipe_preview", "memory", fresh_reply, fresh_data)
    if total == 0:
        return {
            "ok": True,
            "intent": "memory_wipe_execute",
            "tab": "memory",
            "reply": "Your saved memory is already empty, so nothing needed to be cleared.",
            "data": {"read_only": True, "mutated": False},
        }
    ok, deny_msg = _verify_destructive_approval(
        "memory_wipe",
        "adaptive_memory",
        f"Wipe {_plural(total, 'saved memory item')} (a Rewind undo snapshot will be saved first)",
        confirm_fn,
    )
    if not ok:
        return {
            "ok": False,
            "intent": "memory_wipe_denied",
            "tab": "memory",
            "reply": deny_msg,
            "data": {"read_only": True, "mutated": False, "denied": True},
        }
    from sios.ui.memory_api import clear_memory_gated

    cstore, tok, broker = _issue_scoped_token(base_dir, "memory_clear", "adaptive_memory")
    status, res = clear_memory_gated(
        base_dir,
        confirmed=True,
        approval_token=tok,
        confirmation_store=cstore,
        permission_broker=broker,
    )
    if status != 200 or not res.get("ok"):
        reason = str(res.get("reason") or res.get("error") or "could not clear memory")
        return {
            "ok": False,
            "intent": "memory_wipe_execute",
            "tab": "memory",
            "reply": f"I couldn't clear your memory ({reason}). Nothing was changed.",
            "data": {"read_only": True, "mutated": False, **res},
        }
    cleared = int(res.get("items_cleared", 0) or 0)
    snap_id = str(res.get("rewind_snapshot_id") or "")
    undo_hint = (
        f" A Rewind snapshot ({snap_id}) was saved first — say 'rewind my last change' if you want it back."
        if snap_id
        else " You can undo this from Rewind if you change your mind."
    )
    return {
        "ok": True,
        "intent": "memory_wipe_execute",
        "tab": "memory",
        "reply": f"Cleared {_plural(cleared, 'saved memory item')}.{undo_hint}",
        "data": {"read_only": False, "mutated": True, **res},
    }


# ---------------------------------------------------------------------------
# 2. Files cleanup (reversible — moves into folders + Rewind undo snapshot)
# ---------------------------------------------------------------------------


def _cleanup_state_fingerprint(base_dir: Path, prev: dict[str, Any]) -> str:
    target_dir = Path(str(prev.get("dir") or ""))
    entries: list[tuple[str, int, int]] = []
    if target_dir.is_dir():
        for child in sorted(target_dir.iterdir(), key=lambda p: p.name):
            try:
                st = child.lstat()
                entries.append((child.name, int(st.st_size), int(st.st_mtime_ns)))
            except OSError:
                continue
    return _hash_payload(
        {
            "dir": str(target_dir),
            "moves": int(prev.get("move_count", 0) or 0),
            "dupes": int(prev.get("duplicate_count", 0) or 0),
            "entries": entries,
        }
    )


def preview_files_cleanup_action(base_dir: Path, *, raw_dir: str | None = None) -> tuple[str, dict[str, Any]]:
    from sios.ui.files_api import preview_folder_cleanup

    status, prev = preview_folder_cleanup(base_dir, raw_dir=raw_dir)
    data: dict[str, Any] = {"read_only": True, "mutated": False, "preview": prev}
    if status != 200 or not prev.get("ok"):
        reason = str(prev.get("reason") or prev.get("error") or "blocked")
        return f"Cleanup preview is unavailable for Downloads: {reason}. Nothing has been changed yet.", data
    moves = int(prev.get("move_count", 0) or 0)
    dupes = int(prev.get("duplicate_count", 0) or 0)
    savings = float(prev.get("byte_savings_mb", 0.0) or 0.0)
    target_dir = str(prev.get("dir") or "")
    folder_name = Path(target_dir or "Downloads").name or "Downloads"
    if moves == 0 and dupes == 0:
        reply = (
            f"I checked your {folder_name} folder and it already looks tidy — "
            "nothing needs organizing and no duplicates were found. Nothing has been changed yet."
        )
        return reply, data
    parts = []
    if moves:
        parts.append(f"{_plural(moves, 'file')} to organize")
    if dupes:
        parts.append(f"{_plural(dupes, 'duplicate')} found")
    detail = ", ".join(parts)
    extra = f" (about {savings:.1f} MB reclaimable)" if savings > 0 else ""
    state_hash = _cleanup_state_fingerprint(base_dir, prev)
    set_pending_proposal(
        base_dir,
        action="maintenance_files_cleanup",
        target_id=target_dir,
        summary=f"organize {folder_name} ({detail})",
        meta={"state_hash": state_hash, "dir": target_dir, "moves": moves, "dupes": dupes},
    )
    data["proposed"] = True
    reply = (
        f"I checked your {folder_name} folder: {detail}{extra}. "
        "Nothing is permanently deleted — files are organized into folders with an undo snapshot saved first. "
        "Nothing has been changed yet — would you like me to clean it up? Just say yes or no."
    )
    return reply, data


def execute_files_cleanup_action(proposal: PendingProposal, base_dir: Path) -> dict[str, Any]:
    from sios.ui.files_api import apply_folder_cleanup_gated, preview_folder_cleanup

    target_dir = str(proposal.meta.get("dir") or proposal.target_id or "")
    status_p, prev = preview_folder_cleanup(base_dir, raw_dir=target_dir or None)
    if status_p != 200 or not prev.get("ok"):
        fresh_reply, fresh_data = preview_files_cleanup_action(base_dir, raw_dir=target_dir or None)
        return _stale_response("files_cleanup_preview", "files", fresh_reply, fresh_data)
    if _cleanup_state_fingerprint(base_dir, prev) != str(proposal.meta.get("state_hash") or ""):
        fresh_reply, fresh_data = preview_files_cleanup_action(base_dir, raw_dir=target_dir or None)
        return _stale_response("files_cleanup_preview", "files", fresh_reply, fresh_data)

    resolved = str(prev.get("dir") or target_dir)
    cstore, tok, broker = _issue_scoped_token(base_dir, "files_cleanup_apply", resolved)
    status, res = apply_folder_cleanup_gated(
        base_dir,
        raw_dir=resolved,
        confirmed=True,
        approval_token=tok,
        confirmation_store=cstore,
        permission_broker=broker,
    )
    if status != 200 or not res.get("ok"):
        reason = str(res.get("reason") or res.get("error") or "cleanup failed")
        return {
            "ok": False,
            "intent": "files_cleanup_execute",
            "tab": "files",
            "reply": f"I couldn't clean up that folder ({reason}). Nothing was changed.",
            "data": {"read_only": True, "mutated": False, **res},
        }
    moved = int(res.get("moved", 0) or 0)
    folder_name = Path(resolved or "Downloads").name or "Downloads"
    snap_id = str(res.get("rewind_snapshot_id") or "")
    undo_hint = (
        f" Saved undo snapshot ({snap_id}) — say 'rewind my last change' if you want everything put back."
        if snap_id
        else " You can undo this from Rewind if you want everything put back."
    )
    return {
        "ok": True,
        "intent": "files_cleanup_execute",
        "tab": "files",
        "reply": f"Tidied your {folder_name} folder ({_plural(moved, 'file')} organized).{undo_hint}",
        "data": {"read_only": False, "mutated": True, **res},
    }


# ---------------------------------------------------------------------------
# 3. File recovery (reversible — restores from Trash / snapshot / Rewind)
# ---------------------------------------------------------------------------


def _recovery_candidate_fingerprint(cand: dict[str, Any]) -> str:
    src_path = Path(str(cand.get("trash_path") or cand.get("snapshot_path") or cand.get("source_path") or ""))
    exists = src_path.exists() if str(src_path) else True
    size = -1
    if exists and src_path.is_file():
        try:
            size = int(src_path.stat().st_size)
        except OSError:
            size = -1
    return _hash_payload(
        {
            "id": str(cand.get("id") or ""),
            "source": str(cand.get("source") or ""),
            "filename": str(cand.get("filename") or ""),
            "original_path": str(cand.get("original_path") or ""),
            "exists": exists,
            "size": size,
        }
    )


def preview_file_recovery_action(text: str, base_dir: Path) -> tuple[str, dict[str, Any]]:
    from sios.core.file_recovery import extract_recovery_target, preview_file_recovery

    target = extract_recovery_target(text)
    prev = preview_file_recovery(target, base_dir=base_dir)
    summary = str(prev.get("summary") or "Checked Trash and Rewind for deleted files.")
    candidates = list(prev.get("candidates") or [])
    tok = str(prev.get("confirm_token") or "")
    if not prev.get("requires_confirm") or not candidates or not tok:
        return summary, prev
    top = candidates[0]
    cand_id = str(top.get("id") or "")
    cand_name = str(top.get("filename") or target or "the file")
    state_hash = _recovery_candidate_fingerprint(top)
    set_pending_proposal(
        base_dir,
        action="maintenance_file_recovery",
        target_id=cand_id or cand_name,
        summary=f"restore {cand_name}",
        meta={
            "state_hash": state_hash,
            "confirm_token": tok,
            "candidate_id": cand_id,
            "query": target,
            "filename": cand_name,
        },
    )
    prev = dict(prev)
    prev["proposed"] = True
    reply = f"{summary} Nothing has been changed yet — would you like me to restore it? Just say yes or no."
    return reply, prev


def execute_file_recovery_action(proposal: PendingProposal, base_dir: Path) -> dict[str, Any]:
    from sios.core.file_recovery import find_deleted_files, restore_deleted_file

    query = str(proposal.meta.get("query") or "")
    cand_id = str(proposal.meta.get("candidate_id") or "")
    found_res = find_deleted_files(query, base_dir=base_dir)
    found = found_res.get("candidates") if isinstance(found_res, dict) else found_res
    match = next((c for c in (found or []) if str(c.get("id") or "") == cand_id), None)
    if match is None or _recovery_candidate_fingerprint(match) != str(proposal.meta.get("state_hash") or ""):
        fresh_reply, fresh_data = preview_file_recovery_action(query or "deleted file", base_dir)
        return _stale_response("file_recovery_preview", "rewind", fresh_reply, fresh_data)

    tok = str(proposal.meta.get("confirm_token") or "")
    res = restore_deleted_file(tok, candidate_id=cand_id or None, base_dir=base_dir)
    if not res.get("ok"):
        reason = str(res.get("summary") or res.get("error") or "could not restore the file")
        return {
            "ok": False,
            "intent": "file_recovery_execute",
            "tab": "rewind",
            "reply": f"I couldn't restore that file ({reason}). Nothing was changed.",
            "data": {"read_only": True, "mutated": False, **res},
        }
    restored_path = str(res.get("restored_path") or res.get("destination") or proposal.meta.get("filename") or "your file")
    msg = str(res.get("summary") or f"Restored {restored_path}.")
    return {
        "ok": True,
        "intent": "file_recovery_execute",
        "tab": "rewind",
        "reply": msg,
        "data": {"read_only": False, "mutated": True, **res},
    }


# ---------------------------------------------------------------------------
# 4. Rewind restore (destructive -> native approval + pre-restore safety snap)
# ---------------------------------------------------------------------------


def _rewind_state_fingerprint(base_dir: Path, checkpoint_id: str, timeline: dict[str, Any], prev: dict[str, Any]) -> str:
    return _hash_payload(
        {
            "checkpoint_id": checkpoint_id,
            "latest_id": str(timeline.get("latest_id") or ""),
            "count": int(timeline.get("count", 0) or 0),
            "summary": str(prev.get("summary") or ""),
        }
    )


def preview_rewind_action(base_dir: Path, *, wants_restore: bool) -> tuple[str, str, dict[str, Any]]:
    from sios.core.rewind_hub import list_rewind_timeline
    from sios.ui.rewind_workspace_api import get_rewind_timeline, preview_rewind_checkpoint

    _, timeline = get_rewind_timeline(base_dir)
    hub = list_rewind_timeline(limit=10, base_dir=base_dir)
    count = int(timeline.get("count", 0) or 0)
    latest = str(timeline.get("latest_id") or "")
    data: dict[str, Any] = {"read_only": True, "mutated": False, "timeline": timeline, "rewind_hub": hub}
    prev: dict[str, Any] = {}
    if latest:
        status, p = preview_rewind_checkpoint(base_dir, checkpoint_id=latest)
        if status == 200:
            prev = p
            data["preview"] = prev
    intent = "rewind_restore_preview" if wants_restore else "rewind_timeline"
    if count == 0 or not latest:
        reply = "There aren't any Rewind snapshots saved yet, so there's nothing to roll back right now. Nothing was changed."
        return reply, intent, data
    reply = f"You have {_plural(count, 'Rewind snapshot')} saved (latest: {latest})."
    summary = str(prev.get("summary") or "")
    if summary:
        reply += f" {summary}"
    if wants_restore:
        state_hash = _rewind_state_fingerprint(base_dir, latest, timeline, prev)
        set_pending_proposal(
            base_dir,
            action="maintenance_rewind_restore",
            target_id=latest,
            summary=f"restore Rewind snapshot {latest}",
            meta={"state_hash": state_hash, "checkpoint_id": latest},
        )
        data["proposed"] = True
        reply += (
            " I'll save a fresh safety snapshot first so you can undo this restore too. "
            "Nothing has been changed yet — say yes to restore it (you'll see a confirmation dialog) or no to cancel."
        )
    else:
        reply += " Nothing has been changed yet."
    return reply, intent, data


def execute_rewind_restore_action(
    proposal: PendingProposal,
    base_dir: Path,
    *,
    confirm_fn: Callable[[str], bool] | None = None,
) -> dict[str, Any]:
    from sios.ui.rewind_workspace_api import (
        get_rewind_timeline,
        preview_rewind_checkpoint,
        restore_rewind_checkpoint_gated,
    )

    cid = str(proposal.meta.get("checkpoint_id") or proposal.target_id or "")
    _, timeline = get_rewind_timeline(base_dir)
    status_p, prev = preview_rewind_checkpoint(base_dir, checkpoint_id=cid) if cid else (404, {})
    if status_p != 200 or _rewind_state_fingerprint(base_dir, cid, timeline, prev) != str(proposal.meta.get("state_hash") or ""):
        fresh_reply, _, fresh_data = preview_rewind_action(base_dir, wants_restore=True)
        return _stale_response("rewind_restore_preview", "rewind", fresh_reply, fresh_data)

    ok, deny_msg = _verify_destructive_approval(
        "rewind_restore",
        cid,
        f"Restore Rewind snapshot {cid} (a safety snapshot will be taken first)",
        confirm_fn,
    )
    if not ok:
        return {
            "ok": False,
            "intent": "rewind_restore_denied",
            "tab": "rewind",
            "reply": deny_msg,
            "data": {"read_only": True, "mutated": False, "denied": True},
        }
    cstore, tok, broker = _issue_scoped_token(base_dir, "rewind_restore", cid)
    status, res = restore_rewind_checkpoint_gated(
        base_dir,
        checkpoint_id=cid,
        confirmed=True,
        keep_newer_files=True,
        approval_token=tok,
        confirmation_store=cstore,
        permission_broker=broker,
    )
    if status != 200 or not res.get("ok"):
        reason = str(res.get("reason") or res.get("error") or "restore failed")
        return {
            "ok": False,
            "intent": "rewind_restore_execute",
            "tab": "rewind",
            "reply": f"I couldn't restore snapshot {cid} ({reason}). Nothing was changed.",
            "data": {"read_only": True, "mutated": False, **res},
        }
    safety_id = str(res.get("pre_restore_snapshot_id") or res.get("safety_snapshot_id") or "")
    undo_hint = (
        f" A safety snapshot ({safety_id}) was saved first — say 'rewind my last change' if you want to undo this restore."
        if safety_id
        else " A safety snapshot was saved first so you can undo this restore anytime."
    )
    return {
        "ok": True,
        "intent": "rewind_restore_execute",
        "tab": "rewind",
        "reply": f"Restored Rewind snapshot {cid}.{undo_hint}",
        "data": {"read_only": False, "mutated": True, **res},
    }


# ---------------------------------------------------------------------------
# 5. Personal encrypted backup run
# ---------------------------------------------------------------------------


def _backup_state_fingerprint(base_dir: Path, status: dict[str, Any]) -> tuple[str, Path, int]:
    from sios.ui.backup_phone_api import _default_backup_source_dir

    src = _default_backup_source_dir(base_dir)
    count = 0
    total_bytes = 0
    if src.is_dir():
        for p in sorted(src.rglob("*")):
            if p.is_file() and not p.is_symlink():
                count += 1
                try:
                    total_bytes += int(p.stat().st_size)
                except OSError:
                    pass
                if count >= 2000:
                    break
    sig = _hash_payload(
        {
            "src": str(src),
            "snapshots": int(status.get("snapshot_count", 0) or 0),
            "files": count,
            "bytes": total_bytes,
        }
    )
    return sig, src, count


def preview_backup_run_action(base_dir: Path) -> tuple[str, dict[str, Any]]:
    from sios.ui.backup_phone_api import get_backup_status

    _, status = get_backup_status(base_dir)
    state_hash, src, file_count = _backup_state_fingerprint(base_dir, status)
    snaps = int(status.get("snapshot_count", 0) or 0)
    data: dict[str, Any] = {"read_only": True, "mutated": False, "backup": status}
    set_pending_proposal(
        base_dir,
        action="maintenance_backup_run",
        target_id=str(src),
        summary=f"run encrypted backup of {src.name}",
        meta={"state_hash": state_hash, "source_dir": str(src), "snapshot_count": snaps},
    )
    data["proposed"] = True
    reply = (
        f"Ready to create an encrypted local backup of {src.name} "
        f"({_plural(file_count, 'file')}, {_plural(snaps, 'existing snapshot')}). "
        "Passwords and private keys are skipped automatically. "
        "Nothing has been changed yet — would you like me to start the backup? Just say yes or no."
    )
    return reply, data


def execute_backup_run_action(proposal: PendingProposal, base_dir: Path) -> dict[str, Any]:
    from sios.ui.backup_phone_api import get_backup_status, run_backup_gated

    _, status = get_backup_status(base_dir)
    cur_hash, src, _ = _backup_state_fingerprint(base_dir, status)
    if cur_hash != str(proposal.meta.get("state_hash") or ""):
        fresh_reply, fresh_data = preview_backup_run_action(base_dir)
        return _stale_response("backup_run_preview", "backup", fresh_reply, fresh_data)

    cstore, tok, broker = _issue_scoped_token(base_dir, "backup_run", str(src))
    code, res = run_backup_gated(
        base_dir,
        confirmed=True,
        approval_token=tok,
        confirmation_store=cstore,
        permission_broker=broker,
    )
    if code != 200 or not res.get("ok"):
        reason = str(res.get("reason") or res.get("error") or "backup failed")
        return {
            "ok": False,
            "intent": "backup_run_execute",
            "tab": "backup",
            "reply": f"I couldn't complete the backup ({reason}). Nothing was changed.",
            "data": {"read_only": True, "mutated": False, **res},
        }
    backed = int(res.get("files_backed_up", res.get("files_count", 0)) or 0)
    snap_id = str(res.get("snapshot_id") or "")
    detail = f" (snapshot {snap_id})" if snap_id else ""
    return {
        "ok": True,
        "intent": "backup_run_execute",
        "tab": "backup",
        "reply": f"Encrypted backup finished{detail} — {_plural(backed, 'file')} saved safely.",
        "data": {"read_only": False, "mutated": True, **res},
    }


# ---------------------------------------------------------------------------
# 6. Clipboard clear
# ---------------------------------------------------------------------------


def _clipboard_state_fingerprint(base_dir: Path) -> tuple[str, int, dict[str, Any]]:
    from sios.ui.games_clipboard_api import get_clipboard_status

    _, status = get_clipboard_status(base_dir)
    stats = status.get("stats") if isinstance(status.get("stats"), dict) else {}
    items = status.get("items") if isinstance(status.get("items"), list) else []
    total = int(stats.get("item_count", stats.get("total_items", len(items))) or 0)
    pinned = int(stats.get("pinned_count", stats.get("pinned_items", 0)) or 0)
    clearable = max(0, total - pinned)
    ids = sorted(str(i.get("id") or "") for i in items if isinstance(i, dict))
    return _hash_payload({"total": total, "pinned": pinned, "ids": ids}), clearable, status


def preview_clipboard_clear_action(base_dir: Path) -> tuple[str, dict[str, Any]]:
    state_hash, clearable, status = _clipboard_state_fingerprint(base_dir)
    data: dict[str, Any] = {"read_only": True, "mutated": False, "clipboard": status}
    if clearable == 0:
        reply = "Your clipboard history is already clear (nothing unpinned to remove). Nothing has been changed yet."
        return reply, data
    set_pending_proposal(
        base_dir,
        action="maintenance_clipboard_clear",
        target_id="clipboard_history",
        summary=f"clear {_plural(clearable, 'clipboard item')}",
        meta={"state_hash": state_hash, "clearable": clearable},
    )
    data["proposed"] = True
    reply = (
        f"Your clipboard history has {_plural(clearable, 'item')} ready to clear (pinned items stay safe). "
        "Nothing has been changed yet — would you like me to clear it? Just say yes or no."
    )
    return reply, data


def execute_clipboard_clear_action(proposal: PendingProposal, base_dir: Path) -> dict[str, Any]:
    from sios.ui.games_clipboard_api import clear_clipboard_gated

    cur_hash, clearable, _ = _clipboard_state_fingerprint(base_dir)
    if cur_hash != str(proposal.meta.get("state_hash") or ""):
        fresh_reply, fresh_data = preview_clipboard_clear_action(base_dir)
        return _stale_response("clipboard_clear_preview", "games", fresh_reply, fresh_data)
    if clearable == 0:
        return {
            "ok": True,
            "intent": "clipboard_clear_execute",
            "tab": "games",
            "reply": "Your clipboard history is already clear.",
            "data": {"read_only": True, "mutated": False},
        }
    cstore, tok, broker = _issue_scoped_token(base_dir, "clipboard_clear", "clipboard_history")
    code, res = clear_clipboard_gated(
        base_dir,
        confirmed=True,
        approval_token=tok,
        confirmation_store=cstore,
        permission_broker=broker,
        include_pinned=False,
    )
    if code != 200 or not res.get("ok"):
        reason = str(res.get("reason") or res.get("error") or "could not clear clipboard")
        return {
            "ok": False,
            "intent": "clipboard_clear_execute",
            "tab": "games",
            "reply": f"I couldn't clear your clipboard ({reason}). Nothing was changed.",
            "data": {"read_only": True, "mutated": False, **res},
        }
    cleared = int(res.get("cleared", 0) or 0)
    remaining = int(res.get("remaining", 0) or 0)
    kept_note = f" ({_plural(remaining, 'pinned item')} kept.)" if remaining else ""
    return {
        "ok": True,
        "intent": "clipboard_clear_execute",
        "tab": "games",
        "reply": f"Cleared {_plural(cleared, 'clipboard item')}.{kept_note}",
        "data": {"read_only": False, "mutated": True, **res},
    }


# ---------------------------------------------------------------------------
# 7. Self-improvement rollback (destructive -> native approval)
# ---------------------------------------------------------------------------


def _rollback_state_fingerprint(base_dir: Path) -> tuple[str, bool, str, dict[str, Any]]:
    from sios.ui.self_improve_api import get_self_improve_live

    _, live = get_self_improve_live(base_dir)
    ready = bool(live.get("rollback_ready"))
    target = live.get("rollback_target") if isinstance(live.get("rollback_target"), dict) else {}
    target_id = str(target.get("id") or target.get("proposal_id") or target.get("timestamp") or "last_improvement")
    sig = _hash_payload({"ready": ready, "target_id": target_id, "target": target})
    return sig, ready, target_id, live


def preview_self_improve_rollback_action(base_dir: Path) -> tuple[str, dict[str, Any]]:
    state_hash, ready, target_id, live = _rollback_state_fingerprint(base_dir)
    data: dict[str, Any] = {"read_only": True, "mutated": False, "self_improve": live}
    if not ready:
        reply = "There isn't a recent self-improvement change to roll back right now. Nothing has been changed yet."
        return reply, data
    set_pending_proposal(
        base_dir,
        action="maintenance_self_improve_rollback",
        target_id=target_id,
        summary="roll back the last self-improvement",
        meta={"state_hash": state_hash, "target_id": target_id},
    )
    data["proposed"] = True
    reply = (
        f"I found a self-improvement rollback target ready ({target_id}). "
        "Nothing has been changed yet — say yes to roll it back (you'll see a confirmation dialog) or no to keep things as they are."
    )
    return reply, data


def execute_self_improve_rollback_action(
    proposal: PendingProposal,
    base_dir: Path,
    *,
    confirm_fn: Callable[[str], bool] | None = None,
) -> dict[str, Any]:
    from sios.ui.self_improve_api import rollback_self_improve_gated

    cur_hash, ready, target_id, _ = _rollback_state_fingerprint(base_dir)
    if not ready or cur_hash != str(proposal.meta.get("state_hash") or ""):
        fresh_reply, fresh_data = preview_self_improve_rollback_action(base_dir)
        return _stale_response("self_improve_rollback_preview", "self-improve", fresh_reply, fresh_data)

    ok, deny_msg = _verify_destructive_approval(
        "self_improve_rollback",
        target_id,
        f"Roll back the last applied self-improvement ({target_id})",
        confirm_fn,
    )
    if not ok:
        return {
            "ok": False,
            "intent": "self_improve_rollback_denied",
            "tab": "self-improve",
            "reply": deny_msg,
            "data": {"read_only": True, "mutated": False, "denied": True},
        }
    cstore, tok, broker = _issue_scoped_token(base_dir, "self_improve_rollback", "last_improvement")
    code, res = rollback_self_improve_gated(
        base_dir,
        confirmed=True,
        approval_token=tok,
        confirmation_store=cstore,
        permission_broker=broker,
    )
    if code != 200 or not res.get("ok") or not res.get("rolled_back"):
        reason = str(res.get("message") or res.get("reason") or res.get("error") or "rollback could not be completed")
        return {
            "ok": False,
            "intent": "self_improve_rollback_execute",
            "tab": "self-improve",
            "reply": f"I couldn't roll back that self-improvement ({reason}). Nothing was changed.",
            "data": {"read_only": True, "mutated": False, **res},
        }
    msg = str(res.get("message") or "Rolled back the last self-improvement.")
    return {
        "ok": True,
        "intent": "self_improve_rollback_execute",
        "tab": "self-improve",
        "reply": msg,
        "data": {"read_only": False, "mutated": True, **res},
    }


# ---------------------------------------------------------------------------
# 8. Zero-root app uninstall (destructive -> native approval + named app)
# ---------------------------------------------------------------------------


def extract_app_uninstall_name(text: str) -> str:
    raw = (text or "").strip()
    m = re.search(
        r"\b(?:uninstall|delete|remove)\s+(?:the\s+|my\s+)?(.+?)(?:\s+apps?|\s+applications?|\s+programs?)?\s*[?.!]*$",
        raw,
        re.IGNORECASE,
    )
    if not m:
        return ""
    cand = m.group(1).strip(' \'"?.!,')
    cand = re.sub(r"\s+(?:please|now|for\s+me)$", "", cand, flags=re.IGNORECASE).strip()
    cand = re.sub(r"\s+(?:apps?|applications?|programs?)$", "", cand, flags=re.IGNORECASE).strip()
    if cand.lower() in {"", "app", "apps", "an app", "the app", "my app", "application", "program"}:
        return ""
    return cand


def _find_installed_zero_root_app(base_dir: Path, query: str) -> dict[str, Any] | None:
    q = (query or "").strip().lower()
    if not q:
        return None
    q_slug = re.sub(r"[^a-z0-9]+", "-", q).strip("-")

    try:
        from sios.apps.forge import AppForge

        forge = AppForge(home=base_dir)
        for item in forge.list_apps():
            aid = str(item.get("app_id") or "")
            name = str(item.get("name") or aid)
            if q in {aid.lower(), name.lower()} or (q_slug and q_slug == aid.lower()):
                return {"source": "forge", "app_id": aid, "name": name, "meta": item}
    except Exception:
        pass

    try:
        from sios.apps.maker import AppMaker

        maker = AppMaker(root=base_dir / "apps")
        for spec in maker.list_apps():
            aid = str(getattr(spec, "app_id", "") or getattr(spec, "id", "") or "")
            name = str(getattr(spec, "name", "") or getattr(spec, "title", "") or aid)
            if q in {aid.lower(), name.lower()} or (q_slug and q_slug == aid.lower()):
                return {"source": "maker", "app_id": aid, "name": name, "meta": {"app_id": aid, "name": name}}
    except Exception:
        pass

    try:
        from sios.core.everyday_controls import get_command_runner

        run = get_command_runner()
        rc, out = run(["flatpak", "list", "--user", "--app", "--columns=application,name"])
        if rc == 0 and out:
            for line in out.splitlines():
                parts = [p.strip() for p in line.split("	") if p.strip()]
                if not parts:
                    continue
                fid = parts[0]
                fname = parts[1] if len(parts) > 1 else fid.rsplit(".", 1)[-1]
                if q in {fid.lower(), fname.lower(), fid.rsplit(".", 1)[-1].lower()}:
                    return {"source": "flatpak_user", "app_id": fid, "name": fname, "meta": {"flatpak_id": fid}}
    except Exception:
        pass

    return None


def preview_app_delete_action(text: str, base_dir: Path) -> tuple[str, dict[str, Any]]:
    app_query = extract_app_uninstall_name(text)
    data: dict[str, Any] = {"read_only": True, "mutated": False, "requested_app": app_query}
    if not app_query:
        reply = "Which app would you like to uninstall? Tell me its name and I'll check if it's installed. Nothing has been changed yet."
        return reply, data

    found = _find_installed_zero_root_app(base_dir, app_query)
    if found is None:
        reply = f"I couldn't find an installed app named '{app_query}', so there's nothing to uninstall. Nothing has been changed yet."
        return reply, data

    app_id = str(found["app_id"])
    app_name = str(found["name"])
    source = str(found["source"])
    state_hash = _hash_payload({"source": source, "app_id": app_id, "name": app_name})
    set_pending_proposal(
        base_dir,
        action="maintenance_app_uninstall",
        target_id=app_id,
        summary=f"uninstall {app_name}",
        meta={"state_hash": state_hash, "source": source, "app_id": app_id, "app_name": app_name, "query": app_query},
    )
    data["app"] = found
    data["proposed"] = True
    reply = (
        f"I found '{app_name}' installed in your local apps. "
        "Nothing has been changed yet — say yes to uninstall it (you'll see a confirmation dialog) or no to keep it."
    )
    return reply, data


def execute_app_delete_action(
    proposal: PendingProposal,
    base_dir: Path,
    *,
    confirm_fn: Callable[[str], bool] | None = None,
) -> dict[str, Any]:
    query = str(proposal.meta.get("query") or proposal.meta.get("app_name") or proposal.target_id or "")
    found = _find_installed_zero_root_app(base_dir, query)
    if found is None:
        return _stale_response(
            "app_delete_preview",
            "apps",
            f"'{query}' is no longer installed, so nothing was changed.",
        )
    cur_hash = _hash_payload({"source": found["source"], "app_id": found["app_id"], "name": found["name"]})
    if cur_hash != str(proposal.meta.get("state_hash") or ""):
        fresh_reply, fresh_data = preview_app_delete_action(f"uninstall {query}", base_dir)
        return _stale_response("app_delete_preview", "apps", fresh_reply, fresh_data)

    app_id = str(found["app_id"])
    app_name = str(found["name"])
    source = str(found["source"])
    ok, deny_msg = _verify_destructive_approval(
        "app_uninstall",
        app_id,
        f"Uninstall app '{app_name}' ({app_id})",
        confirm_fn,
    )
    if not ok:
        return {
            "ok": False,
            "intent": "app_delete_denied",
            "tab": "apps",
            "reply": deny_msg,
            "data": {"read_only": True, "mutated": False, "denied": True, "app_id": app_id},
        }

    if source == "forge":
        from sios.apps.forge import AppForge

        _, _, broker = _issue_scoped_token(base_dir, "app_remove", app_id)
        res = AppForge(home=base_dir).remove_app(app_id, broker=broker)
        if not res.get("ok"):
            reason = str(res.get("error") or res.get("reason") or "uninstall failed")
            return {
                "ok": False,
                "intent": "app_delete_execute",
                "tab": "apps",
                "reply": f"I couldn't uninstall '{app_name}' ({reason}). Nothing was changed.",
                "data": {"read_only": True, "mutated": False, **res},
            }
        return {
            "ok": True,
            "intent": "app_delete_execute",
            "tab": "apps",
            "reply": f"Uninstalled '{app_name}'.",
            "data": {"read_only": False, "mutated": True, "app_id": app_id, "app_name": app_name, **res},
        }

    if source == "maker":
        from sios.apps.maker import AppMaker

        removed, msg = AppMaker(root=base_dir / "apps").remove_app(app_id)
        if not removed:
            return {
                "ok": False,
                "intent": "app_delete_execute",
                "tab": "apps",
                "reply": f"I couldn't uninstall '{app_name}' ({msg}). Nothing was changed.",
                "data": {"read_only": True, "mutated": False, "app_id": app_id},
            }
        return {
            "ok": True,
            "intent": "app_delete_execute",
            "tab": "apps",
            "reply": f"Uninstalled '{app_name}'.",
            "data": {"read_only": False, "mutated": True, "app_id": app_id, "app_name": app_name},
        }

    from sios.core.everyday_controls import get_command_runner

    run = get_command_runner()
    rc, out = run(["flatpak", "uninstall", "--user", "-y", app_id])
    if rc != 0:
        return {
            "ok": False,
            "intent": "app_delete_execute",
            "tab": "apps",
            "reply": f"I couldn't uninstall '{app_name}' ({out or 'flatpak failed'}). Nothing was changed.",
            "data": {"read_only": True, "mutated": False, "app_id": app_id},
        }
    return {
        "ok": True,
        "intent": "app_delete_execute",
        "tab": "apps",
        "reply": f"Uninstalled '{app_name}'.",
        "data": {"read_only": False, "mutated": True, "app_id": app_id, "app_name": app_name, "source": "flatpak_user"},
    }


# ---------------------------------------------------------------------------
# 9. Offline sync queue
# ---------------------------------------------------------------------------


def _offline_queue_fingerprint(base_dir: Path) -> tuple[str, int, str, dict[str, Any]]:
    from sios.ui.backup_phone_api import get_offline_queue

    _, queue = get_offline_queue(base_dir)
    count = int(queue.get("count", queue.get("pending_count", 0)) or 0)
    mode = str(queue.get("mode") or "local")
    items = queue.get("items") if isinstance(queue.get("items"), list) else []
    ids = sorted(str(i.get("id") or i.get("kind") or "") for i in items if isinstance(i, dict))
    return _hash_payload({"count": count, "mode": mode, "ids": ids}), count, mode, queue


def preview_offline_sync_action(base_dir: Path) -> tuple[str, dict[str, Any]]:
    state_hash, count, mode, queue = _offline_queue_fingerprint(base_dir)
    data: dict[str, Any] = {"read_only": True, "mutated": False, "offline_queue": queue}
    if count == 0:
        reply = f"Your Offline Catch-Up Queue is empty (mode: {mode}), so there's nothing waiting to sync. Nothing has been changed yet."
        return reply, data
    if mode != "connected":
        reply = (
            f"You have {_plural(count, 'item')} waiting in your Offline Catch-Up Queue, "
            "but your PC is in Local mode so nothing is sent over the network. "
            "Switch to Connected mode when you want to sync them. Nothing has been changed yet."
        )
        return reply, data
    set_pending_proposal(
        base_dir,
        action="maintenance_offline_sync",
        target_id="offline_queue",
        summary=f"sync {_plural(count, 'queued offline item')}",
        meta={"state_hash": state_hash, "count": count, "mode": mode},
    )
    data["proposed"] = True
    reply = (
        f"You have {_plural(count, 'item')} waiting in your Offline Catch-Up Queue (Connected mode). "
        "Nothing has been changed yet — would you like me to sync them now? Just say yes or no."
    )
    return reply, data


def execute_offline_sync_action(proposal: PendingProposal, base_dir: Path) -> dict[str, Any]:
    from sios.ui.backup_phone_api import sync_offline_queue_gated

    cur_hash, count, mode, _ = _offline_queue_fingerprint(base_dir)
    if cur_hash != str(proposal.meta.get("state_hash") or ""):
        fresh_reply, fresh_data = preview_offline_sync_action(base_dir)
        return _stale_response("offline_sync_preview", "backup", fresh_reply, fresh_data)
    if count == 0 or mode != "connected":
        fresh_reply, fresh_data = preview_offline_sync_action(base_dir)
        return {"ok": False, "intent": "offline_sync_execute", "tab": "backup", "reply": fresh_reply, "data": fresh_data}

    cstore, tok, broker = _issue_scoped_token(base_dir, "offline_sync", "offline_queue")
    code, res = sync_offline_queue_gated(
        base_dir,
        confirmed=True,
        approval_token=tok,
        confirmation_store=cstore,
        permission_broker=broker,
    )
    if code != 200 or not res.get("ok"):
        reason = str(res.get("reason") or res.get("error") or "sync failed")
        return {
            "ok": False,
            "intent": "offline_sync_execute",
            "tab": "backup",
            "reply": f"I couldn't sync the offline queue ({reason}). Nothing was changed.",
            "data": {"read_only": True, "mutated": False, **res},
        }
    synced = int(res.get("synced", res.get("processed", count)) or 0)
    return {
        "ok": True,
        "intent": "offline_sync_execute",
        "tab": "backup",
        "reply": f"Synced {_plural(synced, 'item')} from your Offline Catch-Up Queue.",
        "data": {"read_only": False, "mutated": True, **res},
    }


# ---------------------------------------------------------------------------
# 10. Task plan undo
# ---------------------------------------------------------------------------


def _task_plan_undo_fingerprint(plan: dict[str, Any]) -> str:
    return _hash_payload(
        {
            "plan_id": str(plan.get("plan_id") or ""),
            "status": str(plan.get("status") or ""),
            "undo_available": bool(plan.get("undo_available")),
        }
    )


def preview_task_plan_undo_action(base_dir: Path) -> tuple[str, dict[str, Any]]:
    from sios.core.task_planner import list_recent_plans

    recent = list_recent_plans(limit=25, base_dir=base_dir)
    undoable = next((p for p in recent if p.get("undo_available")), None)
    if undoable is None:
        return (
            "There's no recent task plan available to undo right now. Nothing has been changed yet.",
            {"read_only": True, "mutated": False, "plan": None},
        )
    pid = str(undoable.get("plan_id") or "")
    goal = str(undoable.get("goal") or "your last plan")
    state_hash = _task_plan_undo_fingerprint(undoable)
    set_pending_proposal(
        base_dir,
        action="maintenance_task_plan_undo",
        target_id=pid,
        summary=f"undo plan '{goal}'",
        meta={"state_hash": state_hash, "plan_id": pid, "goal": goal},
    )
    reply = (
        f"I can undo your recent plan '{goal}'. "
        "Nothing has been changed yet — would you like me to undo it now? Just say yes or no."
    )
    return reply, {"read_only": True, "mutated": False, "plan": undoable, "proposed": True}


def execute_task_plan_undo_action(proposal: PendingProposal, base_dir: Path) -> dict[str, Any]:
    from sios.core.task_planner import list_recent_plans, undo_plan

    pid = str(proposal.meta.get("plan_id") or proposal.target_id or "")
    recent = list_recent_plans(limit=25, base_dir=base_dir)
    match = next((p for p in recent if str(p.get("plan_id") or "") == pid), None)
    if match is None or not match.get("undo_available") or _task_plan_undo_fingerprint(match) != str(proposal.meta.get("state_hash") or ""):
        fresh_reply, fresh_data = preview_task_plan_undo_action(base_dir)
        return _stale_response("task_plan_undo_preview", "", fresh_reply, fresh_data)

    res = undo_plan(pid, base_dir=base_dir)
    if not res.get("ok"):
        reason = str(res.get("summary") or res.get("error") or "undo failed")
        return {
            "ok": False,
            "intent": "task_plan_undo_execute",
            "tab": "",
            "reply": f"I couldn't undo that plan ({reason}). Nothing was changed.",
            "data": {"read_only": True, "mutated": False, **res},
        }
    return {
        "ok": True,
        "intent": "task_plan_undo_execute",
        "tab": "",
        "reply": strip_internal_ids(str(res.get("summary") or "Undid your recent plan.")),
        "data": {"read_only": False, "mutated": True, **res},
    }


# ---------------------------------------------------------------------------
# 11. Additional preview-only & status-invited actions
# ---------------------------------------------------------------------------


def preview_storage_cleanup_undo_action(base_dir: Path) -> tuple[str, dict[str, Any]]:
    from sios.core.storage_cleaner import list_trash_batches

    batches = list_trash_batches(base_dir)
    restorable = [b for b in batches if b.get("restorable")]
    if not restorable:
        return (
            "There are no recent storage cleanup batches waiting to be restored right now. Nothing has been changed yet.",
            {"read_only": True, "mutated": False, "trash_batches": batches},
        )
    latest = restorable[0]
    bid = str(latest.get("batch_id") or "")
    rcount = int(latest.get("restorable_count", 0) or 0)
    total_h = str(latest.get("total_human") or "")
    state_hash = _hash_payload({"batch_id": bid, "restorable_count": rcount})
    set_pending_proposal(
        base_dir,
        action="maintenance_storage_cleanup_undo",
        target_id=bid,
        summary=f"restore {_plural(rcount, 'cleaned file')}",
        meta={"state_hash": state_hash, "batch_id": bid},
    )
    reply = (
        f"I found a reversible storage cleanup batch with {_plural(rcount, 'file')} ({total_h}). "
        "Nothing has been changed yet — would you like me to put those files back? Just say yes or no."
    )
    return reply, {"read_only": True, "mutated": False, "latest_batch": latest, "trash_batches": batches, "proposed": True}


def execute_storage_cleanup_undo_action(proposal: PendingProposal, base_dir: Path) -> dict[str, Any]:
    from sios.core.storage_cleaner import list_trash_batches, undo_cleanup

    bid = str(proposal.meta.get("batch_id") or proposal.target_id or "")
    batches = list_trash_batches(base_dir)
    match = next((b for b in batches if str(b.get("batch_id") or "") == bid and b.get("restorable")), None)
    if match is None or _hash_payload({"batch_id": bid, "restorable_count": int(match.get("restorable_count", 0) or 0)}) != str(proposal.meta.get("state_hash") or ""):
        fresh_reply, fresh_data = preview_storage_cleanup_undo_action(base_dir)
        return _stale_response("storage_cleanup_undo_preview", "files", fresh_reply, fresh_data)
    res = undo_cleanup(bid, base_dir=base_dir)
    if not res.get("ok"):
        return {
            "ok": False,
            "intent": "storage_cleanup_undo_execute",
            "tab": "files",
            "reply": f"I couldn't restore those cleaned files ({res.get('error') or 'failed'}). Nothing was changed.",
            "data": {"read_only": True, "mutated": False, **res},
        }
    restored = len(res.get("restored") or [])
    return {
        "ok": True,
        "intent": "storage_cleanup_undo_execute",
        "tab": "files",
        "reply": f"Restored {_plural(restored, 'file')} from your last storage cleanup.",
        "data": {"read_only": False, "mutated": True, **res},
    }


def preview_rewind_hub_undo_action(base_dir: Path) -> tuple[str, dict[str, Any]]:
    from sios.core.rewind_hub import list_rewind_timeline

    hub = list_rewind_timeline(limit=10, base_dir=base_dir)
    latest = next((e for e in hub["entries"] if e.get("reversible")), None)
    if latest is None:
        return (
            "There's no recent reversible change to undo yet. Nothing was changed.",
            {"read_only": True, "mutated": False, "rewind_hub": hub, "latest_reversible": None},
        )
    eid = str(latest.get("entry_id") or latest.get("id") or "")
    label = str(latest.get("source_label") or "SiOS")
    summary = str(latest.get("summary") or "your last change")
    state_hash = _hash_payload({"id": eid, "summary": summary})
    set_pending_proposal(
        base_dir,
        action="maintenance_rewind_hub_undo",
        target_id=eid or "latest",
        summary=f"undo {summary}",
        meta={"state_hash": state_hash, "entry_id": eid},
    )
    reply = (
        f"Your latest reversible change is [{label}] {summary}. "
        "Nothing has been changed yet — would you like me to undo it? Just say yes or no."
    )
    return reply, {"read_only": True, "mutated": False, "rewind_hub": hub, "latest_reversible": latest, "proposed": True}


def execute_rewind_hub_undo_immediate(base_dir: Path) -> tuple[str, dict[str, Any]]:
    """Act-first rewind/undo for reversible changes (ADR 0187): executes immediately with no popup."""
    from sios.core.rewind_hub import apply_undo_last, list_rewind_timeline, preview_undo_last

    hub = list_rewind_timeline(limit=10, base_dir=base_dir)
    latest = next((e for e in hub["entries"] if e.get("reversible")), None)
    if latest is None:
        return (
            "There's no recent reversible change to undo yet. Nothing was changed.",
            {"read_only": True, "mutated": False, "rewind_hub": hub, "latest_reversible": None},
        )
    prev = preview_undo_last(base_dir=base_dir)
    tok = str(prev.get("confirm_token") or "")
    if not prev.get("ok") or not tok:
        return (
            str(prev.get("message") or "I couldn't prepare that undo. Nothing was changed."),
            {"read_only": True, "mutated": False, "rewind_hub": hub, **prev},
        )
    res = apply_undo_last(tok, base_dir=base_dir)
    if not res.get("ok"):
        return (
            str(res.get("message") or res.get("error") or "Couldn't undo that change. Nothing was changed."),
            {"read_only": True, "mutated": False, "rewind_hub": hub, **res},
        )
    label = str(latest.get("source_label") or "SiOS")
    summary = str(latest.get("summary") or "your last change")
    msg = strip_internal_ids(str(res.get("message") or f"Done — undid [{label}] {summary}."))
    return (
        msg,
        {"read_only": False, "mutated": True, "act_first": True, "rewind_hub": hub, "latest_reversible": latest, **res},
    )


def execute_rewind_hub_undo_action(proposal: PendingProposal, base_dir: Path) -> dict[str, Any]:
    from sios.core.rewind_hub import apply_undo_last, list_rewind_timeline, preview_undo_last

    hub = list_rewind_timeline(limit=10, base_dir=base_dir)
    latest = next((e for e in hub["entries"] if e.get("reversible")), None)
    if latest is None:
        fresh_reply, fresh_data = preview_rewind_hub_undo_action(base_dir)
        return _stale_response("rewind_hub_undo_preview", "rewind", fresh_reply, fresh_data)
    eid = str(latest.get("entry_id") or latest.get("id") or "")
    cur_hash = _hash_payload({"id": eid, "summary": str(latest.get("summary") or "your last change")})
    if cur_hash != str(proposal.meta.get("state_hash") or ""):
        fresh_reply, fresh_data = preview_rewind_hub_undo_action(base_dir)
        return _stale_response("rewind_hub_undo_preview", "rewind", fresh_reply, fresh_data)
    prev = preview_undo_last(base_dir=base_dir)
    tok = str(prev.get("confirm_token") or "")
    if not prev.get("ok") or not tok:
        return {
            "ok": False,
            "intent": "rewind_hub_undo_execute",
            "tab": "rewind",
            "reply": str(prev.get("message") or "I couldn't prepare that undo. Nothing was changed."),
            "data": {"read_only": True, "mutated": False, **prev},
        }
    res = apply_undo_last(tok, base_dir=base_dir)
    if not res.get("ok"):
        return {
            "ok": False,
            "intent": "rewind_hub_undo_execute",
            "tab": "rewind",
            "reply": str(res.get("message") or res.get("error") or "Couldn't undo that change. Nothing was changed."),
            "data": {"read_only": True, "mutated": False, **res},
        }
    return {
        "ok": True,
        "intent": "rewind_hub_undo_execute",
        "tab": "rewind",
        "reply": strip_internal_ids(str(res.get("message") or "Undid your last change.")),
        "data": {"read_only": False, "mutated": True, **res},
    }


def execute_focus_shield_start_action(proposal: PendingProposal, base_dir: Path) -> dict[str, Any]:
    from sios.core.focus_shield import start_focus_session

    mins = int(proposal.meta.get("minutes", 25) or 25)
    preset = str(proposal.meta.get("preset") or "quiet")
    res = start_focus_session(minutes=mins, preset=preset, base_dir=base_dir)
    if not res.get("ok"):
        return {
            "ok": False,
            "intent": "focus_shield_start",
            "tab": "rewind",
            "reply": str(res.get("summary") or "Couldn't start Focus Shield. Nothing was changed."),
            "data": {"read_only": True, "mutated": False, **res},
        }
    return {
        "ok": True,
        "intent": "focus_shield_start",
        "tab": "rewind",
        "reply": str(res.get("summary") or f"Focus Shield is on for {mins} minutes ({preset} preset)."),
        "data": {"read_only": False, "mutated": True, **res},
    }


def execute_helper_toggle_action(proposal: PendingProposal, base_dir: Path) -> dict[str, Any]:
    from sios.ui.helper_recipes_api import update_helper_settings

    want_enabled = bool(proposal.meta.get("target_enabled", True))
    code, res = update_helper_settings(base_dir, {"enabled": want_enabled})
    if code != 200 or not res.get("ok"):
        return {
            "ok": False,
            "intent": "manual_helper_toggle",
            "tab": "rewind",
            "reply": "I couldn't update the Manual Mode Helper setting. Nothing was changed.",
            "data": {"read_only": True, "mutated": False, **res},
        }
    state = "on" if want_enabled else "off"
    return {
        "ok": True,
        "intent": "manual_helper_toggle",
        "tab": "rewind",
        "reply": f"Manual Mode Helper is now {state}. It stays 100% local and never uploads screenshots.",
        "data": {"read_only": False, "mutated": True, **res},
    }


def execute_journal_undo_action(proposal: PendingProposal, base_dir: Path) -> dict[str, Any]:
    from sios.ui.quick_journal_api import journal_snapshot, undo_journal_entry

    eid = str(proposal.meta.get("entry_id") or proposal.target_id or "")
    snap = journal_snapshot(base_dir, limit=10)
    entries = snap.get("entries") or []
    match = next((e for e in entries if str(e.get("id") or "") == eid and e.get("undoable") and not e.get("undone")), None)
    if match is None:
        return _stale_response(
            "action_journal_status",
            "rewind",
            "That action is no longer available to undo, so nothing was changed.",
        )
    cstore, tok, broker = _issue_scoped_token(base_dir, "journal_undo", eid)
    code, res = undo_journal_entry(
        base_dir,
        {"entry_id": eid, "confirmed": True, "approval_token": tok},
        confirmation_store=cstore,
        permission_broker=broker,
    )
    if code != 200 or not res.get("ok"):
        return {
            "ok": False,
            "intent": "action_journal_undo",
            "tab": "rewind",
            "reply": str(res.get("reason") or res.get("error") or "I couldn't undo that action. Nothing was changed."),
            "data": {"read_only": True, "mutated": False, **res},
        }
    return {
        "ok": True,
        "intent": "action_journal_undo",
        "tab": "rewind",
        "reply": f"Undid: {match.get('description') or 'your last action'}.",
        "data": {"read_only": False, "mutated": True, **res},
    }


MAINTENANCE_CONFIRM_ACTIONS: frozenset[str] = frozenset(
    {
        "maintenance_memory_wipe",
        "maintenance_files_cleanup",
        "maintenance_file_recovery",
        "maintenance_rewind_restore",
        "maintenance_backup_run",
        "maintenance_clipboard_clear",
        "maintenance_self_improve_rollback",
        "maintenance_app_uninstall",
        "maintenance_offline_sync",
        "maintenance_task_plan_undo",
        "maintenance_storage_cleanup_undo",
        "maintenance_rewind_hub_undo",
        "maintenance_focus_shield_start",
        "maintenance_helper_toggle",
        "maintenance_journal_undo",
    }
)


def execute_maintenance_proposal(
    proposal: PendingProposal,
    base_dir: Path,
    *,
    confirm_fn: Callable[[str], bool] | None = None,
) -> dict[str, Any]:
    """Dispatch one confirmed maintenance/recovery proposal."""
    action = proposal.action
    if action == "maintenance_memory_wipe":
        return execute_memory_wipe_action(proposal, base_dir, confirm_fn=confirm_fn)
    if action == "maintenance_files_cleanup":
        return execute_files_cleanup_action(proposal, base_dir)
    if action == "maintenance_file_recovery":
        return execute_file_recovery_action(proposal, base_dir)
    if action == "maintenance_rewind_restore":
        return execute_rewind_restore_action(proposal, base_dir, confirm_fn=confirm_fn)
    if action == "maintenance_backup_run":
        return execute_backup_run_action(proposal, base_dir)
    if action == "maintenance_clipboard_clear":
        return execute_clipboard_clear_action(proposal, base_dir)
    if action == "maintenance_self_improve_rollback":
        return execute_self_improve_rollback_action(proposal, base_dir, confirm_fn=confirm_fn)
    if action == "maintenance_app_uninstall":
        return execute_app_delete_action(proposal, base_dir, confirm_fn=confirm_fn)
    if action == "maintenance_offline_sync":
        return execute_offline_sync_action(proposal, base_dir)
    if action == "maintenance_task_plan_undo":
        return execute_task_plan_undo_action(proposal, base_dir)
    if action == "maintenance_storage_cleanup_undo":
        return execute_storage_cleanup_undo_action(proposal, base_dir)
    if action == "maintenance_rewind_hub_undo":
        return execute_rewind_hub_undo_action(proposal, base_dir)
    if action == "maintenance_focus_shield_start":
        return execute_focus_shield_start_action(proposal, base_dir)
    if action == "maintenance_helper_toggle":
        return execute_helper_toggle_action(proposal, base_dir)
    if action == "maintenance_journal_undo":
        return execute_journal_undo_action(proposal, base_dir)
    return {
        "ok": False,
        "intent": "pending_confirm_unknown",
        "tab": "",
        "reply": "Nothing was changed.",
        "data": {"read_only": True, "mutated": False},
    }
