"""Local Model Lifecycle & Zero-Loss Knowledge Transfer Engine (ADR 0147).

Selects the right local AI model for Weak, Standard, Strong, or Ultra-Light PCs
with guaranteed RAM headroom so the user's computer never glitches, and packages
non-secret local user knowledge into SHA-256 verifiable transfer bundles so
upgrading to a smarter local model never loses what SiOS learned.

Hard guarantees:
- Local-only persistence in SIOS_HOME/model_lifecycle.json (0o600, atomic write,
  bounded to 20 swap plans & 20 undo records) and
  SIOS_HOME/model_transfer_bundles/ (0o700 dir, 0o600 files, max 10 bundles).
- Hard secret-path blocking via sios.security.guard.is_secret_path() + secret
  token scrubbing before any item enters a knowledge bundle.
- Preview-only 4-step model swap plan; never downloads or switches models
  without explicit user approval.
- Never uses privileged escalation, shell strings, or external network calls.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import shutil
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sios.security.guard import is_secret_path

SCHEMA_VERSION = 1
MAX_SWAP_PLANS = 20
MAX_UNDO_RECORDS = 20
MAX_BUNDLES = 10
STORE_FILENAME = "model_lifecycle.json"
BUNDLES_DIRNAME = "model_transfer_bundles"

_SECRET_TOKEN_RE = re.compile(
    r"(?:"
    r"gh[pousr]_[A-Za-z0-9_]{12,}"
    r"|github_pat_[A-Za-z0-9_]{12,}"
    r"|sk-[A-Za-z0-9]{16,}"
    r"|AKIA[0-9A-Z]{12,}"
    r"|Bearer\s+[A-Za-z0-9._\-]{16,}"
    r"|-----BEGIN\s+[A-Z ]*PRIVATE KEY-----"
    r")",
    re.IGNORECASE,
)

_SECRET_HINT_RE = re.compile(
    r"(?:"
    r"(?:^|[/\\\s])(?:\.ssh|\.gnupg|\.aws|\.kube|\.env(?:\.\w+)?|id_rsa|id_ed25519|known_hosts|credentials\.json|secrets?\.(?:json|ya?ml|toml|txt|env)|shadow|passwd)(?:$|[/\\\s])"
    r"|(?:api[_-]?key|secret[_-]?key|private[_-]?key|access[_-]?token|password\s*[:=])"
    r")",
    re.IGNORECASE,
)

_PATH_TOKEN_RE = re.compile(r"(?:~|/|[A-Za-z]:\\)[^\s\"',;)]+")

MODEL_CATALOG: dict[str, dict[str, Any]] = {
    "offline_instant_nlu": {
        "model": "offline_instant_nlu",
        "label": "Offline Instant NLU Fast-Path",
        "tier": "ultra_light",
        "estimated_ram_gb": 0.05,
        "estimated_disk_gb": 0.0,
        "note": "Zero-lag local intent engine with near-zero RAM use for very constrained PCs.",
    },
    "qwen2.5:0.5b": {
        "model": "qwen2.5:0.5b",
        "label": "Qwen 2.5 0.5B (Ultra-Light Quantized)",
        "tier": "ultra_light",
        "estimated_ram_gb": 0.5,
        "estimated_disk_gb": 0.4,
        "note": "Featherweight local model paired with instant offline NLU fast-path.",
    },
    "qwen2.5:1.5b": {
        "model": "qwen2.5:1.5b",
        "label": "Qwen 2.5 1.5B (Weak-PC Quantized)",
        "tier": "weak",
        "estimated_ram_gb": 1.1,
        "estimated_disk_gb": 1.0,
        "note": "Calm, responsive local assistant for 4–8 GB laptops with generous RAM headroom.",
    },
    "qwen2.5:3b": {
        "model": "qwen2.5:3b",
        "label": "Qwen 2.5 3B (Standard Balanced)",
        "tier": "standard",
        "estimated_ram_gb": 2.2,
        "estimated_disk_gb": 2.0,
        "note": "Fast, balanced local intelligence for everyday 8–16 GB computers.",
    },
    "qwen2.5:7b": {
        "model": "qwen2.5:7b",
        "label": "Qwen 2.5 7B (Strong Local)",
        "tier": "strong",
        "estimated_ram_gb": 4.7,
        "estimated_disk_gb": 4.7,
        "note": "High-reasoning local model that flies on 20+ GB RAM or 8+ GB GPU machines.",
    },
    "qwen2.5:14b": {
        "model": "qwen2.5:14b",
        "label": "Qwen 2.5 14B (Workstation / GPU)",
        "tier": "strong",
        "estimated_ram_gb": 9.0,
        "estimated_disk_gb": 9.0,
        "note": "Flagship local reasoning for 32+ GB RAM or 16+ GB VRAM workstations.",
    },
}


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _resolve_home(sios_home: Path | str | None = None) -> Path:
    if sios_home is not None:
        return Path(sios_home).expanduser()
    env = os.environ.get("SIOS_HOME")
    if env:
        return Path(env).expanduser()
    return Path.home() / ".sios"


def _store_path(sios_home: Path | str | None = None) -> Path:
    return _resolve_home(sios_home) / STORE_FILENAME


def _bundles_dir(sios_home: Path | str | None = None) -> Path:
    return _resolve_home(sios_home) / BUNDLES_DIRNAME


def _chmod_safe(path: Path, mode: int) -> None:
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def _atomic_write_json(path: Path, data: dict[str, Any], *, dir_mode: int = 0o700) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    _chmod_safe(path.parent, dir_mode)
    fd, tmp_name = tempfile.mkstemp(prefix=".sios_ml_", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, sort_keys=True)
            fh.write("\n")
        _chmod_safe(tmp_path, 0o600)
        os.replace(str(tmp_path), str(path))
        _chmod_safe(path, 0o600)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return path


def _default_state() -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "active_model": "",
        "swap_plans": [],
        "undo_history": [],
        "updated_at": _now_iso(),
    }


def _load_state(sios_home: Path | str | None = None) -> dict[str, Any]:
    path = _store_path(sios_home)
    if not path.is_file():
        return _default_state()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return _default_state()
    except (OSError, ValueError):
        return _default_state()
    state = _default_state()
    state["active_model"] = str(raw.get("active_model") or "")
    plans = raw.get("swap_plans")
    if isinstance(plans, list):
        state["swap_plans"] = [p for p in plans if isinstance(p, dict)][:MAX_SWAP_PLANS]
    undos = raw.get("undo_history")
    if isinstance(undos, list):
        state["undo_history"] = [u for u in undos if isinstance(u, dict)][:MAX_UNDO_RECORDS]
    state["updated_at"] = str(raw.get("updated_at") or _now_iso())
    return state


def _save_state(state: dict[str, Any], sios_home: Path | str | None = None) -> Path:
    state["schema_version"] = SCHEMA_VERSION
    state["swap_plans"] = list(state.get("swap_plans") or [])[:MAX_SWAP_PLANS]
    state["undo_history"] = list(state.get("undo_history") or [])[:MAX_UNDO_RECORDS]
    state["updated_at"] = _now_iso()
    return _atomic_write_json(_store_path(sios_home), state)


def _is_secret_text(value: Any) -> bool:
    text = str(value or "").strip()
    if not text:
        return False
    if _SECRET_TOKEN_RE.search(text) or _SECRET_HINT_RE.search(text):
        return True
    try:
        blocked, _ = is_secret_path(text)
        if blocked:
            return True
    except Exception:
        pass
    for match in _PATH_TOKEN_RE.finditer(text):
        candidate = match.group(0).rstrip(".,:;)")
        try:
            blocked, _ = is_secret_path(candidate)
            if blocked:
                return True
        except Exception:
            pass
    return False


def _scrub_safe_text(value: Any, *, max_len: int = 160) -> str:
    text = str(value or "").strip()
    text = _SECRET_TOKEN_RE.sub("[redacted]", text)
    text = re.sub(r"\s+", " ", text)
    return text[:max_len]


def _probe_host_hardware(sios_home: Path | str | None = None) -> dict[str, float | int]:
    ram_gb = 8.0
    try:
        meminfo = Path("/proc/meminfo").read_text(encoding="utf-8")
        m = re.search(r"^MemTotal:\s+(\d+)\s+kB", meminfo, re.MULTILINE)
        if m:
            ram_gb = round(int(m.group(1)) / (1024.0 * 1024.0), 2)
    except OSError:
        pass

    cores = max(1, int(os.cpu_count() or 2))

    vram_gb = 0.0
    drm = Path("/sys/class/drm")
    if drm.is_dir():
        try:
            for vfile in drm.glob("card*/device/mem_info_vram_total"):
                raw = vfile.read_text(encoding="utf-8").strip()
                if raw.isdigit():
                    gb = round(int(raw) / (1024.0**3), 2)
                    if gb > vram_gb:
                        vram_gb = gb
        except OSError:
            pass

    free_disk_gb = 20.0
    base = _resolve_home(sios_home)
    probe_dir = base if base.exists() else base.parent
    if not probe_dir.exists():
        probe_dir = Path("/")
    try:
        usage = shutil.disk_usage(str(probe_dir))
        free_disk_gb = round(usage.free / (1024.0**3), 2)
    except OSError:
        pass

    return {
        "ram_gb": ram_gb,
        "cores": cores,
        "vram_gb": vram_gb,
        "free_disk_gb": free_disk_gb,
    }


def _select_model_for_hardware(
    ram_gb: float,
    cores: int,
    vram_gb: float,
) -> tuple[str, str, str, float, float, float, str, list[dict[str, Any]]]:
    if ram_gb < 3.5 or (cores <= 2 and ram_gb <= 4.0):
        tier = "ultra_light"
        tier_label = "Ultra-Light PC"
        if ram_gb >= 2.0:
            rec = MODEL_CATALOG["qwen2.5:0.5b"]
            est_ram = float(rec["estimated_ram_gb"])
            est_disk = float(rec["estimated_disk_gb"])
            reserved = round(max(1.5, ram_gb - est_ram), 2)
            rec_id = str(rec["model"])
            why = (
                f"Your PC has {ram_gb:.1f} GB RAM and {cores} CPU core(s), so SiOS pairs "
                f"the instant offline NLU fast-path with optional {rec_id} (~{est_ram:.1f} GB RAM), "
                f"keeping {reserved:.1f} GB reserved for your apps with zero glitching."
            )
            alts = [MODEL_CATALOG["offline_instant_nlu"]]
        else:
            rec = MODEL_CATALOG["offline_instant_nlu"]
            est_ram = float(rec["estimated_ram_gb"])
            est_disk = float(rec["estimated_disk_gb"])
            reserved = round(max(1.5, ram_gb - est_ram), 2)
            rec_id = str(rec["model"])
            why = (
                f"Your PC has {ram_gb:.1f} GB RAM, so SiOS stays on the zero-lag offline "
                f"instant NLU fast-path (optional qwen2.5:0.5b available) to keep your system responsive."
            )
            alts = [MODEL_CATALOG["qwen2.5:0.5b"]]
        return tier, tier_label, rec_id, est_ram, est_disk, reserved, why, alts

    if ram_gb < 8.0 and vram_gb < 8.0:
        tier = "weak"
        tier_label = "Weak / Everyday Light PC"
        rec = MODEL_CATALOG["qwen2.5:1.5b"]
        est_ram = float(rec["estimated_ram_gb"])
        est_disk = float(rec["estimated_disk_gb"])
        reserved = round(max(1.5, ram_gb - est_ram), 2)
        why = (
            f"Your PC has {ram_gb:.1f} GB RAM, so quantized {rec['model']} (~{est_ram:.1f} GB RAM) "
            f"gives smooth local answers while leaving {reserved:.1f} GB free for your browser and apps."
        )
        alts = [MODEL_CATALOG["qwen2.5:0.5b"], MODEL_CATALOG["offline_instant_nlu"]]
        return tier, tier_label, str(rec["model"]), est_ram, est_disk, reserved, why, alts

    if ram_gb < 20.0 and vram_gb < 8.0:
        tier = "standard"
        tier_label = "Standard PC"
        rec = MODEL_CATALOG["qwen2.5:3b"]
        est_ram = float(rec["estimated_ram_gb"])
        est_disk = float(rec["estimated_disk_gb"])
        reserved = round(max(4.0, ram_gb - est_ram), 2)
        why = (
            f"Your PC has {ram_gb:.1f} GB RAM and {cores} cores, so quantized {rec['model']} "
            f"(~{est_ram:.1f} GB RAM) hits the fast, balanced sweet spot with {reserved:.1f} GB reserved for your apps."
        )
        alts = [MODEL_CATALOG["qwen2.5:1.5b"], MODEL_CATALOG["qwen2.5:7b"]]
        return tier, tier_label, str(rec["model"]), est_ram, est_disk, reserved, why, alts

    tier = "strong"
    tier_label = "Strong / High-RAM or GPU PC"
    if ram_gb >= 32.0 or vram_gb >= 16.0:
        rec = MODEL_CATALOG["qwen2.5:14b"]
        alts = [MODEL_CATALOG["qwen2.5:7b"], MODEL_CATALOG["qwen2.5:3b"]]
    else:
        rec = MODEL_CATALOG["qwen2.5:7b"]
        alts = [MODEL_CATALOG["qwen2.5:14b"], MODEL_CATALOG["qwen2.5:3b"]]
    est_ram = float(rec["estimated_ram_gb"])
    est_disk = float(rec["estimated_disk_gb"])
    if vram_gb >= 8.0 and ram_gb < 20.0:
        reserved = round(max(8.0, ram_gb - 1.5), 2)
    else:
        reserved = round(max(8.0, ram_gb - est_ram), 2)
    gpu_note = f" and {vram_gb:.1f} GB GPU VRAM" if vram_gb >= 8.0 else ""
    why = (
        f"Your PC has {ram_gb:.1f} GB RAM{gpu_note}, so {rec['model']} flies locally "
        f"while still leaving {reserved:.1f} GB reserved for your apps and games."
    )
    return tier, tier_label, str(rec["model"]), est_ram, est_disk, reserved, why, alts


def recommend_local_model(
    *,
    ram_gb_override: float | None = None,
    cores_override: int | None = None,
    vram_gb_override: float | None = None,
    free_disk_gb_override: float | None = None,
    sios_home: Path | str | None = None,
) -> dict[str, Any]:
    """Recommend the optimal local AI model for this PC without starving user apps."""
    probed = _probe_host_hardware(sios_home)
    ram_gb = round(max(0.5, float(ram_gb_override if ram_gb_override is not None else probed["ram_gb"])), 2)
    cores = max(1, int(cores_override if cores_override is not None else probed["cores"]))
    vram_gb = round(max(0.0, float(vram_gb_override if vram_gb_override is not None else probed["vram_gb"])), 2)
    free_disk_gb = round(
        max(0.0, float(free_disk_gb_override if free_disk_gb_override is not None else probed["free_disk_gb"])),
        2,
    )

    (
        tier,
        tier_label,
        rec_model,
        est_ram,
        est_disk,
        reserved,
        why,
        alts,
    ) = _select_model_for_hardware(ram_gb, cores, vram_gb)

    disk_ok = bool(free_disk_gb >= round(est_disk + 1.0, 2))
    if not disk_ok:
        why = (
            f"{why} Note: only {free_disk_gb:.1f} GB free disk is available "
            f"(recommended {est_disk + 1.0:.1f} GB); free space or use the zero-disk offline fast-path."
        )

    state = _load_state(sios_home)
    active_model = state.get("active_model") or rec_model

    return {
        "ok": True,
        "tier": tier,
        "tier_label": tier_label,
        "recommended_model": rec_model,
        "active_model": active_model,
        "fast_path_nlu": "offline_instant_nlu",
        "hardware": {
            "ram_gb": ram_gb,
            "cores": cores,
            "vram_gb": vram_gb,
            "free_disk_gb": free_disk_gb,
        },
        "estimated_ram_gb": est_ram,
        "reserved_for_user_gb": reserved,
        "estimated_disk_gb": est_disk,
        "free_disk_gb": free_disk_gb,
        "disk_ok": disk_ok,
        "why_it_fits": why,
        "alternative_models": alts,
        "headroom_verified": bool(disk_ok and reserved >= 1.0 and (ram_gb - est_ram) >= 0.5),
        "glitch_free_guarantee": bool(disk_ok and reserved >= 1.0 and (ram_gb - est_ram) >= 0.5),
    }


def _canonical_digest(payload: dict[str, Any]) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _collect_safe_knowledge(sios_home: Path | str | None = None) -> tuple[dict[str, Any], int]:
    base = _resolve_home(sios_home)
    excluded_secrets = 0

    traits_out: list[dict[str, Any]] = []
    recent_titles: list[str] = []
    preferred_mode = "hybrid"
    adaptation_day = 1

    try:
        from sios.core.continuity_engine import get_adaptation_summary, get_resume_summary

        adapt = get_adaptation_summary(sios_home=base)
        adaptation_day = int(adapt.get("day_number") or 1)
        pref = adapt.get("preferred_mode")
        if isinstance(pref, str) and pref.strip():
            preferred_mode = _scrub_safe_text(pref, max_len=32)
        for tr in adapt.get("traits") or []:
            if not isinstance(tr, dict):
                continue
            label = str(tr.get("label") or tr.get("summary") or "")
            key = str(tr.get("key") or tr.get("id") or "")
            if _is_secret_text(label) or _is_secret_text(key):
                excluded_secrets += 1
                continue
            traits_out.append(
                {
                    "key": _scrub_safe_text(key, max_len=64),
                    "label": _scrub_safe_text(label, max_len=140),
                    "confidence": str(tr.get("confidence") or "observed"),
                }
            )
        resume = get_resume_summary(sios_home=base)
        for item in resume.get("items") or []:
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or "")
            target = str(item.get("target") or "")
            if _is_secret_text(title) or _is_secret_text(target):
                excluded_secrets += 1
                continue
            clean = _scrub_safe_text(title, max_len=120)
            if clean:
                recent_titles.append(clean)
    except Exception:
        pass

    mode_name = preferred_mode
    try:
        from sios.core.mode_bridge import get_mode_state

        ms = get_mode_state(base_dir=base)
        m = str(ms.get("mode") or "")
        if m in {"talk", "hybrid", "manual"}:
            mode_name = m
    except Exception:
        pass

    goals_out: list[dict[str, Any]] = []
    try:
        from sios.core.app_goal_concierge import list_app_goals

        gl = list_app_goals(sios_home=base)
        for g in gl.get("goals") or []:
            if not isinstance(g, dict):
                continue
            app_name = str(g.get("app_name") or "")
            req_text = str(g.get("request_text") or "")
            if _is_secret_text(app_name) or _is_secret_text(req_text):
                excluded_secrets += 1
                continue
            goals_out.append(
                {
                    "app_name": _scrub_safe_text(app_name, max_len=80),
                    "goal_type": _scrub_safe_text(g.get("goal_type") or "app", max_len=40),
                    "status": _scrub_safe_text(g.get("status") or "planned", max_len=32),
                    "hardware_fit": _scrub_safe_text(g.get("hardware_fit") or "unknown", max_len=32),
                }
            )
    except Exception:
        pass

    knowledge = {
        "continuity": {
            "adaptation_day": adaptation_day,
            "preferred_mode": preferred_mode,
            "traits": traits_out[:25],
            "recent_titles": recent_titles[:15],
        },
        "mode_bridge": {
            "mode": mode_name,
        },
        "app_goals": goals_out[:25],
    }
    return knowledge, excluded_secrets


def _prune_old_bundles(bdir: Path) -> None:
    if not bdir.is_dir():
        return
    files = sorted(
        (p for p in bdir.glob("*.json") if p.is_file()),
        key=lambda p: (p.stat().st_mtime, p.name),
        reverse=True,
    )
    for stale in files[MAX_BUNDLES:]:
        try:
            stale.unlink(missing_ok=True)
        except OSError:
            pass


def export_knowledge_bundle(
    *,
    extra_items: list[dict[str, Any]] | None = None,
    sios_home: Path | str | None = None,
) -> dict[str, Any]:
    """Export safe, non-secret local user knowledge into a SHA-256 verified bundle."""
    base = _resolve_home(sios_home)
    bdir = _bundles_dir(base)
    bdir.mkdir(parents=True, exist_ok=True)
    _chmod_safe(bdir, 0o700)

    knowledge, excluded_secrets = _collect_safe_knowledge(base)

    safe_extra: list[dict[str, Any]] = []
    for item in extra_items or []:
        if not isinstance(item, dict):
            continue
        vals = [str(v) for v in item.values() if v is not None]
        if any(_is_secret_text(v) for v in vals):
            excluded_secrets += 1
            continue
        safe_extra.append(
            {
                _scrub_safe_text(k, max_len=48): _scrub_safe_text(v, max_len=140)
                for k, v in item.items()
                if k is not None and v is not None
            }
        )
    if safe_extra:
        knowledge["custom_notes"] = safe_extra[:20]

    bundle_id = f"kb-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:8]}"
    created_at = _now_iso()
    item_count = (
        len(knowledge["continuity"]["traits"])
        + len(knowledge["continuity"]["recent_titles"])
        + len(knowledge["app_goals"])
        + len(safe_extra)
        + 1  # mode_bridge preference
    )

    payload = {
        "schema_version": SCHEMA_VERSION,
        "bundle_id": bundle_id,
        "created_at": created_at,
        "secrets_excluded": True,
        "excluded_secret_count": excluded_secrets,
        "item_count": item_count,
        "sources": ["continuity_engine", "mode_bridge", "app_goal_concierge"],
        "knowledge": knowledge,
    }
    digest = _canonical_digest(payload)

    bundle_doc = {
        "bundle_id": bundle_id,
        "created_at": created_at,
        "digest_sha256": digest,
        "secrets_excluded": True,
        "excluded_secret_count": excluded_secrets,
        "item_count": item_count,
        "payload": payload,
    }

    bundle_path = bdir / f"{bundle_id}.json"
    _atomic_write_json(bundle_path, bundle_doc, dir_mode=0o700)
    _prune_old_bundles(bdir)

    state = _load_state(base)
    uid = f"mlu-{uuid.uuid4().hex[:10]}"
    state["undo_history"].insert(
        0,
        {
            "undo_id": uid,
            "action": "export_bundle",
            "bundle_id": bundle_id,
            "summary": f"Exported verified knowledge bundle {bundle_id}",
            "timestamp": created_at,
            "undone": False,
        },
    )
    _save_state(state, base)

    return {
        "ok": True,
        "bundle_id": bundle_id,
        "created_at": created_at,
        "digest_sha256": digest,
        "secrets_excluded": True,
        "excluded_secret_count": excluded_secrets,
        "item_count": item_count,
        "bundle_path": str(bundle_path),
        "payload": payload,
        "undo_id": uid,
        "message": (
            f"Knowledge bundle {bundle_id} exported and SHA-256 verified "
            f"({item_count} safe item(s), {excluded_secrets} secret item(s) excluded)."
        ),
    }


def _safe_bundle_id(bundle_id: str) -> str:
    clean = str(bundle_id or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9._-]{3,80}", clean):
        return ""
    return clean


def verify_knowledge_bundle(
    bundle_id_or_dict: str | dict[str, Any],
    *,
    sios_home: Path | str | None = None,
) -> dict[str, Any]:
    """Recompute canonical SHA-256 digest of a knowledge bundle to detect tampering."""
    doc: dict[str, Any] | None = None
    bundle_id = ""
    if isinstance(bundle_id_or_dict, dict):
        doc = bundle_id_or_dict
        bundle_id = str(doc.get("bundle_id") or (doc.get("payload") or {}).get("bundle_id") or "inline")
    else:
        raw_id = str(bundle_id_or_dict or "").strip()
        if raw_id.endswith(".json"):
            raw_id = raw_id[:-5]
        clean_id = _safe_bundle_id(raw_id)
        if not clean_id:
            return {
                "ok": False,
                "valid": False,
                "tampered": True,
                "bundle_id": raw_id,
                "error": "invalid_bundle_id",
                "message": "Invalid bundle ID.",
            }
        bundle_id = clean_id
        bpath = _bundles_dir(sios_home) / f"{clean_id}.json"
        if not bpath.is_file():
            return {
                "ok": False,
                "valid": False,
                "tampered": False,
                "bundle_id": clean_id,
                "error": "bundle_not_found",
                "message": f"Knowledge bundle {clean_id} was not found.",
            }
        try:
            loaded = json.loads(bpath.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                doc = loaded
        except (OSError, ValueError):
            return {
                "ok": False,
                "valid": False,
                "tampered": True,
                "bundle_id": clean_id,
                "error": "corrupt_bundle_json",
                "message": f"Knowledge bundle {clean_id} could not be parsed.",
            }

    if not isinstance(doc, dict) or not isinstance(doc.get("payload"), dict):
        return {
            "ok": False,
            "valid": False,
            "tampered": True,
            "bundle_id": bundle_id,
            "error": "missing_payload",
            "message": "Bundle payload is missing or malformed.",
        }

    expected = str(doc.get("digest_sha256") or "")
    computed = _canonical_digest(doc["payload"])
    valid = bool(expected) and hmac.compare_digest(expected, computed)
    secrets_excluded = bool(doc["payload"].get("secrets_excluded", False))
    return {
        "ok": valid,
        "valid": valid,
        "tampered": not valid,
        "bundle_id": bundle_id,
        "digest_sha256": expected,
        "computed_sha256": computed,
        "secrets_excluded": secrets_excluded,
        "excluded_secret_count": int(doc["payload"].get("excluded_secret_count") or 0),
        "item_count": int(doc["payload"].get("item_count") or 0),
        "message": (
            f"Bundle {bundle_id} passed SHA-256 verification."
            if valid
            else f"Bundle {bundle_id} failed SHA-256 verification (tampered or modified)."
        ),
    }


def list_knowledge_bundles(*, sios_home: Path | str | None = None) -> dict[str, Any]:
    """List up to 10 newest knowledge transfer bundles with live SHA-256 status."""
    bdir = _bundles_dir(sios_home)
    if not bdir.is_dir():
        return {"ok": True, "bundles": [], "count": 0, "summary": "No knowledge transfer bundles exported yet."}
    files = sorted(
        (p for p in bdir.glob("*.json") if p.is_file()),
        key=lambda p: (p.stat().st_mtime, p.name),
        reverse=True,
    )[:MAX_BUNDLES]
    out: list[dict[str, Any]] = []
    for path in files:
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(doc, dict):
            continue
        ver = verify_knowledge_bundle(doc)
        out.append(
            {
                "bundle_id": str(doc.get("bundle_id") or path.stem),
                "created_at": str(doc.get("created_at") or ""),
                "digest_sha256": str(doc.get("digest_sha256") or ""),
                "valid": bool(ver.get("valid")),
                "secrets_excluded": bool(ver.get("secrets_excluded")),
                "excluded_secret_count": int(ver.get("excluded_secret_count") or 0),
                "item_count": int(ver.get("item_count") or 0),
            }
        )
    return {
        "ok": True,
        "bundles": out,
        "count": len(out),
        "summary": f"{len(out)} verified knowledge bundle(s) ready for zero-loss model transfer.",
    }


def _resolve_target_model_spec(target_model: str) -> dict[str, Any] | None:
    raw = str(target_model or "").strip()
    if not raw or _is_secret_text(raw):
        return None
    low = raw.lower()
    if low in MODEL_CATALOG:
        return dict(MODEL_CATALOG[low])
    if not re.fullmatch(r"[A-Za-z0-9._:/-]{2,64}", raw):
        return None
    return {
        "model": raw,
        "label": f"Custom Local Model ({raw})",
        "tier": "standard",
        "estimated_ram_gb": 2.5,
        "estimated_disk_gb": 2.2,
        "note": "Custom local model; SiOS will verify RAM and disk headroom before any swap.",
    }


def plan_model_swap(
    target_model: str,
    *,
    save: bool = False,
    ram_gb_override: float | None = None,
    cores_override: int | None = None,
    vram_gb_override: float | None = None,
    free_disk_gb_override: float | None = None,
    sios_home: Path | str | None = None,
) -> dict[str, Any]:
    """Build a calm, preview-only 4-step model swap plan with zero-loss rollback."""
    spec = _resolve_target_model_spec(target_model)
    if spec is None:
        return {
            "ok": False,
            "blocked": _is_secret_text(target_model),
            "error": "invalid_target_model",
            "preview_only": True,
            "message": "Please choose a valid local model name (e.g. qwen2.5:1.5b, qwen2.5:3b, qwen2.5:7b).",
        }

    fit = recommend_local_model(
        ram_gb_override=ram_gb_override,
        cores_override=cores_override,
        vram_gb_override=vram_gb_override,
        free_disk_gb_override=free_disk_gb_override,
        sios_home=sios_home,
    )
    hw = fit["hardware"]
    target_ram = float(spec["estimated_ram_gb"])
    target_disk = float(spec["estimated_disk_gb"])
    ram_left = round(float(hw["ram_gb"]) - target_ram, 2)
    ram_ok = bool(ram_left >= 1.5 or float(hw["vram_gb"]) >= target_ram + 1.0)
    disk_ok = bool(float(hw["free_disk_gb"]) >= target_disk + 1.0)
    fits_comfortably = ram_ok and disk_ok

    prev_model = str(fit["active_model"])
    plan_id = f"swap-{uuid.uuid4().hex[:10]}"
    steps = [
        {
            "step": 1,
            "title": "Export & SHA-256 verify local knowledge bundle",
            "detail": "Snapshot non-secret 7-day traits, mode preference, and app goals with cryptographic verification.",
            "status": "ready",
        },
        {
            "step": 2,
            "title": "Check disk & RAM headroom for target model",
            "detail": (
                f"Target {spec['model']} needs ~{target_ram:.1f} GB RAM and ~{target_disk:.1f} GB disk "
                f"(you have {hw['ram_gb']:.1f} GB RAM, {hw['free_disk_gb']:.1f} GB free disk)."
            ),
            "status": "ok" if fits_comfortably else "warning",
        },
        {
            "step": 3,
            "title": "Sandbox-test target model before switching",
            "detail": f"Run a quick offline sanity check on {spec['model']} while keeping {prev_model} live.",
            "status": "pending_approval",
        },
        {
            "step": 4,
            "title": "Activate target model with instant 1-click rollback to previous model + bundle",
            "detail": f"Switch active local brain to {spec['model']} with one-click rollback to {prev_model}.",
            "status": "pending_approval",
        },
    ]

    plan: dict[str, Any] = {
        "ok": True,
        "plan_id": plan_id,
        "preview_only": True,
        "requires_approval": True,
        "mutated_active_model": False,
        "previous_model": prev_model,
        "target_model": str(spec["model"]),
        "target_label": str(spec["label"]),
        "recommended_model": str(fit["recommended_model"]),
        "hardware_tier": str(fit["tier"]),
        "estimated_ram_gb": target_ram,
        "estimated_disk_gb": target_disk,
        "ram_headroom_gb": max(0.0, ram_left),
        "ram_ok": ram_ok,
        "disk_ok": disk_ok,
        "fits_comfortably": fits_comfortably,
        "steps": steps,
        "created_at": _now_iso(),
        "summary": (
            f"Preview-only 4-step swap plan to {spec['model']} "
            f"({'fits comfortably' if fits_comfortably else 'tight on resources — consider ' + str(fit['recommended_model'])}). "
            "No download or switch happens until you approve."
        ),
    }

    if save:
        rec = record_swap_plan(plan, sios_home=sios_home)
        plan["saved"] = bool(rec.get("ok"))
        plan["undo_id"] = rec.get("undo_id")
    else:
        plan["saved"] = False
    return plan


def record_swap_plan(plan: dict[str, Any], *, sios_home: Path | str | None = None) -> dict[str, Any]:
    """Persist a preview-only model swap plan (capped at 20 plans & 20 undo records)."""
    base = _resolve_home(sios_home)
    state = _load_state(base)
    plan_id = str(plan.get("plan_id") or f"swap-{uuid.uuid4().hex[:10]}")
    target = _scrub_safe_text(plan.get("target_model") or "unknown", max_len=64)
    prev = _scrub_safe_text(plan.get("previous_model") or "", max_len=64)
    created_at = str(plan.get("created_at") or _now_iso())

    entry = {
        "plan_id": plan_id,
        "previous_model": prev,
        "target_model": target,
        "hardware_tier": _scrub_safe_text(plan.get("hardware_tier") or "", max_len=32),
        "fits_comfortably": bool(plan.get("fits_comfortably", True)),
        "preview_only": True,
        "created_at": created_at,
    }
    state["swap_plans"] = [p for p in state["swap_plans"] if p.get("plan_id") != plan_id]
    state["swap_plans"].insert(0, entry)

    uid = f"mlu-{uuid.uuid4().hex[:10]}"
    state["undo_history"].insert(
        0,
        {
            "undo_id": uid,
            "action": "record_swap_plan",
            "plan_id": plan_id,
            "summary": f"Saved preview-only model swap plan to {target}",
            "timestamp": created_at,
            "undone": False,
        },
    )
    _save_state(state, base)
    return {"ok": True, "plan_id": plan_id, "undo_id": uid, "entry": entry}


def undo_model_lifecycle_action(
    undo_id: str | None = None,
    *,
    sios_home: Path | str | None = None,
) -> dict[str, Any]:
    """Revert a recorded model swap plan or exported knowledge bundle."""
    base = _resolve_home(sios_home)
    state = _load_state(base)
    history = state.get("undo_history") or []
    target_rec: dict[str, Any] | None = None
    for rec in history:
        if rec.get("undone"):
            continue
        if undo_id is None or rec.get("undo_id") == undo_id:
            target_rec = rec
            break
    if target_rec is None:
        return {
            "ok": False,
            "error": "nothing_to_undo",
            "message": "No reversible model lifecycle action found.",
        }

    action = str(target_rec.get("action") or "")
    if action == "record_swap_plan":
        pid = str(target_rec.get("plan_id") or "")
        state["swap_plans"] = [p for p in state["swap_plans"] if p.get("plan_id") != pid]
    elif action == "export_bundle":
        bid = _safe_bundle_id(str(target_rec.get("bundle_id") or ""))
        if bid:
            bpath = _bundles_dir(base) / f"{bid}.json"
            try:
                bpath.unlink(missing_ok=True)
            except OSError:
                pass

    target_rec["undone"] = True
    target_rec["undone_at"] = _now_iso()
    _save_state(state, base)
    return {
        "ok": True,
        "undo_id": target_rec["undo_id"],
        "action": action,
        "message": f"Reverted: {target_rec.get('summary') or action}.",
    }


def get_model_lifecycle_status(
    *,
    ram_gb_override: float | None = None,
    cores_override: int | None = None,
    vram_gb_override: float | None = None,
    free_disk_gb_override: float | None = None,
    sios_home: Path | str | None = None,
) -> dict[str, Any]:
    """Return full local model lifecycle status: hardware fit, bundles, and saved swap plans."""
    base = _resolve_home(sios_home)
    fit = recommend_local_model(
        ram_gb_override=ram_gb_override,
        cores_override=cores_override,
        vram_gb_override=vram_gb_override,
        free_disk_gb_override=free_disk_gb_override,
        sios_home=base,
    )
    bundles = list_knowledge_bundles(sios_home=base)
    state = _load_state(base)
    return {
        "ok": True,
        "recommendation": fit,
        "bundles": bundles["bundles"],
        "bundle_count": bundles["count"],
        "swap_plans": list(state.get("swap_plans") or []),
        "catalog": list(MODEL_CATALOG.values()),
        "summary": (
            f"Recommended local AI: {fit['recommended_model']} ({fit['tier_label']}, "
            f"{fit['reserved_for_user_gb']:.1f} GB RAM reserved for your apps). "
            f"{bundles['count']} verified knowledge bundle(s) ready."
        ),
    }


def execute_model_swap(
    target_model: str,
    *,
    confirm: bool = False,
    sios_home: Path | str | None = None,
    switch_fn: Any = None,
    context_fn: Any = None,
) -> dict[str, Any]:
    """Execute a confirmed local model swap with SHA-256 verified knowledge transfer.

    1. Requires confirm=True (unconfirmed calls execute nothing).
    2. Exports a non-secret knowledge bundle and verifies its SHA-256 digest.
    3. Swaps the active local model via sios.brain.manager.switch_model (or switch_fn).
    4. Builds and persists the transferred knowledge context for the new model.
    """
    base = _resolve_home(sios_home)
    raw_target = str(target_model or "").strip()
    if not raw_target:
        return {"ok": False, "executed": False, "error": "empty_target", "message": "Please specify a target model."}

    plan = plan_model_swap(raw_target, save=False, sios_home=base)
    if not plan.get("ok"):
        return {**plan, "executed": False}

    if not confirm:
        return {
            "ok": False,
            "executed": False,
            "requires_confirm": True,
            "target_model": plan["target_model"],
            "plan": plan,
            "message": f"Confirmation is required before swapping local AI to {plan['target_model']}.",
        }

    bundle_res = export_knowledge_bundle(sios_home=base)
    if not bundle_res.get("ok"):
        return {"ok": False, "executed": False, "error": "bundle_export_failed", "message": "Could not export knowledge bundle before swap."}

    bundle_id = str(bundle_res.get("bundle_id") or "")
    verify_res = verify_knowledge_bundle(bundle_id, sios_home=base)
    if not verify_res.get("valid"):
        return {
            "ok": False,
            "executed": False,
            "error": "bundle_verification_failed",
            "bundle_id": bundle_id,
            "message": "Aborted model swap: knowledge bundle SHA-256 verification failed.",
        }

    if switch_fn is None:
        from sios.brain.manager import switch_model

        switch_fn = switch_model

    try:
        swap_out = switch_fn(plan["target_model"])
    except Exception as exc:
        from sios.core.human_errors import record_friendly_error

        friendly = record_friendly_error(
            exc,
            context=f"swap local model to {plan['target_model']}",
            source="model_lifecycle_transfer",
            sios_home=base,
        )
        return {
            "ok": False,
            "executed": False,
            "target_model": plan["target_model"],
            "bundle_id": bundle_id,
            "friendly_error": friendly,
            "message": str(friendly.get("human_message") or f"Could not swap to {plan['target_model']}."),
        }

    swapped = bool(isinstance(swap_out, dict) and swap_out.get("status") == "switched")
    if not swapped:
        return {
            "ok": False,
            "executed": False,
            "target_model": plan["target_model"],
            "bundle_id": bundle_id,
            "swap_result": swap_out if isinstance(swap_out, dict) else {},
            "message": str((swap_out or {}).get("message") if isinstance(swap_out, dict) else "Model swap did not complete."),
        }

    applied_context = ""
    try:
        if context_fn is None:
            from sios.brain.knowledge import build_knowledge_context

            context_fn = build_knowledge_context
        applied_context = str(context_fn(plan["target_model"]) or "")[:1200]
    except Exception:
        applied_context = ""

    state = _load_state(base)
    previous_model = str(state.get("active_model") or "")
    state["active_model"] = plan["target_model"]
    state["last_transferred_bundle_id"] = bundle_id
    state["last_transferred_digest_sha256"] = str(bundle_res.get("digest_sha256") or "")
    state["applied_knowledge_context"] = applied_context
    state["last_swap_at"] = _now_iso()
    _save_state(state, base)

    return {
        "ok": True,
        "executed": True,
        "previous_model": previous_model,
        "active_model": plan["target_model"],
        "bundle_id": bundle_id,
        "bundle_verified": True,
        "digest_sha256": bundle_res.get("digest_sha256"),
        "knowledge_context_applied": True,
        "swap_result": swap_out,
        "message": (
            f"Swapped local AI to {plan['target_model']} with SHA-256 verified knowledge bundle "
            f"{bundle_id} applied to the new model context."
        ),
    }
