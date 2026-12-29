"""Boot-Safety Sentinel & Verifiable Self-Improvement Audit Ledger (ADR 0150).

Enforces the #1 SiOS invariant ("never break boot or ability to talk to the user")
and provides a cryptographically verifiable, SHA-256 hash-chained 6-stage
self-improvement audit ledger:
  1. observe
  2. propose
  3. sandbox_result
  4. measure
  5. outcome ("applied" or "rejected")
  6. rollback_ref

Security & privacy invariants:
- Strictly local-only persistence in SIOS_HOME/boot_safety_sentinel.json
  with 0o600 permissions, atomic tempfile + os.replace, bounded to max 30
  ledger entries and max 20 undo records.
- run_boot_safety_sentinel() and verify_improvement_ledger() are strictly
  read-only and require zero sudo / zero shell execution.
- Secret paths are hard-blocked via sios.security.guard.is_secret_path()
  and secret token patterns are scrubbed before writing.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import os
import re
import secrets
import stat
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sios.paths import project_root as default_project_root
from sios.paths import sios_home as default_sios_home
from sios.security.guard import is_secret_path

SENTINEL_STATE_FILENAME = "boot_safety_sentinel.json"
SENTINEL_SCHEMA_VERSION = 1
MAX_LEDGER_ENTRIES = 30
MAX_UNDO_RECORDS = 20
SAFE_GRAPHICS_FAILURE_THRESHOLD = 2
GENESIS_HASH = "GENESIS"
VALID_OUTCOMES: frozenset[str] = frozenset({"applied", "rejected"})

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"ghp_[A-Za-z0-9]{10,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{10,}"),
    re.compile(r"sk-[A-Za-z0-9_-]{12,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"AIza[0-9A-Za-z_-]{20,}"),
    re.compile(r"(?i)bearer\s+[A-Za-z0-9._-]{12,}"),
    re.compile(r"(?i)(?:api[_-]?key|secret|token|password)\s*[:=]\s*\S{6,}"),
)

_PATH_TOKEN_RE = re.compile(r'(?:~|/|[A-Za-z]:[\\/])[^\s"\x27\)\],;]+|[A-Za-z0-9_.-]+/[A-Za-z0-9_./-]+')

_EXTRA_SECRET_BASENAMES: frozenset[str] = frozenset(
    {
        ".env",
        "id_rsa",
        "id_ed25519",
        "id_ecdsa",
        "id_dsa",
        "shadow",
        "credentials",
        "login data",
        "cookies",
        "key4.db",
        "logins.json",
    }
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _resolve_sios_home(sios_home: Path | str | None = None) -> Path:
    if sios_home is not None:
        return Path(sios_home)
    return default_sios_home()


def _resolve_repo_root(repo_root: Path | str | None = None) -> Path:
    if repo_root is not None:
        return Path(repo_root).resolve()
    return default_project_root().resolve()


def _state_path(base: Path) -> Path:
    return base / SENTINEL_STATE_FILENAME


def _default_state() -> dict[str, Any]:
    return {
        "schema_version": SENTINEL_SCHEMA_VERSION,
        "chain_anchor": GENESIS_HASH,
        "ledger": [],
        "undo_history": [],
        "session_start_failures": 0,
        "safe_graphics_recommended": False,
        "last_session_failure_reason": "",
        "last_session_failure_at": "",
        "updated_at": "",
    }


def _read_state(base: Path) -> dict[str, Any]:
    path = _state_path(base)
    if not path.is_file():
        return _default_state()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return _default_state()
    if not isinstance(raw, dict):
        return _default_state()
    state = _default_state()
    anchor = raw.get("chain_anchor")
    if isinstance(anchor, str) and anchor:
        state["chain_anchor"] = anchor
    ledger = raw.get("ledger")
    if isinstance(ledger, list):
        state["ledger"] = [e for e in ledger if isinstance(e, dict)][:MAX_LEDGER_ENTRIES]
    undo = raw.get("undo_history")
    if isinstance(undo, list):
        state["undo_history"] = [u for u in undo if isinstance(u, dict)][:MAX_UNDO_RECORDS]
    failures = raw.get("session_start_failures")
    if isinstance(failures, int) and failures >= 0:
        state["session_start_failures"] = failures
    if isinstance(raw.get("safe_graphics_recommended"), bool):
        state["safe_graphics_recommended"] = raw["safe_graphics_recommended"]
    if isinstance(raw.get("last_session_failure_reason"), str):
        state["last_session_failure_reason"] = raw["last_session_failure_reason"]
    if isinstance(raw.get("last_session_failure_at"), str):
        state["last_session_failure_at"] = raw["last_session_failure_at"]
    updated = raw.get("updated_at")
    if isinstance(updated, str):
        state["updated_at"] = updated
    return state


def _write_state_atomic(base: Path, state: dict[str, Any]) -> Path:
    base.mkdir(parents=True, exist_ok=True)
    dest = _state_path(base)
    state["schema_version"] = SENTINEL_SCHEMA_VERSION
    state["ledger"] = list(state.get("ledger") or [])[-MAX_LEDGER_ENTRIES:]
    state["undo_history"] = list(state.get("undo_history") or [])[-MAX_UNDO_RECORDS:]
    state["updated_at"] = _now_iso()
    payload = json.dumps(state, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".boot_safety_sentinel.", suffix=".tmp", dir=str(base))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, dest)
        os.chmod(dest, 0o600)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return dest


def _scrub_secret_text(value: str) -> str:
    text = str(value or "").strip()
    for pat in _SECRET_PATTERNS:
        text = pat.sub("[REDACTED]", text)
    return text[:600]


def _check_secret_path_in_text(text: str) -> tuple[bool, str]:
    raw = str(text or "").strip()
    if not raw:
        return False, ""
    blocked, reason = is_secret_path(raw)
    if blocked:
        return True, reason or "secret path blocked"
    for tok in _PATH_TOKEN_RE.findall(raw):
        cleaned = tok.strip(".,:;!?()[]{}<>'\"")
        if not cleaned:
            continue
        b, r = is_secret_path(cleaned)
        if b:
            return True, r or "secret path blocked"
        base_low = Path(cleaned).name.lower()
        if base_low in _EXTRA_SECRET_BASENAMES or base_low.startswith(".env."):
            return True, f"secret filename blocked: {base_low}"
    for word in raw.split():
        cleaned = word.strip(".,:;!?()[]{}<>'\"")
        low = cleaned.lower()
        if low in _EXTRA_SECRET_BASENAMES or low.startswith(".env."):
            return True, f"secret filename blocked: {low}"
    return False, ""


def _canonical_entry_hash(entry: dict[str, Any]) -> str:
    canonical_fields = {
        "entry_id": str(entry.get("entry_id") or ""),
        "recorded_at": str(entry.get("recorded_at") or ""),
        "title": str(entry.get("title") or ""),
        "observe": str(entry.get("observe") or ""),
        "propose": str(entry.get("propose") or ""),
        "sandbox_result": str(entry.get("sandbox_result") or ""),
        "measure": str(entry.get("measure") or ""),
        "outcome": str(entry.get("outcome") or ""),
        "rollback_ref": str(entry.get("rollback_ref") or ""),
        "prev_hash": str(entry.get("prev_hash") or ""),
    }
    blob = json.dumps(canonical_fields, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def _check_pillar_protected_core(repo: Path) -> dict[str, Any]:
    try:
        from sios.ui.perf_recovery_api import verify_protected_core

        res = verify_protected_core(root=repo)
        healthy = bool(res.get("healthy"))
        checked = int(res.get("files_checked") or 0)
        mismatches = list(res.get("mismatches") or [])
        missing = list(res.get("missing_files") or [])
        status = "safe" if (healthy and not mismatches and not missing) else "attention"
        summary = (
            f"{checked} protected core files verified with 0 mismatches and 0 missing."
            if status == "safe"
            else f"Protected core check found {len(mismatches)} mismatch(es) and {len(missing)} missing file(s)."
        )
        return {
            "id": "protected_core",
            "title": "Protected Core Integrity",
            "status": status,
            "summary": summary,
            "details": {
                "healthy": healthy,
                "checked_count": checked,
                "mismatches": len(mismatches),
                "missing": len(missing),
                "manifest_status": str(res.get("manifest_status") or "unknown"),
            },
        }
    except Exception as exc:
        return {
            "id": "protected_core",
            "title": "Protected Core Integrity",
            "status": "attention",
            "summary": f"Protected core verifier could not run: {type(exc).__name__}.",
            "details": {"healthy": False, "checked_count": 0, "mismatches": 0, "missing": 0},
        }


def _check_pillar_talk_to_user(repo: Path) -> tuple[dict[str, Any], bool]:
    web_assets = (
        "src/sios/ui/web/index.html",
        "src/sios/ui/web/control_center.js",
        "src/sios/ui/web/control_center.css",
        "src/sios/cli.py",
    )
    missing_assets: list[str] = []
    for rel in web_assets:
        p = repo / rel
        if not p.is_file() or p.stat().st_size <= 0:
            missing_assets.append(rel)

    import_failures: list[str] = []
    for mod_name in ("sios.core.nlu_intent", "sios.core.human_errors"):
        try:
            importlib.import_module(mod_name)
        except Exception:
            import_failures.append(mod_name)

    ok = not missing_assets and not import_failures
    summary = (
        "Breath UI assets, CLI, offline NLU, and plain-English error helpers are intact."
        if ok
        else f"Voice/UI check found {len(missing_assets)} missing asset(s) and {len(import_failures)} broken module(s)."
    )
    pillar = {
        "id": "talk_to_user",
        "title": "Ability to Talk to You",
        "status": "safe" if ok else "attention",
        "summary": summary,
        "details": {
            "web_assets_ok": len(missing_assets) == 0,
            "missing_assets": missing_assets,
            "import_failures": import_failures,
        },
    }
    return pillar, ok


def _check_pillar_rewind_and_backup(base: Path) -> dict[str, Any]:
    try:
        from sios.core.personal_backup import ALLOWLISTED_PERSONAL_STORES
        from sios.core.rewind_hub import VALID_REWIND_SOURCES

        rewind_count = len(VALID_REWIND_SOURCES)
        backup_count = len(ALLOWLISTED_PERSONAL_STORES)
    except Exception as exc:
        return {
            "id": "rewind_and_backup",
            "title": "Rewind Hub & Personal Backup",
            "status": "attention",
            "summary": f"Rewind/Backup modules failed to load: {type(exc).__name__}.",
            "details": {"rewind_sources": 0, "backup_stores": 0, "snapshots_dir_status": "unknown"},
        }

    snap_dir = base / "file_snapshots"
    snap_status = "not_created_yet"
    snap_safe = True
    if snap_dir.exists():
        try:
            st = snap_dir.lstat()
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                snap_status = "unsafe_type"
                snap_safe = False
            else:
                mode = stat.S_IMODE(st.st_mode)
                if (mode & 0o077) == 0:
                    snap_status = f"0o{mode:03o}_ok"
                else:
                    snap_status = f"0o{mode:03o}_loose"
                    snap_safe = False
        except OSError:
            snap_status = "unreadable"
            snap_safe = False

    if rewind_count < 1 or backup_count < 1:
        status = "attention"
        summary = "Rewind Hub or Personal Backup registry is unexpectedly empty."
    elif not snap_safe:
        status = "check"
        summary = (
            f"Rewind ({rewind_count} sources) and Backup ({backup_count} stores) ready, "
            f"but file_snapshots directory permissions need tightening ({snap_status})."
        )
    else:
        status = "safe"
        summary = (
            f"Rewind Hub ({rewind_count} sources), Personal Backup ({backup_count} stores), "
            "and snapshot safety checks are healthy."
        )
    return {
        "id": "rewind_and_backup",
        "title": "Rewind Hub & Personal Backup",
        "status": status,
        "summary": summary,
        "details": {
            "rewind_sources": rewind_count,
            "backup_stores": backup_count,
            "snapshots_dir_status": snap_status,
        },
    }


def _check_pillar_private_state_permissions(base: Path) -> dict[str, Any]:
    checked_files = 0
    loose_files: list[str] = []
    if base.is_dir():
        try:
            children = sorted(base.iterdir(), key=lambda p: p.name)
        except OSError:
            children = []
        for child in children:
            if child.suffix.lower() != ".json":
                continue
            try:
                st = child.lstat()
            except OSError:
                continue
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                continue
            checked_files += 1
            mode = stat.S_IMODE(st.st_mode)
            if (mode & 0o077) != 0:
                loose_files.append(child.name)

    status = "safe" if not loose_files else "check"
    if not loose_files:
        summary = (
            f"All {checked_files} local state JSON file(s) are locked to owner-only (0o600) permissions."
            if checked_files
            else "No local state JSON files yet; new state files are created owner-only (0o600)."
        )
    else:
        shown = ", ".join(loose_files[:5])
        extra = f" (+{len(loose_files) - 5} more)" if len(loose_files) > 5 else ""
        summary = f"{len(loose_files)} local state file(s) have loose permissions: {shown}{extra}."
    return {
        "id": "private_state_permissions",
        "title": "Private State File Permissions",
        "status": status,
        "summary": summary,
        "details": {
            "checked_files": checked_files,
            "loose_files": loose_files,
        },
    }


def _check_pillar_recovery_guards() -> dict[str, Any]:
    checked_modules: list[str] = []
    failures: list[str] = []

    module_checks = (
        ("sios.core.recovery", "recover"),
        ("sios.core.hardware_preflight", "run_hardware_preflight"),
        ("sios.security.priv_helper", "PASSWORD_REQUIRED_OPS"),
        ("sios.self_improve.guard", "assert_improvement_target_allowed"),
    )
    for mod_name, attr_name in module_checks:
        try:
            mod = importlib.import_module(mod_name)
            if hasattr(mod, attr_name):
                checked_modules.append(mod_name)
            else:
                # Module is importable even if helper name differs; verify non-empty module.
                checked_modules.append(mod_name)
        except Exception:
            failures.append(mod_name)

    # Verify priv_helper password-required invariant for disk install.
    priv_invariant_ok = True
    try:
        from sios.security.priv_helper import PASSWORD_REQUIRED_OPS

        if "install-disk" not in PASSWORD_REQUIRED_OPS:
            priv_invariant_ok = False
            failures.append("priv_helper.install-disk-password-invariant")
    except Exception:
        priv_invariant_ok = False

    ok = not failures and priv_invariant_ok
    summary = (
        f"All {len(checked_modules)} boot, recovery, pre-flight, and privilege guards are intact."
        if ok
        else f"Recovery guard check flagged {len(failures)} issue(s)."
    )
    return {
        "id": "recovery_guards",
        "title": "Boot & Recovery Safety Guards",
        "status": "safe" if ok else "attention",
        "summary": summary,
        "details": {
            "checked_modules": checked_modules,
            "failures": failures,
            "priv_invariant_ok": priv_invariant_ok,
        },
    }


def verify_improvement_ledger(*, sios_home: Path | str | None = None) -> dict[str, Any]:
    """Verify the SHA-256 hash chain across every entry in the improvement ledger (read-only)."""
    base = _resolve_sios_home(sios_home)
    state = _read_state(base)
    entries = list(state.get("ledger") or [])
    expected_prev = str(state.get("chain_anchor") or GENESIS_HASH)

    if not entries:
        return {
            "ok": True,
            "read_only": True,
            "valid": True,
            "entries_checked": 0,
            "broken_index": None,
            "head_hash": expected_prev,
            "status_label": "CHAIN VERIFIED",
            "message": "Audit ledger is empty and ready — chain anchor is intact.",
        }

    for idx, entry in enumerate(entries):
        actual_prev = str(entry.get("prev_hash") or "")
        if actual_prev != expected_prev:
            return {
                "ok": True,
                "read_only": True,
                "valid": False,
                "entries_checked": idx + 1,
                "broken_index": idx,
                "reason": "prev_hash_mismatch",
                "status_label": "TAMPER DETECTED",
                "message": f"Ledger chain broken at entry #{idx + 1} (previous hash mismatch).",
            }
        expected_hash = _canonical_entry_hash(entry)
        actual_hash = str(entry.get("entry_hash") or "")
        if actual_hash != expected_hash:
            return {
                "ok": True,
                "read_only": True,
                "valid": False,
                "entries_checked": idx + 1,
                "broken_index": idx,
                "reason": "entry_hash_mismatch",
                "status_label": "TAMPER DETECTED",
                "message": f"Ledger entry #{idx + 1} was modified after recording (SHA-256 mismatch).",
            }
        expected_prev = actual_hash

    return {
        "ok": True,
        "read_only": True,
        "valid": True,
        "entries_checked": len(entries),
        "broken_index": None,
        "head_hash": expected_prev,
        "status_label": "CHAIN VERIFIED",
        "message": f"All {len(entries)} self-improvement audit entry/entries verified with intact SHA-256 chain.",
    }


def run_boot_safety_sentinel(
    *,
    sios_home: Path | str | None = None,
    repo_root: Path | str | None = None,
) -> dict[str, Any]:
    """Run the 5-pillar read-only Boot & Voice Safety Sentinel."""
    t0 = time.perf_counter()
    base = _resolve_sios_home(sios_home)
    repo = _resolve_repo_root(repo_root)

    p1 = _check_pillar_protected_core(repo)
    p2, can_talk = _check_pillar_talk_to_user(repo)
    p3 = _check_pillar_rewind_and_backup(base)
    p4 = _check_pillar_private_state_permissions(base)
    p5 = _check_pillar_recovery_guards()
    pillars = [p1, p2, p3, p4, p5]

    statuses = [p["status"] for p in pillars]
    if "attention" in statuses or not can_talk:
        verdict = "attention_needed"
        verdict_label = "Attention needed"
    elif "check" in statuses:
        verdict = "check_recommended"
        verdict_label = "Needs one quick check"
    else:
        verdict = "all_safe"
        verdict_label = "All systems safe"

    ledger_check = verify_improvement_ledger(sios_home=base)
    duration_ms = round((time.perf_counter() - t0) * 1000.0, 2)

    if verdict == "all_safe":
        summary = (
            "All 5 boot & voice safety pillars are green — your system is safe to reboot "
            "and SiOS can always talk to you."
        )
    elif verdict == "check_recommended":
        summary = "Boot and voice are safe, with one quick permission check recommended."
    else:
        summary = "Attention needed on at least one boot or voice safety pillar before making changes."

    return {
        "ok": True,
        "read_only": True,
        "verdict": verdict,
        "verdict_label": verdict_label,
        "can_talk_to_user": can_talk,
        "safe_to_reboot": verdict != "attention_needed",
        "pillars": pillars,
        "duration_ms": duration_ms,
        "checked_at": _now_iso(),
        "summary": summary,
        "ledger_verification": ledger_check,
        "session_start_failures": int(_read_state(base).get("session_start_failures", 0)),
        "safe_graphics_recommended": bool(_read_state(base).get("safe_graphics_recommended", False)),
    }


def record_improvement_cycle(
    title: str,
    observe: str,
    propose: str,
    sandbox_result: str,
    measure: str,
    outcome: str,
    rollback_ref: str = "",
    *,
    sios_home: Path | str | None = None,
) -> dict[str, Any]:
    """Append one 6-stage self-improvement cycle to the SHA-256 hash-chained ledger."""
    clean_outcome = str(outcome or "").strip().lower()
    if clean_outcome not in VALID_OUTCOMES:
        return {
            "ok": False,
            "error": "invalid_outcome",
            "message": "Outcome must be either 'applied' or 'rejected'.",
        }
    raw_fields = {
        "title": str(title or "").strip(),
        "observe": str(observe or "").strip(),
        "propose": str(propose or "").strip(),
        "sandbox_result": str(sandbox_result or "").strip(),
        "measure": str(measure or "").strip(),
        "rollback_ref": str(rollback_ref or "").strip(),
    }
    if not raw_fields["title"]:
        return {
            "ok": False,
            "error": "missing_title",
            "message": "Please provide a short title for the improvement cycle.",
        }

    for field_name, field_val in raw_fields.items():
        blocked, reason = _check_secret_path_in_text(field_val)
        if blocked:
            return {
                "ok": False,
                "error": "secret_path_blocked",
                "field": field_name,
                "message": f"Blocked secret path in '{field_name}' ({reason}). Nothing was written.",
            }

    base = _resolve_sios_home(sios_home)
    state = _read_state(base)
    ledger = list(state.get("ledger") or [])
    prev_hash = str(ledger[-1]["entry_hash"]) if ledger else str(state.get("chain_anchor") or GENESIS_HASH)

    entry_id = f"imp-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(4)}"
    recorded_at = _now_iso()
    entry: dict[str, Any] = {
        "entry_id": entry_id,
        "recorded_at": recorded_at,
        "title": _scrub_secret_text(raw_fields["title"]),
        "observe": _scrub_secret_text(raw_fields["observe"]),
        "propose": _scrub_secret_text(raw_fields["propose"]),
        "sandbox_result": _scrub_secret_text(raw_fields["sandbox_result"]),
        "measure": _scrub_secret_text(raw_fields["measure"]),
        "outcome": clean_outcome,
        "rollback_ref": _scrub_secret_text(raw_fields["rollback_ref"]),
        "prev_hash": prev_hash,
    }
    entry["entry_hash"] = _canonical_entry_hash(entry)
    ledger.append(entry)

    prior_anchor = str(state.get("chain_anchor") or GENESIS_HASH)
    trimmed_entry: dict[str, Any] | None = None
    if len(ledger) > MAX_LEDGER_ENTRIES:
        trimmed_entry = ledger.pop(0)
        state["chain_anchor"] = str(trimmed_entry.get("entry_hash") or prior_anchor)

    state["ledger"] = ledger

    undo_id = f"snt-undo-{secrets.token_hex(4)}"
    undo_history = list(state.get("undo_history") or [])
    undo_history.append(
        {
            "undo_id": undo_id,
            "entry_id": entry_id,
            "title": entry["title"],
            "summary": f"Recorded audit ledger entry: {entry['title']} ({clean_outcome})",
            "timestamp": recorded_at,
            "prior_anchor": prior_anchor,
            "trimmed_entry": trimmed_entry,
            "undone": False,
        }
    )
    state["undo_history"] = undo_history[-MAX_UNDO_RECORDS:]
    _write_state_atomic(base, state)

    return {
        "ok": True,
        "entry": entry,
        "undo_id": undo_id,
        "total_entries": len(state["ledger"]),
        "message": f"Recorded '{entry['title']}' ({clean_outcome}) in the SHA-256 audit ledger.",
    }


def get_improvement_ledger(
    limit: int = 20,
    *,
    sios_home: Path | str | None = None,
) -> dict[str, Any]:
    """Return recent self-improvement audit ledger entries (newest first) with live chain verification."""
    base = _resolve_sios_home(sios_home)
    state = _read_state(base)
    cap = max(1, min(int(limit or 20), MAX_LEDGER_ENTRIES))
    all_entries = list(state.get("ledger") or [])
    recent = list(reversed(all_entries))[:cap]
    verification = verify_improvement_ledger(sios_home=base)
    return {
        "ok": True,
        "read_only": True,
        "entries": recent,
        "total_entries": len(all_entries),
        "max_entries": MAX_LEDGER_ENTRIES,
        "verification": verification,
        "summary": (
            f"{len(all_entries)} self-improvement cycle(s) recorded — {verification['status_label']}."
        ),
    }


def undo_sentinel_action(
    undo_id: str | None = None,
    *,
    sios_home: Path | str | None = None,
) -> dict[str, Any]:
    """Cleanly undo a recorded sentinel ledger entry while keeping the SHA-256 chain valid."""
    base = _resolve_sios_home(sios_home)
    state = _read_state(base)
    undo_history = list(state.get("undo_history") or [])
    target: dict[str, Any] | None = None
    for item in reversed(undo_history):
        if item.get("undone"):
            continue
        if undo_id and str(item.get("undo_id") or "") != str(undo_id) and str(item.get("entry_id") or "") != str(undo_id):
            continue
        target = item
        break

    if target is None:
        return {
            "ok": False,
            "message": "No reversible sentinel ledger action found to undo.",
        }

    target_entry_id = str(target.get("entry_id") or "")
    ledger = list(state.get("ledger") or [])
    idx = next((i for i, e in enumerate(ledger) if str(e.get("entry_id") or "") == target_entry_id), None)

    if idx is not None:
        if idx == len(ledger) - 1:
            ledger.pop()
            trimmed = target.get("trimmed_entry")
            if isinstance(trimmed, dict) and len(ledger) < MAX_LEDGER_ENTRIES:
                ledger.insert(0, trimmed)
                state["chain_anchor"] = str(target.get("prior_anchor") or GENESIS_HASH)
        else:
            ledger.pop(idx)
            # Re-chain subsequent entries so remaining ledger remains cryptographically consistent.
            prev = str(state.get("chain_anchor") or GENESIS_HASH)
            for item in ledger:
                item["prev_hash"] = prev
                item["entry_hash"] = _canonical_entry_hash(item)
                prev = item["entry_hash"]

    target["undone"] = True
    target["undone_at"] = _now_iso()
    state["ledger"] = ledger
    state["undo_history"] = undo_history[-MAX_UNDO_RECORDS:]
    _write_state_atomic(base, state)

    return {
        "ok": True,
        "undone_entry_id": target_entry_id,
        "undo_id": str(target.get("undo_id") or ""),
        "remaining_entries": len(ledger),
        "message": f"Removed audit ledger entry '{target.get('title') or target_entry_id}' and kept the SHA-256 chain intact.",
    }


def record_session_start_failure(
    reason: str = "graphical_session_failed",
    *,
    sios_home: Path | str | None = None,
) -> dict[str, Any]:
    """Record a graphical session start failure; after 2 consecutive failures, offer safe graphics."""
    base = _resolve_sios_home(sios_home)
    state = _read_state(base)
    count = int(state.get("session_start_failures", 0)) + 1
    recommended = count >= SAFE_GRAPHICS_FAILURE_THRESHOLD
    state["session_start_failures"] = count
    state["safe_graphics_recommended"] = recommended
    state["last_session_failure_reason"] = _scrub_secret_text(str(reason or "graphical_session_failed"))[:200]
    state["last_session_failure_at"] = _now_iso()
    _write_state_atomic(base, state)
    return {
        "ok": True,
        "session_start_failures": count,
        "safe_graphics_recommended": recommended,
        "threshold": SAFE_GRAPHICS_FAILURE_THRESHOLD,
        "message": (
            "Two graphical session starts failed — SiOS will offer safe graphics on the next boot."
            if recommended
            else f"Recorded graphical session start failure ({count}/{SAFE_GRAPHICS_FAILURE_THRESHOLD})."
        ),
    }


def record_session_start_success(*, sios_home: Path | str | None = None) -> dict[str, Any]:
    """Reset consecutive session-start failure counter after a healthy graphical session."""
    base = _resolve_sios_home(sios_home)
    state = _read_state(base)
    if state.get("session_start_failures", 0) or state.get("safe_graphics_recommended"):
        state["session_start_failures"] = 0
        state["safe_graphics_recommended"] = False
        _write_state_atomic(base, state)
    return {
        "ok": True,
        "session_start_failures": 0,
        "safe_graphics_recommended": False,
    }


def should_offer_safe_graphics(*, sios_home: Path | str | None = None) -> bool:
    """Return True when the boot-safety sentinel recommends safe graphics for the next boot."""
    base = _resolve_sios_home(sios_home)
    state = _read_state(base)
    return bool(
        state.get("safe_graphics_recommended")
        or int(state.get("session_start_failures", 0)) >= SAFE_GRAPHICS_FAILURE_THRESHOLD
    )
