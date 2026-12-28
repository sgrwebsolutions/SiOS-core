"""Safe Local Self-Repair & Recovery Engine (ADR 0131).

Diagnoses common local SiOS health, permission, corruption, and safety-net issues
inside SIOS_HOME with zero sudo and zero external calls, then plans and executes
strictly reversible local repairs gated by a single-use confirm_token and wired
into the 19-subsystem Rewind Hub.
"""

from __future__ import annotations

import json
import os
import secrets
import shutil
import stat
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

STATE_FILENAME = "self_repair_state.json"
QUARANTINE_DIRNAME = "quarantine"
TOKEN_TTL_SECONDS = 900
MAX_UNDO_RECORDS = 20
LOW_DISK_WARN_MIB = 500.0


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _resolve_home(sios_home: Path | str | None = None) -> Path:
    if sios_home is not None:
        return Path(sios_home).expanduser().resolve()
    env_home = os.environ.get("SIOS_HOME")
    if env_home:
        return Path(env_home).expanduser().resolve()
    from sios.paths import sios_home as default_sios_home

    return default_sios_home().resolve()


def _is_within(child: Path, parent: Path) -> bool:
    try:
        real_parent = Path(os.path.realpath(str(parent)))
        real_child = Path(os.path.realpath(str(child)))
        real_child.relative_to(real_parent)
        return True
    except ValueError:
        return False


def _ensure_private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    encoded = json.dumps(payload, indent=2, sort_keys=True).encode("utf-8")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, encoded)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _load_state(base: Path) -> dict[str, Any]:
    path = base / STATE_FILENAME
    default: dict[str, Any] = {
        "schema_version": 1,
        "pending_tokens": {},
        "undo_records": [],
    }
    if not path.is_file() or path.is_symlink():
        return default
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default
    if not isinstance(raw, dict):
        return default
    pending = raw.get("pending_tokens")
    undo = raw.get("undo_records")
    return {
        "schema_version": 1,
        "pending_tokens": pending if isinstance(pending, dict) else {},
        "undo_records": undo if isinstance(undo, list) else [],
    }


def _save_state(base: Path, state: dict[str, Any]) -> None:
    now = time.time()
    pending = state.get("pending_tokens")
    cleaned_tokens: dict[str, Any] = {}
    if isinstance(pending, dict):
        for tok, meta in pending.items():
            if not isinstance(tok, str) or not isinstance(meta, dict):
                continue
            exp = float(meta.get("expires_at") or 0.0)
            if exp > now:
                cleaned_tokens[tok] = meta
    records = state.get("undo_records")
    if not isinstance(records, list):
        records = []
    trimmed_records = records[-MAX_UNDO_RECORDS:]
    payload = {
        "schema_version": 1,
        "updated_at": _utc_now_iso(),
        "pending_tokens": cleaned_tokens,
        "undo_records": trimmed_records,
    }
    _atomic_write_json(base / STATE_FILENAME, payload)


def _check_core_integrity() -> tuple[dict[str, Any], list[dict[str, Any]]]:
    issues: list[dict[str, Any]] = []
    try:
        from sios.ui.perf_recovery_api import verify_protected_core

        res = verify_protected_core()
        healthy = bool(res.get("healthy", False))
        files_checked = int(res.get("files_checked") or 0)
        mismatches = len(res.get("mismatches") or [])
        extras = len(res.get("extra_files") or [])
        manifest_status = str(res.get("manifest_status") or "unknown")
    except Exception:
        healthy = False
        files_checked = 0
        mismatches = 0
        extras = 0
        manifest_status = "unavailable"

    if not healthy:
        issues.append(
            {
                "id": "core_integrity_drift",
                "pillar": "core_integrity",
                "severity": "high",
                "auto_fixable": False,
                "action": "manual_review",
                "target": "protected_manifest.json",
                "detail": (
                    f"Protected core integrity check reported status={manifest_status} "
                    f"(mismatches={mismatches}, extras={extras})."
                ),
            }
        )
    summary = (
        f"Protected core manifest verified ({files_checked} files, 0 mismatches, 0 extras)."
        if healthy
        else f"Protected core needs review (status={manifest_status}, mismatches={mismatches}, extras={extras})."
    )
    check = {
        "id": "core_integrity",
        "title": "Protected Core Integrity",
        "status": "pass" if healthy else "attention",
        "summary": summary,
        "metrics": {
            "healthy": healthy,
            "files_checked": files_checked,
            "mismatches": mismatches,
            "extras": extras,
            "manifest_status": manifest_status,
        },
    }
    return check, issues


def _check_local_store_health(base: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    issues: list[dict[str, Any]] = []
    checked_json = 0
    loose_files: list[str] = []
    corrupt_files: list[str] = []
    backups_dir_loose = False

    if base.is_dir() and not base.is_symlink():
        try:
            entries = sorted(os.scandir(base), key=lambda e: e.name)
        except OSError:
            entries = []
        for entry in entries:
            if entry.is_symlink():
                continue
            p = Path(entry.path)
            if not entry.is_file(follow_symlinks=False) or p.suffix.lower() != ".json":
                continue
            try:
                st = os.lstat(p)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            checked_json += 1
            mode_int = stat.S_IMODE(st.st_mode)
            if (mode_int & 0o077) != 0:
                loose_files.append(entry.name)
                issues.append(
                    {
                        "id": f"loose_perms:{entry.name}",
                        "pillar": "local_store_health",
                        "severity": "medium",
                        "auto_fixable": True,
                        "action": "tighten_permissions",
                        "target": entry.name,
                        "current_mode": oct(mode_int),
                        "desired_mode": "0o600",
                        "detail": f"Local store '{entry.name}' has mode {oct(mode_int)} instead of owner-only 0o600.",
                    }
                )
            try:
                json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError, UnicodeDecodeError):
                corrupt_files.append(entry.name)
                issues.append(
                    {
                        "id": f"corrupt_json:{entry.name}",
                        "pillar": "local_store_health",
                        "severity": "high",
                        "auto_fixable": True,
                        "action": "quarantine_corrupt_json",
                        "target": entry.name,
                        "detail": f"Local store '{entry.name}' is unreadable or invalid JSON and can be safely quarantined.",
                    }
                )

        bdir = base / "backups"
        if bdir.exists() and not bdir.is_symlink() and bdir.is_dir():
            try:
                bst = os.lstat(bdir)
                bmode = stat.S_IMODE(bst.st_mode)
                if (bmode & 0o077) != 0:
                    backups_dir_loose = True
                    issues.append(
                        {
                            "id": "loose_perms:backups",
                            "pillar": "local_store_health",
                            "severity": "medium",
                            "auto_fixable": True,
                            "action": "tighten_permissions",
                            "target": "backups",
                            "current_mode": oct(bmode),
                            "desired_mode": "0o700",
                            "detail": f"Backups folder has mode {oct(bmode)} instead of owner-only 0o700.",
                        }
                    )
            except OSError:
                pass

    ok = not loose_files and not corrupt_files and not backups_dir_loose
    if ok:
        summary = (
            f"All {checked_json} local JSON store(s) are valid JSON with strict 0o600 permissions."
            if checked_json > 0
            else "No local JSON stores found yet; new stores default to strict 0o600 permissions."
        )
    else:
        parts: list[str] = []
        if loose_files or backups_dir_loose:
            parts.append(f"{len(loose_files) + (1 if backups_dir_loose else 0)} loose permission(s)")
        if corrupt_files:
            parts.append(f"{len(corrupt_files)} corrupt JSON file(s)")
        summary = "Local store health found " + " and ".join(parts) + " (safe local repair available)."

    check = {
        "id": "local_store_health",
        "title": "Local Store Health & Permissions",
        "status": "pass" if ok else "attention",
        "summary": summary,
        "metrics": {
            "checked_json_count": checked_json,
            "loose_files": loose_files,
            "corrupt_files": corrupt_files,
            "backups_dir_loose": backups_dir_loose,
        },
    }
    return check, issues


def _check_backup_rewind_safety(base: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    issues: list[dict[str, Any]] = []
    backup_count = 0
    try:
        from sios.core.personal_backup import list_backups

        bk = list_backups(sios_home=base)
        backup_count = int(bk.get("count") or 0)
    except Exception:
        backup_count = 0

    rewind_count = 0
    has_self_repair_rewind = False
    try:
        from sios.core.rewind_hub import VALID_REWIND_SOURCES

        rewind_count = len(VALID_REWIND_SOURCES)
        has_self_repair_rewind = "self_repair" in VALID_REWIND_SOURCES
    except Exception:
        rewind_count = 0

    if backup_count == 0:
        issues.append(
            {
                "id": "missing_baseline_backup",
                "pillar": "backup_rewind_safety",
                "severity": "low",
                "auto_fixable": True,
                "action": "create_baseline_backup",
                "target": "backups",
                "detail": "No personal backup bundle exists yet; safe repair can create a verified baseline backup.",
            }
        )

    ok = backup_count > 0 and rewind_count >= 19 and has_self_repair_rewind
    if ok:
        summary = f"Safety net ready: {backup_count} verified backup(s) and {rewind_count}-subsystem Rewind Hub online."
    elif backup_count == 0:
        summary = f"0 personal backups found (Rewind Hub has {rewind_count} subsystems). Create a baseline backup before changes."
    else:
        summary = f"{backup_count} backup(s) found; Rewind Hub reports {rewind_count} subsystems."

    check = {
        "id": "backup_rewind_safety",
        "title": "Backup & Rewind Safety Net",
        "status": "pass" if ok else "attention",
        "summary": summary,
        "metrics": {
            "backup_count": backup_count,
            "rewind_subsystems": rewind_count,
            "self_repair_in_rewind": has_self_repair_rewind,
        },
    }
    return check, issues


def _check_disk_runtime_headroom(base: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    issues: list[dict[str, Any]] = []
    probe = base if base.exists() else base.parent
    if not probe.exists():
        probe = Path("/")
    try:
        usage = shutil.disk_usage(probe)
        free_mib = round(usage.free / (1024 * 1024), 1)
    except OSError:
        free_mib = -1.0

    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    low_disk = 0.0 <= free_mib < LOW_DISK_WARN_MIB
    if low_disk:
        issues.append(
            {
                "id": "low_disk_space",
                "pillar": "disk_runtime_headroom",
                "severity": "medium",
                "auto_fixable": False,
                "action": "free_disk_space",
                "target": str(base),
                "detail": f"Only {free_mib:.1f} MiB free on SIOS_HOME volume (recommended >= {int(LOW_DISK_WARN_MIB)} MiB).",
            }
        )

    ok = not low_disk and free_mib >= 0.0
    summary = (
        f"Plenty of headroom: {free_mib:.1f} MiB free on disk, Python {py_ver}."
        if ok
        else f"Disk headroom needs attention ({free_mib:.1f} MiB free), Python {py_ver}."
    )
    check = {
        "id": "disk_runtime_headroom",
        "title": "Disk & Runtime Headroom",
        "status": "pass" if ok else "attention",
        "summary": summary,
        "metrics": {
            "free_mib": free_mib,
            "warn_threshold_mib": LOW_DISK_WARN_MIB,
            "python_version": py_ver,
        },
    }
    return check, issues


def _check_ui_recovery_readiness() -> tuple[dict[str, Any], list[dict[str, Any]]]:
    issues: list[dict[str, Any]] = []
    web_dir = Path(__file__).resolve().parent.parent / "ui" / "web"
    index_html = web_dir / "index.html"
    cc_js = web_dir / "control_center.js"

    index_ok = index_html.is_file() and os.access(index_html, os.R_OK)
    js_ok = cc_js.is_file() and os.access(cc_js, os.R_OK)
    ok = index_ok and js_ok
    if not ok:
        missing = []
        if not index_ok:
            missing.append("index.html")
        if not js_ok:
            missing.append("control_center.js")
        issues.append(
            {
                "id": "ui_assets_missing",
                "pillar": "ui_recovery_readiness",
                "severity": "high",
                "auto_fixable": False,
                "action": "manual_review",
                "target": ", ".join(missing),
                "detail": f"Breath UI recovery asset(s) missing or unreadable: {', '.join(missing)}.",
            }
        )
    summary = (
        "Breath UI recovery assets (index.html and control_center.js) are present and readable."
        if ok
        else "One or more Breath UI recovery assets are missing or unreadable."
    )
    check = {
        "id": "ui_recovery_readiness",
        "title": "UI & Recovery Readiness",
        "status": "pass" if ok else "attention",
        "summary": summary,
        "metrics": {
            "index_html_readable": index_ok,
            "control_center_js_readable": js_ok,
        },
    }
    return check, issues


def diagnose_self_repair(sios_home: Path | str | None = None) -> dict[str, Any]:
    """Run a fast, 100% local, zero-sudo 5-pillar self-diagnostic inside SIOS_HOME."""
    base = _resolve_home(sios_home)
    checks: list[dict[str, Any]] = []
    issues: list[dict[str, Any]] = []

    for check_item, check_issues in (
        _check_core_integrity(),
        _check_local_store_health(base),
        _check_backup_rewind_safety(base),
        _check_disk_runtime_headroom(base),
        _check_ui_recovery_readiness(),
    ):
        checks.append(check_item)
        issues.extend(check_issues)

    from sios.core.human_errors import get_recent_friendly_errors

    recent_errors = get_recent_friendly_errors(limit=5, sios_home=base)
    recovery_suggestions: list[dict[str, str]] = []
    seen_labels: set[str] = set()
    for err_entry in recent_errors:
        for act in err_entry.get("suggested_actions") or []:
            if not isinstance(act, dict):
                continue
            label = str(act.get("label") or "").strip()
            if label and label not in seen_labels:
                seen_labels.add(label)
                recovery_suggestions.append(
                    {
                        "label": label,
                        "capability": str(act.get("capability") or "self_repair"),
                        "command": str(act.get("command") or "sios self-repair"),
                    }
                )

    auto_fixable_count = sum(1 for item in issues if item.get("auto_fixable"))
    healthy = len(issues) == 0
    if healthy:
        plain_summary = "All 5 local self-repair checks passed. Your SiOS settings, permissions, backups, and UI are healthy."
    else:
        plain_summary = (
            f"Found {len(issues)} issue(s) across 5 local checks "
            f"({auto_fixable_count} safely auto-fixable with preview and one-click undo)."
        )
    if recent_errors:
        latest_msg = str(recent_errors[0].get("human_message") or "").strip()
        next_lbl = recovery_suggestions[0]["label"] if recovery_suggestions else "Run a quick self-check"
        plain_summary += (
            f" Recent hiccup ({len(recent_errors)}): {latest_msg} Suggested next step: {next_lbl}."
        )

    return {
        "ok": True,
        "healthy": healthy,
        "issues": issues,
        "issue_count": len(issues),
        "auto_fixable_count": auto_fixable_count,
        "checks": checks,
        "recent_friendly_errors": recent_errors,
        "recent_error_count": len(recent_errors),
        "recovery_suggestions": recovery_suggestions,
        "plain_summary": plain_summary,
        "checked_at": _utc_now_iso(),
    }


def _build_planned_actions(diag: dict[str, Any]) -> list[dict[str, Any]]:
    actions: list[dict[str, Any]] = []
    corrupt_targets: set[str] = set()
    issues = diag.get("issues") or []
    for item in issues:
        if not isinstance(item, dict) or not item.get("auto_fixable"):
            continue
        if item.get("action") == "quarantine_corrupt_json":
            target = str(item.get("target") or "")
            if target:
                corrupt_targets.add(target)
                actions.append(
                    {
                        "action": "quarantine_corrupt_json",
                        "target": target,
                        "reversible": True,
                        "description": f"Move corrupt JSON '{target}' into SIOS_HOME/quarantine/ (0o600) so SiOS starts cleanly.",
                    }
                )
    for item in issues:
        if not isinstance(item, dict) or not item.get("auto_fixable"):
            continue
        act = item.get("action")
        target = str(item.get("target") or "")
        if act == "tighten_permissions" and target and target not in corrupt_targets:
            desired = str(item.get("desired_mode") or "0o600")
            actions.append(
                {
                    "action": "tighten_permissions",
                    "target": target,
                    "desired_mode": desired,
                    "reversible": True,
                    "description": f"Tighten '{target}' permissions from {item.get('current_mode', 'loose')} to {desired}.",
                }
            )
        elif act == "create_baseline_backup":
            actions.append(
                {
                    "action": "create_baseline_backup",
                    "target": "backups",
                    "reversible": True,
                    "description": "Create a verified local baseline backup ('Auto-baseline before repair') before making changes.",
                }
            )
    return actions


def preview_safe_repairs(sios_home: Path | str | None = None) -> dict[str, Any]:
    """Preview strictly safe, reversible local repairs and issue a single-use 15-min confirm_token."""
    base = _resolve_home(sios_home)
    diag = diagnose_self_repair(sios_home=base)
    planned = _build_planned_actions(diag)

    if not planned:
        summary = "No safe local repairs are needed right now."
        return {
            "ok": True,
            "has_repairs": False,
            "confirm_token": None,
            "expires_in_seconds": 0,
            "planned_actions": [],
            "action_count": 0,
            "diagnosis": diag,
            "summary": summary,
            "plain_summary": summary,
        }

    token = secrets.token_urlsafe(18)
    state = _load_state(base)
    state["pending_tokens"][token] = {
        "created_at": _utc_now_iso(),
        "expires_at": time.time() + TOKEN_TTL_SECONDS,
        "planned_actions": planned,
    }
    _save_state(base, state)

    summary = (
        f"Ready to apply {len(planned)} safe local repair(s) inside SIOS_HOME "
        "(zero sudo, fully reversible via Rewind Hub). Confirm to proceed."
    )
    return {
        "ok": True,
        "has_repairs": True,
        "confirm_token": token,
        "expires_in_seconds": TOKEN_TTL_SECONDS,
        "planned_actions": planned,
        "action_count": len(planned),
        "diagnosis": diag,
        "summary": summary,
        "plain_summary": summary,
    }


def _execute_planned_action(base: Path, action: dict[str, Any]) -> dict[str, Any] | None:
    kind = str(action.get("action") or "")
    target = str(action.get("target") or "").strip()
    if kind == "quarantine_corrupt_json":
        if not target or "/" in target or "\\" in target or target in (".", ".."):
            return None
        src = base / target
        if not src.exists() or src.is_symlink() or not src.is_file() or not _is_within(src, base):
            return None
        st = os.lstat(src)
        orig_mode = stat.S_IMODE(st.st_mode)
        qdir = base / QUARANTINE_DIRNAME
        _ensure_private_dir(qdir)
        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        dst = qdir / f"{target}.{ts}.corrupt"
        if dst.exists():
            dst = qdir / f"{target}.{ts}.{secrets.token_hex(2)}.corrupt"
        os.replace(src, dst)
        try:
            os.chmod(dst, 0o600)
        except OSError:
            pass
        return {
            "kind": "quarantine_corrupt_json",
            "target": target,
            "original_path": str(src),
            "quarantine_path": str(dst),
            "original_mode": orig_mode,
        }

    if kind == "tighten_permissions":
        if not target or "/" in target or "\\" in target or target in (".", ".."):
            return None
        path = base / target
        if not path.exists() or path.is_symlink() or not _is_within(path, base):
            return None
        st = os.lstat(path)
        orig_mode = stat.S_IMODE(st.st_mode)
        new_mode = 0o700 if path.is_dir() else 0o600
        os.chmod(path, new_mode)
        return {
            "kind": "tighten_permissions",
            "target": target,
            "path": str(path),
            "original_mode": orig_mode,
            "new_mode": new_mode,
        }

    if kind == "create_baseline_backup":
        from sios.core.personal_backup import create_backup_bundle

        res = create_backup_bundle(label="Auto-baseline before repair", sios_home=base)
        if not res.get("ok"):
            return None
        return {
            "kind": "create_baseline_backup",
            "target": "backups",
            "bundle_id": str(res.get("bundle_id") or ""),
            "bundle_path": str(res.get("bundle_path") or ""),
        }

    return None


def apply_safe_repairs(
    confirm_token: str | None,
    *,
    sios_home: Path | str | None = None,
) -> dict[str, Any]:
    """Apply planned safe local repairs after validating and consuming a single-use confirm_token."""
    base = _resolve_home(sios_home)
    tok = str(confirm_token or "").strip()
    if not tok:
        return {
            "ok": False,
            "error": "missing_confirm_token",
            "message": "A single-use confirm_token from preview_safe_repairs is required.",
            "plain_summary": "Repair blocked: please preview repairs first to get a confirmation token.",
        }

    state = _load_state(base)
    pending = state.get("pending_tokens") or {}
    meta = pending.pop(tok, None)
    if not isinstance(meta, dict):
        return {
            "ok": False,
            "error": "invalid_confirm_token",
            "message": "Confirmation token is invalid, expired, or already used.",
            "plain_summary": "Repair blocked: confirmation token is invalid or already used.",
        }

    exp = float(meta.get("expires_at") or 0.0)
    if exp <= time.time():
        _save_state(base, state)
        return {
            "ok": False,
            "error": "expired_confirm_token",
            "message": "Confirmation token has expired. Please run preview again.",
            "plain_summary": "Repair blocked: confirmation token expired. Please preview again.",
        }

    # Consume token immediately before mutating anything.
    _save_state(base, state)

    planned = meta.get("planned_actions") or []
    executed: list[dict[str, Any]] = []
    for act in planned:
        if not isinstance(act, dict):
            continue
        rec = _execute_planned_action(base, act)
        if rec is not None:
            executed.append(rec)

    undo_id = f"rep-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-{secrets.token_hex(3)}"
    summary = f"Applied {len(executed)} safe local repair(s) inside SIOS_HOME."
    state = _load_state(base)
    state["undo_records"].append(
        {
            "undo_id": undo_id,
            "timestamp": _utc_now_iso(),
            "summary": summary,
            "actions": executed,
            "undone": False,
        }
    )
    _save_state(base, state)

    after_diag = diagnose_self_repair(sios_home=base)
    return {
        "ok": True,
        "undo_id": undo_id,
        "applied_actions": executed,
        "applied_count": len(executed),
        "diagnosis": after_diag,
        "plain_summary": (
            f"Completed {len(executed)} safe local repair(s) (undo ID: {undo_id}). "
            f"{after_diag['plain_summary']}"
        ),
    }


def undo_safe_repairs(
    undo_id: str | None = None,
    *,
    sios_home: Path | str | None = None,
) -> dict[str, Any]:
    """Undo a previous safe self-repair by restoring permissions and quarantined files."""
    base = _resolve_home(sios_home)
    state = _load_state(base)
    records = state.get("undo_records") or []

    target_rec: dict[str, Any] | None = None
    want_id = str(undo_id or "").strip()
    for rec in reversed(records):
        if not isinstance(rec, dict) or rec.get("undone"):
            continue
        if want_id and str(rec.get("undo_id") or "") != want_id:
            continue
        target_rec = rec
        break

    if target_rec is None:
        return {
            "ok": False,
            "error": "nothing_to_undo",
            "message": "No reversible self-repair record found to undo.",
            "plain_summary": "There is no self-repair change available to undo.",
        }

    restored: list[dict[str, Any]] = []
    actions = target_rec.get("actions") or []
    for item in reversed(actions):
        if not isinstance(item, dict):
            continue
        kind = str(item.get("kind") or "")
        if kind == "tighten_permissions":
            p = Path(str(item.get("path") or ""))
            orig_mode = int(item.get("original_mode") or 0o600)
            if p.exists() and not p.is_symlink() and _is_within(p, base):
                os.chmod(p, orig_mode)
                restored.append({"kind": kind, "target": item.get("target"), "restored_mode": oct(orig_mode)})
        elif kind == "quarantine_corrupt_json":
            qpath = Path(str(item.get("quarantine_path") or ""))
            opath = Path(str(item.get("original_path") or ""))
            orig_mode = int(item.get("original_mode") or 0o600)
            if (
                qpath.exists()
                and not qpath.is_symlink()
                and _is_within(qpath, base)
                and _is_within(opath, base)
            ):
                os.replace(qpath, opath)
                os.chmod(opath, orig_mode)
                restored.append({"kind": kind, "target": item.get("target"), "restored_mode": oct(orig_mode)})
        elif kind == "create_baseline_backup":
            restored.append(
                {
                    "kind": kind,
                    "target": item.get("bundle_id") or "backups",
                    "kept_safety_backup": True,
                }
            )

    target_rec["undone"] = True
    target_rec["undone_at"] = _utc_now_iso()
    _save_state(base, state)

    rid = str(target_rec.get("undo_id") or "")
    return {
        "ok": True,
        "undo_id": rid,
        "restored": restored,
        "restored_count": len(restored),
        "plain_summary": f"Undid self-repair '{rid}' and restored {len(restored)} item(s).",
    }
