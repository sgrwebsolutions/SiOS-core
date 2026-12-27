"""Plain-English "Fix It For Me" Troubleshooter (ADR 0104).

Diagnoses everyday PC problems (network/Wi-Fi, audio/sound, slow/hot PC,
low disk space, app won't open, or general health) using real, read-only,
non-privileged local probes. State-changing fixes require a short-lived,
single-use confirm_token bound to (action_id, params) and only execute
allowlisted user-level reversible actions.

Zero sudo. Zero arbitrary shell execution. Zero silent installs.
"""

from __future__ import annotations

import hmac
import json
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from sios.paths import sios_home

CATEGORIES = ("network", "audio", "performance", "storage", "app_compat", "general")

ALLOWED_FIX_ACTIONS = frozenset({
    "set_tune_profile",
    "clean_safe_cache",
    "unmute_audio",
    "open_wifi_picker",
    "create_task_plan",
})

DEFAULT_TOKEN_TTL_SECONDS = 300.0
MAX_PENDING_TOKENS = 128

_SUBPROCESS_TIMEOUT_S = 2.0


def _canonical_target(action_id: str, params: dict[str, Any] | None) -> str:
    clean_params = params if isinstance(params, dict) else {}
    return f"{action_id}:{json.dumps(clean_params, sort_keys=True, separators=(',', ':'))}"


class FixConfirmTokenStore:
    """Thread-safe, short-lived, single-use token store bound to (action_id, params)."""

    def __init__(self, *, ttl_seconds: float = DEFAULT_TOKEN_TTL_SECONDS) -> None:
        self._ttl = float(ttl_seconds)
        self._lock = threading.Lock()
        self._tokens: dict[str, tuple[str, float]] = {}

    def _prune_locked(self, now: float) -> None:
        expired = [tok for tok, (_, exp) in self._tokens.items() if exp <= now]
        for tok in expired:
            del self._tokens[tok]

    def issue(
        self,
        action_id: str,
        params: dict[str, Any] | None = None,
        *,
        ttl_seconds: float | None = None,
    ) -> str:
        target = _canonical_target(action_id, params)
        ttl = self._ttl if ttl_seconds is None else float(ttl_seconds)
        now = time.monotonic()
        token = secrets.token_urlsafe(24)
        with self._lock:
            self._prune_locked(now)
            if len(self._tokens) >= MAX_PENDING_TOKENS:
                oldest = min(self._tokens, key=lambda k: self._tokens[k][1])
                del self._tokens[oldest]
            self._tokens[token] = (target, now + max(1.0, ttl))
        return token

    def consume(
        self,
        token: str,
        action_id: str,
        params: dict[str, Any] | None = None,
    ) -> bool:
        clean_tok = str(token or "").strip()
        if not clean_tok:
            return False
        expected = _canonical_target(action_id, params)
        now = time.monotonic()
        with self._lock:
            self._prune_locked(now)
            matched_key: str | None = None
            for key in self._tokens:
                if hmac.compare_digest(key, clean_tok):
                    matched_key = key
            if matched_key is None:
                return False
            bound_target, exp = self._tokens[matched_key]
            if exp <= now or not hmac.compare_digest(bound_target, expected):
                return False
            del self._tokens[matched_key]
            return True


_DEFAULT_TOKEN_STORE = FixConfirmTokenStore()


def default_fix_token_store() -> FixConfirmTokenStore:
    return _DEFAULT_TOKEN_STORE


def _run_readonly(cmd: list[str]) -> tuple[int | None, str, str]:
    """Run a fixed read-only argv command safely without shell=True or sudo."""
    if not cmd or not shutil.which(cmd[0]):
        return None, "", "tool_unavailable"
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=_SUBPROCESS_TIMEOUT_S,
            check=False,
        )
        return proc.returncode, (proc.stdout or "").strip(), (proc.stderr or "").strip()
    except (OSError, subprocess.TimeoutExpired):
        return None, "", "probe_timeout_or_error"


def classify_issue(query: str, *, category: str | None = None) -> str:
    """Map a plain-English complaint to a troubleshooter category."""
    if category:
        clean = str(category).strip().lower()
        if clean in CATEGORIES:
            return clean
    low = (query or "").strip().lower()
    if not low:
        return "general"
    if re.search(
        r"\b(?:wi-?fi|wireless|internet|network|ethernet|offline|dns|no\s+connection|can.?t\s+connect)\b",
        low,
    ):
        return "network"
    if re.search(
        r"\b(?:no\s+sound|sound|audio|speaker|speakers|headphone|headphones|muted?|volume|microphone|mic|can.?t\s+hear)\b",
        low,
    ):
        return "audio"
    if re.search(
        r"\b(?:slow|lag|laggy|sluggish|freez(?:e|ing)|hot|overheat|loud\s+fan|fan\s+noise|high\s+cpu|cpu|memory|ram)\b",
        low,
    ):
        return "performance"
    if re.search(
        r"\b(?:disk|storage|low\s+space|out\s+of\s+space|disk\s+is\s+full|disk\s+full|storage\s+full)\b",
        low,
    ):
        return "storage"
    if re.search(
        r"\b(?:won.?t\s+open|can.?t\s+open|won.?t\s+launch|doesn.?t\s+open|app\s+crash|open\s+this\s+file)\b"
        r"|\.(?:exe|msi|dmg|pkg|appimage|deb|rpm|apk|docx|xlsx|pdf|mkv|heic)\b",
        low,
    ):
        return "app_compat"
    return "general"


def probe_network() -> dict[str, Any]:
    """Read-only probe of network interfaces, IP addresses, and NetworkManager state."""
    interfaces: list[dict[str, Any]] = []
    sys_net = Path("/sys/class/net")
    if sys_net.is_dir():
        for entry in sorted(sys_net.iterdir()):
            name = entry.name
            if name == "lo":
                continue
            state = "unknown"
            try:
                state = (entry / "operstate").read_text(encoding="utf-8").strip()
            except OSError:
                pass
            is_wifi = (entry / "wireless").is_dir() or name.startswith(("wl", "wlan"))
            interfaces.append({"name": name, "operstate": state, "wifi": is_wifi})

    ip_addrs: list[str] = []
    rc_ip, out_ip, _ = _run_readonly(["ip", "-o", "addr", "show"])
    if rc_ip == 0 and out_ip:
        for line in out_ip.splitlines():
            parts = line.split()
            if len(parts) >= 4 and parts[1] != "lo" and parts[2] in ("inet", "inet6"):
                addr = parts[3]
                if not addr.startswith(("127.", "::1", "fe80:")):
                    ip_addrs.append(f"{parts[1]}:{addr}")

    nmcli_state = ""
    nmcli_conn = ""
    rc_nm, out_nm, _ = _run_readonly(["nmcli", "-t", "-f", "STATE,CONNECTIVITY", "general"])
    if rc_nm == 0 and out_nm:
        first = out_nm.splitlines()[0]
        bits = first.split(":", 1)
        nmcli_state = bits[0].strip() if bits else ""
        nmcli_conn = bits[1].strip() if len(bits) > 1 else ""

    up_ifaces = [i["name"] for i in interfaces if i["operstate"] == "up"]
    wifi_ifaces = [i["name"] for i in interfaces if i["wifi"]]
    connected = bool(up_ifaces and ip_addrs) or nmcli_conn == "full"

    return {
        "connected": connected,
        "interfaces": interfaces,
        "up_interfaces": up_ifaces,
        "wifi_interfaces": wifi_ifaces,
        "ip_addresses": ip_addrs[:8],
        "nmcli_state": nmcli_state or None,
        "nmcli_connectivity": nmcli_conn or None,
        "probe_tools": {
            "sysfs_net": sys_net.is_dir(),
            "ip": rc_ip is not None,
            "nmcli": rc_nm is not None,
        },
    }


def probe_audio() -> dict[str, Any]:
    """Read-only probe of audio sink mute/volume status via wpctl, pactl, or amixer."""
    rc, out, _ = _run_readonly(["wpctl", "get-volume", "@DEFAULT_AUDIO_SINK@"])
    if rc == 0 and out:
        muted = "[MUTED]" in out.upper()
        m = re.search(r"([0-9]+(?:\.[0-9]+)?)", out)
        vol_pct = int(round(float(m.group(1)) * 100)) if m else None
        return {
            "daemon_active": True,
            "backend": "wpctl",
            "muted": muted,
            "volume_pct": vol_pct,
            "raw": out[:120],
        }

    rc_m, out_m, _ = _run_readonly(["pactl", "get-sink-mute", "@DEFAULT_SINK@"])
    if rc_m == 0 and out_m:
        muted = "yes" in out_m.lower()
        rc_v, out_v, _ = _run_readonly(["pactl", "get-sink-volume", "@DEFAULT_SINK@"])
        vol_pct = None
        if rc_v == 0 and out_v:
            mv = re.search(r"(\d+)%", out_v)
            if mv:
                vol_pct = int(mv.group(1))
        return {
            "daemon_active": True,
            "backend": "pactl",
            "muted": muted,
            "volume_pct": vol_pct,
            "raw": out_m[:120],
        }

    rc_a, out_a, _ = _run_readonly(["amixer", "sget", "Master"])
    if rc_a == 0 and out_a:
        muted = "[off]" in out_a.lower()
        mv = re.search(r"\[(\d+)%\]", out_a)
        vol_pct = int(mv.group(1)) if mv else None
        return {
            "daemon_active": True,
            "backend": "amixer",
            "muted": muted,
            "volume_pct": vol_pct,
            "raw": out_a.splitlines()[-1][:120],
        }

    return {
        "daemon_active": False,
        "backend": None,
        "muted": None,
        "volume_pct": None,
        "note": "No active audio service (PipeWire/PulseAudio/ALSA mixer) was detected on this machine.",
    }


def _read_meminfo() -> dict[str, Any]:
    mem_path = Path("/proc/meminfo")
    total_kb = 0
    avail_kb = 0
    if mem_path.is_file():
        try:
            for line in mem_path.read_text(encoding="utf-8").splitlines():
                if line.startswith("MemTotal:"):
                    total_kb = int(line.split()[1])
                elif line.startswith("MemAvailable:"):
                    avail_kb = int(line.split()[1])
        except (OSError, ValueError):
            pass
    used_pct = round(((total_kb - avail_kb) / total_kb) * 100.0, 1) if total_kb > 0 else None
    return {
        "total_mb": round(total_kb / 1024.0, 1) if total_kb else None,
        "available_mb": round(avail_kb / 1024.0, 1) if avail_kb else None,
        "used_pct": used_pct,
    }


def probe_performance(base_dir: Path | None = None) -> dict[str, Any]:
    """Read-only probe of load average, memory pressure, top processes, and tuner profile."""
    from sios.core.hardware_tuner import get_tuning_profile

    load_1m = None
    load_5m = None
    load_15m = None
    load_path = Path("/proc/loadavg")
    if load_path.is_file():
        try:
            parts = load_path.read_text(encoding="utf-8").split()
            if len(parts) >= 3:
                load_1m = float(parts[0])
                load_5m = float(parts[1])
                load_15m = float(parts[2])
        except (OSError, ValueError):
            pass

    cpu_count = os.cpu_count() or 1
    mem = _read_meminfo()

    top_procs: list[dict[str, Any]] = []
    rc_ps, out_ps, _ = _run_readonly(["ps", "-eo", "pid,comm,pcpu,pmem", "--sort=-pcpu"])
    if rc_ps == 0 and out_ps:
        for line in out_ps.splitlines()[1:6]:
            cols = line.split()
            if len(cols) >= 4:
                try:
                    top_procs.append({
                        "pid": int(cols[0]),
                        "name": cols[1][:40],
                        "cpu_pct": float(cols[2]),
                        "mem_pct": float(cols[3]),
                    })
                except ValueError:
                    continue

    tuner = get_tuning_profile(base_dir=base_dir)
    high_load = load_1m is not None and load_1m > max(1.5, cpu_count * 0.85)
    high_mem = mem["used_pct"] is not None and mem["used_pct"] >= 85.0

    return {
        "cpu_count": cpu_count,
        "load_1m": load_1m,
        "load_5m": load_5m,
        "load_15m": load_15m,
        "high_load": high_load,
        "memory": mem,
        "high_memory": high_mem,
        "top_processes": top_procs,
        "tuning_profile": tuner.get("profile", "balanced"),
        "hardware_tier": (tuner.get("hardware") or {}).get("tier"),
    }


def probe_storage(
    base_dir: Path | None = None,
    home_dir: Path | None = None,
) -> dict[str, Any]:
    """Read-only probe of disk usage + safe cleanup candidates from storage_cleaner."""
    from sios.core.storage_cleaner import format_bytes, scan_storage

    home = Path(home_dir).resolve() if home_dir is not None else Path.home().resolve()
    usage = shutil.disk_usage(home)
    used_pct = round((usage.used / usage.total) * 100.0, 1) if usage.total else 0.0
    scan = scan_storage(base_dir=base_dir, home_dir=home)
    candidates = scan.get("candidates") or []
    safe_cache_ids = [
        str(c["id"])
        for c in candidates
        if c.get("category") in ("safe_cache", "temp_file") and c.get("id")
    ][:20]
    reclaimable_bytes = int(scan.get("total_reclaimable_bytes") or 0)
    return {
        "total_bytes": usage.total,
        "used_bytes": usage.used,
        "free_bytes": usage.free,
        "free_human": format_bytes(usage.free),
        "used_pct": used_pct,
        "low_space": used_pct >= 85.0 or usage.free < 2 * 1024 * 1024 * 1024,
        "candidate_count": len(candidates),
        "reclaimable_bytes": reclaimable_bytes,
        "reclaimable_human": format_bytes(reclaimable_bytes),
        "safe_cache_ids": safe_cache_ids,
    }


def _extract_app_target(query: str) -> str:
    m = re.search(
        r"([A-Za-z0-9_./~-]+\.(?:exe|msi|dmg|pkg|appimage|deb|rpm|apk|docx|xlsx|pdf|mkv|heic|zip|tar\.gz))",
        query or "",
        re.IGNORECASE,
    )
    if m:
        return m.group(1).strip()
    m_open = re.search(r"(?:open|launch|run|start)\s+([A-Za-z0-9._ -]{2,40})", query or "", re.IGNORECASE)
    if m_open:
        return m_open.group(1).strip(" ?!.")
    return (query or "").strip()[:80] or "unknown-app"


def probe_app_compat(
    query: str,
    *,
    base_dir: Path | None = None,
    home_dir: Path | None = None,
) -> dict[str, Any]:
    """Read-only app/file compatibility check via compat_runner & drop_advisor."""
    from sios.core.compat_runner import resolve_compat
    from sios.core.drop_advisor import suggest_file_actions

    target = _extract_app_target(query)
    compat_raw = resolve_compat(target, base_dir=base_dir, home_dir=home_dir)
    compat = compat_raw.to_dict() if hasattr(compat_raw, "to_dict") else dict(compat_raw)
    drop_advice: dict[str, Any] | None = None
    if home_dir is not None or "/" in target or target.startswith("~"):
        candidate = Path(target).expanduser()
        if not candidate.is_absolute() and home_dir is not None:
            for folder in ("Downloads", "Documents", "Desktop"):
                maybe = Path(home_dir) / folder / target
                if maybe.exists():
                    candidate = maybe
                    break
        if candidate.exists():
            drop_advice = suggest_file_actions(str(candidate), base_dir=base_dir, home_dir=home_dir)

    return {
        "target": target,
        "compat": compat,
        "drop_advice": drop_advice,
        "blocked": bool(compat.get("blocked") or (drop_advice and drop_advice.get("blocked"))),
    }


def _make_fix(
    *,
    action_id: str,
    label: str,
    plain_description: str,
    params: dict[str, Any],
    reversible: bool,
    needs_confirm: bool,
    token_store: FixConfirmTokenStore | None,
) -> dict[str, Any]:
    fix: dict[str, Any] = {
        "action_id": action_id,
        "label": label,
        "plain_description": plain_description,
        "params": params,
        "reversible": bool(reversible),
        "needs_confirm": bool(needs_confirm),
    }
    if token_store is not None and needs_confirm:
        fix["confirm_token"] = token_store.issue(action_id, params)
    return fix


def diagnose(
    query: str = "",
    *,
    category: str | None = None,
    base_dir: Path | None = None,
    home_dir: Path | None = None,
    token_store: FixConfirmTokenStore | None = None,
) -> dict[str, Any]:
    """Run read-only local probes and return a plain-English diagnosis + safe fixes."""
    resolved_base = Path(base_dir) if base_dir is not None else sios_home()
    resolved_home = Path(home_dir).resolve() if home_dir is not None else Path.home().resolve()
    cat = classify_issue(query, category=category)
    issue_id = f"issue-{secrets.token_hex(6)}"
    fixes: list[dict[str, Any]] = []

    if cat == "network":
        findings = probe_network()
        if findings["connected"]:
            headline = (
                f"Your network looks connected ({len(findings['up_interfaces'])} active interface(s)); "
                "if one site won't load, try switching networks in the Wi-Fi picker."
            )
        else:
            headline = "No active internet connection was detected on your network interfaces."
        fixes.append(
            _make_fix(
                action_id="open_wifi_picker",
                label="Open Wi-Fi Picker",
                plain_description="Open the built-in Wi-Fi picker to choose or reconnect to a network.",
                params={},
                reversible=True,
                needs_confirm=True,
                token_store=token_store,
            )
        )
    elif cat == "audio":
        findings = probe_audio()
        if not findings["daemon_active"]:
            headline = (
                "No active audio service was detected on this machine right now "
                "(common in headless or container environments)."
            )
        elif findings["muted"]:
            headline = "Your default sound output is currently muted."
            fixes.append(
                _make_fix(
                    action_id="unmute_audio",
                    label="Unmute Audio",
                    plain_description="Unmute the default speaker/headphone output without changing anything else.",
                    params={},
                    reversible=True,
                    needs_confirm=True,
                    token_store=token_store,
                )
            )
        else:
            vol = findings.get("volume_pct")
            vol_txt = f" at {vol}%" if vol is not None else ""
            headline = f"Your sound service is active and unmuted{vol_txt}."
            fixes.append(
                _make_fix(
                    action_id="unmute_audio",
                    label="Ensure Audio Is Unmuted",
                    plain_description="Send a safe unmute check to the default audio output.",
                    params={},
                    reversible=True,
                    needs_confirm=True,
                    token_store=token_store,
                )
            )
    elif cat == "performance":
        findings = probe_performance(base_dir=resolved_base)
        current_prof = str(findings.get("tuning_profile") or "balanced")
        target_prof = "eco" if current_prof != "eco" else "balanced"
        if findings["high_load"] or findings["high_memory"]:
            headline = (
                f"Your PC is under noticeable load (1m load {findings['load_1m']}, "
                f"memory {findings['memory'].get('used_pct')}% used)."
            )
        else:
            headline = (
                f"Your PC load looks calm right now (1m load {findings['load_1m']}, "
                f"current profile: {current_prof})."
            )
        fixes.append(
            _make_fix(
                action_id="set_tune_profile",
                label=f"Switch to {target_prof.title()} Mode",
                plain_description=(
                    f"Switch SiOS hardware tuning from {current_prof} to {target_prof} mode "
                    "to reduce background load and fan noise (reversible anytime)."
                ),
                params={"profile": target_prof},
                reversible=True,
                needs_confirm=True,
                token_store=token_store,
            )
        )
    elif cat == "storage":
        findings = probe_storage(base_dir=resolved_base, home_dir=resolved_home)
        if findings["low_space"]:
            headline = (
                f"Disk space is getting tight ({findings['used_pct']}% used, "
                f"{findings['free_human']} free)."
            )
        else:
            headline = (
                f"You have {findings['free_human']} free ({findings['used_pct']}% used) "
                f"and {findings['reclaimable_human']} of safe cleanup candidates."
            )
        if findings["safe_cache_ids"]:
            fixes.append(
                _make_fix(
                    action_id="clean_safe_cache",
                    label="Clean Safe Cache Files",
                    plain_description=(
                        f"Move {len(findings['safe_cache_ids'])} safe cache/temp item(s) into "
                        "reversible SiOS trash (one-click undo)."
                    ),
                    params={"item_ids": findings["safe_cache_ids"]},
                    reversible=True,
                    needs_confirm=True,
                    token_store=token_store,
                )
            )
        fixes.append(
            _make_fix(
                action_id="create_task_plan",
                label="Plan a Downloads Cleanup",
                plain_description="Create a reversible dry-run plan to organize your Downloads folder.",
                params={"goal": "organize my downloads"},
                reversible=True,
                needs_confirm=True,
                token_store=token_store,
            )
        )
    elif cat == "app_compat":
        findings = probe_app_compat(query, base_dir=resolved_base, home_dir=resolved_home)
        compat = findings.get("compat") or {}
        if findings["blocked"]:
            headline = "That path is protected by SiOS privacy rules and cannot be opened directly."
        else:
            headline = str(
                compat.get("plain_summary")
                or compat.get("recommended_action")
                or f"Checked compatibility for {findings['target']} without installing anything."
            )
        fixes.append(
            _make_fix(
                action_id="create_task_plan",
                label="Build a Safe Open Plan",
                plain_description=(
                    f"Create a read-only dry-run plan to inspect how to open {findings['target']} safely."
                ),
                params={"goal": f"open {findings['target']}"},
                reversible=True,
                needs_confirm=True,
                token_store=token_store,
            )
        )
    else:
        net = probe_network()
        aud = probe_audio()
        perf = probe_performance(base_dir=resolved_base)
        stor = probe_storage(base_dir=resolved_base, home_dir=resolved_home)
        findings = {
            "network": net,
            "audio": aud,
            "performance": perf,
            "storage": stor,
        }
        issues: list[str] = []
        if not net["connected"]:
            issues.append("network appears disconnected")
        if aud["daemon_active"] and aud["muted"]:
            issues.append("sound is muted")
        if perf["high_load"] or perf["high_memory"]:
            issues.append("system load is high")
        if stor["low_space"]:
            issues.append("disk space is low")
        if issues:
            headline = "Quick health scan noticed: " + "; ".join(issues) + "."
        else:
            headline = (
                f"Quick health scan looks good: {stor['free_human']} free disk space, "
                f"load {perf['load_1m']}, tuning profile {perf['tuning_profile']}."
            )
        target_prof = "eco" if perf.get("tuning_profile") != "eco" else "balanced"
        fixes.append(
            _make_fix(
                action_id="set_tune_profile",
                label=f"Switch to {target_prof.title()} Mode",
                plain_description=f"Switch hardware tuning to {target_prof} mode (reversible).",
                params={"profile": target_prof},
                reversible=True,
                needs_confirm=True,
                token_store=token_store,
            )
        )
        if stor["safe_cache_ids"]:
            fixes.append(
                _make_fix(
                    action_id="clean_safe_cache",
                    label="Clean Safe Cache Files",
                    plain_description=(
                        f"Move {len(stor['safe_cache_ids'])} safe cache/temp item(s) to reversible trash."
                    ),
                    params={"item_ids": stor["safe_cache_ids"]},
                    reversible=True,
                    needs_confirm=True,
                    token_store=token_store,
                )
            )

    return {
        "ok": True,
        "issue_id": issue_id,
        "category": cat,
        "query": (query or "").strip(),
        "headline": headline,
        "findings": findings,
        "suggested_fixes": fixes,
        "read_only": True,
    }


def apply_fix(
    action_id: str,
    *,
    confirm_token: str = "",
    params: dict[str, Any] | None = None,
    base_dir: Path | None = None,
    home_dir: Path | None = None,
    token_store: FixConfirmTokenStore | None = None,
) -> dict[str, Any]:
    """Execute an allowlisted safe user-level fix after validating its single-use confirm_token."""
    clean_action = str(action_id or "").strip()
    clean_params = params if isinstance(params, dict) else {}

    if clean_action not in ALLOWED_FIX_ACTIONS:
        return {
            "ok": False,
            "blocked": True,
            "error": f"Fix action '{clean_action}' is not in the safe allowlist.",
        }

    store = token_store if token_store is not None else _DEFAULT_TOKEN_STORE
    if not store.consume(confirm_token, clean_action, clean_params):
        return {
            "ok": False,
            "requires_confirmation": True,
            "action_id": clean_action,
            "error": "A valid single-use confirm_token bound to this fix action and parameters is required.",
        }

    resolved_base = Path(base_dir) if base_dir is not None else sios_home()
    resolved_home = Path(home_dir).resolve() if home_dir is not None else Path.home().resolve()

    if clean_action == "set_tune_profile":
        from sios.core.hardware_tuner import set_tuning_profile

        profile = str(clean_params.get("profile") or "eco").strip().lower()
        if profile not in ("eco", "balanced", "full"):
            return {"ok": False, "error": "Profile must be eco, balanced, or full."}
        res = set_tuning_profile(profile, base_dir=resolved_base)
        return {
            "ok": True,
            "action_id": clean_action,
            "reversible": True,
            "message": f"Switched hardware tuning profile to {res.get('profile', profile)}.",
            "result": res,
        }

    if clean_action == "clean_safe_cache":
        from sios.core.storage_cleaner import clean_items

        raw_ids = clean_params.get("item_ids")
        if not isinstance(raw_ids, list) or not raw_ids:
            return {"ok": False, "error": "No safe cache item_ids were provided."}
        item_ids = [str(x).strip() for x in raw_ids if str(x).strip()]
        res = clean_items(item_ids, base_dir=resolved_base, home_dir=resolved_home)
        if res.get("blocked"):
            return {"ok": False, "blocked": True, "error": res.get("error", "Blocked path."), "result": res}
        if not res.get("ok"):
            return {"ok": False, "error": res.get("error", "Cleanup did not complete."), "result": res}
        return {
            "ok": True,
            "action_id": clean_action,
            "reversible": True,
            "message": (
                f"Moved {res.get('moved_count', 0)} safe cache item(s) to reversible trash "
                f"(batch {res.get('batch_id')})."
            ),
            "result": res,
        }

    if clean_action == "unmute_audio":
        if shutil.which("wpctl"):
            rc, _, err = _run_readonly(["wpctl", "set-mute", "@DEFAULT_AUDIO_SINK@", "0"])
            if rc == 0:
                return {
                    "ok": True,
                    "action_id": clean_action,
                    "reversible": True,
                    "message": "Unmuted your default audio output via WirePlumber.",
                }
            return {"ok": False, "error": f"Could not unmute via wpctl: {err or 'no active audio daemon'}."}
        if shutil.which("pactl"):
            rc, _, err = _run_readonly(["pactl", "set-sink-mute", "@DEFAULT_SINK@", "0"])
            if rc == 0:
                return {
                    "ok": True,
                    "action_id": clean_action,
                    "reversible": True,
                    "message": "Unmuted your default audio output via PulseAudio.",
                }
            return {"ok": False, "error": f"Could not unmute via pactl: {err or 'no active audio daemon'}."}
        return {
            "ok": False,
            "error": "No supported audio control tool (wpctl/pactl) is active on this machine.",
        }

    if clean_action == "open_wifi_picker":
        return {
            "ok": True,
            "action_id": clean_action,
            "reversible": True,
            "ui_action": "open_wifi_picker",
            "message": "Ready to open the Wi-Fi picker so you can select a network.",
        }

    if clean_action == "create_task_plan":
        from sios.core.task_planner import build_task_plan

        goal = str(clean_params.get("goal") or "organize my downloads").strip()[:160]
        plan = build_task_plan(goal, base_dir=resolved_base, home_dir=resolved_home)
        return {
            "ok": True,
            "action_id": clean_action,
            "reversible": True,
            "message": f"Created a dry-run task plan ({plan.plan_id}) for: {goal}.",
            "result": plan.to_dict(),
        }

    return {"ok": False, "blocked": True, "error": "Unsupported fix action."}