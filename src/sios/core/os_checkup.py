"""Unified Plain-English OS Checkup (ADR 0114).

Aggregates real, read-only SiOS signals across four calm pillars with zero sudo
and zero fabricated metrics:
  1. Core Integrity    — protected core SHA-256 manifest verification
  2. Privacy Posture   — live Privacy Proof Receipt (0 telemetry, loopback, 0o600)
  3. Speed & Hardware  — live PC explainer + active hardware tuning profile
  4. Everyday Readiness — mode, saved workspaces, habits, catch-up queue, rewind, devices
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sios.core.device_helper import get_connected_devices_summary
from sios.core.hardware_tuner import get_tuning_profile
from sios.core.human_habits import list_habits
from sios.core.live_explainer import explain_pc_now
from sios.core.offline_catchup import get_catchup_status
from sios.core.privacy_receipt import generate_privacy_receipt
from sios.core.rewind_hub import list_rewind_timeline
from sios.core.smart_resume import list_workspaces
from sios.core.workspace_mode import get_interface_mode
from sios.paths import sios_home


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _resolve_base(base_dir: Path | str | None) -> Path:
    return Path(base_dir).expanduser().resolve() if base_dir is not None else sios_home()


def _resolve_home(home_dir: Path | str | None) -> Path:
    return Path(home_dir).expanduser().resolve() if home_dir is not None else Path.home().resolve()


def _check_core_integrity(repo_root: Path | str | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    try:
        from sios.ui.perf_recovery_api import verify_protected_core

        root_path = Path(repo_root).resolve() if repo_root is not None else None
        res = verify_protected_core(root=root_path)
        healthy = bool(res.get("healthy", False))
        files_checked = int(res.get("files_checked") or 0)
        mismatches = len(res.get("mismatches") or [])
        missing = len(res.get("missing_from_disk") or [])
        manifest_status = str(res.get("manifest_status") or "unknown")
    except Exception as exc:
        healthy = False
        files_checked = 0
        mismatches = 0
        missing = 0
        manifest_status = f"unavailable ({type(exc).__name__})"

    ok = healthy and mismatches == 0 and missing == 0
    if ok:
        summary = f"All {files_checked} protected core files match their SHA-256 fingerprint."
    else:
        summary = (
            f"Protected core needs attention (status: {manifest_status}, "
            f"{mismatches} mismatch(es), {missing} missing)."
        )

    pillar = {
        "id": "core_integrity",
        "label": "Core Integrity",
        "status": "PASS" if ok else "WARN",
        "summary": summary,
        "details": {
            "healthy": healthy,
            "manifest_status": manifest_status,
            "files_checked": files_checked,
            "mismatches_count": mismatches,
            "missing_count": missing,
        },
    }
    return pillar, pillar["details"]


def _check_privacy_posture(
    base: Path,
    home: Path,
    repo_root: Path | str | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    receipt = generate_privacy_receipt(base_dir=base, home_dir=home, repo_root=repo_root)
    telemetry_bytes = int(receipt.get("telemetry_bytes_sent", 0) or 0)
    bind_host = str(receipt.get("web_shell_bind") or "127.0.0.1")
    stores = receipt.get("local_stores") if isinstance(receipt.get("local_stores"), dict) else {}
    loose_files = stores.get("loose_permission_files") or []
    loose_count = len(loose_files) if isinstance(loose_files, list) else 0
    total_files = int(stores.get("total_files") or 0)
    receipt_sha256 = str(receipt.get("receipt_sha256") or "")

    loopback_ok = bind_host in ("127.0.0.1", "::1", "localhost")
    perms_ok = loose_count == 0
    telemetry_ok = telemetry_bytes == 0
    ok = loopback_ok and perms_ok and telemetry_ok

    if ok:
        summary = (
            f"0 telemetry bytes sent, web shell locked to {bind_host}, "
            f"and all {total_files} local store file(s) are private (0o600)."
        )
    else:
        issues: list[str] = []
        if not telemetry_ok:
            issues.append(f"{telemetry_bytes} telemetry bytes reported")
        if not loopback_ok:
            issues.append(f"web shell bound to {bind_host}")
        if not perms_ok:
            issues.append(f"{loose_count} local store file(s) looser than 0o600")
        summary = "Privacy check spotted: " + "; ".join(issues) + "."

    details = {
        "telemetry_bytes_sent": telemetry_bytes,
        "bind_host": bind_host,
        "loopback_only": loopback_ok,
        "total_local_files": total_files,
        "loose_permission_count": loose_count,
        "receipt_sha256": receipt_sha256,
    }
    pillar = {
        "id": "privacy_posture",
        "label": "Privacy Posture",
        "status": "PASS" if ok else "WARN",
        "summary": summary,
        "details": details,
    }
    return pillar, details


def _check_speed_and_hardware(base: Path, home: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    live = explain_pc_now(base_dir=base, home_dir=home)
    tune = get_tuning_profile(base_dir=base)

    cpu = live.get("cpu") if isinstance(live.get("cpu"), dict) else {}
    mem = live.get("memory") if isinstance(live.get("memory"), dict) else {}
    storage = live.get("storage") if isinstance(live.get("storage"), dict) else {}

    cpu_feel = str(cpu.get("feel") or "steady")
    memory_feel = str(mem.get("feel") or "plenty of room")
    storage_free_gb = float(storage.get("free_gb") or 0.0)
    storage_free_pct = float(storage.get("free_percent") or 0.0)
    power_profile = str(tune.get("profile") or "balanced")
    power_label = str(tune.get("label") or power_profile.capitalize())

    low_disk = storage_free_pct > 0.0 and storage_free_pct < 10.0
    tight_mem = "very tight" in memory_feel.lower() or "almost full" in memory_feel.lower()
    heavy_cpu = "very busy" in cpu_feel.lower() or "overloaded" in cpu_feel.lower()
    ok = not (low_disk or tight_mem or heavy_cpu)

    disk_str = f"{storage_free_gb:.1f} GB free ({storage_free_pct:.0f}%)" if storage_free_gb > 0 else "storage checked"
    summary = (
        f"PC feels {cpu_feel}, memory has {memory_feel}, {disk_str}, "
        f"running on the {power_label} power profile."
    )

    details = {
        "cpu_feel": cpu_feel,
        "memory_feel": memory_feel,
        "storage_free_gb": round(storage_free_gb, 1),
        "storage_free_percent": round(storage_free_pct, 1),
        "power_profile": power_profile,
        "power_label": power_label,
        "low_disk": low_disk,
        "tight_memory": tight_mem,
        "heavy_cpu": heavy_cpu,
    }
    pillar = {
        "id": "speed_hardware",
        "label": "Speed & Hardware",
        "status": "PASS" if ok else "WARN",
        "summary": summary,
        "details": details,
    }
    return pillar, details


def _check_everyday_readiness(base: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    mode_state = get_interface_mode(base)
    ws_state = list_workspaces(base_dir=base)
    habits_state = list_habits(base_dir=base)
    catchup_state = get_catchup_status(base_dir=base)
    rewind_state = list_rewind_timeline(limit=50, base_dir=base)
    devices_state = get_connected_devices_summary()

    mode = str(mode_state.get("mode") or "talk")
    mode_label = str(mode_state.get("label") or mode.capitalize())
    workspaces_count = int(ws_state.get("count") or 0)
    habits_count = int(habits_state.get("count") or 0)
    enabled_habits = int(habits_state.get("enabled_count") or 0)
    pending_catchup = int(catchup_state.get("pending_count") or 0)
    rewind_depth = int(rewind_state.get("reversible_count") or 0)
    device_counts = devices_state.get("counts") if isinstance(devices_state.get("counts"), dict) else {}
    device_summary = str(devices_state.get("summary") or "Connected devices checked.")

    ok = pending_catchup == 0
    summary = (
        f"{mode_label} mode active · {workspaces_count} saved workspace(s) · "
        f"{enabled_habits} active habit(s) · {pending_catchup} pending catch-up item(s) · "
        f"{rewind_depth} reversible rewind step(s)."
    )

    details = {
        "interface_mode": mode,
        "interface_mode_label": mode_label,
        "workspaces_count": workspaces_count,
        "habits_count": habits_count,
        "enabled_habits_count": enabled_habits,
        "pending_catchup_count": pending_catchup,
        "rewind_reversible_count": rewind_depth,
        "devices_counts": dict(device_counts),
        "devices_summary": device_summary,
    }
    pillar = {
        "id": "everyday_readiness",
        "label": "Everyday Readiness",
        "status": "PASS" if ok else "WARN",
        "summary": summary,
        "details": details,
    }
    return pillar, details


def _build_recommendations(
    core_details: dict[str, Any],
    privacy_details: dict[str, Any],
    speed_details: dict[str, Any],
    readiness_details: dict[str, Any],
) -> list[str]:
    recs: list[str] = []
    if not core_details.get("healthy") or core_details.get("mismatches_count") or core_details.get("missing_count"):
        recs.append("Verify or restore protected core files in Recovery & Integrity before making further changes.")
    if not privacy_details.get("loopback_only"):
        recs.append("Bind the SiOS web shell back to 127.0.0.1 so your local session stays private to this PC.")
    if privacy_details.get("loose_permission_count", 0) > 0:
        recs.append("Tighten local store file permissions to 0o600 and re-run the Privacy Proof Receipt.")
    if speed_details.get("low_disk"):
        recs.append("Disk headroom is below 10% — run Safe Storage Cleanup to preview reclaimable files with Undo.")
    if speed_details.get("tight_memory") or speed_details.get("heavy_cpu"):
        recs.append("Your PC is working hard right now — try switching to Eco mode or closing unused apps.")
    if readiness_details.get("pending_catchup_count", 0) > 0:
        n = int(readiness_details["pending_catchup_count"])
        recs.append(f"You have {n} offline catch-up item(s) waiting — run your Catch-Up Briefing when ready.")
    if not recs:
        recs.append("Everything is healthy. Re-run this read-only checkup anytime from Health & Activity or with 'sios checkup'.")
    return recs[:3]


def run_os_checkup(
    *,
    base_dir: Path | str | None = None,
    home_dir: Path | str | None = None,
    repo_root: Path | str | None = None,
) -> dict[str, Any]:
    """Run a unified, read-only plain-English OS checkup across all 4 SiOS pillars."""
    base = _resolve_base(base_dir)
    home = _resolve_home(home_dir)

    p_core, d_core = _check_core_integrity(repo_root=repo_root)
    p_priv, d_priv = _check_privacy_posture(base, home, repo_root=repo_root)
    p_speed, d_speed = _check_speed_and_hardware(base, home)
    p_ready, d_ready = _check_everyday_readiness(base)

    pillars = [p_core, p_priv, p_speed, p_ready]
    warn_pillars = [p for p in pillars if p["status"] != "PASS"]
    grade = "all_good" if not warn_pillars else "needs_attention"
    grade_label = "All Good" if grade == "all_good" else "Needs Attention"

    if grade == "all_good":
        headline = (
            f"Your SiOS PC is in great shape: all {d_core['files_checked']} protected core files verified, "
            f"0 telemetry bytes sent, and {d_ready['interface_mode_label']} mode is ready. "
            f"Your system feels {d_speed['cpu_feel']} on the {d_speed['power_label']} profile with "
            f"{d_ready['rewind_reversible_count']} reversible rewind step(s) available."
        )
    else:
        warn_names = ", ".join(p["label"] for p in warn_pillars)
        headline = (
            f"SiOS checked all 4 pillars and flagged {len(warn_pillars)} area(s) for attention: {warn_names}. "
            "Review the plain-English recommendations below — nothing was changed during this read-only checkup."
        )

    recommendations = _build_recommendations(d_core, d_priv, d_speed, d_ready)

    return {
        "ok": True,
        "read_only": True,
        "checked_at": _utc_now(),
        "grade": grade,
        "grade_label": grade_label,
        "headline": headline,
        "pillars": pillars,
        "recommendations": recommendations,
        "signals": {
            "core_integrity": d_core,
            "privacy_posture": d_priv,
            "speed_hardware": d_speed,
            "everyday_readiness": d_ready,
        },
    }
