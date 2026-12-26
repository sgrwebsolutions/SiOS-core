"""Safe Smart Files (FTS5 search, cleanup preview/apply/undo) & Open-Anything API (ADR 0080).

Security invariants:
- Symlink-safe path validation on every endpoint via os.path.realpath and
  sios.security.guard.is_secret_read_path, hard-denying secret/credential folders
  (.ssh, .gnupg, .aws, .kube, .config/gh, sealed_keys, keys, /etc/shadow, etc.).
- cleanup-preview is strictly read-only (zero disk mutation).
- cleanup-apply and cleanup-undo are fail-closed gated by PermissionBroker and
  explicit confirmation, and always create a Rewind checkpoint before mutation.
"""

from __future__ import annotations

import json
import os
import secrets
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sios.core.atomic import write_atomic_json
from sios.core.preview import PlannedFileOp, build_file_preview
from sios.files.index import LocalFileIndex
from sios.files.organizer import (
    apply_folder_cleanup,
    find_duplicates,
    plan_folder_cleanup,
    undo_folder_cleanup,
)
from sios.opener.detect import EXT_KIND, detect, sniff
from sios.opener.security import scan_file_safety
from sios.opener.universal import (
    inspect_linux_package_or_portable,
    inspect_macos_dmg_or_pkg,
)
from sios.security.broker import PermissionBroker
from sios.security.guard import is_secret_read_path

_RAW_SECRET_DIR_PARTS = frozenset({".ssh", ".gnupg", ".aws", ".kube", "sealed_keys"})
_RAW_SECRET_SYSTEM = frozenset({"/etc/shadow", "/etc/gshadow", "/etc/sudoers"})
_MAX_RECEIPTS = 100


def is_forbidden_secret_path(raw_path: str | Path, *, base_dir: Path | None = None) -> tuple[bool, str]:
    """Check both raw path components and symlink-resolved realpath against secret guards."""
    text = str(raw_path or "").strip()
    if not text or "\x00" in text:
        return True, "Invalid or empty path"

    expanded = os.path.expanduser(text)
    raw_p = Path(expanded)
    raw_parts = set(raw_p.parts)
    if str(raw_p) in _RAW_SECRET_SYSTEM or str(raw_p).startswith("/etc/sudoers.d/"):
        return True, f"Blocked secret system file: {raw_p.name}"
    if raw_parts & _RAW_SECRET_DIR_PARTS:
        return True, "Blocked secret credential directory"
    if ".config" in raw_p.parts and "gh" in raw_p.parts:
        return True, "Blocked GitHub CLI credential directory"

    blocked, reason = is_secret_read_path(expanded)
    if blocked:
        return True, reason

    if base_dir is not None:
        try:
            real = Path(os.path.realpath(expanded))
            bdir = Path(os.path.realpath(str(base_dir)))
            for sub in ("keys", "sealed_keys"):
                kdir = bdir / sub
                try:
                    real.relative_to(kdir)
                    return True, f"Blocked SiOS key store: {sub}"
                except ValueError:
                    pass
        except OSError:
            return True, "Unresolvable path"

    return False, "ok"


def validate_safe_path(
    raw_path: str | Path,
    *,
    base_dir: Path | None = None,
    must_exist: bool = False,
    expect_dir: bool = False,
) -> tuple[int, Path | None, str]:
    """Validate path with symlink-safe secret-folder denial.

    Returns (http_status, resolved_path_or_none, message).
    200 means valid; 400 invalid input; 403 secret path; 404 missing.
    """
    text = str(raw_path or "").strip()
    if not text or "\x00" in text:
        return 400, None, "Path is required"

    blocked, reason = is_forbidden_secret_path(text, base_dir=base_dir)
    if blocked:
        return 403, None, reason

    try:
        real = Path(os.path.realpath(os.path.expanduser(text)))
    except OSError as exc:
        return 400, None, f"Invalid path: {exc}"

    if must_exist and not real.exists():
        return 404, None, f"Path not found: {Path(text).name}"
    if expect_dir and not real.is_dir():
        return 404, None, f"Directory not found: {Path(text).name}"
    return 200, real, "ok"


def resolve_default_downloads_dir(base_dir: Path) -> Path:
    """Resolve safe default Downloads folder without mutating disk."""
    home_dl = Path.home() / "Downloads"
    blocked, _ = is_forbidden_secret_path(home_dl, base_dir=base_dir)
    if not blocked and home_dl.is_dir():
        return home_dl.resolve()
    return (base_dir / "Downloads").resolve()


def search_indexed_files(
    base_dir: Path,
    *,
    query: str,
    limit: int = 20,
) -> tuple[int, dict[str, Any]]:
    """Run local SQLite FTS5 search and auto-filter any secret-folder hits."""
    bounded_limit = max(1, min(100, int(limit)))
    idx = LocalFileIndex(base_dir=base_dir)
    q = (query or "").strip()
    total = idx.count()
    if not q:
        return 200, {
            "ok": True,
            "query": "",
            "count": 0,
            "total_indexed": total,
            "index_local_only": True,
            "hits": [],
        }

    # Fetch extra rows in case any legacy indexed row must be filtered out
    raw_hits = idx.search(q, limit=min(120, bounded_limit + 20))
    safe_hits: list[dict[str, Any]] = []
    filtered_count = 0
    for hit in raw_hits:
        hp = str(hit.get("path", ""))
        blocked, _ = is_forbidden_secret_path(hp, base_dir=base_dir)
        if blocked:
            filtered_count += 1
            continue
        safe_hits.append(hit)
        if len(safe_hits) >= bounded_limit:
            break

    return 200, {
        "ok": True,
        "query": q,
        "count": len(safe_hits),
        "filtered_secret_hits": filtered_count,
        "total_indexed": total,
        "index_local_only": True,
        "hits": safe_hits,
    }


def _build_open_plan(
    real_path: Path,
    kind: str,
    magic_details: dict[str, str],
    safety_action: str,
    safety_explanation: str,
) -> tuple[str, str, list[str]]:
    """Return (strategy, recommended_action, alternatives) for a detected file kind."""
    if safety_action == "refuse":
        return "refuse", safety_explanation, []

    if kind in ("macos_dmg", "macos_pkg", "macos_app"):
        meta = inspect_macos_dmg_or_pkg(real_path)
        return (
            f"macos_{meta.resolution_priority}",
            meta.recommended_action,
            list(meta.alternatives),
        )

    if kind in ("appimage", "deb", "rpm", "flatpakref"):
        info = inspect_linux_package_or_portable(real_path, has_fuse=False)
        return (
            str(info.get("strategy", f"linux_{kind}")),
            str(info.get("recommended_action", f"Inspect and run {real_path.name} safely.")),
            list(info.get("alternatives", [])) if isinstance(info.get("alternatives"), list) else [],
        )

    if kind in ("windows_exe", "windows_msi", "windows_dll"):
        arch = magic_details.get("arch") or magic_details.get("subsystem") or "PE"
        return (
            "proton_or_wine_sandbox",
            f"Detected Windows {kind} ({arch}). Route through Proton (for games) or an isolated Wine + Bubblewrap sandbox.",
            ["Proton (games)", "Isolated Wine prefix in Bubblewrap", "Native Linux equivalent"],
        )

    if kind == "linux_elf":
        return (
            "native_elf_sandbox",
            f"Detected native Linux ELF binary ({real_path.name}). Inspect permissions and run inside a Bubblewrap sandbox.",
            ["Bubblewrap sandboxed execution"],
        )

    if kind == "archive":
        return (
            "safe_extract",
            f"Archive passed ZipSlip and zip-bomb safety checks. Extract into an isolated subfolder of {real_path.parent.name}.",
            ["Extract to dedicated subfolder"],
        )

    if kind == "pdf":
        return ("native_viewer", f"Open PDF document {real_path.name} in the local document viewer.", [])
    if kind == "text":
        return ("native_editor", f"Open plain text file {real_path.name} in the local text viewer.", [])
    if kind == "image":
        return ("native_viewer", f"Open image {real_path.name} in the local image viewer.", [])
    if kind in ("audio", "video"):
        return ("native_media", f"Play {kind} file {real_path.name} in the local media player.", [])
    if kind == "office":
        return ("office_suite", f"Open office document {real_path.name} in LibreOffice.", [])
    if kind == "android_apk":
        return ("waydroid_confirm", f"Android package {real_path.name} requires confirmation before Waydroid install.", [])
    if kind == "java_jar":
        return ("jvm_sandbox", f"Java archive {real_path.name} should be launched inside a Bubblewrap sandbox.", [])
    if kind == "shell_script":
        return ("script_inspect_first", f"Inspect shell script {real_path.name} before running; never auto-execute.", [])

    return (
        "inspect_universal",
        f"Inspected {real_path.name} ({kind}); open with a matching local viewer or inspect bytes safely.",
        [],
    )


def inspect_file_open_anything(
    base_dir: Path,
    *,
    raw_path: str,
) -> tuple[int, dict[str, Any]]:
    """Symlink-safe magic-byte inspection and Open-Anything plan without executing the file."""
    status, real_path, msg = validate_safe_path(raw_path, base_dir=base_dir, must_exist=True)
    if status != 200 or real_path is None:
        err = "forbidden_secret_path" if status == 403 else ("not_found" if status == 404 else "invalid_path")
        return status, {"ok": False, "error": err, "reason": msg}

    if real_path.is_dir():
        kind = "macos_app" if real_path.suffix.lower() == ".app" else "folder"
        return 200, {
            "ok": True,
            "path": str(real_path),
            "name": real_path.name,
            "size": 0,
            "detected_kind": kind,
            "claimed_ext": real_path.suffix.lower(),
            "mislabeled": False,
            "magic_details": {},
            "strategy": "macos_app_inspect" if kind == "macos_app" else "open_folder",
            "recommended_action": (
                f"Inspect macOS app bundle {real_path.name} for Linux/web equivalents."
                if kind == "macos_app"
                else f"Open folder {real_path.name} in the local file manager."
            ),
            "alternatives": [],
            "safety": {
                "action": "allow",
                "risk_level": "low",
                "reasons": [],
                "explanation": "Directory path validated.",
                "archive_safe": True,
                "nested_archives": [],
            },
        }

    sniffed_kind, magic_details = sniff(real_path)
    target = detect(str(real_path))
    ext = real_path.suffix.lower()
    detected_kind = sniffed_kind or target.kind or EXT_KIND.get(ext) or "unknown"
    verdict = scan_file_safety(real_path, detected_kind=detected_kind)

    archive_safe = True
    if verdict.action == "refuse" and any(
        kw in " ".join(verdict.reasons).lower()
        for kw in ("zip", "bomb", "archive", "traversal", "ratio", "uncompressed", "nested")
    ):
        archive_safe = False

    strategy, recommended_action, alternatives = _build_open_plan(
        real_path,
        detected_kind,
        magic_details,
        verdict.action,
        verdict.explanation,
    )

    try:
        size = int(real_path.stat().st_size)
    except OSError:
        size = 0

    return 200, {
        "ok": True,
        "path": str(real_path),
        "name": real_path.name,
        "size": size,
        "detected_kind": detected_kind,
        "claimed_ext": ext,
        "mislabeled": bool(verdict.is_mislabeled or target.detail.get("mislabeled") == "true"),
        "magic_details": dict(magic_details),
        "strategy": strategy,
        "recommended_action": recommended_action,
        "alternatives": alternatives,
        "safety": {
            "action": verdict.action,
            "risk_level": verdict.risk_level,
            "reasons": list(verdict.reasons),
            "explanation": verdict.explanation,
            "archive_safe": archive_safe,
            "nested_archives": list(verdict.nested_archives),
        },
    }


def _receipts_path(base_dir: Path) -> Path:
    return base_dir / "files" / "cleanup_receipts.json"


def _load_receipts(base_dir: Path) -> dict[str, dict[str, Any]]:
    path = _receipts_path(base_dir)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {str(k): v for k, v in data.items() if isinstance(v, dict)}
    except (OSError, ValueError):
        return {}
    return {}


def _save_receipts(base_dir: Path, receipts: dict[str, dict[str, Any]]) -> None:
    if len(receipts) > _MAX_RECEIPTS:
        keys = list(receipts.keys())[-_MAX_RECEIPTS:]
        receipts = {k: receipts[k] for k in keys}
    write_atomic_json(_receipts_path(base_dir), receipts, keep_backup=True, mode=0o600)


def _get_broker(base_dir: Path, permission_broker: Any) -> PermissionBroker:
    if permission_broker is not None:
        return permission_broker
    return PermissionBroker(confirm=None, base_dir=base_dir)


def preview_folder_cleanup(
    base_dir: Path,
    *,
    raw_dir: str | None = None,
) -> tuple[int, dict[str, Any]]:
    """Read-only dry-run cleanup & duplicate preview with Preview-before-doing report."""
    if raw_dir and str(raw_dir).strip():
        status, target_dir, msg = validate_safe_path(
            str(raw_dir), base_dir=base_dir, must_exist=True, expect_dir=True
        )
        if status != 200 or target_dir is None:
            err = "forbidden_secret_path" if status == 403 else ("not_found" if status == 404 else "invalid_path")
            return status, {"ok": False, "error": err, "reason": msg}
    else:
        target_dir = resolve_default_downloads_dir(base_dir)
        blocked, reason = is_forbidden_secret_path(target_dir, base_dir=base_dir)
        if blocked:
            return 403, {"ok": False, "error": "forbidden_secret_path", "reason": reason}
        if not target_dir.is_dir():
            prev = build_file_preview([], title=f"Cleanup preview: {target_dir.name}", rewind_base_dir=base_dir)
            return 200, {
                "ok": True,
                "dry_run": True,
                "exists": False,
                "dir": str(target_dir),
                "move_count": 0,
                "categories": {},
                "moves": [],
                "duplicate_count": 0,
                "duplicate_groups": [],
                "byte_savings": 0,
                "byte_savings_mb": 0.0,
                "rewind_ready": prev.rewind_ready,
                "preview": prev.to_dict(),
            }

    plan = plan_folder_cleanup(target_dir)
    dups = find_duplicates(target_dir)
    planned_ops = [
        PlannedFileOp(
            op="move",
            path=str(m["src"]),
            destination=str(m["dst"]),
            reason=f"Organize into {m['category']}/",
        )
        for m in plan.get("moves", [])
    ]
    prev = build_file_preview(
        planned_ops,
        title=f"Cleanup preview: {target_dir.name}",
        rewind_base_dir=base_dir,
    )
    wasted = int(dups.get("wasted_bytes", 0))
    return 200, {
        "ok": True,
        "dry_run": True,
        "exists": True,
        "dir": str(target_dir),
        "move_count": int(plan.get("count", 0)),
        "categories": dict(plan.get("categories", {})),
        "moves": list(plan.get("moves", [])),
        "duplicate_count": int(dups.get("duplicate_count", 0)),
        "duplicate_groups": list(dups.get("groups", [])),
        "byte_savings": wasted,
        "byte_savings_mb": round(wasted / (1024 * 1024), 4),
        "rewind_ready": prev.rewind_ready,
        "preview": prev.to_dict(),
    }


def apply_folder_cleanup_gated(
    base_dir: Path,
    *,
    raw_dir: str | None = None,
    confirmed: bool = False,
    permission_broker: Any = None,
    approval_token: str | None = None,
    confirmation_store: Any = None,
) -> tuple[int, dict[str, Any]]:
    """Fail-closed PermissionBroker-gated cleanup with Rewind checkpoint & undo token."""
    target_str = str(raw_dir).strip() if raw_dir else str(resolve_default_downloads_dir(base_dir))
    status, target_dir, msg = validate_safe_path(
        target_str, base_dir=base_dir, must_exist=True, expect_dir=True
    )
    if status != 200 or target_dir is None:
        err = "forbidden_secret_path" if status == 403 else ("not_found" if status == 404 else "invalid_path")
        return status, {"ok": False, "error": err, "reason": msg}

    tok = (approval_token or "").strip()
    if tok:
        from sios.security.web_confirm import make_scoped_approval_broker

        accepted = False
        if confirmation_store is not None:
            candidates = [str(target_dir)]
            if target_str != str(target_dir):
                candidates.append(target_str)
            for cand in candidates:
                if confirmation_store.consume_approval(tok, "files_cleanup_apply", cand):
                    accepted = True
                    break
        if not accepted:
            return 403, {
                "ok": False,
                "error": "invalid_approval_token",
                "reason": "Approval token is invalid, expired, already used, or bound to a different action/target.",
                "requires_confirm": True,
            }
        broker = make_scoped_approval_broker(base_dir, base_broker=permission_broker)
    else:
        if not confirmed:
            return 403, {
                "ok": False,
                "error": "confirmation_required",
                "reason": "Explicit confirmation (confirmed=true) is required before organizing files.",
                "requires_confirm": True,
            }
        broker = _get_broker(base_dir, permission_broker)
    decision = broker.authorize(
        "files_cleanup_apply",
        "confirm",
        {"dir": str(target_dir)},
        f"organize files in {target_dir.name}",
    )
    if not decision.allowed:
        return 403, {
            "ok": False,
            "error": "permission_denied",
            "reason": decision.reason,
            "requires_confirm": decision.requires_confirm,
        }

    result = apply_folder_cleanup(target_dir, base_dir=base_dir)
    snapshot_id = str(result.get("rewind_snapshot_id", ""))
    undo_token = secrets.token_urlsafe(18) if snapshot_id else ""
    receipt = {
        "undo_token": undo_token,
        "dir": str(target_dir),
        "rewind_snapshot_id": snapshot_id,
        "moved": int(result.get("moved", 0)),
        "moves": list(result.get("moves", [])),
        "created_at": datetime.now(timezone.utc).isoformat(),
        "undone": False,
    }
    if undo_token:
        receipts = _load_receipts(base_dir)
        receipts[undo_token] = receipt
        _save_receipts(base_dir, receipts)

    return 200, {
        "ok": bool(result.get("ok", False)),
        "dir": str(target_dir),
        "moved": receipt["moved"],
        "moves": receipt["moves"],
        "rewind_snapshot_id": snapshot_id,
        "undo_token": undo_token,
        "receipt": receipt,
    }


def undo_folder_cleanup_gated(
    base_dir: Path,
    *,
    undo_token: str,
    confirmed: bool = False,
    permission_broker: Any = None,
    approval_token: str | None = None,
    confirmation_store: Any = None,
) -> tuple[int, dict[str, Any]]:
    """Fail-closed PermissionBroker-gated Rewind undo for a previous cleanup receipt."""
    token = (undo_token or "").strip()
    if not token:
        return 400, {"ok": False, "error": "missing_undo_token", "reason": "undo_token is required."}

    tok = (approval_token or "").strip()
    if not tok and not confirmed:
        return 403, {
            "ok": False,
            "error": "confirmation_required",
            "reason": "Explicit confirmation (confirmed=true) is required before undoing cleanup.",
            "requires_confirm": True,
        }

    receipts = _load_receipts(base_dir)
    receipt = receipts.get(token)
    if receipt is None:
        return 404, {"ok": False, "error": "unknown_undo_token", "reason": "Undo token not found."}
    if receipt.get("undone"):
        return 409, {"ok": False, "error": "already_undone", "reason": "This cleanup has already been undone."}

    folder = str(receipt.get("dir", ""))
    snapshot_id = str(receipt.get("rewind_snapshot_id", ""))
    status, target_dir, msg = validate_safe_path(
        folder, base_dir=base_dir, must_exist=True, expect_dir=True
    )
    if status != 200 or target_dir is None:
        err = "forbidden_secret_path" if status == 403 else "not_found"
        return status, {"ok": False, "error": err, "reason": msg}

    if tok:
        from sios.security.web_confirm import make_scoped_approval_broker

        if confirmation_store is None or not confirmation_store.consume_approval(
            tok, "files_cleanup_undo", token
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
        "files_cleanup_undo",
        "confirm",
        {"dir": str(target_dir), "undo_token": token},
        f"undo file cleanup in {target_dir.name}",
    )
    if not decision.allowed:
        return 403, {
            "ok": False,
            "error": "permission_denied",
            "reason": decision.reason,
            "requires_confirm": decision.requires_confirm,
        }

    res = undo_folder_cleanup(target_dir, snapshot_id, base_dir=base_dir)
    removed_moved = 0
    if res.get("ok"):
        for m in receipt.get("moves") or []:
            if not isinstance(m, dict):
                continue
            src_p = Path(str(m.get("src", "")))
            dst_p = Path(str(m.get("dst", "")))
            try:
                dst_real = dst_p.resolve()
                dst_real.relative_to(target_dir.resolve())
            except (OSError, ValueError):
                continue
            if dst_p != src_p and src_p.is_file() and dst_p.is_file() and not dst_p.is_symlink():
                try:
                    dst_p.unlink()
                    removed_moved += 1
                except OSError:
                    pass
        for sub in list(target_dir.iterdir()):
            if sub.is_dir() and not sub.is_symlink():
                try:
                    if not any(sub.iterdir()):
                        sub.rmdir()
                except OSError:
                    pass
    receipt["undone"] = bool(res.get("ok", False))
    receipt["undone_at"] = datetime.now(timezone.utc).isoformat()
    receipts[token] = receipt
    _save_receipts(base_dir, receipts)

    return 200, {
        "ok": bool(res.get("ok", False)),
        "dir": str(target_dir),
        "undo_token": token,
        "rewind_snapshot_id": snapshot_id,
        "files_restored": int(res.get("files_restored", 0)),
        "files_deleted": int(res.get("files_deleted", 0)) + removed_moved,
        "message": str(res.get("message", "")),
    }
