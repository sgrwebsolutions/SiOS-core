"""Weak-PC Performance Diet & Safe Recovery / Protected Core API (ADR 0097).

Endpoints for Breath Evolved (Health & Activity tab):
- GET  /api/perf/live          read-only active hardware tier, budgets, diet settings, live RSS
- POST /api/perf/diagnostics   read-only, strictly scrubbed JSON diagnostic bundle
- GET  /api/recovery/live      read-only protected-core paths, snapshots, recovery readiness
- POST /api/recovery/verify    read-only integrity check of protected core paths and entrypoints
- POST /api/recovery/rollback  safe rollback of the last change, two-step confirmed (fail-closed)

Invariants:
- State is read under the shell base_dir (SIOS_HOME); each call binds SIOS_HOME under a lock.
- Live reads never run benchmarks, shell commands or model calls.
- Every string in the diagnostic bundle passes through sios.ants.scrub plus extra
  secret-pattern scrubbing, so tokens, home usernames, IPs and private paths never leak.
- Rollback is fail-closed behind a single-use WebConfirmationStore token bound to
  action "recovery.rollback" and target "last_change".
- Python 3.10 AST compatible, every function <= 250 lines.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import os
import platform
import re
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

ROLLBACK_ACTION = "recovery.rollback"
ROLLBACK_TARGET = "last_change"
SNAPSHOT_LIST_LIMIT = 20
from sios.ui.home_scope import HOME_LOCK as _HOME_LOCK  # shared across UI modules

TIER_LABELS = {"weak": "Floor", "mid": "Mid", "strong": "Strong"}
TIER_PUBLIC = {"weak": "floor", "mid": "mid", "strong": "strong"}

_ANIMATIONS = {"glass_lite": "off", "glass_standard": "reduced", "glass_full": "full"}

_EXTRA_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)\b(?:bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(
        r"(?i)\b(?:password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key|auth)\b\s*[:=]\s*\S+"
    ),
    re.compile(r"\b(?:gh[pousr]_|github_pat_|sk-|xox[abp]-|AKIA)[A-Za-z0-9_-]{6,}"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}(?:\.[A-Za-z0-9_-]+)?"),
    re.compile(r"(?i)\b(?:[0-9a-f]{1,4}:){2,7}[0-9a-f]{1,4}\b"),  # IPv6
    re.compile(r"(?:/home/|/Users/|/root/)[^\s'\"<>:,;)]*"),
    re.compile(r"\b[A-Fa-f0-9]{32,}\b"),
)


@contextmanager
def _scoped_sios_home(base_dir: Path | str) -> Iterator[Path]:
    """Bind SIOS_HOME to base_dir for isolated, lock-protected state access."""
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


# ------------------------------------------------------------------ scrubbing


def scrub_report_text(text: str) -> str:
    """Scrub one string with sios.ants.scrub and extra secret patterns."""
    from sios.ants.scrub import scrub_text

    out, _removed = scrub_text(str(text))
    for pattern in _EXTRA_SECRET_PATTERNS:
        out = pattern.sub("<secret removed>", out)
    return out


def scrub_report(value: Any) -> Any:
    """Recursively scrub every string (and dict key) in a JSON-like value."""
    if isinstance(value, str):
        return scrub_report_text(value)
    if isinstance(value, dict):
        return {scrub_report_text(str(k)): scrub_report(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [scrub_report(v) for v in value]
    return value


# ------------------------------------------------------------------ performance diet


def _read_meminfo_kb() -> dict[str, int]:
    out: dict[str, int] = {}
    try:
        for line in Path("/proc/meminfo").read_text(encoding="utf-8", errors="replace").splitlines():
            key, _sep, rest = line.partition(":")
            parts = rest.split()
            if parts and parts[0].isdigit():
                out[key.strip()] = int(parts[0])
    except OSError:
        pass
    return out


def _root_is_rotational() -> bool:
    """Best-effort HDD detection from sysfs; False when unknown."""
    try:
        dev = os.stat("/").st_dev
        block = Path("/sys/dev/block") / f"{os.major(dev)}:{os.minor(dev)}"
        target = block.resolve()
        for cand in (target / "queue" / "rotational", target.parent / "queue" / "rotational"):
            if cand.is_file():
                return cand.read_text(encoding="utf-8").strip() == "1"
    except (OSError, ValueError):
        pass
    return False


def _has_gpu() -> bool:
    """Best-effort GPU detection: a DRM card exposing a PCI vendor id."""
    try:
        drm = Path("/sys/class/drm")
        if not drm.is_dir():
            return False
        for card in drm.iterdir():
            if re.fullmatch(r"card\d+", card.name) and (card / "device" / "vendor").is_file():
                return True
    except OSError:
        pass
    return False


def detect_live_hardware() -> dict[str, Any]:
    """Lightweight live hardware facts (no benchmarks, no subprocesses)."""
    mem = _read_meminfo_kb()
    total_kb = mem.get("MemTotal", 0)
    avail_kb = mem.get("MemAvailable", 0)
    ram_gb = round(total_kb / (1024.0 * 1024.0), 2) if total_kb else 4.0
    return {
        "ram_gb": ram_gb,
        "ram_available_gb": round(avail_kb / (1024.0 * 1024.0), 2) if avail_kb else None,
        "cores": max(1, os.cpu_count() or 1),
        "is_hdd": _root_is_rotational(),
        "has_gpu": _has_gpu(),
        "ram_detected": bool(total_kb),
    }


def process_rss_mb() -> float | None:
    """Resident set size of this process in MB, from /proc/self/status."""
    try:
        for line in Path("/proc/self/status").read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("VmRSS:"):
                parts = line.split()
                if len(parts) >= 2 and parts[1].isdigit():
                    return round(int(parts[1]) / 1024.0, 1)
    except OSError:
        pass
    try:
        import resource

        rss = float(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
        return round(rss / 1024.0 if sys.platform != "darwin" else rss / (1024.0 * 1024.0), 1)
    except (ImportError, OSError, ValueError):
        return None


def _os_summary() -> str:
    system = platform.system() or "unknown"
    release = platform.release() or ""
    machine = platform.machine() or ""
    return " ".join(p for p in (system, release, machine) if p)


def live_diet_plan() -> tuple[Any, dict[str, Any]]:
    from sios.perf.profile import build_diet_plan

    hw = detect_live_hardware()
    plan = build_diet_plan(
        ram_gb=float(hw["ram_gb"]),
        cores=int(hw["cores"]),
        is_hdd=bool(hw["is_hdd"]),
        has_gpu=bool(hw["has_gpu"]),
    )
    return plan, hw


def perf_live_snapshot() -> dict[str, Any]:
    """Read-only performance diet snapshot for the live tier."""
    from dataclasses import asdict

    plan, hw = live_diet_plan()
    raw_tier = str(plan.tier)
    budgets = asdict(plan.budgets)
    diet = {
        "animations": _ANIMATIONS.get(str(plan.ui_style), "reduced"),
        "ui_style": plan.ui_style,
        "worker_concurrency": int(plan.parallel_workers),
        "ram_ceiling_mb": float(plan.budgets.max_idle_sios_pss_mb),
        "gtk_pss_ceiling_mb": float(plan.budgets.max_gtk_pss_mb),
        "model_tier_guidance": str(plan.model_tier),
        "gtk_renderer": str(plan.gtk_renderer),
        "gpu_offload": bool(plan.gpu_offload),
        "prewarm_enabled": bool(plan.prewarm_enabled),
        "borrow_power_auto_offer": bool(plan.auto_offer_borrow_power),
        "zram_percent": int(plan.zram_percent),
        "swappiness": int(plan.swappiness),
        "io_scheduler": str(plan.io_scheduler),
        "background_services": dict(plan.background_services),
    }
    rss = process_rss_mb()
    ceiling = float(plan.budgets.max_idle_sios_pss_mb)
    return {
        "ok": True,
        "read_only": True,
        "tier": TIER_PUBLIC.get(raw_tier, raw_tier),
        "tier_label": TIER_LABELS.get(raw_tier, raw_tier.title()),
        "diet_tier": raw_tier,
        "hardware": hw,
        "budgets": budgets,
        "diet": diet,
        "process": {
            "rss_mb": rss,
            "within_ram_ceiling": (rss <= ceiling) if rss is not None else None,
            "python_version": platform.python_version(),
            "os": _os_summary(),
        },
        "rss_mb": rss,
        "note": "Live tier and diet settings only. No benchmark was run and nothing was changed.",
    }


def get_perf_live(base_dir: Path | str) -> tuple[int, dict[str, Any]]:
    with _scoped_sios_home(base_dir):
        return 200, perf_live_snapshot()


def _protected_core_ok() -> bool:
    try:
        return bool(verify_protected_core().get("healthy"))
    except Exception:
        return False


def _watchdog_status(base: Path) -> str:
    try:
        from sios.core.watchdog import SelfHealingWatchdog

        return str(SelfHealingWatchdog(home=base).collect_snapshot().overall_status)
    except Exception:
        return "unavailable"


def diagnostics_bundle(base_dir: Path | str, extra_context: dict[str, Any] | None = None) -> dict[str, Any]:
    """Build a strictly scrubbed, read-only diagnostic bundle."""
    base = Path(base_dir).resolve()
    with _scoped_sios_home(base):
        perf = perf_live_snapshot()
        recovery = recovery_live_snapshot(base)
        bundle: dict[str, Any] = {
            "ok": True,
            "read_only": True,
            "tier": perf["tier"],
            "tier_label": perf["tier_label"],
            "budgets": perf["budgets"],
            "diet": perf["diet"],
            "hardware": perf["hardware"],
            "rss_mb": perf["rss_mb"],
            "python_version": perf["process"]["python_version"],
            "os": perf["process"]["os"],
            "platform": platform.platform(),
            "host": platform.node(),
            "user_home": str(Path.home()),
            "protected_core_ok": _protected_core_ok(),
            "snapshots_count": int(recovery.get("snapshots_count", 0)),
            "watchdog_status": _watchdog_status(base),
            "privacy_scrubbed": True,
            "note": "Scrubbed local diagnostics. Nothing was uploaded or changed.",
        }
        if extra_context:
            bundle["context"] = dict(extra_context)
    scrubbed = scrub_report(bundle)
    scrubbed["privacy_scrubbed"] = True
    return scrubbed


def post_perf_diagnostics(base_dir: Path | str, data: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
    """Generate the scrubbed diagnostic bundle. Request body fields are ignored."""
    del data
    return 200, diagnostics_bundle(base_dir)


# ------------------------------------------------------------------ recovery & protected core


def _path_status(path: Path) -> str:
    try:
        if not path.exists():
            return "missing"
        if not os.access(path, os.R_OK):
            return "unreadable"
        if path.is_dir():
            os.listdir(path)
        else:
            with path.open("rb") as fh:
                fh.read(1)
        return "ok"
    except PermissionError:
        return "unreadable"
    except OSError:
        return "unreadable"


def protected_core_paths() -> list[dict[str, Any]]:
    """Protected core paths (relative to the project root) with live status."""
    from sios.paths import project_root
    from sios.protected import CORE_RELATIVE_PREFIXES

    root = project_root()
    out: list[dict[str, Any]] = []
    for rel in CORE_RELATIVE_PREFIXES:
        clean = rel.rstrip("/")
        out.append({"path": clean, "kind": "directory" if rel.endswith("/") else "file", "status": _path_status(root / clean)})
    return out


def _entrypoint_status() -> list[dict[str, Any]]:
    checks = (
        ("sios.core.recovery", "recover"),
        ("sios.improve", "rollback_last"),
        ("sios.improve", "latest_snapshot_id"),
        ("sios.protected", "is_core_path"),
    )
    out: list[dict[str, Any]] = []
    for mod_name, attr in checks:
        status = "ok"
        try:
            mod = importlib.import_module(mod_name)
            if not callable(getattr(mod, attr, None)):
                status = "missing"
        except ImportError:
            status = "missing"
        except Exception:
            status = "unreadable"
        out.append({"entrypoint": f"{mod_name}.{attr}", "status": status})
    return out


MANIFEST_REL_PATH = "src/sios/core/protected_manifest.json"


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def compute_protected_core_hashes(root: Path | None = None) -> dict[str, str]:
    """Compute SHA-256 hex digests for every file under CORE_RELATIVE_PREFIXES."""
    from sios.paths import project_root
    from sios.protected import CORE_RELATIVE_PREFIXES

    base = (root or project_root()).resolve()
    hashes: dict[str, str] = {}
    for rel in CORE_RELATIVE_PREFIXES:
        clean = rel.rstrip("/")
        target = base / clean
        if not target.exists():
            continue
        if target.is_file():
            rel_posix = target.relative_to(base).as_posix()
            if rel_posix != MANIFEST_REL_PATH:
                hashes[rel_posix] = _sha256_file(target)
        elif target.is_dir():
            for child in sorted(target.rglob("*")):
                if not child.is_file():
                    continue
                if "__pycache__" in child.parts or child.suffix in (".pyc", ".pyo"):
                    continue
                rel_posix = child.relative_to(base).as_posix()
                if rel_posix == MANIFEST_REL_PATH:
                    continue
                hashes[rel_posix] = _sha256_file(child)
    return dict(sorted(hashes.items()))


def write_protected_core_manifest(
    *,
    root: Path | None = None,
    manifest_path: Path | None = None,
) -> Path:
    """Write a deterministic SHA-256 manifest of all protected core files."""
    from sios.paths import project_root

    base = (root or project_root()).resolve()
    dest = manifest_path or (base / MANIFEST_REL_PATH)
    dest.parent.mkdir(parents=True, exist_ok=True)
    hashes = compute_protected_core_hashes(base)
    payload = {"algorithm": "sha256", "files": hashes}
    dest.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return dest


def _protected_core_paths_for(root: Path) -> list[dict[str, Any]]:
    from sios.protected import CORE_RELATIVE_PREFIXES

    out: list[dict[str, Any]] = []
    for rel in CORE_RELATIVE_PREFIXES:
        clean = rel.rstrip("/")
        out.append({"path": clean, "kind": "directory" if rel.endswith("/") else "file", "status": _path_status(root / clean)})
    return out


def verify_protected_core(
    *,
    root: Path | None = None,
    manifest_path: Path | None = None,
) -> dict[str, Any]:
    from sios.paths import project_root

    base = (root or project_root()).resolve()
    paths = _protected_core_paths_for(base)
    entries = _entrypoint_status()
    counts = {"ok": 0, "missing": 0, "unreadable": 0}
    for item in paths:
        counts[item["status"]] = counts.get(item["status"], 0) + 1

    mpath = manifest_path or (base / MANIFEST_REL_PATH)
    mismatches: list[dict[str, Any]] = []
    missing_from_disk: list[str] = []
    hash_verified = False
    files_checked = 0
    manifest_status = "missing"

    if mpath.is_file():
        try:
            raw = json.loads(mpath.read_text(encoding="utf-8"))
            expected_files = raw.get("files") if isinstance(raw, dict) else None
            if isinstance(expected_files, dict) and expected_files:
                manifest_status = "ok"
                for rel_posix, expected_sha in sorted(expected_files.items()):
                    fpath = base / rel_posix
                    if not fpath.is_file():
                        missing_from_disk.append(rel_posix)
                        mismatches.append(
                            {"path": rel_posix, "reason": "missing", "expected_sha256": expected_sha, "actual_sha256": None}
                        )
                        continue
                    actual_sha = _sha256_file(fpath)
                    files_checked += 1
                    if actual_sha != str(expected_sha):
                        mismatches.append(
                            {"path": rel_posix, "reason": "modified", "expected_sha256": str(expected_sha), "actual_sha256": actual_sha}
                        )
                hash_verified = len(mismatches) == 0
                if not hash_verified:
                    manifest_status = "mismatch"
            else:
                manifest_status = "invalid"
        except (OSError, ValueError):
            manifest_status = "invalid"

    healthy = (
        all(p["status"] == "ok" for p in paths)
        and all(e["status"] == "ok" for e in entries)
        and hash_verified
    )
    return {
        "ok": True,
        "read_only": True,
        "healthy": bool(healthy),
        "hash_verified": bool(hash_verified),
        "manifest_status": manifest_status,
        "files_checked": files_checked,
        "mismatches": mismatches,
        "missing_files": missing_from_disk,
        "paths": paths,
        "entrypoints": entries,
        "paths_total": len(paths),
        "paths_ok": counts["ok"],
        "paths_missing": counts["missing"],
        "paths_unreadable": counts["unreadable"],
        "note": "Read-only SHA-256 integrity check against stored manifest. No file was modified.",
    }


def _improvement_snapshots(base: Path) -> list[dict[str, Any]]:
    snap_dir = base / "snapshots"
    out: list[dict[str, Any]] = []
    if not snap_dir.is_dir():
        return out
    try:
        children = sorted(snap_dir.iterdir(), reverse=True)
    except OSError:
        return out
    for child in children:
        if child.is_dir() and (child / "manifest.json").is_file():
            out.append({"id": child.name, "kind": "improvement_checkpoint"})
    return out


def _latest_snapshot_id(base: Path) -> str | None:
    latest = base / "snapshots" / "LATEST"
    try:
        if latest.is_file():
            value = latest.read_text(encoding="utf-8").strip()
            if value and re.fullmatch(r"[A-Za-z0-9._-]{1,80}", value):
                return value
    except OSError:
        pass
    return None


def recovery_live_snapshot(base_dir: Path | str) -> dict[str, Any]:
    base = Path(base_dir).resolve()
    core = verify_protected_core()
    snaps = _improvement_snapshots(base)
    latest = _latest_snapshot_id(base)
    rollback_ready = bool(latest and any(s["id"] == latest for s in snaps))
    entries_ok = all(e["status"] == "ok" for e in core["entrypoints"])
    return {
        "ok": True,
        "read_only": True,
        "protected_core_healthy": bool(core["healthy"]),
        "paths": core["paths"],
        "paths_total": core["paths_total"],
        "paths_ok": core["paths_ok"],
        "entrypoints": core["entrypoints"],
        "snapshots": snaps[:SNAPSHOT_LIST_LIMIT],
        "snapshots_count": len(snaps),
        "latest_snapshot": latest if rollback_ready else None,
        "rollback_ready": rollback_ready,
        "recovery_ready": bool(entries_ok),
        "chat_recovery_ready": bool(entries_ok and core["healthy"]),
        "safe_mode_ready": bool(entries_ok),
        "rollback_confirmation": {"action": ROLLBACK_ACTION, "target": ROLLBACK_TARGET, "two_step": True},
        "note": (
            "Rollback restores the last improvement checkpoint and needs the two-step confirmation. "
            + ("A checkpoint is available." if rollback_ready else "No checkpoint is available right now.")
        ),
    }


def get_recovery_live(base_dir: Path | str) -> tuple[int, dict[str, Any]]:
    with _scoped_sios_home(base_dir):
        return 200, recovery_live_snapshot(base_dir)


def post_recovery_verify(base_dir: Path | str, data: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
    del data
    with _scoped_sios_home(base_dir):
        return 200, verify_protected_core()


def _extract_token(data: dict[str, Any], approval_token: str | None) -> str:
    tok = (approval_token or "").strip()
    if tok:
        return tok
    for key in ("confirm_token", "approval_token"):
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _run_recover() -> tuple[bool, str]:
    """Run sios.core.recovery.recover(); returns (restored, message)."""
    from sios.core import recovery

    message = str(recovery.recover())
    return message.startswith("SiOS recovered"), message


def _journal_rollback(restored: bool) -> None:
    try:
        from sios import journal

        journal.record(
            "recovery_rollback",
            "Rolled back the last change from Safe Recovery" if restored else "Safe Recovery rollback: nothing to roll back",
            None,
        )
    except Exception:
        pass


def post_recovery_rollback(
    base_dir: Path | str,
    data: dict[str, Any] | None = None,
    *,
    approval_token: str | None = None,
    confirmation_store: Any = None,
) -> tuple[int, dict[str, Any]]:
    """Two-step confirmed rollback of the last change (fail-closed)."""
    data = data if isinstance(data, dict) else {}
    base = Path(base_dir).resolve()
    tok = _extract_token(data, approval_token)
    if not tok:
        challenge: dict[str, Any] = {}
        if confirmation_store is not None:
            ch = confirmation_store.issue_challenge(
                action=ROLLBACK_ACTION,
                target=ROLLBACK_TARGET,
                summary="Roll back the last change? SiOS restores the most recent recovery checkpoint.",
            )
            challenge = ch.to_public_dict()
        return 409, {
            "ok": False,
            "error": "confirmation_required",
            "requires_confirm": True,
            "action": ROLLBACK_ACTION,
            "target": ROLLBACK_TARGET,
            "challenge": challenge,
            "reason": "Rolling back the last change needs the two-step confirmation.",
        }
    if confirmation_store is None or not confirmation_store.consume_approval(tok, ROLLBACK_ACTION, ROLLBACK_TARGET):
        return 403, {
            "ok": False,
            "error": "invalid_approval_token",
            "requires_confirm": True,
            "reason": "Confirmation token is invalid, expired, already used, or bound to a different action or target.",
        }
    with _scoped_sios_home(base):
        try:
            restored, message = _run_recover()
            error = ""
        except Exception as exc:  # never crash the shell on a failed rollback
            restored, message, error = False, "Rollback could not be completed.", f"{type(exc).__name__}"
        _journal_rollback(restored)
        snap = recovery_live_snapshot(base)
    if error:
        return 500, {"ok": False, "error": "rollback_failed", "detail": error, "message": message, "restored": False}
    if not restored:
        message = message or "Nothing to roll back. SiOS is still able to talk with you."
    snap.update({
        "read_only": False,
        "restored": bool(restored),
        "rolled_back": bool(restored),
        "nothing_to_roll_back": not restored,
        "message": message,
        "journaled": True,
    })
    return 200, snap

