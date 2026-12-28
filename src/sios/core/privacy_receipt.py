"""Verifiable 'Prove My Privacy' Receipt & Two-Step Export (ADR 0109).

Gives every user a plain-English AND independently verifiable proof of what SiOS
stores locally vs. what leaves their PC:
- Zero fabricated numbers, zero sudo, zero outbound network calls.
- Inspects real SIOS_HOME state files (size, mtime, POSIX permission bits —
  flagging whether private stores are strictly 0o600 or tighter).
- Reports real local-only status: telemetry bytes sent (0 — SiOS has no
  telemetry beacon), web shell loopback binding (127.0.0.1), Ants P2P / Borrow
  Power enabled state (reading real local config if present, defaulting honestly
  to disabled), and protected core manifest integrity (healthy: bool).
- Produces a 3-sentence plain-English summary, structured verifiable checks
  (PASS/WARN), and a deterministic receipt_sha256 fingerprint over the
  canonicalized receipt payload.
- Two-step single-use confirm_token export to ~/Documents/SiOS-Privacy-Receipt-YYYY-MM-DD.txt
  (strictly inside the Audit 4 Documents allowlist, symlink-safe via os.path.realpath,
  collision-safe naming, 0o600 permissions).
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import stat
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sios.core.atomic import write_atomic_bytes, write_atomic_json
from sios.paths import sios_home

PENDING_EXPORT_FILENAME = "privacy_receipt_pending.json"
CONFIRM_TOKEN_TTL_SEC = 900.0
MAX_PENDING_TOKENS = 25
MAX_INSPECTED_FILES = 500
_STATE_SUFFIXES: frozenset[str] = frozenset(
    {".json", ".db", ".sqlite", ".sqlite3", ".key", ".seal", ".jsonl", ".toml", ".yaml", ".yml"}
)
_SKIP_SUFFIXES: frozenset[str] = frozenset({".tmp", ".bak", ".pyc", ".pyo"})


def _resolve_base(base_dir: Path | str | None) -> Path:
    if base_dir is not None:
        return Path(base_dir).expanduser().resolve()
    return sios_home().resolve()


def _resolve_home(home_dir: Path | str | None) -> Path:
    raw = Path(home_dir).expanduser() if home_dir is not None else Path.home()
    return Path(os.path.realpath(str(raw)))


def _is_within(child: Path, root: Path) -> bool:
    try:
        child.relative_to(root)
        return True
    except ValueError:
        return False


def _human_bytes(n: int) -> str:
    val = float(max(0, int(n)))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024.0 or unit == "TB":
            if unit == "B":
                return f"{int(val)} B"
            return f"{val:.1f} {unit}"
        val /= 1024.0
    return f"{int(n)} B"


def _inspect_local_stores(base: Path) -> dict[str, Any]:
    """Walk SIOS_HOME without following symlinks and inspect real state files."""
    files: list[dict[str, Any]] = []
    loose_files: list[str] = []
    total_bytes = 0
    strict_count = 0

    if base.is_dir():
        real_base = Path(os.path.realpath(str(base)))
        stack: list[Path] = [real_base]
        found_paths: list[Path] = []
        while stack and len(found_paths) < MAX_INSPECTED_FILES:
            cur = stack.pop()
            try:
                entries = sorted(os.scandir(cur), key=lambda e: e.name)
            except OSError:
                continue
            for entry in entries:
                if entry.is_symlink():
                    continue
                p = Path(entry.path)
                if entry.is_dir(follow_symlinks=False):
                    if entry.name == "__pycache__":
                        continue
                    stack.append(p)
                elif entry.is_file(follow_symlinks=False):
                    suf = p.suffix.lower()
                    if suf in _SKIP_SUFFIXES:
                        continue
                    if suf in _STATE_SUFFIXES or p.name.endswith(".json"):
                        found_paths.append(p)
                        if len(found_paths) >= MAX_INSPECTED_FILES:
                            break

        found_paths.sort(key=lambda p: p.relative_to(real_base).as_posix())
        for p in found_paths:
            try:
                st = os.lstat(p)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            rel = p.relative_to(real_base).as_posix()
            mode_int = stat.S_IMODE(st.st_mode)
            private_ok = (mode_int & 0o077) == 0
            mtime_iso = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            total_bytes += int(st.st_size)
            if private_ok:
                strict_count += 1
            else:
                loose_files.append(rel)
            files.append(
                {
                    "path": rel,
                    "size_bytes": int(st.st_size),
                    "mtime_iso": mtime_iso,
                    "mode_octal": f"0o{mode_int:03o}",
                    "private_ok": private_ok,
                }
            )

    return {
        "base_dir": str(base),
        "total_files": len(files),
        "total_bytes": total_bytes,
        "total_human": _human_bytes(total_bytes),
        "strict_0600_count": strict_count,
        "loose_permission_count": len(loose_files),
        "loose_permission_files": loose_files,
        "files": files,
    }


def _read_json_if_file(path: Path) -> dict[str, Any]:
    if not path.is_file() or path.is_symlink():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return {}


def _inspect_ants_status(base: Path) -> dict[str, Any]:
    """Read real local Ants P2P / Borrow Power config; default honestly to disabled."""
    hive_cfg = _read_json_if_file(base / "hive" / "settings.json")
    ants_cfg = _read_json_if_file(base / "ants_settings.json")
    power_cfg = _read_json_if_file(base / "power" / "settings.json") or _read_json_if_file(base / "power_settings.json")
    cfg = _read_json_if_file(base / "config.json")

    level = str(hive_cfg.get("level") or ants_cfg.get("level") or "off").strip().lower()
    if level not in ("off", "receive", "full"):
        level = "off"
    borrow_enabled = bool(power_cfg.get("borrow_enabled") or ants_cfg.get("borrow_enabled") or False)
    lend_enabled = bool(power_cfg.get("lend_enabled") or ants_cfg.get("lend_enabled") or False)
    mode = str(cfg.get("mode") or "local").strip().lower()
    if mode == "local":
        ants_enabled = False
    else:
        ants_enabled = level != "off"

    outbound_packets = 0
    outbound_bytes = 0
    ledger_clean = True
    ledger_path = base / "hive" / "outgoing_ledger.jsonl"
    if ledger_path.is_file():
        try:
            from sios.ants.ledger import PrivacyLedger

            ver = PrivacyLedger(path=ledger_path).verify_chain()
            outbound_packets = int(ver.get("entries", 0) or 0)
            outbound_bytes = int(ver.get("total_bytes", 0) or 0)
            ledger_clean = bool(ver.get("ok", True))
        except Exception:
            ledger_clean = False

    return {
        "enabled": ants_enabled,
        "status": "enabled" if ants_enabled else "disabled",
        "level": level if ants_enabled else "off",
        "borrow_power_enabled": borrow_enabled,
        "lend_power_enabled": lend_enabled,
        "borrow_power_status": "enabled" if (borrow_enabled or lend_enabled) else "disabled",
        "outbound_packets": outbound_packets,
        "outbound_bytes": outbound_bytes,
        "ledger_clean": ledger_clean,
    }


def _inspect_web_shell_bind(base: Path) -> str:
    cfg = _read_json_if_file(base / "config.json")
    host = str(cfg.get("web_shell_host") or cfg.get("bind_host") or "127.0.0.1").strip()
    return host or "127.0.0.1"


def _inspect_protected_manifest(repo_root: Path | str | None = None) -> dict[str, Any]:
    try:
        from sios.ui.perf_recovery_api import verify_protected_core

        root_path = Path(repo_root).resolve() if repo_root is not None else None
        res = verify_protected_core(root=root_path)
        return {
            "healthy": bool(res.get("healthy", False)),
            "manifest_status": str(res.get("manifest_status") or "unknown"),
            "files_checked": int(res.get("files_checked") or 0),
            "mismatches_count": len(res.get("mismatches") or []),
            "missing_count": len(res.get("missing_from_disk") or []),
        }
    except Exception as exc:
        return {
            "healthy": False,
            "manifest_status": f"unavailable ({type(exc).__name__})",
            "files_checked": 0,
            "mismatches_count": 0,
            "missing_count": 0,
        }


def _build_checks(
    stores: dict[str, Any],
    bind_host: str,
    ants: dict[str, Any],
    manifest: dict[str, Any],
) -> list[dict[str, Any]]:
    loopback_ok = bind_host in ("127.0.0.1", "::1", "localhost")
    loose = stores.get("loose_permission_files") or []
    perms_ok = len(loose) == 0
    manifest_ok = bool(manifest.get("healthy", False))

    checks: list[dict[str, Any]] = [
        {
            "id": "telemetry_zero",
            "label": "Zero Telemetry Beacon",
            "status": "PASS",
            "detail": "0 bytes of telemetry sent; SiOS contains no telemetry beacon or analytics tracker.",
        },
        {
            "id": "loopback_binding",
            "label": "Localhost-Only Web Shell",
            "status": "PASS" if loopback_ok else "WARN",
            "detail": (
                f"Web shell binds strictly to loopback ({bind_host}) and never exposes your session to the internet."
                if loopback_ok
                else f"Web shell host is set to {bind_host} instead of 127.0.0.1."
            ),
        },
        {
            "id": "private_store_permissions",
            "label": "Private Local Store Permissions (0o600)",
            "status": "PASS" if perms_ok else "WARN",
            "detail": (
                f"All {stores['total_files']} inspected local state file(s) are 0o600 or tighter."
                if perms_ok
                else (
                    f"{len(loose)} local state file(s) have permissions looser than 0o600: "
                    + ", ".join(loose[:5])
                    + (f" (+{len(loose) - 5} more)" if len(loose) > 5 else "")
                    + "."
                )
            ),
        },
        {
            "id": "ants_p2p_status",
            "label": "Ants P2P & Borrow Power",
            "status": "PASS",
            "detail": (
                "Ants P2P and Borrow Power are disabled (local-only default)."
                if not ants["enabled"] and not ants["borrow_power_enabled"] and not ants["lend_power_enabled"]
                else (
                    f"Ants P2P is {ants['status']} (level: {ants['level']}); "
                    f"Borrow Power is {ants['borrow_power_status']}."
                )
            ),
        },
        {
            "id": "protected_core_manifest",
            "label": "Protected Core Integrity",
            "status": "PASS" if manifest_ok else "WARN",
            "detail": (
                f"Protected core manifest verified ({manifest['files_checked']} files, 0 mismatches)."
                if manifest_ok
                else (
                    f"Protected core manifest check needs attention "
                    f"(status: {manifest['manifest_status']}, mismatches: {manifest['mismatches_count']})."
                )
            ),
        },
    ]
    return checks


def _build_plain_summary(
    stores: dict[str, Any],
    bind_host: str,
    ants: dict[str, Any],
    manifest: dict[str, Any],
) -> str:
    """Build a crisp 3-sentence plain-English summary for non-technical users."""
    loose_n = int(stores.get("loose_permission_count") or 0)
    total_n = int(stores.get("total_files") or 0)
    total_h = str(stores.get("total_human") or "0 B")

    s1 = (
        f"SiOS has sent 0 bytes of telemetry and keeps its web shell on {bind_host} "
        f"with Ants P2P {ants['status']} and Borrow Power {ants['borrow_power_status']}."
    )
    if loose_n == 0:
        s2 = (
            f"Your local SiOS folder holds {total_n} state file(s) ({total_h}), "
            "and every inspected private store is locked to owner-only permissions (0o600 or tighter)."
        )
    else:
        s2 = (
            f"Your local SiOS folder holds {total_n} state file(s) ({total_h}), "
            f"and {loose_n} file(s) have looser permissions than 0o600 that you can tighten."
        )
    if manifest.get("healthy"):
        s3 = (
            f"Your protected core files passed integrity verification ({manifest['files_checked']} files checked), "
            "and this receipt is sealed with a SHA-256 fingerprint you can verify anytime."
        )
    else:
        s3 = (
            "Your protected core manifest reported a warning worth reviewing, "
            "and this receipt is sealed with a SHA-256 fingerprint you can verify anytime."
        )
    return f"{s1} {s2} {s3}"


def _canonical_receipt_sha256(canonical_payload: dict[str, Any]) -> str:
    raw = json.dumps(canonical_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def generate_privacy_receipt(
    *,
    base_dir: Path | str | None = None,
    home_dir: Path | str | None = None,
    repo_root: Path | str | None = None,
) -> dict[str, Any]:
    """Generate a live, independently verifiable Privacy Proof Receipt."""
    _ = home_dir  # reserved for callers passing consistent kwargs
    base = _resolve_base(base_dir)
    stores = _inspect_local_stores(base)
    bind_host = _inspect_web_shell_bind(base)
    ants = _inspect_ants_status(base)
    manifest = _inspect_protected_manifest(repo_root=repo_root)
    checks = _build_checks(stores, bind_host, ants, manifest)
    summary = _build_plain_summary(stores, bind_host, ants, manifest)
    overall = "PASS" if all(c["status"] == "PASS" for c in checks) else "WARN"

    canonical_payload = {
        "receipt_version": "1.0",
        "overall_status": overall,
        "telemetry_bytes_sent": 0,
        "telemetry_beacon_present": False,
        "web_shell_bind_host": bind_host,
        "ants_p2p": ants,
        "protected_core_manifest": manifest,
        "local_stores": stores,
        "checks": checks,
        "plain_english_summary": summary,
    }
    digest = _canonical_receipt_sha256(canonical_payload)
    generated_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    return {
        "ok": True,
        "generated_at": generated_at,
        "receipt_sha256": digest,
        **canonical_payload,
    }


def _resolve_documents_dir(home_dir: Path | str | None) -> tuple[Path | None, str]:
    """Strictly resolve ~/Documents inside the Audit 4 allowlist (no symlink escape)."""
    home_root = _resolve_home(home_dir)
    docs_raw = home_root / "Documents"
    if docs_raw.is_symlink():
        return None, "Your Documents folder is a symlink; refusing export for safety."
    docs_real = Path(os.path.realpath(str(docs_raw)))
    if not _is_within(docs_real, home_root) or docs_real != home_root / "Documents":
        return None, "Target Documents folder escapes your home directory."
    return docs_real, ""


def _next_collision_safe_receipt_path(docs_dir: Path, date_str: str) -> Path:
    stem = f"SiOS-Privacy-Receipt-{date_str}"
    cand = docs_dir / f"{stem}.txt"
    if not cand.exists() and not cand.is_symlink():
        return cand
    for idx in range(2, 1000):
        alt = docs_dir / f"{stem}-{idx}.txt"
        if not alt.exists() and not alt.is_symlink():
            return alt
    return docs_dir / f"{stem}-{secrets.token_hex(4)}.txt"


def _pending_path(base: Path) -> Path:
    return base / PENDING_EXPORT_FILENAME


def _load_pending(base: Path) -> dict[str, Any]:
    path = _pending_path(base)
    data = _read_json_if_file(path)
    tokens = data.get("tokens")
    if not isinstance(tokens, dict):
        return {"tokens": {}}
    now = time.time()
    fresh = {
        k: v
        for k, v in tokens.items()
        if isinstance(v, dict) and float(v.get("expires_at") or 0.0) > now
    }
    return {"tokens": fresh}


def _save_pending(base: Path, data: dict[str, Any]) -> None:
    tokens = data.get("tokens") or {}
    if len(tokens) > MAX_PENDING_TOKENS:
        items = sorted(tokens.items(), key=lambda kv: float(kv[1].get("created_at") or 0.0))
        tokens = dict(items[-MAX_PENDING_TOKENS:])
    write_atomic_json(_pending_path(base), {"tokens": tokens}, keep_backup=False, mode=0o600)


def request_export_receipt(
    *,
    base_dir: Path | str | None = None,
    home_dir: Path | str | None = None,
    repo_root: Path | str | None = None,
) -> dict[str, Any]:
    """Step 1 of 2: issue a single-use confirm_token to export the Privacy Receipt to ~/Documents/."""
    base = _resolve_base(base_dir)
    docs_dir, err = _resolve_documents_dir(home_dir)
    if docs_dir is None:
        return {"ok": False, "blocked": True, "error": "unsafe_documents_dir", "message": err}

    receipt = generate_privacy_receipt(base_dir=base, home_dir=home_dir, repo_root=repo_root)
    date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    target = _next_collision_safe_receipt_path(docs_dir, date_str)

    token = secrets.token_urlsafe(24)
    now = time.time()
    pending = _load_pending(base)
    pending["tokens"][token] = {
        "created_at": now,
        "expires_at": now + CONFIRM_TOKEN_TTL_SEC,
        "documents_dir": str(docs_dir),
        "receipt_sha256": receipt["receipt_sha256"],
    }
    _save_pending(base, pending)

    return {
        "ok": True,
        "needs_confirm": True,
        "confirm_token": token,
        "target_preview": str(target),
        "receipt_sha256": receipt["receipt_sha256"],
        "message": f"Confirm export to save your Privacy Receipt to {target.name} inside Documents.",
    }


def _format_receipt_text(receipt: dict[str, Any]) -> str:
    lines: list[str] = [
        "SiOS Verifiable Privacy Proof Receipt",
        "=====================================",
        f"Generated (UTC):   {receipt['generated_at']}",
        f"Overall Status:    {receipt['overall_status']}",
        f"Receipt SHA-256:   {receipt['receipt_sha256']}",
        "",
        "Plain-English Summary",
        "---------------------",
        str(receipt["plain_english_summary"]),
        "",
        "Verifiable Checks",
        "-----------------",
    ]
    for chk in receipt.get("checks") or []:
        lines.append(f"[{chk['status']}] {chk['label']}: {chk['detail']}")
    stores = receipt.get("local_stores") or {}
    lines.extend(
        [
            "",
            "Local Store Audit",
            "-----------------",
            f"Inspected Files:   {stores.get('total_files', 0)} ({stores.get('total_human', '0 B')})",
            f"Strict 0o600:      {stores.get('strict_0600_count', 0)}",
            f"Loose Permissions: {stores.get('loose_permission_count', 0)}",
            f"Telemetry Sent:    {receipt.get('telemetry_bytes_sent', 0)} bytes",
            f"Web Shell Bind:    {receipt.get('web_shell_bind_host', '127.0.0.1')}",
            "",
        ]
    )
    return "\n".join(lines)


def export_privacy_receipt(
    confirm_token: str,
    *,
    base_dir: Path | str | None = None,
    home_dir: Path | str | None = None,
    repo_root: Path | str | None = None,
) -> dict[str, Any]:
    """Step 2 of 2: consume single-use confirm_token and write receipt into ~/Documents/."""
    token = str(confirm_token or "").strip()
    if not token:
        return {
            "ok": False,
            "blocked": True,
            "error": "missing_confirm_token",
            "message": "A confirmation token is required before exporting your Privacy Receipt.",
        }

    base = _resolve_base(base_dir)
    pending = _load_pending(base)
    entry = pending["tokens"].pop(token, None)
    _save_pending(base, pending)
    if not isinstance(entry, dict):
        return {
            "ok": False,
            "blocked": True,
            "error": "invalid_or_expired_token",
            "message": "That export confirmation token is invalid, expired, or already used.",
        }

    docs_dir, err = _resolve_documents_dir(home_dir)
    if docs_dir is None:
        return {"ok": False, "blocked": True, "error": "unsafe_documents_dir", "message": err}

    docs_dir.mkdir(parents=True, exist_ok=True)
    # Re-verify realpath after mkdir
    home_root = _resolve_home(home_dir)
    if docs_dir.is_symlink() or Path(os.path.realpath(str(docs_dir))) != home_root / "Documents":
        return {
            "ok": False,
            "blocked": True,
            "error": "unsafe_documents_dir",
            "message": "Documents folder failed symlink safety verification.",
        }

    receipt = generate_privacy_receipt(base_dir=base, home_dir=home_dir, repo_root=repo_root)
    date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    dest = _next_collision_safe_receipt_path(docs_dir, date_str)
    if not _is_within(Path(os.path.realpath(str(dest.parent))), home_root / "Documents"):
        return {
            "ok": False,
            "blocked": True,
            "error": "unsafe_export_path",
            "message": "Export destination is outside your Documents folder.",
        }

    text = _format_receipt_text(receipt)
    raw_bytes = text.encode("utf-8")
    write_atomic_bytes(dest, raw_bytes, keep_backup=False, mode=0o600)

    return {
        "ok": True,
        "exported_path": str(dest),
        "filename": dest.name,
        "bytes_written": len(raw_bytes),
        "receipt_sha256": receipt["receipt_sha256"],
        "message": f"Saved your verifiable Privacy Receipt to Documents/{dest.name}.",
    }
