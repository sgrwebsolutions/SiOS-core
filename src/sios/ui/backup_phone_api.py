"""Modular Encrypted Backup, Phone QR Pairing & Offline Catch-Up API (ADR 0084).

Provides honest, live, fail-closed endpoints for Breath Evolved's Backup & Phone tab:
- GET  /api/backup/status
- POST /api/backup/verify
- POST /api/backup/run               (PermissionBroker + WebConfirmationStore gated)
- GET  /api/phone/status
- POST /api/phone/pair-qr            (real scannable ISO/IEC 18004 QR SVG)
- DELETE /api/phone/device/<id>      (PermissionBroker + WebConfirmationStore gated)
- GET  /api/offline/queue
- POST /api/offline/sync             (hard-blocked in local mode + gated)

Invariants:
- Python 3.10+ AST compatible, 0 unused imports, modular functions (<= 250 lines).
- Zero plaintext private keys on disk (all keys sealed via KeySealManager).
- Blind confirmed=true calls without a valid single-use action-bound approval_token
  are rejected with HTTP 403.
- Offline catch-up sync fails closed in local mode (HTTP 403, zero outbound sync).
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sios.backup.engine import BackupEngine
from sios.offline.catchup import run_catchup
from sios.offline.config import classify_connection, load_offline_settings
from sios.offline.queue import OfflineGoalQueue
from sios.phone.pairing import PhonePairingManager
from sios.security.key_sealing import KeySealManager
from sios.security.web_confirm import make_scoped_approval_broker
from sios.ui.files_api import is_forbidden_secret_path, validate_safe_path

_DEVICE_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_LABEL_RE = re.compile(r"^[A-Za-z0-9 ._-]{1,64}$")


def _backup_dir(base_dir: Path) -> Path:
    return Path(base_dir) / "backup"


def _phone_dir(base_dir: Path) -> Path:
    return Path(base_dir) / "phone"


def _offline_dir(base_dir: Path) -> Path:
    return Path(base_dir) / "offline"


def _read_mode(base_dir: Path) -> str:
    """Read current privacy mode ('local' or 'connected') from base_dir config."""
    cfg_path = Path(base_dir) / "config.json"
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


def _default_backup_source_dir(base_dir: Path, *, user_root: Path | None = None) -> Path:
    """Resolve a safe default folder to back up without mutating disk."""
    if user_root is not None:
        blocked, _ = is_forbidden_secret_path(user_root, base_dir=base_dir)
        if not blocked and Path(user_root).is_dir():
            return Path(user_root).resolve()
    docs = Path(base_dir) / "Documents"
    return docs.resolve()


def _key_seal_info(base_dir: Path, *, key_name: str, plaintext_path: Path) -> dict[str, Any]:
    """Inspect sealed-key status without unsealing or exposing key bytes."""
    sealer = KeySealManager(base_dir=Path(base_dir))
    env_path = sealer._envelope_path(key_name)
    sealed = env_path.is_file()
    plaintext_present = plaintext_path.is_file()
    return {
        "initialized": bool(sealed or plaintext_present),
        "sealed": bool(sealed and not plaintext_present),
        "backend": sealer.backend_name,
        "plaintext_present": bool(plaintext_present),
    }


def _repo_chunk_stats(repo: Path) -> tuple[int, int]:
    """Return real (chunk_count, deduplicated_bytes) from the chunk store."""
    chunks_dir = repo / "chunks"
    if not chunks_dir.is_dir():
        return 0, 0
    count = 0
    total_bytes = 0
    for entry in chunks_dir.rglob("*"):
        if entry.is_file() and not entry.is_symlink():
            try:
                total_bytes += entry.stat().st_size
                count += 1
            except OSError:
                continue
    return count, total_bytes


def _collect_safe_backup_files(
    source_path: Path,
    *,
    base_dir: Path,
    include_secrets: bool,
) -> tuple[list[Path], int]:
    """Walk source_path with symlink-safe secret-folder exclusion."""
    if source_path.is_file():
        if not include_secrets:
            blocked, _ = is_forbidden_secret_path(source_path, base_dir=base_dir)
            if blocked:
                return [], 1
        return [source_path], 0

    safe_files: list[Path] = []
    skipped = 0
    for root, dirnames, filenames in os.walk(source_path, followlinks=False):
        root_p = Path(root)
        if not include_secrets:
            kept_dirs: list[str] = []
            for dname in sorted(dirnames):
                cand_dir = root_p / dname
                blocked, _ = is_forbidden_secret_path(cand_dir, base_dir=base_dir)
                if blocked:
                    skipped += 1
                else:
                    kept_dirs.append(dname)
            dirnames[:] = kept_dirs
        else:
            dirnames.sort()

        for fname in sorted(filenames):
            cand = root_p / fname
            if not include_secrets:
                blocked, _ = is_forbidden_secret_path(cand, base_dir=base_dir)
                if blocked:
                    skipped += 1
                    continue
            if cand.is_file():
                safe_files.append(cand)
    return safe_files, skipped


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
    """Shared fail-closed PermissionBroker + WebConfirmationStore gate.

    Returns None when authorized, or (http_status, error_payload) when denied.
    """
    tok = (approval_token or "").strip()
    if not tok:
        return 403, {
            "ok": False,
            "error": "approval_token_required",
            "reason": (
                f"Blind confirmed=true calls are rejected. Complete interactive two-step "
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


# ------------------------------------------------------------------ Backups


def get_backup_status(
    base_dir: Path,
    *,
    user_root: Path | None = None,
) -> tuple[int, dict[str, Any]]:
    """GET /api/backup/status — honest encrypted backup repo & sealed-key state."""
    eng = BackupEngine(base_dir=_backup_dir(base_dir))
    cfg = eng.load_config()
    repo = Path(cfg["default_target"])
    snaps = eng.list_snapshots(target_dir=repo)
    chunk_count, dedup_bytes = _repo_chunk_stats(repo)
    sealed_info = _key_seal_info(
        base_dir,
        key_name=f"backup_vault_{eng.vault_path.stem}",
        plaintext_path=eng.vault_path,
    )
    last_snap = snaps[-1] if snaps else None
    return 200, {
        "ok": True,
        "repo_path": str(repo),
        "repo_exists": repo.is_dir(),
        "cipher": "ChaCha20-Poly1305 + HKDF-SHA256 + Ed25519",
        "sealed_key": sealed_info,
        "snapshot_count": len(snaps),
        "snapshots": list(reversed(snaps))[:20],
        "last_snapshot_id": str(cfg.get("last_snapshot_id") or (last_snap["snapshot_id"] if last_snap else "")),
        "last_backup_at": str(cfg.get("last_backup_at") or (last_snap["timestamp"] if last_snap else "")),
        "last_drill_ok": cfg.get("last_drill_ok"),
        "last_drill_at": str(cfg.get("last_drill_at", "")),
        "chunk_count": chunk_count,
        "deduplicated_bytes": dedup_bytes,
        "ants_peers_enabled": bool(cfg.get("ants_peers_enabled", False)),
        "default_source_dir": str(_default_backup_source_dir(base_dir, user_root=user_root)),
    }


def verify_backup_integrity(
    base_dir: Path,
    *,
    snapshot_id: str | None = None,
) -> tuple[int, dict[str, Any]]:
    """POST /api/backup/verify — read-only cryptographic verification of manifests & chunks."""
    t0 = time.monotonic()
    eng = BackupEngine(base_dir=_backup_dir(base_dir))
    cfg = eng.load_config()
    repo = Path(cfg["default_target"])
    snaps = eng.list_snapshots(target_dir=repo)
    if not snaps:
        return 200, {
            "ok": True,
            "verified": False,
            "empty": True,
            "verified_snapshots": 0,
            "files_checked": 0,
            "chunks_checked": 0,
            "signature_ok": False,
            "decryption_ready": False,
            "errors": [],
            "duration_s": round(time.monotonic() - t0, 4),
            "message": "No encrypted snapshots found yet. Run a backup first.",
        }

    req_sid = (snapshot_id or "").strip()
    if req_sid == "all":
        target_sids = [s["snapshot_id"] for s in snaps]
    elif req_sid:
        target_sids = [req_sid]
    else:
        target_sids = [snaps[-1]["snapshot_id"]]

    errors: list[str] = []
    verified_snaps = 0
    files_checked = 0
    chunks_checked = 0
    sig_ok = True
    decryption_ready = True

    for sid in target_sids:
        try:
            manifest = eng._load_and_verify_manifest(repo, sid)
        except (OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
            sig_ok = False
            decryption_ready = False
            errors.append(f"{sid}: {exc}")
            continue

        snap_ok = True
        for fentry in manifest.get("files", []):
            h = hashlib.sha256()
            file_ok = True
            for cid in fentry.get("chunks", []):
                cpath = eng._chunk_path(repo, cid)
                if not cpath.is_file():
                    errors.append(f"{sid}: missing chunk {cid[:12]}")
                    file_ok = False
                    decryption_ready = False
                    continue
                try:
                    plain = eng._decrypt_chunk(cid, cpath.read_bytes())
                except (OSError, ValueError) as exc:
                    errors.append(f"{sid}: chunk {cid[:12]} corrupt ({exc})")
                    file_ok = False
                    decryption_ready = False
                    continue
                if eng._chunk_id(plain) != cid:
                    errors.append(f"{sid}: chunk {cid[:12]} hash mismatch")
                    file_ok = False
                    continue
                h.update(plain)
                chunks_checked += 1
            expected_sha = str(fentry.get("sha256", ""))
            if file_ok and expected_sha and h.hexdigest() != expected_sha:
                errors.append(f"{sid}: file hash mismatch for {fentry.get('rel_path', '?')}")
                file_ok = False
            if not file_ok:
                snap_ok = False
            files_checked += 1
        if snap_ok:
            verified_snaps += 1

    dt = round(time.monotonic() - t0, 4)
    verified = sig_ok and decryption_ready and len(errors) == 0 and verified_snaps == len(target_sids)
    msg = (
        f"Verified {verified_snaps} snapshot(s): {files_checked} file(s), {chunks_checked} chunk(s) "
        f"(Ed25519 + ChaCha20-Poly1305 AEAD OK in {dt}s)."
        if verified
        else f"Integrity check failed ({len(errors)} error(s)): {'; '.join(errors[:3])}"
    )
    return 200, {
        "ok": True,
        "verified": verified,
        "empty": False,
        "snapshot_ids": target_sids,
        "verified_snapshots": verified_snaps,
        "files_checked": files_checked,
        "chunks_checked": chunks_checked,
        "signature_ok": sig_ok,
        "decryption_ready": decryption_ready,
        "errors": errors,
        "duration_s": dt,
        "message": msg,
    }


def run_backup_gated(
    base_dir: Path,
    *,
    source_dir: str | None = None,
    label: str = "manual",
    include_secrets: bool = False,
    confirmed: bool = False,
    permission_broker: Any = None,
    approval_token: str | None = None,
    confirmation_store: Any = None,
    user_root: Path | None = None,
) -> tuple[int, dict[str, Any]]:
    """POST /api/backup/run — fail-closed gated encrypted backup snapshot."""
    raw_source = (source_dir or "").strip()
    if raw_source:
        if include_secrets:
            if "\x00" in raw_source:
                return 400, {"ok": False, "error": "invalid_source_dir", "reason": "Invalid source path."}
            resolved_source = Path(os.path.realpath(os.path.expanduser(raw_source)))
            if not resolved_source.exists():
                return 404, {"ok": False, "error": "source_not_found", "reason": "Source path not found."}
        else:
            st_code, resolved_opt, msg = validate_safe_path(
                raw_source, base_dir=base_dir, must_exist=True, expect_dir=False
            )
            if st_code != 200 or resolved_opt is None:
                return st_code, {"ok": False, "error": "invalid_source_dir", "reason": msg}
            resolved_source = resolved_opt
    else:
        resolved_source = _default_backup_source_dir(base_dir, user_root=user_root)
        if not include_secrets:
            blocked, reason = is_forbidden_secret_path(resolved_source, base_dir=base_dir)
            if blocked:
                return 403, {"ok": False, "error": "forbidden_secret_path", "reason": reason}

    clean_label = (label or "manual").strip() or "manual"
    if not _LABEL_RE.match(clean_label):
        return 400, {"ok": False, "error": "invalid_label", "reason": "Backup label contains invalid characters."}

    target_str = str(resolved_source)
    denied = _require_confirmed_action(
        base_dir,
        action="backup_run",
        target=target_str,
        description=f"run encrypted backup snapshot of {target_str}",
        confirmed=confirmed,
        approval_token=approval_token,
        confirmation_store=confirmation_store,
        permission_broker=permission_broker,
        args={"source_dir": target_str, "label": clean_label, "include_secrets": bool(include_secrets)},
    )
    if denied is not None:
        return denied

    if not resolved_source.exists():
        resolved_source.mkdir(parents=True, exist_ok=True)

    safe_files, skipped_secrets = _collect_safe_backup_files(
        resolved_source,
        base_dir=base_dir,
        include_secrets=bool(include_secrets),
    )
    eng = BackupEngine(base_dir=_backup_dir(base_dir))
    report = eng.backup(safe_files, label=clean_label, throttle=False)
    receipt = report.to_dict()
    receipt["source_dir"] = target_str
    receipt["skipped_secret_paths"] = skipped_secrets
    receipt["sealed_key"] = _key_seal_info(
        base_dir,
        key_name=f"backup_vault_{eng.vault_path.stem}",
        plaintext_path=eng.vault_path,
    )
    return 200, receipt


# ------------------------------------------------------------ Phone Pairing


def get_phone_status(base_dir: Path) -> tuple[int, dict[str, Any]]:
    """GET /api/phone/status — live paired devices, E2EE & sealed-key state."""
    mgr = PhonePairingManager(base_dir=_phone_dir(base_dir))
    devices = mgr.list_devices()
    active_count = sum(1 for d in devices if not d.get("revoked"))
    revoked_count = sum(1 for d in devices if d.get("revoked"))
    sealed_info = _key_seal_info(
        base_dir,
        key_name="phone_pc_x25519",
        plaintext_path=mgr.keys_path,
    )
    return 200, {
        "ok": True,
        "pc_node_id": mgr.pc_node_id,
        "e2ee": {
            "enabled": True,
            "cipher": "X25519 + HKDF-SHA256 + ChaCha20-Poly1305",
            "signing": "Ed25519",
        },
        "sealed_key": sealed_info,
        "devices": devices,
        "active_count": active_count,
        "revoked_count": revoked_count,
    }


def create_phone_pair_qr(
    base_dir: Path,
    *,
    lan_url: str,
    relay_url: str = "",
    ttl_s: float = 300.0,
) -> tuple[int, dict[str, Any]]:
    """POST /api/phone/pair-qr — generate a fresh scannable ISO/IEC 18004 QR SVG."""
    clean_lan = (lan_url or "").strip()
    if not (clean_lan.startswith("http://") or clean_lan.startswith("https://")) or any(
        ch in clean_lan for ch in ("\r", "\n", "\x00", " ")
    ):
        return 400, {
            "ok": False,
            "error": "invalid_lan_url",
            "reason": "Provide a valid http:// or https:// LAN URL.",
        }
    clean_relay = (relay_url or "").strip()
    if clean_relay and not (clean_relay.startswith("http://") or clean_relay.startswith("https://")):
        return 400, {
            "ok": False,
            "error": "invalid_relay_url",
            "reason": "Relay URL must start with http:// or https://.",
        }
    try:
        ttl_val = max(30.0, min(900.0, float(ttl_s)))
    except (TypeError, ValueError):
        ttl_val = 300.0

    mgr = PhonePairingManager(base_dir=_phone_dir(base_dir))
    ch = mgr.create_pairing_challenge(clean_lan, relay_url=clean_relay, ttl_s=ttl_val)
    qr_svg = str(ch["qr_svg"])
    qr_svg_b64 = base64.b64encode(qr_svg.encode("utf-8")).decode("ascii")

    raw_short = re.sub(r"[^A-Za-z0-9]", "", str(ch["nonce"])).upper()[:8].ljust(8, "0")
    short_code = f"{raw_short[:4]}-{raw_short[4:8]}"
    exp_epoch = int(ch["payload"]["expires_at"])
    exp_iso = datetime.fromtimestamp(exp_epoch, tz=timezone.utc).isoformat(timespec="seconds")

    return 200, {
        "ok": True,
        "qr_svg_b64": qr_svg_b64,
        "pair_url": ch["pair_url"],
        "short_code": short_code,
        "code": ch["code"],
        "nonce": ch["nonce"],
        "expires_at": exp_iso,
        "expires_at_epoch": exp_epoch,
        "ttl_seconds": ttl_val,
        "pc_node_id": mgr.pc_node_id,
    }


def revoke_phone_device_gated(
    base_dir: Path,
    *,
    device_id: str,
    confirmed: bool = False,
    permission_broker: Any = None,
    approval_token: str | None = None,
    confirmation_store: Any = None,
) -> tuple[int, dict[str, Any]]:
    """DELETE /api/phone/device/<device_id> — fail-closed gated device revocation."""
    clean_id = (device_id or "").strip()
    if not _DEVICE_ID_RE.match(clean_id):
        return 400, {
            "ok": False,
            "error": "invalid_device_id",
            "reason": "Provide a valid paired device identifier.",
        }

    denied = _require_confirmed_action(
        base_dir,
        action="phone_revoke",
        target=clean_id,
        description=f"revoke paired phone device {clean_id}",
        confirmed=confirmed,
        approval_token=approval_token,
        confirmation_store=confirmation_store,
        permission_broker=permission_broker,
        args={"device_id": clean_id},
    )
    if denied is not None:
        return denied

    mgr = PhonePairingManager(base_dir=_phone_dir(base_dir))
    revoked = mgr.revoke_device(clean_id)
    if not revoked:
        return 404, {
            "ok": False,
            "error": "device_not_found",
            "reason": f"Paired device '{clean_id}' was not found.",
        }
    return 200, {
        "ok": True,
        "revoked": True,
        "device_id": clean_id,
        "devices": mgr.list_devices(),
        "message": f"Revoked paired phone device '{clean_id}'.",
    }


# --------------------------------------------------------- Offline Catch-Up


def get_offline_queue(base_dir: Path) -> tuple[int, dict[str, Any]]:
    """GET /api/offline/queue — real pending offline catch-up queue & sync lag."""
    mode = _read_mode(base_dir)
    odir = _offline_dir(base_dir)
    st = load_offline_settings(odir)
    q = OfflineGoalQueue(odir)
    all_tasks = q.load()
    pending = q.pending()
    now_dt = datetime.now(timezone.utc)
    lag_vals: list[float] = []
    for t in pending:
        if t.created_at:
            try:
                ts = datetime.fromisoformat(t.created_at)
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=timezone.utc)
                lag_vals.append(max(0.0, (now_dt - ts).total_seconds()))
            except ValueError:
                pass
    sync_lag_s = max(lag_vals) if lag_vals else 0.0
    sync_allowed = (mode == "connected") and (not st.offline_mode)
    return 200, {
        "ok": True,
        "mode": mode,
        "sync_allowed": sync_allowed,
        "offline_mode": bool(st.offline_mode),
        "metered": bool(st.metered),
        "weekly_budget_mb": float(st.weekly_budget_mb),
        "spent_this_week_mb": float(st.spent_this_week_mb),
        "remaining_budget_mb": round(st.remaining_budget_mb(), 2),
        "pending_count": len(pending),
        "total_count": len(all_tasks),
        "sync_lag_seconds": round(sync_lag_s, 1),
        "items": [t.to_dict() for t in all_tasks],
    }


def sync_offline_queue_gated(
    base_dir: Path,
    *,
    confirmed: bool = False,
    permission_broker: Any = None,
    approval_token: str | None = None,
    confirmation_store: Any = None,
) -> tuple[int, dict[str, Any]]:
    """POST /api/offline/sync — fail-closed in Local mode + two-step confirmed."""
    mode = _read_mode(base_dir)
    if mode != "connected":
        return 403, {
            "ok": False,
            "error": "offline_sync_blocked_in_local_mode",
            "reason": (
                "Local mode is active: outbound offline catch-up sync is hard-blocked. "
                "Switch to Connected mode to drain the catch-up queue."
            ),
            "mode": "local",
        }

    denied = _require_confirmed_action(
        base_dir,
        action="offline_sync",
        target="offline_queue",
        description="run offline catch-up sync in Connected mode",
        confirmed=confirmed,
        approval_token=approval_token,
        confirmation_store=confirmation_store,
        permission_broker=permission_broker,
        args={"mode": mode},
    )
    if denied is not None:
        return denied

    odir = _offline_dir(base_dir)
    st = load_offline_settings(odir)
    conn = classify_connection(
        online=not st.offline_mode,
        metered=st.metered,
        bandwidth_kbps=st.max_bandwidth_kbps if st.max_bandwidth_kbps > 0 else 5000.0,
    )
    report = run_catchup(
        conn,
        base_dir=odir,
        dest_dir=odir / "downloads",
    )
    _, queue_after = get_offline_queue(base_dir)
    payload = report.to_dict()
    payload["mode"] = mode
    payload["pending_after"] = queue_after["pending_count"]
    payload["remaining_budget_mb"] = queue_after["remaining_budget_mb"]
    return 200, payload
