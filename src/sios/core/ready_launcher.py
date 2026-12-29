"""'Everything Is Ready — Open Now?' Pre-Flight Readiness Check (ADR 0107).

Combines real local checks with zero fabrication, zero silent installs, zero sudo,
and zero arbitrary shell execution:
1. Compatibility & runtime probe via compat_runner.resolve_compat + real shutil.which check.
2. Hardware fit (Weak/Mid/Strong) + recommended power profile (eco/balanced/full)
   from hardware_tuner.detect_hardware_tier.
3. Real free disk space check on home (shutil.disk_usage) against a sensible
   headroom guideline.

Produces a plain-English readiness report:
- If ready (ready=True): friendly prompt
  "Everything is ready — do you want to open <Target> now?", recommended power
  profile tip, and a single-use confirm_token strictly for verified safe
  desktop/allowlisted targets (never auto-launches or executes arbitrary shell).
- If something is missing (ready=False): explains in one plain-English sentence
  what is missing and lists concrete, safe next steps.
"""

from __future__ import annotations

import os
import re
import secrets
import shutil
import time
from pathlib import Path
from typing import Any

from sios.core.compat_runner import resolve_compat
from sios.core.hardware_tuner import detect_hardware_tier

_SAFE_BIN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

_APP_TO_BINS: dict[str, tuple[str, ...]] = {
    "python": ("python3", "python"),
    "python3": ("python3",),
    "firefox": ("firefox",),
    "chrome": ("google-chrome", "chromium", "chromium-browser"),
    "chromium": ("chromium", "chromium-browser"),
    "blender": ("blender",),
    "vlc": ("vlc",),
    "mpv": ("mpv",),
    "gimp": ("gimp",),
    "libreoffice": ("libreoffice", "soffice"),
    "vscode": ("code",),
    "vs code": ("code",),
    "code": ("code",),
    "discord": ("discord",),
    "spotify": ("spotify",),
    "steam": ("steam",),
    "lutris": ("lutris",),
    "evince": ("evince",),
    "okular": ("okular",),
    "wine": ("wine",),
}

_HEAVY_KINDS = frozenset({"game", "windows_installer", "macos_image"})
_HEAVY_NAMES = frozenset({"blender", "steam", "lutris", "davinci", "obs", "godot", "unity"})

_PENDING_READY_TOKENS: dict[str, dict[str, Any]] = {}
READY_TOKEN_TTL_SEC = 600.0
MAX_READY_TOKENS = 40


def _disk_free_gb(home_dir: Path | str | None = None, override: float | None = None) -> float:
    if override is not None:
        return round(max(0.0, float(override)), 2)
    probe_dir = Path(home_dir) if home_dir is not None else Path.home()
    if not probe_dir.exists():
        probe_dir = Path("/")
    try:
        usage = shutil.disk_usage(str(probe_dir))
        return round(usage.free / (1024 ** 3), 2)
    except OSError:
        return 0.0


def _required_headroom_gb(clean: str, kind: str, ext: str) -> float:
    low = clean.lower()
    if kind in _HEAVY_KINDS or ext in (".exe", ".msi", ".iso", ".dmg") or any(k in low for k in _HEAVY_NAMES):
        return 5.0
    if kind in ("desktop_app", "linux_package"):
        return 2.0
    return 1.0


def _probe_binary(
    clean: str,
    runtimes_override: dict[str, bool] | None = None,
) -> tuple[bool, str | None, str | None]:
    """Check whether a safe app/binary target is genuinely installed locally."""
    low = clean.strip().lower()
    candidates: list[str] = []
    if low in _APP_TO_BINS:
        candidates.extend(_APP_TO_BINS[low])
    elif _SAFE_BIN_RE.match(clean) and "/" not in clean and "\\" not in clean:
        candidates.append(clean)
        if low != clean:
            candidates.append(low)

    seen: set[str] = set()
    for cand in candidates:
        if cand in seen:
            continue
        seen.add(cand)
        if runtimes_override is not None and cand in runtimes_override:
            if bool(runtimes_override[cand]):
                return True, cand, f"/usr/bin/{cand}"
            continue
        resolved = shutil.which(cand)
        if resolved:
            return True, cand, resolved
    return False, None, None


def _issue_ready_token(target: str, resolved_bin: str | None) -> str:
    now = time.time()
    expired = [k for k, v in _PENDING_READY_TOKENS.items() if float(v.get("expires_at", 0.0)) <= now]
    for k in expired:
        _PENDING_READY_TOKENS.pop(k, None)
    if len(_PENDING_READY_TOKENS) >= MAX_READY_TOKENS:
        oldest = sorted(_PENDING_READY_TOKENS.items(), key=lambda kv: float(kv[1].get("expires_at", 0.0)))
        for k, _ in oldest[: max(1, len(oldest) - MAX_READY_TOKENS + 1)]:
            _PENDING_READY_TOKENS.pop(k, None)
    token = secrets.token_urlsafe(24)
    _PENDING_READY_TOKENS[token] = {
        "target": target,
        "resolved_bin": resolved_bin,
        "expires_at": now + READY_TOKEN_TTL_SEC,
    }
    return token


def _recommended_profile(hw: dict[str, Any], kind: str, hardware_fit: str) -> str:
    tier_key = str(hw.get("tier_key") or "mid")
    if tier_key == "weak" or hardware_fit == "heavy":
        return "eco" if tier_key == "weak" else "balanced"
    if kind == "game" and tier_key == "strong":
        return "full"
    return str(hw.get("recommended_profile") or "balanced")


def _extract_ext(clean: str) -> str:
    name = os.path.basename(clean.rstrip("/\\"))
    if "." in name and not name.startswith("."):
        ext = os.path.splitext(name)[1].lower()
        if 1 < len(ext) <= 12 and ext[1:].isalnum():
            return ext
    return ""


def check_ready(
    target: str,
    *,
    base_dir: Path | str | None = None,
    home_dir: Path | str | None = None,
    hardware: Any | None = None,
    runtimes_override: dict[str, bool] | None = None,
    disk_free_gb_override: float | None = None,
) -> dict[str, Any]:
    """Run a real local pre-flight readiness check for an app, game, or file target."""
    clean = str(target or "").strip()
    if not clean:
        return {
            "ok": False,
            "ready": False,
            "blocked": False,
            "error": "empty_target",
            "target": "",
            "prompt": "Tell me which app, game, or file you want to check first.",
            "summary": "No target provided.",
            "next_steps": ["Try checking an app like 'firefox', 'blender', 'python3', or a file like 'mygame.exe'."],
            "confirm_token": None,
        }

    home_path = Path(home_dir) if home_dir is not None else None
    compat = resolve_compat(
        clean,
        base_dir=base_dir,
        home_dir=home_path,
        hardware=hardware,
        runtimes_override=runtimes_override,
    )
    hw = detect_hardware_tier(hardware)

    if compat.blocked:
        return {
            "ok": False,
            "ready": False,
            "blocked": True,
            "error": "blocked_target",
            "target": clean,
            "prompt": compat.block_reason,
            "summary": compat.block_reason,
            "hardware_tier": hw["tier"],
            "recommended_profile": hw["recommended_profile"],
            "next_steps": [],
            "confirm_token": None,
        }

    ext = _extract_ext(clean)
    binary_found, binary_name, binary_path = (False, None, None)
    if not ext:
        binary_found, binary_name, binary_path = _probe_binary(clean, runtimes_override=runtimes_override)

    free_gb = _disk_free_gb(home_dir=home_path, override=disk_free_gb_override)
    required_gb = _required_headroom_gb(clean, compat.kind, ext)
    disk_ok = free_gb >= required_gb
    rec_profile = _recommended_profile(hw, compat.kind, compat.hardware_fit)

    missing_runtimes = list(compat.missing_runtimes)
    if not ext and binary_found and compat.kind == "unknown":
        # Already-installed native binary does not require Flatpak or Wine.
        missing_runtimes = []
    missing_reasons: list[str] = []
    next_steps: list[str] = []

    if ext == ".dmg":
        missing_reasons.append(f"{clean} is a macOS disk image (.dmg), which does not run natively on Linux")
        next_steps.append("Look for the official Linux build or Flatpak in SiOS App Center.")
        next_steps.append("If you only need files inside the .dmg, extract it safely in a user folder.")
    elif ext:
        if missing_runtimes:
            rt_list = ", ".join(missing_runtimes)
            missing_reasons.append(f"To open {clean}, you need {rt_list} installed first")
            next_steps.append(f"Install {rt_list} via SiOS App Center (with your confirmation).")
    else:
        if not binary_found:
            if missing_runtimes:
                rt_list = ", ".join(missing_runtimes)
                missing_reasons.append(f"{clean} is not ready yet because {rt_list} is not installed on this PC")
                next_steps.append(f"Install {rt_list} via SiOS App Center (with your confirmation).")
            else:
                missing_reasons.append(f"{clean} does not appear to be installed on this PC yet")
                next_steps.append(f"Install {clean} via SiOS App Center or check for an official Linux/web version.")
        elif missing_runtimes:
            rt_list = ", ".join(missing_runtimes)
            missing_reasons.append(f"{clean} needs {rt_list} installed before it can run")
            next_steps.append(f"Install {rt_list} via SiOS App Center (with your confirmation).")

    if not disk_ok:
        missing_reasons.append(
            f"free disk space is low ({free_gb:.1f} GB free; at least {required_gb:.1f} GB recommended)"
        )
        next_steps.append("Free up space safely using the Storage Cleaner ('sios storage' or Control Center -> Files).")

    if hw["tier_key"] == "weak" or compat.hardware_fit == "heavy":
        next_steps.append(f"Switch to '{rec_profile}' power profile in Control Center for smoother performance.")

    # Deduplicate next steps while keeping order
    seen_steps: set[str] = set()
    clean_steps: list[str] = []
    for step in next_steps:
        if step not in seen_steps:
            seen_steps.add(step)
            clean_steps.append(step)

    ready = (len(missing_reasons) == 0) and disk_ok
    power_tip = f"Recommended power profile: {rec_profile} ({hw['tier']} hardware tier, {free_gb:.1f} GB free)."

    if ready:
        prompt = f"Everything is ready — do you want to open {clean} now?"
        summary = f"{clean} passed all pre-flight checks. {power_tip}"
        token = _issue_ready_token(clean, binary_path)
    else:
        lead = missing_reasons[0]
        if len(missing_reasons) > 1:
            lead = f"{lead}, and {missing_reasons[1]}"
        prompt = f"Not quite ready yet: {lead}."
        summary = prompt
        token = None

    return {
        "ok": True,
        "ready": ready,
        "blocked": False,
        "target": clean,
        "kind": compat.kind,
        "strategy": compat.strategy,
        "binary_found": binary_found,
        "binary_name": binary_name,
        "binary_path": binary_path,
        "missing_runtimes": missing_runtimes,
        "hardware_tier": hw["tier"],
        "hardware_fit": compat.hardware_fit,
        "recommended_profile": rec_profile,
        "power_profile_tip": power_tip,
        "disk_free_gb": free_gb,
        "disk_required_gb": required_gb,
        "disk_ok": disk_ok,
        "prompt": prompt,
        "summary": summary,
        "next_steps": clean_steps,
        "alternatives": list(compat.alternatives),
        "confirm_token": token,
    }
