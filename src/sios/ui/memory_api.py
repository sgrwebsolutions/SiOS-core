"""Modular Breath Evolved API for Local SQLite FTS5 Adaptive Memory & Habits (ADR 0085).

Provides:
- GET /api/memory/live: live counts, recent items, detected habits, signed bundle readiness.
- GET /api/memory/search?q=...: local FTS5 search over learned preferences & workflows.
- POST /api/memory/export: creates and verifies a KeySealManager Ed25519-signed bundle.
- POST /api/memory/import: fail-closed PermissionBroker + WebConfirmationStore gated import.
- DELETE /api/memory/item/<item_id>: fail-closed gated deletion with Rewind checkpoint.
- POST /api/memory/clear: fail-closed gated full clear with Rewind checkpoint.
"""

from __future__ import annotations

from datetime import datetime, timezone
import os
from pathlib import Path
import re
import sqlite3
from typing import Any

from sios.memory.adaptive import (
    AdaptiveMemoryStore,
    BundleVerificationError,
    HabitLearner,
    KnowledgeTransfer,
    SecretRejectedError,
)
from sios.rewind.store import RewindStore
from sios.security.web_confirm import make_scoped_approval_broker

_ITEM_ID_RE = re.compile(r"^[a-zA-Z0-9._-]{1,80}$")


def _bundles_dir(base_dir: Path) -> Path:
    d = Path(base_dir).resolve() / "memory_bundles"
    d.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(d, 0o700)
    except OSError:
        pass
    return d


def _create_memory_rewind_checkpoint(base_dir: Path, label: str, reason: str) -> str:
    """Take a local Rewind snapshot of the adaptive memory store before destructive changes."""
    try:
        rewind_root = Path(base_dir).resolve() / "rewind"
        store = RewindStore(rewind_root)
        mem_root = Path(base_dir).resolve()
        snap = store.create_snapshot(
            {"memory": mem_root},
            trigger="pre_memory_mutation",
            label=label[:80],
            extra={"reason": reason[:160]},
        )
        return str(snap.id)
    except (OSError, ValueError, RuntimeError):
        return ""


def _require_confirmed_action(
    base_dir: Path,
    *,
    action: str,
    target: str,
    description: str,
    confirmed: bool,
    approval_token: str | None,
    confirmation_store: Any,
    permission_broker: Any,
    args: dict[str, Any],
) -> tuple[int, dict[str, Any]] | None:
    tok = (approval_token or "").strip()
    if not tok:
        return 403, {
            "ok": False,
            "error": "approval_token_required",
            "reason": (
                "Blind confirmed=true calls are rejected. Complete interactive two-step "
                f"confirmation to obtain a single-use approval_token for {action}."
            ),
            "requires_confirm": True,
        }
    if not confirmed:
        return 403, {
            "ok": False,
            "error": "permission_denied",
            "reason": f"Explicit confirmation (confirmed=true) is required for {action}.",
            "requires_confirm": True,
        }
    if confirmation_store is None or not confirmation_store.consume_approval(tok, action, target):
        return 403, {
            "ok": False,
            "error": "invalid_approval_token",
            "reason": (
                "Approval token is invalid, expired, already used, or bound to a "
                "different action/target."
            ),
            "requires_confirm": True,
        }
    broker = make_scoped_approval_broker(base_dir, base_broker=permission_broker)
    decision = broker.authorize(action, "confirm", args, description)
    if not decision.allowed:
        return 403, {
            "ok": False,
            "error": "permission_denied",
            "reason": decision.reason,
            "requires_confirm": decision.requires_confirm,
        }
    return None


def get_memory_live(base_dir: Path) -> tuple[int, dict[str, Any]]:
    """GET /api/memory/live — live adaptive memory counts, entries, habits, and bundle readiness."""
    store = AdaptiveMemoryStore(base_dir=base_dir)
    stats = store.stats()
    items = [it.to_dict() for it in store.list_items(limit=30)]
    habits = [h.to_dict() for h in HabitLearner(store).detect()]
    kt = KnowledgeTransfer(base_dir=base_dir)
    bdir = _bundles_dir(base_dir)
    bundles = sorted(bdir.glob("*.sios-knowledge.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    last_bundle: dict[str, Any] | None = None
    if bundles:
        latest = bundles[0]
        ver = kt.verify_bundle(latest)
        last_bundle = {
            "path": str(latest),
            "filename": latest.name,
            "verified": bool(ver.get("verified")),
            "content_sha256": str(ver.get("content_sha256") or ""),
            "exported_at": str(ver.get("exported_at") or ""),
        }
    return 200, {
        "ok": True,
        "local_only": True,
        "secret_scrubber_active": True,
        "stats": stats,
        "items": items,
        "habits": habits,
        "knowledge_transfer": {
            "ready": True,
            "model_agnostic": True,
            "key_status": kt.key_status(),
            "bundle_count": len(bundles),
            "last_bundle": last_bundle,
        },
    }


def search_memory_live(
    base_dir: Path,
    query: str,
    *,
    kind: str | None = None,
    limit: int = 25,
) -> tuple[int, dict[str, Any]]:
    """GET /api/memory/search?q=... — local FTS5 search over learned preferences & workflows."""
    store = AdaptiveMemoryStore(base_dir=base_dir)
    matches = [it.to_dict() for it in store.search(query, kind=kind, limit=limit)]
    return 200, {
        "ok": True,
        "query": (query or "").strip(),
        "count": len(matches),
        "items": matches,
    }


def export_memory_bundle(
    base_dir: Path,
    *,
    source_model: str = "",
    filename: str = "",
) -> tuple[int, dict[str, Any]]:
    """POST /api/memory/export — export and verify a signed local knowledge transfer bundle."""
    store = AdaptiveMemoryStore(base_dir=base_dir)
    kt = KnowledgeTransfer(base_dir=base_dir)
    bdir = _bundles_dir(base_dir)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    clean_name = re.sub(r"[^a-zA-Z0-9._-]", "_", (filename or "").strip())
    if clean_name and not clean_name.endswith(".sios-knowledge.json"):
        clean_name = f"{clean_name}.sios-knowledge.json"
    out_path = bdir / (clean_name or f"knowledge_{stamp}.sios-knowledge.json")
    try:
        exported = kt.export_bundle(store, out_path, source_model=source_model)
    except (SecretRejectedError, OSError, sqlite3.Error, ValueError) as exc:
        return 400, {"ok": False, "error": "export_failed", "reason": str(exc)}
    check = kt.verify_bundle(out_path, require_local_key=True)
    if not check.get("verified"):
        return 500, {
            "ok": False,
            "error": "self_verification_failed",
            "reason": str(check.get("reason") or "Verification failed"),
        }
    return 200, {
        "ok": True,
        "bundle_path": exported["bundle_path"],
        "filename": out_path.name,
        "content_sha256": exported["content_sha256"],
        "public_key_b64": exported["public_key_b64"],
        "key_backend": exported["key_backend"],
        "item_count": exported["item_count"],
        "habit_count": exported["habit_count"],
        "signature_verified": True,
    }


def import_memory_bundle_gated(
    base_dir: Path,
    *,
    bundle_path: str,
    confirmed: bool = False,
    permission_broker: Any = None,
    approval_token: str | None = None,
    confirmation_store: Any = None,
    target_model: str = "",
) -> tuple[int, dict[str, Any]]:
    """POST /api/memory/import — fail-closed gated signed knowledge bundle import."""
    raw_path = (bundle_path or "").strip()
    if not raw_path or "\x00" in raw_path:
        return 400, {"ok": False, "error": "invalid_bundle_path", "reason": "Provide a valid bundle path."}
    resolved = Path(os.path.realpath(os.path.expanduser(raw_path)))
    if not resolved.is_file():
        return 404, {"ok": False, "error": "bundle_not_found", "reason": "Knowledge bundle not found."}
    denied = _require_confirmed_action(
        base_dir,
        action="memory_import",
        target=str(resolved),
        description=f"import signed knowledge bundle {resolved.name}",
        confirmed=confirmed,
        approval_token=approval_token,
        confirmation_store=confirmation_store,
        permission_broker=permission_broker,
        args={"bundle_path": str(resolved)},
    )
    if denied is not None:
        return denied
    store = AdaptiveMemoryStore(base_dir=base_dir)
    kt = KnowledgeTransfer(base_dir=base_dir)
    rewind_id = _create_memory_rewind_checkpoint(
        base_dir, label=f"pre_memory_import_{resolved.stem}", reason="Before importing knowledge bundle"
    )
    try:
        result = kt.import_bundle(store, resolved, target_model=target_model)
    except BundleVerificationError as exc:
        return 400, {"ok": False, "error": "bundle_verification_failed", "reason": str(exc)}
    result["rewind_snapshot_id"] = rewind_id
    return 200, result


def delete_memory_item_gated(
    base_dir: Path,
    *,
    item_id: str,
    confirmed: bool = False,
    permission_broker: Any = None,
    approval_token: str | None = None,
    confirmation_store: Any = None,
) -> tuple[int, dict[str, Any]]:
    """DELETE /api/memory/item/<item_id> — fail-closed gated single-item forget with Rewind."""
    clean_id = (item_id or "").strip()
    if not _ITEM_ID_RE.match(clean_id):
        return 400, {"ok": False, "error": "invalid_item_id", "reason": "Invalid memory item id."}
    denied = _require_confirmed_action(
        base_dir,
        action="memory_delete",
        target=clean_id,
        description=f"forget adaptive memory item {clean_id}",
        confirmed=confirmed,
        approval_token=approval_token,
        confirmation_store=confirmation_store,
        permission_broker=permission_broker,
        args={"item_id": clean_id},
    )
    if denied is not None:
        return denied
    store = AdaptiveMemoryStore(base_dir=base_dir)
    if store.get_item(clean_id) is None:
        return 404, {"ok": False, "error": "item_not_found", "reason": f"Memory item {clean_id!r} not found."}
    rewind_id = _create_memory_rewind_checkpoint(
        base_dir, label=f"pre_forget_{clean_id}", reason=f"Before forgetting memory item {clean_id}"
    )
    deleted = store.delete_item(clean_id)
    return 200, {
        "ok": True,
        "deleted": bool(deleted),
        "item_id": clean_id,
        "rewind_snapshot_id": rewind_id,
    }


def clear_memory_gated(
    base_dir: Path,
    *,
    confirmed: bool = False,
    permission_broker: Any = None,
    approval_token: str | None = None,
    confirmation_store: Any = None,
) -> tuple[int, dict[str, Any]]:
    """POST /api/memory/clear — fail-closed gated full clear with Rewind checkpoint."""
    denied = _require_confirmed_action(
        base_dir,
        action="memory_clear",
        target="adaptive_memory",
        description="clear all local adaptive memory items and usage events",
        confirmed=confirmed,
        approval_token=approval_token,
        confirmation_store=confirmation_store,
        permission_broker=permission_broker,
        args={"scope": "adaptive_memory"},
    )
    if denied is not None:
        return denied
    store = AdaptiveMemoryStore(base_dir=base_dir)
    rewind_id = _create_memory_rewind_checkpoint(
        base_dir, label="pre_memory_clear", reason="Before clearing local adaptive memory"
    )
    cleared = store.clear_all()
    return 200, {
        "ok": True,
        "cleared": True,
        "items_cleared": cleared["items_cleared"],
        "events_cleared": cleared["events_cleared"],
        "rewind_snapshot_id": rewind_id,
    }
