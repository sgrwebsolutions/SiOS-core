"""Modular Self-Improvement Lab, Safe Signed Updates & Manual-Mode Helper API (ADR 0086).

Provides honest, live, fail-closed endpoints for Breath Evolved's Self-Improve tab:
- GET  /api/self-improve/live
- POST /api/self-improve/settings   (blocks safety-invariant bypass & local-mode Ants share)
- POST /api/self-improve/cycle      (PermissionBroker + WebConfirmationStore gated)
- POST /api/self-improve/rollback   (PermissionBroker + WebConfirmationStore gated)
- GET  /api/updates/status
- POST /api/updates/verify          (read-only symlink-safe Ed25519 + SHA-256 verification)
- GET  /api/helper/status
- POST /api/helper/toggle

Invariants:
- Python 3.10+ AST compatible, 0 unused imports, modular functions (<= 250 lines).
- Zero fake numbers: all telemetry, ledger entries, pain points, trust roots, and helper stats
  come directly from real on-disk stores and runtime subsystems.
- Blind confirmed=true calls without a valid single-use action+target-bound approval_token
  are rejected with HTTP 403.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict
import json
import os
from pathlib import Path
import shutil
from typing import Any, Iterator

from sios import __version__
from sios.helper.detector import (
    load_helper_profile,
    load_helper_settings,
    save_helper_settings,
)
from sios.helper.flow import helper_privacy_receipt_section
from sios.rewind.store import RewindStore
from sios.security.web_confirm import make_scoped_approval_broker
from sios.self_improve.apply import rollback_last_improvement
from sios.self_improve.journal import (
    load_improve_settings,
    load_pending,
    read_journal,
    update_improve_settings,
)
from sios.self_improve.loop import SelfImprovementLoop
from sios.self_improve.observe import TelemetryStore
from sios.self_improve.propose import check_rate_limit
from sios.ui.files_api import is_forbidden_secret_path, validate_safe_path
from sios.updates.engine import UpdateEngine
from sios.updates.tuf import TUFVerifier, UpdateUnit

from sios.ui.home_scope import HOME_LOCK as _HOME_LOCK  # shared across UI modules

_ALLOWED_SETTINGS_KEYS = frozenset({"paused", "approval_required", "share_via_ants"})
_FORBIDDEN_SAFETY_KEYS = frozenset(
    {
        "disable_sandbox",
        "bypass_sandbox",
        "skip_sandbox",
        "disable_guard",
        "bypass_guard",
        "disable_protected_guard",
        "allow_protected_edits",
        "skip_watchdog",
        "disable_watchdog",
        "disable_invariants",
        "bypass_invariants",
        "auto_approve_all",
    }
)


@contextmanager
def _scoped_sios_home(base_dir: Path) -> Iterator[Path]:
    """Bind SIOS_HOME to base_dir for thread-safe isolated state access."""
    resolved = Path(base_dir).resolve()
    resolved.mkdir(parents=True, exist_ok=True)
    with _HOME_LOCK:
        prev = os.environ.get("SIOS_HOME")
        os.environ["SIOS_HOME"] = str(resolved)
        try:
            yield resolved
        finally:
            if prev is None:
                os.environ.pop("SIOS_HOME", None)
            else:
                os.environ["SIOS_HOME"] = prev


def _read_mode(base_dir: Path) -> str:
    """Read current privacy mode ('local' or 'connected') from base_dir config."""
    cfg_path = Path(base_dir).resolve() / "config.json"
    if cfg_path.is_file():
        try:
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                mode = str(raw.get("mode") or "local").strip().lower()
                if mode in ("local", "connected"):
                    return mode
        except (OSError, json.JSONDecodeError, ValueError):
            pass
    return "local"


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
    """Enforce single-use WebConfirmationStore token + fail-closed PermissionBroker."""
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
            "requires_confirm": True,
        }
    return None


def _find_rollback_target(entries: list[Any], base_dir: Path) -> dict[str, Any] | None:
    """Find the most recent applied self-improvement that has not yet been rolled back."""
    rolled_ids = {
        e.snapshot_id
        for e in entries
        if e.decision in {"rolled_back", "auto_rolled_back"} and e.snapshot_id
    }
    snap_dir = Path(base_dir).resolve() / "improve" / "snapshots"
    for entry in reversed(entries):
        if entry.decision == "applied" and entry.snapshot_id and entry.snapshot_id not in rolled_ids:
            snap_exists = (snap_dir / str(entry.snapshot_id)).is_dir()
            return {
                "id": entry.id,
                "title": entry.title,
                "timestamp": entry.timestamp,
                "snapshot_id": entry.snapshot_id,
                "snapshot_present": snap_exists,
            }
    return None


def get_self_improve_live(base_dir: Path) -> tuple[int, dict[str, Any]]:
    """GET /api/self-improve/live — real status from src/sios/self_improve/."""
    mode = _read_mode(base_dir)
    with _scoped_sios_home(base_dir) as resolved:
        settings = load_improve_settings()
        entries = read_journal(limit=30)
        pending = load_pending()
        pain_points = TelemetryStore().detect_pain_points()
        rate_ok, rate_reason = check_rate_limit()
        bwrap_path = shutil.which("bwrap") or ""
        rb_target = _find_rollback_target(entries, resolved)

    return 200, {
        "ok": True,
        "mode": mode,
        "active": not settings.paused,
        "settings": settings.to_dict(),
        "cooldown": {
            "allowed": bool(rate_ok),
            "reason": str(rate_reason),
            "cooldown_minutes": int(settings.cooldown_minutes),
            "max_cycles_per_hour": int(settings.max_cycles_per_hour),
        },
        "sandbox": {
            "backend": "bwrap",
            "available": bool(bwrap_path),
            "path": bwrap_path,
            "fail_closed": True,
        },
        "safety_invariants": {
            "protected_core_guard": True,
            "watchdog_auto_rollback": True,
            "sandbox_mandatory": True,
        },
        "rollback_ready": bool(rb_target and rb_target.get("snapshot_present")),
        "rollback_target": rb_target,
        "pending_count": len(pending),
        "pain_points": [asdict(p) for p in pain_points],
        "history_count": len(entries),
        "history": [e.to_dict() for e in reversed(entries)],
    }


def update_self_improve_settings_api(
    base_dir: Path,
    updates: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    """POST /api/self-improve/settings — atomic updates with fail-closed safety guards."""
    if not isinstance(updates, dict) or not updates:
        return 400, {
            "ok": False,
            "error": "invalid_settings_payload",
            "reason": "Provide at least one setting (paused, approval_required, share_via_ants).",
        }

    for key in updates:
        low_key = str(key).strip().lower()
        if low_key in _FORBIDDEN_SAFETY_KEYS or "bypass" in low_key or "disable_" in low_key:
            return 403, {
                "ok": False,
                "error": "safety_invariant_immutable",
                "reason": f"Safety invariant '{key}' cannot be disabled.",
            }
        if key not in _ALLOWED_SETTINGS_KEYS:
            return 400, {
                "ok": False,
                "error": "unsupported_setting",
                "reason": f"Setting '{key}' is not configurable via this endpoint.",
            }

    mode = _read_mode(base_dir)
    if updates.get("share_via_ants") is True and mode == "local":
        return 403, {
            "ok": False,
            "error": "ants_share_blocked_in_local_mode",
            "reason": "Sharing self-improvements via Ants is hard-blocked in Local mode.",
            "mode": mode,
        }

    clean: dict[str, bool] = {}
    for key in _ALLOWED_SETTINGS_KEYS:
        if key in updates:
            val = updates[key]
            if not isinstance(val, bool):
                return 400, {
                    "ok": False,
                    "error": "invalid_setting_type",
                    "reason": f"Setting '{key}' must be a boolean.",
                }
            clean[key] = val

    with _scoped_sios_home(base_dir):
        saved = update_improve_settings(**clean)

    return 200, {
        "ok": True,
        "mode": mode,
        "active": not saved.paused,
        "settings": saved.to_dict(),
    }


def run_self_improve_cycle_gated(
    base_dir: Path,
    *,
    confirmed: bool,
    approval_token: str | None,
    confirmation_store: Any,
    permission_broker: Any,
) -> tuple[int, dict[str, Any]]:
    """POST /api/self-improve/cycle — fail-closed gated sandboxed self-improvement cycle."""
    denied = _require_confirmed_action(
        base_dir,
        action="self_improve_cycle",
        target="self_improve_lab",
        description="Run one sandboxed self-improvement cycle",
        confirmed=confirmed,
        approval_token=approval_token,
        confirmation_store=confirmation_store,
        permission_broker=permission_broker,
        args={"action": "self_improve_cycle"},
    )
    if denied is not None:
        return denied

    with _scoped_sios_home(base_dir) as resolved:
        settings = load_improve_settings()
        if settings.paused:
            return 200, {
                "ok": True,
                "status": "deferred",
                "reason": "Self-improvement is paused by user.",
                "candidate_id": None,
                "title": "",
            }
        loop = SelfImprovementLoop(home=resolved)
        result = loop.run_once(force=True, approved=True)

    payload = result.to_dict()
    return 200, {
        "ok": True,
        "status": payload.get("status", "no_candidates"),
        "candidate_id": payload.get("candidate_id"),
        "title": payload.get("title", ""),
        "reason": payload.get("reason", ""),
        "result": payload,
    }


def rollback_self_improve_gated(
    base_dir: Path,
    *,
    confirmed: bool,
    approval_token: str | None,
    confirmation_store: Any,
    permission_broker: Any,
    lang: str = "en",
) -> tuple[int, dict[str, Any]]:
    """POST /api/self-improve/rollback — fail-closed gated rollback of last improvement."""
    denied = _require_confirmed_action(
        base_dir,
        action="self_improve_rollback",
        target="last_improvement",
        description="Roll back the last applied self-improvement",
        confirmed=confirmed,
        approval_token=approval_token,
        confirmation_store=confirmation_store,
        permission_broker=permission_broker,
        args={"action": "self_improve_rollback"},
    )
    if denied is not None:
        return denied

    with _scoped_sios_home(base_dir):
        ok, msg = rollback_last_improvement(lang=lang)

    return 200, {
        "ok": True,
        "rolled_back": bool(ok),
        "message": str(msg),
    }


def _inspect_trusted_root(base_dir: Path) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Inspect anchored Ed25519 TUF root metadata on disk without modifying anything."""
    upd_dir = Path(base_dir).resolve() / "updates"
    candidates = [upd_dir / "trusted_root.json", upd_dir / "root.json"]
    for p in candidates:
        if p.is_file() and not p.is_symlink():
            try:
                raw = json.loads(p.read_text(encoding="utf-8"))
                signed = raw.get("signed") if isinstance(raw, dict) else None
                sigs = raw.get("signatures") if isinstance(raw, dict) else None
                if (
                    isinstance(signed, dict)
                    and signed.get("role") == "root"
                    and isinstance(signed.get("keys"), dict)
                    and isinstance(signed.get("roles"), dict)
                    and isinstance(sigs, list)
                    and len(sigs) >= 1
                ):
                    return raw, {
                        "ready": True,
                        "path": str(p),
                        "version": int(signed.get("version", 0)),
                        "keys_count": len(signed["keys"]),
                        "expires": str(signed.get("expires", "")),
                    }
            except (OSError, json.JSONDecodeError, ValueError, TypeError):
                continue
    return None, {
        "ready": False,
        "path": str(upd_dir / "trusted_root.json"),
        "version": 0,
        "keys_count": 0,
        "expires": "",
    }


def _list_staged_bundles(base_dir: Path) -> list[dict[str, Any]]:
    """List staged update bundle JSON files under base_dir/updates/staged."""
    staged_dir = Path(base_dir).resolve() / "updates" / "staged"
    if not staged_dir.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for p in sorted(staged_dir.glob("*.json")):
        if p.is_symlink() or not p.is_file():
            continue
        try:
            st = p.stat()
            out.append(
                {
                    "name": p.name,
                    "path": str(p.resolve()),
                    "size_bytes": int(st.st_size),
                }
            )
        except OSError:
            continue
    return out


def get_updates_status(base_dir: Path) -> tuple[int, dict[str, Any]]:
    """GET /api/updates/status — live Safe Signed Updates state."""
    mode = _read_mode(base_dir)
    resolved = Path(base_dir).resolve()
    with _scoped_sios_home(resolved):
        eng = UpdateEngine(apply_root=resolved / "applied_updates")
        proofs = eng._load_proofs()
        gov_mode = eng.governance.mode
        prefs = eng.prefs.to_dict()

    _, trust_info = _inspect_trusted_root(resolved)
    staged = _list_staged_bundles(resolved)
    try:
        snaps = RewindStore(resolved / "rewind").load_index()
        snap_count = len(snaps)
    except (OSError, ValueError):
        snap_count = 0

    return 200, {
        "ok": True,
        "current_version": str(__version__),
        "mode": mode,
        "network_fetch_allowed": mode == "connected",
        "governance_mode": gov_mode,
        "preferences": prefs,
        "ed25519_trust": trust_info,
        "staged": {
            "count": len(staged),
            "bundles": staged,
        },
        "applied_proofs_count": len(proofs),
        "rollback": {
            "rewind_ready": True,
            "rewind_snapshots": snap_count,
            "ab_slot_support": True,
        },
    }


def _resolve_bundle_file(
    base_dir: Path,
    bundle_path: str,
    *,
    user_root: Path | None = None,
) -> tuple[int, Path | None, str]:
    """Resolve and validate a bundle path safely (symlink-safe, no secret folders)."""
    resolved_base = Path(base_dir).resolve()
    raw = (bundle_path or "").strip()
    if not raw:
        staged = _list_staged_bundles(resolved_base)
        if not staged:
            return 404, None, "No staged update bundle found to verify."
        raw = staged[0]["path"]

    candidate_raw = Path(raw)
    if candidate_raw.is_symlink():
        return 403, None, "Symlink update bundle paths are rejected fail-closed."

    blocked, reason = is_forbidden_secret_path(raw, base_dir=resolved_base)
    if blocked:
        return 403, None, f"Forbidden bundle path: {reason}"

    code, resolved_path, err = validate_safe_path(raw, base_dir=resolved_base, must_exist=True, expect_dir=False)
    if code != 200 or resolved_path is None:
        return code, None, err

    # Ensure bundle stays within base_dir or explicit user_root
    allowed_roots = [resolved_base]
    if user_root is not None:
        allowed_roots.append(Path(user_root).resolve())
    in_scope = False
    for root in allowed_roots:
        try:
            resolved_path.relative_to(root)
            in_scope = True
            break
        except ValueError:
            continue
    if not in_scope:
        return 403, None, "Update bundle path must reside inside the SiOS workspace or user root."

    return 200, resolved_path, "ok"


def verify_update_bundle_api(
    base_dir: Path,
    *,
    bundle_path: str = "",
    user_root: Path | None = None,
) -> tuple[int, dict[str, Any]]:
    """POST /api/updates/verify — read-only Ed25519 TUF + SHA-256 verification."""
    resolved_base = Path(base_dir).resolve()
    code, target_path, err = _resolve_bundle_file(resolved_base, bundle_path, user_root=user_root)
    if code != 200 or target_path is None:
        return code, {
            "ok": False,
            "verified": False,
            "error": "bundle_path_rejected",
            "reason": err,
        }

    trusted_root, trust_info = _inspect_trusted_root(resolved_base)
    if trusted_root is None:
        return 403, {
            "ok": False,
            "verified": False,
            "error": "trusted_root_missing",
            "reason": "No anchored Ed25519 trusted_root.json found on disk; failing closed.",
            "ed25519_trust": trust_info,
        }

    try:
        bundle = json.loads(target_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return 400, {
            "ok": False,
            "verified": False,
            "error": "invalid_bundle_json",
            "reason": f"Could not parse update bundle JSON: {exc}",
        }

    if not isinstance(bundle, dict):
        return 400, {
            "ok": False,
            "verified": False,
            "error": "invalid_bundle_format",
            "reason": "Update bundle must be a JSON object.",
        }

    ts_meta = bundle.get("timestamp")
    sn_meta = bundle.get("snapshot")
    tg_meta = bundle.get("targets")
    unit_raw = bundle.get("unit")
    if not all(isinstance(x, dict) for x in (ts_meta, sn_meta, tg_meta, unit_raw)):
        return 400, {
            "ok": False,
            "verified": False,
            "error": "incomplete_bundle",
            "reason": "Bundle must contain signed timestamp, snapshot, targets, and unit objects.",
        }

    try:
        unit = UpdateUnit.from_dict(unit_raw)
    except (TypeError, KeyError, ValueError) as exc:
        return 400, {
            "ok": False,
            "verified": False,
            "error": "invalid_update_unit",
            "reason": f"Malformed update unit: {exc}",
        }

    try:
        verifier = TUFVerifier(trusted_root)
        ok, proof, reason = verifier.verify_bundle(
            timestamp_meta=ts_meta,
            snapshot_meta=sn_meta,
            targets_meta=tg_meta,
            unit=unit,
        )
    except (KeyError, ValueError, TypeError) as exc:
        return 403, {
            "ok": False,
            "verified": False,
            "error": "verification_failed",
            "reason": f"TUF verification failed closed: {exc}",
        }

    if not ok:
        return 403, {
            "ok": False,
            "verified": False,
            "error": "signature_or_hash_failed",
            "reason": str(reason),
            "bundle_path": str(target_path),
            "unit_name": unit.name,
            "unit_version": unit.version,
        }

    return 200, {
        "ok": True,
        "verified": True,
        "read_only": True,
        "bundle_path": str(target_path),
        "unit_name": unit.name,
        "unit_version": unit.version,
        "unit_id": unit.unit_id,
        "proof": proof,
        "message": f"Verified Ed25519 TUF chain and SHA-256 integrity for {unit.name} v{unit.version}.",
    }


def get_helper_status(base_dir: Path) -> tuple[int, dict[str, Any]]:
    """GET /api/helper/status — live Manual-Mode Struggle Helper state and privacy guarantees."""
    resolved = Path(base_dir).resolve()
    with _scoped_sios_home(resolved):
        settings = load_helper_settings()
        profile = load_helper_profile()
        privacy = helper_privacy_receipt_section(resolved)

    return 200, {
        "ok": True,
        "enabled": bool(settings.enabled),
        "ocr_fallback_enabled": bool(settings.ocr_fallback_enabled),
        "cooldown_s": float(settings.cooldown_s),
        "muted_tasks": list(settings.muted_tasks),
        "accepted_total": int(sum(profile.accepted_by_kind.values())),
        "declined_total": int(sum(profile.declined_by_kind.values())),
        "privacy": privacy,
    }


def toggle_helper_api(
    base_dir: Path,
    *,
    enabled: bool,
    ocr_fallback_enabled: bool | None = None,
) -> tuple[int, dict[str, Any]]:
    """POST /api/helper/toggle — opt-in toggle for Manual-Mode Struggle Helper."""
    resolved = Path(base_dir).resolve()
    with _scoped_sios_home(resolved):
        settings = load_helper_settings()
        settings.enabled = bool(enabled)
        if isinstance(ocr_fallback_enabled, bool):
            settings.ocr_fallback_enabled = ocr_fallback_enabled
        saved = save_helper_settings(settings)
        privacy = helper_privacy_receipt_section(resolved)

    return 200, {
        "ok": True,
        "enabled": bool(saved.enabled),
        "ocr_fallback_enabled": bool(saved.ocr_fallback_enabled),
        "privacy": privacy,
    }
