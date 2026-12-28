"""Plain-English Personal OS Backup & Safe Restore ("Take My SiOS With Me", ADR 0130).

Provides:
- Allowlisted local personal-store backup bundles in SIOS_HOME/backups/ (0o700 dir, 0o600 files).
- Explicit exclusion of clipboard_vault.json, auth tokens, secret keys, symlinks, and any
  path outside SIOS_HOME, plus recursive secret-pattern scrubbing before writing.
- Per-store SHA-256 and canonical overall bundle_sha256 verification with strict tamper and
  path-traversal rejection.
- Preview-first, single-use 15-minute confirm_token gated restore with automatic pre-restore
  snapshot and one-click undo (restoring modified stores and removing newly created ones).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sios.paths import sios_home as default_sios_home

BACKUP_SCHEMA_VERSION = 1
BACKUPS_DIRNAME = "backups"
BACKUP_STATE_FILENAME = "personal_backup_state.json"
MAX_BUNDLES = 25
MAX_UNDO_RECORDS = 20
CONFIRM_TOKEN_TTL_SECONDS = 900

ALLOWLISTED_PERSONAL_STORES: tuple[str, ...] = (
    "quick_notes.json",
    "personal_recipes.json",
    "session_continuity.json",
    "smart_home_hub.json",
    "app_concierge.json",
    "command_palette.json",
    "local_ai_advisor.json",
    "trust_center.json",
    "human_habits.json",
    "focus_shield.json",
    "voice_comfort.json",
    "mode_bridge.json",
    "continuity_state.json",
    "offline_catchup.json",
    "app_goals.json",
    "model_lifecycle.json",
    "old_os_migration.json",
    "boot_safety_sentinel.json",
)
_ALLOWLIST_SET: frozenset[str] = frozenset(ALLOWLISTED_PERSONAL_STORES)

EXCLUDED_FOR_SAFETY: tuple[str, ...] = (
    "clipboard_vault.json",
    "auth_tokens",
    "secret_keys",
    "symlinks",
)

_BUNDLE_ID_RE = re.compile(r"^bak-[0-9]{8}-[0-9]{6}-[a-f0-9]{8}$")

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


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _resolve_home(sios_home: Path | str | None = None) -> Path:
    return Path(sios_home).resolve() if sios_home is not None else default_sios_home().resolve()


def _backups_dir(base: Path) -> Path:
    return base / BACKUPS_DIRNAME


def _state_path(base: Path) -> Path:
    return base / BACKUP_STATE_FILENAME


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _ensure_private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def _atomic_write_text(path: Path, text: str) -> None:
    _ensure_private_dir(path.parent)
    if path.is_symlink():
        raise ValueError(f"Refusing to overwrite symlink: {path.name}")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        os.chmod(tmp_name, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
        os.chmod(path, 0o600)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    _atomic_write_text(path, json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n")


def _scrub_string(value: str) -> tuple[str, int]:
    hits = 0
    out = value
    for pat in _SECRET_PATTERNS:
        out, n = pat.subn("[REDACTED]", out)
        hits += n
    return out, hits


def _scrub_secrets(obj: Any) -> tuple[Any, int]:
    if isinstance(obj, str):
        return _scrub_string(obj)
    if isinstance(obj, list):
        total = 0
        out_list = []
        for item in obj:
            cleaned, n = _scrub_secrets(item)
            total += n
            out_list.append(cleaned)
        return out_list, total
    if isinstance(obj, dict):
        total = 0
        out_dict: dict[str, Any] = {}
        for k, v in obj.items():
            key_str = str(k)
            if key_str in ("pending_confirmations",):
                out_dict[key_str] = {}
                continue
            cleaned_v, n = _scrub_secrets(v)
            total += n
            out_dict[key_str] = cleaned_v
        return out_dict, total
    return obj, 0


def _validate_bundle_id(bundle_id: str) -> tuple[bool, str]:
    bid = str(bundle_id or "").strip()
    if not bid or not _BUNDLE_ID_RE.match(bid):
        return False, "Invalid backup bundle ID format."
    return True, bid


def _safe_bundle_path(base: Path, bundle_id: str) -> Path | None:
    ok, bid = _validate_bundle_id(bundle_id)
    if not ok:
        return None
    bdir = _backups_dir(base).resolve()
    candidate = (bdir / f"{bid}.json").resolve()
    if candidate.parent != bdir:
        return None
    return candidate


def _safe_store_path(base: Path, filename: str) -> Path | None:
    if filename not in _ALLOWLIST_SET:
        return None
    candidate = base / filename
    if candidate.is_symlink():
        return None
    try:
        resolved = candidate.resolve()
    except OSError:
        return None
    if resolved.parent != base.resolve():
        return None
    return candidate


def _compute_bundle_sha256(bundle: dict[str, Any]) -> str:
    body = {
        "schema_version": bundle.get("schema_version"),
        "bundle_id": bundle.get("bundle_id"),
        "created_at": bundle.get("created_at"),
        "label": bundle.get("label"),
        "stores": bundle.get("stores"),
    }
    return _sha256_text(_canonical_json(body))


def _load_state(base: Path) -> dict[str, Any]:
    path = _state_path(base)
    if not path.is_file() or path.is_symlink():
        return {"pending_confirmations": {}, "undo_records": []}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"pending_confirmations": {}, "undo_records": []}
    if not isinstance(raw, dict):
        return {"pending_confirmations": {}, "undo_records": []}
    pending = raw.get("pending_confirmations")
    undos = raw.get("undo_records")
    return {
        "pending_confirmations": pending if isinstance(pending, dict) else {},
        "undo_records": undos if isinstance(undos, list) else [],
    }


def _prune_expired_tokens(pending: dict[str, Any]) -> dict[str, Any]:
    now = time.time()
    kept: dict[str, Any] = {}
    for tok, rec in pending.items():
        if not isinstance(rec, dict):
            continue
        exp = float(rec.get("expires_at") or 0.0)
        if exp > now:
            kept[str(tok)] = rec
    return kept


def _save_state(base: Path, state: dict[str, Any]) -> None:
    cleaned = {
        "pending_confirmations": _prune_expired_tokens(state.get("pending_confirmations") or {}),
        "undo_records": list(state.get("undo_records") or [])[-MAX_UNDO_RECORDS:],
    }
    _atomic_write_json(_state_path(base), cleaned)


def _prune_old_bundles(base: Path) -> None:
    bdir = _backups_dir(base)
    if not bdir.is_dir():
        return
    files = sorted(
        (p for p in bdir.iterdir() if p.is_file() and not p.is_symlink() and p.suffix == ".json"),
        key=lambda p: p.name,
        reverse=True,
    )
    for stale in files[MAX_BUNDLES:]:
        try:
            stale.unlink()
        except OSError:
            pass


def create_backup_bundle(
    label: str = "",
    *,
    sios_home: Path | str | None = None,
) -> dict[str, Any]:
    """Package all existing allowlisted personal stores into a SHA-256 verified 0o600 bundle."""
    base = _resolve_home(sios_home)
    clean_label, label_hits = _scrub_string(str(label or "").strip()[:120])
    if not clean_label:
        clean_label = "Personal SiOS Backup"

    created_at = _now_iso()
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    bundle_id = f"bak-{stamp}-{secrets.token_hex(4)}"

    stores_payload: dict[str, dict[str, Any]] = {}
    stores_included: list[str] = []
    secrets_scrubbed = label_hits

    for filename in ALLOWLISTED_PERSONAL_STORES:
        spath = _safe_store_path(base, filename)
        if spath is None or not spath.is_file():
            continue
        try:
            raw_data = json.loads(spath.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        scrubbed_data, hits = _scrub_secrets(raw_data)
        secrets_scrubbed += hits
        canonical = _canonical_json(scrubbed_data)
        stores_payload[filename] = {
            "sha256": _sha256_text(canonical),
            "bytes": len(canonical.encode("utf-8")),
            "data": scrubbed_data,
        }
        stores_included.append(filename)

    bundle: dict[str, Any] = {
        "schema_version": BACKUP_SCHEMA_VERSION,
        "bundle_id": bundle_id,
        "created_at": created_at,
        "label": clean_label,
        "excluded_for_safety": list(EXCLUDED_FOR_SAFETY),
        "stores": stores_payload,
    }
    bundle_sha256 = _compute_bundle_sha256(bundle)
    bundle["bundle_sha256"] = bundle_sha256

    bdir = _backups_dir(base)
    _ensure_private_dir(bdir)
    out_path = bdir / f"{bundle_id}.json"
    _atomic_write_json(out_path, bundle)
    _prune_old_bundles(base)

    plain_summary = (
        f"Created verified personal backup '{clean_label}' ({bundle_id}) with "
        f"{len(stores_included)} personal store(s). Clipboard vault and secrets were excluded."
    )
    return {
        "ok": True,
        "bundle_id": bundle_id,
        "label": clean_label,
        "created_at": created_at,
        "bundle_sha256": bundle_sha256,
        "stores_included": stores_included,
        "stores_count": len(stores_included),
        "excluded_for_safety": list(EXCLUDED_FOR_SAFETY),
        "secrets_scrubbed": secrets_scrubbed,
        "bundle_path": str(out_path),
        "plain_summary": plain_summary,
    }


def verify_backup_bundle(
    bundle_id: str,
    *,
    sios_home: Path | str | None = None,
) -> dict[str, Any]:
    """Recompute every per-store SHA-256 and overall bundle_sha256; reject any tampering."""
    base = _resolve_home(sios_home)
    ok_id, bid_or_err = _validate_bundle_id(bundle_id)
    if not ok_id:
        return {
            "ok": False,
            "verified": False,
            "error": "invalid_bundle_id",
            "message": bid_or_err,
            "plain_summary": "Backup verification failed: invalid bundle ID.",
        }

    bpath = _safe_bundle_path(base, bid_or_err)
    if bpath is None or bpath.is_symlink() or not bpath.is_file():
        return {
            "ok": False,
            "verified": False,
            "bundle_id": bid_or_err,
            "error": "bundle_not_found",
            "message": f"Backup bundle '{bid_or_err}' was not found.",
            "plain_summary": f"Backup bundle '{bid_or_err}' was not found.",
        }

    try:
        bundle = json.loads(bpath.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {
            "ok": False,
            "verified": False,
            "bundle_id": bid_or_err,
            "error": "corrupt_bundle_json",
            "message": "Backup file is unreadable or truncated JSON.",
            "plain_summary": f"Backup '{bid_or_err}' failed integrity check: file is corrupt or truncated.",
        }

    if not isinstance(bundle, dict):
        return {
            "ok": False,
            "verified": False,
            "bundle_id": bid_or_err,
            "error": "invalid_bundle_structure",
            "message": "Backup file structure is invalid.",
            "plain_summary": f"Backup '{bid_or_err}' failed integrity check: invalid structure.",
        }

    if str(bundle.get("bundle_id") or "") != bid_or_err:
        return {
            "ok": False,
            "verified": False,
            "bundle_id": bid_or_err,
            "error": "bundle_id_mismatch",
            "message": "Bundle ID inside the file does not match the filename.",
            "plain_summary": f"Backup '{bid_or_err}' failed integrity check: ID mismatch.",
        }

    stores = bundle.get("stores")
    if not isinstance(stores, dict):
        return {
            "ok": False,
            "verified": False,
            "bundle_id": bid_or_err,
            "error": "invalid_stores_section",
            "message": "Backup stores section is missing or invalid.",
            "plain_summary": f"Backup '{bid_or_err}' failed integrity check: stores section invalid.",
        }

    verified_stores: list[str] = []
    for fname, entry in stores.items():
        if fname not in _ALLOWLIST_SET:
            return {
                "ok": False,
                "verified": False,
                "bundle_id": bid_or_err,
                "error": "disallowed_store_in_bundle",
                "message": f"Backup contains a disallowed store '{fname}' and was rejected for safety.",
                "plain_summary": f"Backup '{bid_or_err}' rejected: disallowed store '{fname}'.",
            }
        if not isinstance(entry, dict) or "data" not in entry or not isinstance(entry.get("sha256"), str):
            return {
                "ok": False,
                "verified": False,
                "bundle_id": bid_or_err,
                "error": "malformed_store_entry",
                "message": f"Store '{fname}' metadata is incomplete.",
                "plain_summary": f"Backup '{bid_or_err}' failed integrity check: malformed store '{fname}'.",
            }
        expected_store_sha = str(entry.get("sha256") or "")
        actual_store_sha = _sha256_text(_canonical_json(entry.get("data")))
        if actual_store_sha != expected_store_sha:
            return {
                "ok": False,
                "verified": False,
                "bundle_id": bid_or_err,
                "error": "store_checksum_mismatch",
                "tampered_store": fname,
                "message": f"Integrity check failed for '{fname}' (SHA-256 mismatch). Restore is blocked.",
                "plain_summary": f"Backup '{bid_or_err}' was modified or corrupted in '{fname}'.",
            }
        verified_stores.append(fname)

    recorded_sha = str(bundle.get("bundle_sha256") or "")
    computed_sha = _compute_bundle_sha256(bundle)
    if not recorded_sha or computed_sha != recorded_sha:
        return {
            "ok": False,
            "verified": False,
            "bundle_id": bid_or_err,
            "error": "bundle_checksum_mismatch",
            "message": "Overall bundle SHA-256 does not match. The backup was modified or corrupted.",
            "plain_summary": f"Backup '{bid_or_err}' failed SHA-256 verification and cannot be restored.",
        }

    return {
        "ok": True,
        "verified": True,
        "bundle_id": bid_or_err,
        "label": str(bundle.get("label") or "Personal SiOS Backup"),
        "created_at": str(bundle.get("created_at") or ""),
        "bundle_sha256": computed_sha,
        "stores_included": sorted(verified_stores),
        "stores_count": len(verified_stores),
        "plain_summary": (
            f"Backup '{bundle.get('label') or bid_or_err}' passed SHA-256 verification "
            f"({len(verified_stores)} store(s), digest {computed_sha[:12]}...)."
        ),
    }


def list_backups(
    limit: int = 20,
    *,
    sios_home: Path | str | None = None,
) -> dict[str, Any]:
    """List local personal backup bundles newest-first (strictly read-only)."""
    base = _resolve_home(sios_home)
    cap = max(1, min(int(limit or 20), MAX_BUNDLES))
    bdir = _backups_dir(base)

    items: list[dict[str, Any]] = []
    if bdir.is_dir():
        candidates = sorted(
            (p for p in bdir.iterdir() if p.is_file() and not p.is_symlink() and p.suffix == ".json"),
            key=lambda p: p.name,
            reverse=True,
        )
        for path in candidates:
            bid = path.stem
            if not _BUNDLE_ID_RE.match(bid):
                continue
            ver = verify_backup_bundle(bid, sios_home=base)
            items.append(
                {
                    "bundle_id": bid,
                    "label": str(ver.get("label") or bid),
                    "created_at": str(ver.get("created_at") or ""),
                    "verified": bool(ver.get("verified")),
                    "bundle_sha256": str(ver.get("bundle_sha256") or ""),
                    "stores_included": list(ver.get("stores_included") or []),
                    "stores_count": int(ver.get("stores_count") or 0),
                    "error": ver.get("error") if not ver.get("verified") else None,
                }
            )
            if len(items) >= cap:
                break

    state = _load_state(base)
    active_undos = [r for r in state["undo_records"] if isinstance(r, dict) and not r.get("undone")]

    if items:
        plain_summary = (
            f"You have {len(items)} local personal backup(s) ready. "
            f"Latest: '{items[0]['label']}' ({items[0]['bundle_id']})."
        )
    else:
        plain_summary = (
            "No personal OS backups yet. Create one anytime to save your notes, "
            "recipes, saved moments, habits, and preferences in a verified local bundle."
        )

    return {
        "ok": True,
        "count": len(items),
        "backups": items,
        "undo_available": len(active_undos) > 0,
        "latest_undo_id": str(active_undos[-1].get("undo_id")) if active_undos else None,
        "allowlisted_stores": list(ALLOWLISTED_PERSONAL_STORES),
        "excluded_for_safety": list(EXCLUDED_FOR_SAFETY),
        "plain_summary": plain_summary,
    }


def preview_restore_backup(
    bundle_id: str,
    *,
    sios_home: Path | str | None = None,
) -> dict[str, Any]:
    """Verify a backup bundle, list exact stores to restore, and issue a single-use confirm_token."""
    base = _resolve_home(sios_home)
    ver = verify_backup_bundle(bundle_id, sios_home=base)
    if not ver.get("ok") or not ver.get("verified"):
        return {
            "ok": False,
            "error": ver.get("error") or "verification_failed",
            "bundle_id": str(bundle_id or ""),
            "message": str(ver.get("message") or "Backup failed verification and cannot be restored."),
            "summary": str(ver.get("plain_summary") or "Backup failed verification."),
        }

    bid = str(ver["bundle_id"])
    stores = list(ver.get("stores_included") or [])
    will_overwrite = [s for s in stores if (base / s).is_file()]
    will_create = [s for s in stores if not (base / s).is_file()]

    token = secrets.token_urlsafe(24)
    state = _load_state(base)
    pending = _prune_expired_tokens(state["pending_confirmations"])
    pending[token] = {
        "bundle_id": bid,
        "bundle_sha256": ver["bundle_sha256"],
        "issued_at": _now_iso(),
        "expires_at": time.time() + CONFIRM_TOKEN_TTL_SECONDS,
    }
    state["pending_confirmations"] = pending
    _save_state(base, state)

    summary = (
        f"Ready to restore '{ver['label']}' ({bid}): {len(stores)} personal store(s) "
        f"({len(will_overwrite)} updated, {len(will_create)} newly restored). "
        "A pre-restore safety snapshot will be saved so you can undo in one click."
    )
    return {
        "ok": True,
        "bundle_id": bid,
        "label": ver["label"],
        "bundle_sha256": ver["bundle_sha256"],
        "stores_to_restore": stores,
        "will_overwrite": will_overwrite,
        "will_create": will_create,
        "confirm_token": token,
        "expires_in_seconds": CONFIRM_TOKEN_TTL_SECONDS,
        "summary": summary,
    }


def apply_restore_backup(
    bundle_id: str,
    confirm_token: str | None = None,
    *,
    sios_home: Path | str | None = None,
) -> dict[str, Any]:
    """Validate single-use confirm_token, save pre-restore undo snapshot, and restore stores."""
    base = _resolve_home(sios_home)
    tok = str(confirm_token or "").strip()
    if not tok:
        return {
            "ok": False,
            "error": "missing_confirm_token",
            "message": "A single-use confirmation token is required. Preview the restore first.",
            "summary": "Restore blocked: missing confirmation token.",
        }

    ok_id, bid_or_err = _validate_bundle_id(bundle_id)
    if not ok_id:
        return {
            "ok": False,
            "error": "invalid_bundle_id",
            "message": bid_or_err,
            "summary": "Restore blocked: invalid bundle ID.",
        }

    state = _load_state(base)
    pending = _prune_expired_tokens(state["pending_confirmations"])
    rec = pending.get(tok)
    if not isinstance(rec, dict):
        state["pending_confirmations"] = pending
        _save_state(base, state)
        return {
            "ok": False,
            "error": "invalid_or_expired_token",
            "message": "This restore confirmation token is invalid, expired, or has already been used.",
            "summary": "Restore blocked: confirmation token invalid or already used.",
        }

    if str(rec.get("bundle_id") or "") != bid_or_err:
        return {
            "ok": False,
            "error": "token_bundle_mismatch",
            "message": "Confirmation token does not match the requested backup bundle.",
            "summary": "Restore blocked: confirmation token does not match this backup.",
        }

    # Strictly single-use: consume immediately
    pending.pop(tok, None)
    state["pending_confirmations"] = pending
    _save_state(base, state)

    ver = verify_backup_bundle(bid_or_err, sios_home=base)
    if not ver.get("ok") or not ver.get("verified"):
        return {
            "ok": False,
            "error": ver.get("error") or "verification_failed",
            "message": str(ver.get("message") or "Backup failed verification right before restore."),
            "summary": "Restore blocked: backup failed integrity verification.",
        }

    if str(rec.get("bundle_sha256") or "") != str(ver.get("bundle_sha256") or ""):
        return {
            "ok": False,
            "error": "bundle_changed_since_preview",
            "message": "Backup digest changed since preview. Please preview again.",
            "summary": "Restore blocked: backup changed after preview.",
        }

    bpath = _safe_bundle_path(base, bid_or_err)
    if bpath is None:
        return {"ok": False, "error": "bundle_not_found", "message": "Backup bundle not found."}
    bundle = json.loads(bpath.read_text(encoding="utf-8"))
    stores_map: dict[str, Any] = bundle.get("stores") or {}

    # Capture pre-restore snapshot for every store that will be written
    pre_restore_stores: dict[str, dict[str, Any]] = {}
    for fname in sorted(stores_map.keys()):
        spath = _safe_store_path(base, fname)
        if spath is None:
            return {
                "ok": False,
                "error": "unsafe_target_path",
                "message": f"Refused to restore unsafe store path '{fname}'.",
            }
        if spath.is_file():
            pre_restore_stores[fname] = {
                "existed": True,
                "content": spath.read_text(encoding="utf-8"),
            }
        else:
            pre_restore_stores[fname] = {
                "existed": False,
                "content": None,
            }

    undo_id = f"bku-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}-{secrets.token_hex(4)}"
    undo_record = {
        "undo_id": undo_id,
        "bundle_id": bid_or_err,
        "label": str(ver.get("label") or bid_or_err),
        "timestamp": _now_iso(),
        "undone": False,
        "stores_restored": sorted(stores_map.keys()),
        "summary": f"Restored personal backup '{ver.get('label') or bid_or_err}' ({len(stores_map)} store(s))",
        "pre_restore_stores": pre_restore_stores,
    }
    state = _load_state(base)
    state["undo_records"].append(undo_record)
    _save_state(base, state)

    restored: list[str] = []
    for fname in sorted(stores_map.keys()):
        spath = _safe_store_path(base, fname)
        if spath is None:
            continue
        store_data = stores_map[fname]["data"]
        _atomic_write_json(spath, store_data)
        restored.append(fname)

    summary = (
        f"Restored {len(restored)} personal store(s) from '{ver.get('label') or bid_or_err}'. "
        f"Saved pre-restore safety snapshot ({undo_id}) for one-click undo."
    )
    return {
        "ok": True,
        "bundle_id": bid_or_err,
        "label": str(ver.get("label") or bid_or_err),
        "bundle_sha256": ver["bundle_sha256"],
        "undo_id": undo_id,
        "stores_restored": restored,
        "summary": summary,
    }


def undo_restore_backup(
    undo_id: str | None = None,
    *,
    sios_home: Path | str | None = None,
) -> dict[str, Any]:
    """Undo a personal backup restore using the saved pre-restore snapshot."""
    base = _resolve_home(sios_home)
    state = _load_state(base)
    records = state["undo_records"]

    target_idx: int | None = None
    want_id = str(undo_id or "").strip()
    if want_id:
        for idx in range(len(records) - 1, -1, -1):
            rec = records[idx]
            if isinstance(rec, dict) and str(rec.get("undo_id") or "") == want_id:
                if rec.get("undone"):
                    return {
                        "ok": False,
                        "error": "already_undone",
                        "message": f"Restore snapshot '{want_id}' was already undone.",
                    }
                target_idx = idx
                break
    else:
        for idx in range(len(records) - 1, -1, -1):
            rec = records[idx]
            if isinstance(rec, dict) and not rec.get("undone"):
                target_idx = idx
                break

    if target_idx is None:
        return {
            "ok": False,
            "error": "no_undo_available",
            "message": "No reversible personal backup restore is available to undo.",
        }

    rec = records[target_idx]
    pre_stores = rec.get("pre_restore_stores")
    if not isinstance(pre_stores, dict):
        return {
            "ok": False,
            "error": "invalid_undo_record",
            "message": "Saved pre-restore snapshot is incomplete.",
        }

    restored_stores: list[str] = []
    removed_stores: list[str] = []
    for fname, snap in sorted(pre_stores.items()):
        spath = _safe_store_path(base, fname)
        if spath is None or not isinstance(snap, dict):
            continue
        if snap.get("existed") and isinstance(snap.get("content"), str):
            _atomic_write_text(spath, snap["content"])
            restored_stores.append(fname)
        else:
            if spath.is_file() and not spath.is_symlink():
                spath.unlink()
                removed_stores.append(fname)

    rec["undone"] = True
    rec["undone_at"] = _now_iso()
    records[target_idx] = rec
    state["undo_records"] = records
    _save_state(base, state)

    uid = str(rec.get("undo_id") or "")
    summary = (
        f"Undid personal backup restore ({uid}): restored {len(restored_stores)} prior store(s) "
        f"and removed {len(removed_stores)} newly added store(s)."
    )
    return {
        "ok": True,
        "undo_id": uid,
        "bundle_id": str(rec.get("bundle_id") or ""),
        "restored_stores": restored_stores,
        "removed_stores": removed_stores,
        "summary": summary,
        "message": summary,
    }
