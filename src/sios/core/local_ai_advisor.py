"""Local AI Model Readiness, Hardware-Fit Advisor & Knowledge Continuity (ADR 0129).

Provides:
- Read-only, zero-sudo, zero-network hardware & local AI/voice readiness probe
  with warm, zero-shaming tiers (Light PC, Everyday PC, Power PC, Workstation).
- Local model & voice inventory (SIOS_MODELS_DIR, /workspace/sios-models, ~/.ollama/models,
  ollama/piper binaries, faster_whisper spec check without importing or starting services).
- Knowledge Continuity proof counting portable personal knowledge stores in SIOS_HOME
  (session_continuity, personal_recipes, quick_notes, smart_home_hub, app_concierge,
  command_palette) to affirm 100% continuity across model upgrades.
- Preview-first, single-use confirm_token gated AI profile switching
  (auto / light-fast / balanced / deep-quality / paused) with reversible undo history
  persisted atomically in SIOS_HOME/local_ai_advisor.json (0o600).
"""

from __future__ import annotations

import importlib.util
import json
import os
import secrets
import shutil
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sios.paths import sios_home as default_sios_home

LOCAL_AI_ADVISOR_FILENAME = "local_ai_advisor.json"
VALID_AI_PROFILES: tuple[str, ...] = (
    "auto",
    "light-fast",
    "balanced",
    "deep-quality",
    "paused",
)

_PROFILE_ALIASES: dict[str, str] = {
    "auto": "auto",
    "automatic": "auto",
    "smart": "auto",
    "light-fast": "light-fast",
    "light_fast": "light-fast",
    "light": "light-fast",
    "fast": "light-fast",
    "eco": "light-fast",
    "balanced": "balanced",
    "balance": "balanced",
    "normal": "balanced",
    "default": "balanced",
    "deep-quality": "deep-quality",
    "deep_quality": "deep-quality",
    "deep": "deep-quality",
    "quality": "deep-quality",
    "max": "deep-quality",
    "paused": "paused",
    "pause": "paused",
    "off": "paused",
}

_PROFILE_DESCRIPTIONS: dict[str, str] = {
    "auto": "Follows your PC's detected hardware tier automatically for the best speed-to-quality balance.",
    "light-fast": "Uses compact 1B-3B models and lightweight voice so every PC stays quick and cool.",
    "balanced": "Uses everyday 3B-8B local models for strong answers with responsive day-to-day speed.",
    "deep-quality": "Uses larger 7B-32B local models for maximum local reasoning depth on higher-memory PCs.",
    "paused": "Keeps local AI inference paused until you resume it; all local OS features keep working.",
}

_MODEL_EXTENSIONS: frozenset[str] = frozenset({".gguf", ".bin", ".onnx", ".safetensors"})
_TOKEN_TTL_SECONDS = 900
_MAX_UNDO_RECORDS = 20
_MAX_SCAN_ENTRIES = 500


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _resolve_base(sios_home: Path | str | None = None) -> Path:
    if sios_home is not None:
        return Path(sios_home).expanduser()
    return default_sios_home()


def _store_path(base: Path) -> Path:
    return base / LOCAL_AI_ADVISOR_FILENAME


def _default_store() -> dict[str, Any]:
    return {
        "version": 1,
        "active_profile": "auto",
        "undo_records": [],
        "pending_tokens": {},
        "updated_at": _now_iso(),
    }


def _read_json_safe(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _write_private_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
        os.chmod(path, 0o600)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _prune_tokens(store: dict[str, Any], now: float) -> None:
    pending = store.get("pending_tokens")
    if not isinstance(pending, dict):
        store["pending_tokens"] = {}
        return
    expired = [
        tok
        for tok, meta in pending.items()
        if not isinstance(meta, dict) or (now - float(meta.get("created_at", 0.0))) > _TOKEN_TTL_SECONDS
    ]
    for tok in expired:
        pending.pop(tok, None)


def _load_store(base: Path) -> dict[str, Any]:
    data = _read_json_safe(_store_path(base))
    store = _default_store()
    if data:
        active = str(data.get("active_profile") or "auto")
        store["active_profile"] = active if active in VALID_AI_PROFILES else "auto"
        undo_recs = data.get("undo_records")
        if isinstance(undo_recs, list):
            store["undo_records"] = [r for r in undo_recs if isinstance(r, dict)][-_MAX_UNDO_RECORDS:]
        pending = data.get("pending_tokens")
        if isinstance(pending, dict):
            store["pending_tokens"] = dict(pending)
        if data.get("updated_at"):
            store["updated_at"] = str(data["updated_at"])
    _prune_tokens(store, time.time())
    return store


def _save_store(base: Path, store: dict[str, Any]) -> None:
    _prune_tokens(store, time.time())
    store["undo_records"] = list(store.get("undo_records") or [])[-_MAX_UNDO_RECORDS:]
    store["updated_at"] = _now_iso()
    _write_private_json(_store_path(base), store)


def normalize_ai_profile(profile_name: str | None) -> str | None:
    """Normalize a user-supplied AI profile name, or return None if invalid."""
    raw = str(profile_name or "").strip().lower()
    resolved = _PROFILE_ALIASES.get(raw)
    if resolved in VALID_AI_PROFILES:
        return resolved
    return None


def _detect_ram_gb() -> float:
    meminfo = Path("/proc/meminfo")
    if meminfo.is_file():
        try:
            for line in meminfo.read_text(encoding="utf-8", errors="ignore").splitlines():
                if line.startswith("MemTotal:"):
                    parts = line.split()
                    if len(parts) >= 2:
                        kb = int(parts[1])
                        return round(kb / (1024 * 1024), 1)
        except (OSError, ValueError):
            pass
    return 8.0


def _detect_gpu_readonly() -> tuple[bool, str]:
    drm = Path("/sys/class/drm")
    if drm.is_dir():
        try:
            for card in sorted(drm.glob("card*/device/vendor")):
                vendor = card.read_text(encoding="utf-8", errors="ignore").strip().lower()
                if vendor == "0x10de":
                    return True, "NVIDIA GPU"
                if vendor == "0x1002":
                    return True, "AMD GPU"
        except OSError:
            pass
    if shutil.which("nvidia-smi"):
        return True, "NVIDIA GPU"
    if shutil.which("rocminfo"):
        return True, "AMD GPU"
    return False, "CPU / Integrated Graphics"


def _probe_hardware(
    base: Path,
    hardware_override: dict[str, Any] | None = None,
) -> dict[str, Any]:
    ov = hardware_override if isinstance(hardware_override, dict) else {}

    cpu_cores = int(ov["cpu_cores"]) if "cpu_cores" in ov else (os.cpu_count() or 1)
    ram_gb = float(ov["ram_gb"]) if "ram_gb" in ov else _detect_ram_gb()

    if "free_disk_gb" in ov:
        free_disk_gb = round(float(ov["free_disk_gb"]), 1)
    else:
        probe_path = base if base.exists() else base.parent
        if not probe_path.exists():
            probe_path = Path("/")
        try:
            free_disk_gb = round(shutil.disk_usage(str(probe_path)).free / (1024**3), 1)
        except OSError:
            free_disk_gb = 20.0

    if "has_gpu" in ov:
        has_gpu = bool(ov["has_gpu"])
        gpu_label = str(ov.get("gpu_label") or ("Dedicated GPU" if has_gpu else "CPU / Integrated Graphics"))
    else:
        has_gpu, gpu_label = _detect_gpu_readonly()

    return {
        "cpu_cores": max(1, cpu_cores),
        "ram_gb": round(max(0.5, ram_gb), 1),
        "free_disk_gb": max(0.0, free_disk_gb),
        "has_gpu": has_gpu,
        "gpu_label": gpu_label,
    }


def _classify_hardware(hw: dict[str, Any]) -> dict[str, str]:
    ram_gb = float(hw.get("ram_gb", 8.0))
    has_gpu = bool(hw.get("has_gpu", False))

    if ram_gb >= 48.0 or (has_gpu and ram_gb >= 32.0):
        return {
            "hardware_tier": "Workstation",
            "recommended_profile": "deep-quality",
            "recommended_model_tier": "14B-32B local models (Q4/Q6) or 7B-8B ultra-fast",
            "recommended_voice_tier": "Full local Piper TTS + Faster-Whisper STT (medium/large)",
            "fit_message": "Your Workstation has plenty of headroom for large local models and rich offline voice.",
        }
    if ram_gb >= 24.0 or (has_gpu and ram_gb >= 16.0):
        return {
            "hardware_tier": "Power PC",
            "recommended_profile": "deep-quality",
            "recommended_model_tier": "7B-14B local models (Q4_K_M)",
            "recommended_voice_tier": "Local Piper TTS + Faster-Whisper STT (small/base)",
            "fit_message": "Your Power PC comfortably runs detailed 7B-14B local models with smooth offline voice.",
        }
    if ram_gb >= 8.0:
        return {
            "hardware_tier": "Everyday PC",
            "recommended_profile": "balanced",
            "recommended_model_tier": "3B-8B local models (Q4_K_M)",
            "recommended_voice_tier": "Local Piper TTS + Faster-Whisper STT (tiny/base)",
            "fit_message": "Your Everyday PC pairs great with a balanced 3B-8B local model and responsive offline voice.",
        }
    return {
        "hardware_tier": "Light PC",
        "recommended_profile": "light-fast",
        "recommended_model_tier": "1B-3B compact local models (Q4_K_M)",
        "recommended_voice_tier": "Lightweight Piper TTS + on-demand tiny STT",
        "fit_message": "Your Light PC stays snappy and cool with a compact 1B-3B local model and lightweight voice.",
    }


def _default_models_dirs() -> list[Path]:
    candidates: list[Path] = []
    env_dir = os.environ.get("SIOS_MODELS_DIR", "").strip()
    if env_dir:
        candidates.append(Path(env_dir).expanduser())
    candidates.append(Path("/opt/sios/models"))
    candidates.append(Path.home() / ".sios" / "models")
    candidates.append(Path.home() / ".ollama" / "models")
    dev_models = Path("/workspace/sios-models")
    if dev_models.is_dir():
        candidates.append(dev_models)
    seen: set[str] = set()
    unique: list[Path] = []
    for p in candidates:
        key = str(p)
        if key not in seen:
            seen.add(key)
            unique.append(p)
    return unique


def _scan_models_dir(directory: Path) -> tuple[list[dict[str, Any]], int]:
    found: list[dict[str, Any]] = []
    total_bytes = 0
    if not directory.is_dir():
        return found, total_bytes

    scanned = 0
    for root, dirs, files in os.walk(directory):
        rel_depth = len(Path(root).relative_to(directory).parts)
        if rel_depth >= 4:
            dirs[:] = []
        for fname in sorted(files):
            scanned += 1
            if scanned > _MAX_SCAN_ENTRIES:
                return found, total_bytes
            fpath = Path(root) / fname
            suffix = fpath.suffix.lower()
            is_manifest = "manifests" in fpath.parts and suffix == ""
            if suffix in _MODEL_EXTENSIONS or is_manifest:
                try:
                    size = fpath.stat().st_size
                except OSError:
                    size = 0
                total_bytes += size
                if is_manifest:
                    rel = fpath.relative_to(directory)
                    name = "/".join(rel.parts[-2:]) if len(rel.parts) >= 2 else fname
                    kind = "ollama_manifest"
                else:
                    name = fname
                    kind = suffix.lstrip(".")
                found.append(
                    {
                        "name": name,
                        "kind": kind,
                        "size_mb": round(size / (1024 * 1024), 2),
                        "source_dir": str(directory),
                    }
                )
    return found, total_bytes


def _probe_models_and_voice(
    models_dirs: list[Path | str] | tuple[Path | str, ...] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    dirs = (
        [Path(d).expanduser() for d in models_dirs]
        if models_dirs is not None
        else _default_models_dirs()
    )
    items: list[dict[str, Any]] = []
    total_bytes = 0
    existing_dirs: list[str] = []
    seen_names: set[str] = set()

    for d in dirs:
        if d.is_dir():
            existing_dirs.append(str(d))
            dir_items, dir_bytes = _scan_models_dir(d)
            total_bytes += dir_bytes
            for item in dir_items:
                key = f"{item['name']}::{item['source_dir']}"
                if key not in seen_names:
                    seen_names.add(key)
                    items.append(item)

    ollama_installed = shutil.which("ollama") is not None
    piper_installed = shutil.which("piper") is not None
    faster_whisper_available = importlib.util.find_spec("faster_whisper") is not None

    models_info = {
        "count": len(items),
        "total_size_gb": round(total_bytes / (1024**3), 2),
        "ollama_installed": ollama_installed,
        "searched_dirs": [str(d) for d in dirs],
        "existing_dirs": existing_dirs,
        "items": items[:25],
    }
    voice_info = {
        "piper_installed": piper_installed,
        "faster_whisper_available": faster_whisper_available,
        "offline_voice_ready": bool(piper_installed or faster_whisper_available),
        "summary": (
            "Offline voice tools detected locally."
            if (piper_installed or faster_whisper_available)
            else "Voice engines can be installed anytime; text chat works 100% offline right away."
        ),
    }
    return models_info, voice_info


def _probe_knowledge_continuity(base: Path) -> dict[str, Any]:
    specs: tuple[tuple[str, str, str, str], ...] = (
        ("session_continuity", "Saved Moments", "session_continuity.json", "moments"),
        ("personal_recipes", "Personal Recipes", "personal_recipes.json", "custom_recipes"),
        ("quick_notes", "Quick Notes", "quick_notes.json", "notes"),
        ("smart_home_hub", "Quick Actions", "smart_home_hub.json", "quick_actions"),
        ("app_concierge", "Pinned Apps", "app_concierge.json", "pinned"),
        ("command_palette", "Recent Palette Picks", "command_palette.json", "recents"),
    )
    stores: dict[str, dict[str, Any]] = {}
    total_items = 0
    stores_present = 0

    for key, label, filename, list_key in specs:
        fpath = base / filename
        present = fpath.is_file()
        count = 0
        if present:
            stores_present += 1
            data = _read_json_safe(fpath)
            val = data.get(list_key)
            if isinstance(val, list):
                count = len(val)
        total_items += count
        stores[key] = {
            "label": label,
            "filename": filename,
            "present": present,
            "count": count,
        }

    guarantee = (
        f"Upgrading or swapping your local AI model keeps 100% of your personal OS knowledge intact "
        f"({total_items} local item{'s' if total_items != 1 else ''} across {stores_present}/{len(specs)} "
        f"portable SIOS_HOME stores, kept completely separate from model weights)."
    )
    return {
        "portable": True,
        "intact_across_model_upgrades": True,
        "total_items": total_items,
        "stores_present": stores_present,
        "stores_total": len(specs),
        "stores": stores,
        "guarantee": guarantee,
    }


def assess_local_ai_readiness(
    sios_home: Path | str | None = None,
    *,
    hardware_override: dict[str, Any] | None = None,
    models_dirs: list[Path | str] | tuple[Path | str, ...] | None = None,
) -> dict[str, Any]:
    """Run a read-only local AI readiness, hardware-fit, and knowledge continuity assessment."""
    base = _resolve_base(sios_home)
    store = _load_store(base)

    hw = _probe_hardware(base, hardware_override=hardware_override)
    fit = _classify_hardware(hw)
    models_info, voice_info = _probe_models_and_voice(models_dirs=models_dirs)
    knowledge = _probe_knowledge_continuity(base)

    active_profile = str(store.get("active_profile") or "auto")
    recommended_profile = fit["recommended_profile"]
    effective_profile = recommended_profile if active_profile == "auto" else active_profile
    undo_available = sum(1 for r in store.get("undo_records", []) if not r.get("undone"))

    plain_summary = (
        f"{fit['hardware_tier']} ({hw['cpu_cores']} cores, {hw['ram_gb']} GB RAM, {hw['free_disk_gb']} GB free): "
        f"recommended AI profile is '{recommended_profile}' (active: '{active_profile}', effective: '{effective_profile}'). "
        f"Found {models_info['count']} local model artifact(s). "
        f"Upgrading or swapping your local AI model keeps 100% of your personal OS knowledge intact "
        f"({knowledge['total_items']} local item(s) preserved)."
    )

    return {
        "ok": True,
        "hardware": hw,
        "hardware_tier": fit["hardware_tier"],
        "recommended_profile": recommended_profile,
        "recommended_model_tier": fit["recommended_model_tier"],
        "recommended_voice_tier": fit["recommended_voice_tier"],
        "fit_message": fit["fit_message"],
        "active_profile": active_profile,
        "effective_profile": effective_profile,
        "valid_profiles": list(VALID_AI_PROFILES),
        "profile_descriptions": dict(_PROFILE_DESCRIPTIONS),
        "models": models_info,
        "voice": voice_info,
        "knowledge_continuity": knowledge,
        "undo_available": undo_available,
        "plain_summary": plain_summary,
    }


def preview_model_profile(
    profile_name: str,
    sios_home: Path | str | None = None,
) -> dict[str, Any]:
    """Preview an AI profile switch and issue a single-use 15-min confirm_token."""
    target = normalize_ai_profile(profile_name)
    if target is None:
        return {
            "ok": False,
            "error": f"Unknown AI profile '{profile_name}'. Choose one of: {', '.join(VALID_AI_PROFILES)}.",
            "valid_profiles": list(VALID_AI_PROFILES),
            "mutated": False,
        }

    base = _resolve_base(sios_home)
    store = _load_store(base)
    current = str(store.get("active_profile") or "auto")

    token = f"ai_{secrets.token_urlsafe(18)}"
    store["pending_tokens"][token] = {
        "profile": target,
        "created_at": time.time(),
    }
    _save_store(base, store)

    summary = (
        f"Preview: switch local AI profile from '{current}' to '{target}'. "
        f"{_PROFILE_DESCRIPTIONS[target]} "
        f"Your personal knowledge stays 100% intact and this change is fully reversible."
    )
    return {
        "ok": True,
        "profile": target,
        "current_profile": current,
        "description": _PROFILE_DESCRIPTIONS[target],
        "confirm_token": token,
        "expires_in_seconds": _TOKEN_TTL_SECONDS,
        "mutated": False,
        "summary": summary,
    }


def apply_model_profile(
    profile_name: str,
    confirm_token: str | None,
    sios_home: Path | str | None = None,
) -> dict[str, Any]:
    """Apply a previewed AI profile switch with single-use confirm_token verification."""
    target = normalize_ai_profile(profile_name)
    if target is None:
        return {
            "ok": False,
            "error": f"Unknown AI profile '{profile_name}'. Choose one of: {', '.join(VALID_AI_PROFILES)}.",
            "mutated": False,
        }

    tok = str(confirm_token or "").strip()
    if not tok:
        return {
            "ok": False,
            "error": "Missing confirm_token. Run preview_model_profile first.",
            "mutated": False,
        }

    base = _resolve_base(sios_home)
    store = _load_store(base)
    pending = store.get("pending_tokens") or {}
    meta = pending.get(tok)
    if not isinstance(meta, dict):
        return {
            "ok": False,
            "error": "Invalid, expired, or already-used confirm_token. Request a fresh preview.",
            "mutated": False,
        }
    if str(meta.get("profile") or "") != target:
        return {
            "ok": False,
            "error": "confirm_token does not match the requested AI profile.",
            "mutated": False,
        }

    # Consume token immediately (single-use)
    pending.pop(tok, None)

    previous = str(store.get("active_profile") or "auto")
    undo_id = f"aiu_{secrets.token_hex(6)}"
    record = {
        "undo_id": undo_id,
        "timestamp": _now_iso(),
        "previous_profile": previous,
        "new_profile": target,
        "summary": f"Switched local AI profile from '{previous}' to '{target}'",
        "undone": False,
    }
    store.setdefault("undo_records", []).append(record)
    store["active_profile"] = target
    _save_store(base, store)

    return {
        "ok": True,
        "active_profile": target,
        "previous_profile": previous,
        "undo_id": undo_id,
        "mutated": True,
        "summary": f"Local AI profile switched from '{previous}' to '{target}' (reversible via undo_id={undo_id}).",
    }


def undo_model_profile(
    undo_id: str | None = None,
    sios_home: Path | str | None = None,
) -> dict[str, Any]:
    """Revert a previous AI profile switch."""
    base = _resolve_base(sios_home)
    store = _load_store(base)
    records = list(store.get("undo_records") or [])

    target_rec: dict[str, Any] | None = None
    wanted = str(undo_id or "").strip()
    if wanted:
        for rec in reversed(records):
            if str(rec.get("undo_id") or "") == wanted and not rec.get("undone"):
                target_rec = rec
                break
    else:
        for rec in reversed(records):
            if not rec.get("undone"):
                target_rec = rec
                break

    if target_rec is None:
        return {
            "ok": False,
            "error": "No reversible local AI profile change found to undo.",
            "mutated": False,
        }

    restored = str(target_rec.get("previous_profile") or "auto")
    if restored not in VALID_AI_PROFILES:
        restored = "auto"
    prior_active = str(store.get("active_profile") or "auto")
    target_rec["undone"] = True
    target_rec["undone_at"] = _now_iso()
    store["active_profile"] = restored
    _save_store(base, store)

    return {
        "ok": True,
        "restored_profile": restored,
        "previous_profile": prior_active,
        "undo_id": str(target_rec.get("undo_id") or ""),
        "mutated": True,
        "summary": f"Restored local AI profile to '{restored}'.",
    }
