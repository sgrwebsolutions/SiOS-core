"""Modular Hardware Profile, Model Scout & Voice Settings API for Breath Evolved (ADR 0083).

Provides:
- GET /api/hardware/profile: live CPU, RAM, GPU, disk, 5-level tier (tiny/weak/mid/strong/workstation),
  and recommended local model stack (zero fake numbers).
- GET /api/models/live: active local model, installed models, hardware recommendation,
  signed fallback catalog metadata, and honest knowledge-store transfer status.
- POST /api/models/switch: fail-closed PermissionBroker + WebConfirmationStore (single-use
  action+target-bound approval_token) gated local model switch; hard-blocks cloud/OpenAI
  models in Local mode; preserves all knowledge stores via brain.manager.switch_model.
- GET /api/voice/settings & POST /api/voice/settings: live voice persona (male/female),
  real engine/voice id (Supertonic M5 0.95x / F3x2+F5 0.88x / Piper fallback), validated
  speaking speed (0.7..1.4), and hands-free wake toggle persisted atomically via sios.core.atomic.
"""

from __future__ import annotations

from contextlib import contextmanager
from copy import deepcopy
import json
import math
import os
import subprocess
import tempfile
from pathlib import Path
import threading
from typing import Any, Iterator

from sios.brain.catalog import load_fallback_catalog, verify_fallback_catalog
from sios.brain.fit import estimate_hardware_fit
from sios.brain.knowledge import collect_knowledge_inventory
from sios.brain.manager import brain_status, switch_model
from sios.brain.tiers import recommend_model_stack
from sios.config import DEFAULTS as CONFIG_DEFAULTS
from sios.config import load_config
from sios.core.atomic import write_atomic_json
from sios.hardware import adapt, detect_hardware
from sios.security.web_confirm import make_scoped_approval_broker
from sios.voice.config import PRESETS, VoiceSettings
from sios.voice.tts import VoiceSynthesizer, available_tts_engines, select_tts_engine

from sios.ui.home_scope import HOME_LOCK as _HOME_LOCK  # shared across UI modules

HARDWARE_TIERS = ("tiny", "weak", "mid", "strong", "workstation")

_STACK_TO_HARDWARE_TIER: dict[str, str] = {
    "nano": "tiny",
    "lite": "weak",
    "standard": "mid",
    "performance": "strong",
    "workstation": "workstation",
}

_CLOUD_MODEL_PREFIXES = (
    "openai:",
    "openai/",
    "anthropic:",
    "anthropic/",
    "claude",
    "gpt-",
    "gpt4",
    "gpt5",
    "o1-",
    "o3-",
    "o4-",
    "chatgpt",
    "gemini",
    "google:",
    "cohere:",
    "grok",
    "xai:",
    "perplexity:",
    "bedrock:",
    "azure:",
    "vertex:",
    "cloud:",
    "remote:",
    "https://",
    "http://",
)

_CLOUD_MODEL_EXACT = frozenset({"openai", "anthropic", "claude", "gemini", "cloud", "remote", "gpt4", "gpt4o", "o1", "o3"})

SUPPORTED_VOICE_PERSONAS = ("male", "female")
MIN_VOICE_SPEED = 0.7
MAX_VOICE_SPEED = 1.4


@contextmanager
def _scoped_sios_home(base_dir: Path) -> Iterator[Path]:
    """Bind SIOS_HOME to base_dir for thread-safe isolated state access."""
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


def _adaptive_memory_continuity_status(base_dir: Path) -> dict[str, Any]:
    """Read-only summary of local adaptive memory & signed transfer readiness."""
    try:
        from sios.memory.adaptive import AdaptiveMemoryStore, HabitLearner, KnowledgeTransfer

        store = AdaptiveMemoryStore(base_dir=base_dir)
        st = store.stats()
        habits = HabitLearner(store).detect()
        kt = KnowledgeTransfer(base_dir=base_dir)
        return {
            "ready": True,
            "item_count": int(st.get("total_items", 0)),
            "event_count": int(st.get("total_events", 0)),
            "habit_count": len(habits),
            "key_status": kt.key_status(),
        }
    except (ImportError, OSError, ValueError):
        return {"ready": False, "item_count": 0, "event_count": 0, "habit_count": 0}


def _export_and_verify_continuity_bundle(
    base_dir: Path,
    *,
    source_model: str,
    target_model: str,
) -> dict[str, Any]:
    """Export & fail-closed verify an Ed25519-signed adaptive memory bundle across model switch."""
    try:
        from sios.memory.adaptive import AdaptiveMemoryStore, KnowledgeTransfer

        store = AdaptiveMemoryStore(base_dir=base_dir)
        kt = KnowledgeTransfer(base_dir=base_dir)
        bundle_path = Path(base_dir).resolve() / "memory_bundles" / "last_model_switch.sios-knowledge.json"
        exported = kt.export_bundle(store, bundle_path, source_model=source_model or target_model)
        verified = kt.verify_bundle(bundle_path, require_local_key=True)
        if verified.get("verified"):
            store.record_event(
                "model_transfer",
                target_model,
                metadata={"from": source_model, "sha256": exported["content_sha256"][:16]},
            )
        return {
            "verified": bool(verified.get("verified")),
            "content_sha256": str(exported.get("content_sha256") or ""),
            "item_count": int(exported.get("item_count", 0)),
            "habit_count": int(exported.get("habit_count", 0)),
            "bundle_path": str(bundle_path),
            "key_backend": str(exported.get("key_backend") or ""),
        }
    except (ImportError, OSError, ValueError) as exc:
        return {"verified": False, "reason": str(exc)}


def _map_hardware_tier(stack_tier: str) -> str:
    return _STACK_TO_HARDWARE_TIER.get(str(stack_tier or "").strip().lower(), "mid")


def is_cloud_model(model_id: str) -> tuple[bool, str]:
    """Return (is_cloud, reason) for a candidate model identifier."""
    low = (model_id or "").strip().lower()
    if not low:
        return False, ""
    if low in _CLOUD_MODEL_EXACT:
        return True, f"Model '{model_id}' targets a cloud provider."
    for prefix in _CLOUD_MODEL_PREFIXES:
        if low.startswith(prefix):
            return True, f"Model '{model_id}' matches cloud provider prefix '{prefix}'."
    if "openai" in low or "anthropic" in low:
        return True, f"Model '{model_id}' references a cloud AI provider."
    return False, ""


def _valid_model_id(model_id: str) -> bool:
    if not model_id or len(model_id) > 128:
        return False
    if ".." in model_id or any(ch.isspace() for ch in model_id):
        return False
    return all(ch.isalnum() or ch in "._:/-" for ch in model_id)


def _format_voice_id(settings: VoiceSettings, selected_engine: str) -> str:
    preset = settings.preset()
    if selected_engine == "supertonic":
        if preset.gender == "male":
            return f"Supertonic M5 ({preset.supertonic_speed:.2f}x base)"
        return f"Supertonic F3x2+F5 ({preset.supertonic_speed:.2f}x base)"
    if selected_engine == "piper":
        return f"Piper {preset.piper_voice}"
    if selected_engine == "espeak":
        return "espeak-ng (offline fallback)"
    return f"Supertonic {'M5' if preset.gender == 'male' else 'F3x2+F5'} / Piper {preset.piper_voice}"


def get_hardware_profile(base_dir: Path) -> tuple[int, dict[str, Any]]:
    """Return real live hardware metrics, 5-level tier, and recommended local model stack."""
    hw = detect_hardware(storage_path=str(base_dir) if base_dir.exists() else "/")
    stack = recommend_model_stack(hw)
    adaptive = adapt(hw)
    tier = _map_hardware_tier(stack.tier)
    vram_gb = round(max(((g.memory_mb or 0) / 1024.0 for g in hw.gpus), default=0.0), 2)
    return 200, {
        "ok": True,
        "tier": tier,
        "stack_tier": stack.tier,
        "hardware_class": stack.hardware_class,
        "hardware_bucket": stack.hardware_bucket,
        "cpu": {
            "model": hw.cpu_model,
            "cores": int(hw.cpu_cores),
            "threads": int(hw.cpu_threads),
            "arch": hw.arch,
        },
        "memory": {
            "total_mb": int(hw.ram_mb),
            "available_mb": int(hw.ram_available_mb),
            "total_gb": round(hw.ram_mb / 1024.0, 2),
            "available_gb": round(hw.ram_available_mb / 1024.0, 2),
        },
        "gpus": [
            {"name": g.name, "vendor": g.vendor, "memory_mb": g.memory_mb}
            for g in hw.gpus
        ],
        "gpu_count": len(hw.gpus),
        "has_gpu": bool(hw.gpus),
        "vram_gb": vram_gb,
        "disk": {
            "path": hw.storage_path,
            "total_gb": round(float(hw.storage_total_gb), 2),
            "free_gb": round(float(hw.storage_free_gb), 2),
        },
        "os": {
            "name": hw.os_name,
            "version": hw.os_version,
            "kernel": hw.kernel,
            "has_battery": bool(hw.has_battery),
        },
        "recommended_model_tier": {
            "tier": tier,
            "stack_tier": stack.tier,
            "llm_model": stack.llm_model,
            "llm_quant": stack.llm_quant,
            "stt_model": stack.stt_model,
            "stt_backend": stack.stt_backend,
            "tts_model": stack.tts_model,
            "tts_backend": stack.tts_backend,
            "gpu_offload": stack.gpu_offload,
            "disk_budget_gb": stack.disk_budget_gb,
            "reason": stack.reason,
        },
        "adaptive": adaptive.to_dict(),
    }


def get_models_live(base_dir: Path) -> tuple[int, dict[str, Any]]:
    """Return active local model, installed models, signed catalog metadata, and knowledge transfer status."""
    hw = detect_hardware(storage_path=str(base_dir) if base_dir.exists() else "/")
    stack = recommend_model_stack(hw)
    tier = _map_hardware_tier(stack.tier)

    with _scoped_sios_home(base_dir):
        st = brain_status(hw)
        inv = collect_knowledge_inventory()

    active_model = str(st.get("active_model") or "")
    installed_list = sorted(set(str(m) for m in (st.get("installed_models") or []) if m))
    mode = str(st.get("mode") or "local").strip().lower()
    if mode not in ("local", "connected"):
        mode = "local"

    catalog_ok, catalog_reason = verify_fallback_catalog()
    catalog_models: list[dict[str, Any]] = []
    if catalog_ok:
        for cand in load_fallback_catalog():
            fit = estimate_hardware_fit(cand, hw)
            catalog_models.append(
                {
                    "id": cand.id,
                    "name": cand.name,
                    "publisher": cand.publisher,
                    "params_b": cand.params_b,
                    "quant": cand.quant,
                    "license": cand.license,
                    "license_status": cand.license_status,
                    "installed": cand.id in installed_list,
                    "active": cand.id == active_model,
                    "fits": bool(fit.fits),
                    "fit_score": round(float(fit.fit_score), 1),
                    "ram_needed_gb": round(float(fit.ram_needed_gb), 2),
                    "gpu_offload": fit.gpu_offload,
                    "reason": fit.reason,
                }
            )

    # Include recommended stack model & installed models in selectable list
    seen_ids = {m["id"] for m in catalog_models}
    for extra_id in [stack.llm_model, *installed_list]:
        if extra_id and extra_id not in seen_ids:
            seen_ids.add(extra_id)
            catalog_models.append(
                {
                    "id": extra_id,
                    "name": extra_id,
                    "publisher": "local",
                    "params_b": 0.0,
                    "quant": stack.llm_quant,
                    "license": "local",
                    "license_status": "allowed",
                    "installed": extra_id in installed_list,
                    "active": extra_id == active_model,
                    "fits": True,
                    "fit_score": 80.0,
                    "ram_needed_gb": 0.0,
                    "gpu_offload": stack.gpu_offload,
                    "reason": "Installed or hardware-recommended local model",
                }
            )

    stores = {
        "facts": inv.facts_count,
        "preferences": inv.preferences_count,
        "history": inv.history_count,
        "learned_recipes": inv.learned_recipes_count,
        "improvement_journal": inv.improvement_journal_count,
        "skills": inv.skills_count,
        "week_one_learning": inv.week_one_learning_count,
        "rewind_snapshots": inv.rewind_snapshots_count,
    }
    return 200, {
        "ok": True,
        "mode": mode,
        "cloud_models_allowed": mode == "connected",
        "hardware_tier": tier,
        "active_model": active_model,
        "previous_model": st.get("previous_model"),
        "fallback_model": st.get("fallback_model"),
        "pinned_model": st.get("pinned_model"),
        "model_family": st.get("model_family"),
        "installed_models": installed_list,
        "recommended_model": stack.llm_model,
        "recommended_stack": stack.to_dict(),
        "catalog": {
            "verified": bool(catalog_ok),
            "reason": catalog_reason,
            "model_count": len(catalog_models),
            "models": catalog_models,
        },
        "knowledge_transfer": {
            "ready": True,
            "stores": stores,
            "total_items": sum(stores.values()),
            "index_entries_count": inv.index_entries_count,
            "embedding_model": inv.index_embedding_model,
            "store_digests": inv.store_digests,
            "adaptive_memory": _adaptive_memory_continuity_status(base_dir),
        },
    }


def switch_model_gated(
    base_dir: Path,
    *,
    model_id: str,
    confirmed: bool = False,
    permission_broker: Any = None,
    approval_token: str | None = None,
    confirmation_store: Any = None,
) -> tuple[int, dict[str, Any]]:
    """Fail-closed PermissionBroker + WebConfirmationStore gated local model switch."""
    clean_model = (model_id or "").strip()
    if not _valid_model_id(clean_model):
        return 400, {
            "ok": False,
            "error": "invalid_model_id",
            "reason": "Provide a valid local model identifier.",
        }

    with _scoped_sios_home(base_dir):
        cfg = load_config()
    mode = str(cfg.get("mode") or "local").strip().lower()
    if mode != "connected":
        cloud, cloud_reason = is_cloud_model(clean_model)
        if cloud:
            return 403, {
                "ok": False,
                "error": "cloud_model_blocked_in_local_mode",
                "reason": (
                    f"Local mode is active: cloud models are hard-blocked. {cloud_reason}"
                ),
                "mode": "local",
                "model": clean_model,
            }

    tok = (approval_token or "").strip()
    if not tok:
        return 403, {
            "ok": False,
            "error": "approval_token_required",
            "reason": (
                "Blind confirmed=true calls are rejected. Complete interactive two-step "
                "confirmation to obtain a single-use approval_token for model_switch."
            ),
            "requires_confirm": True,
        }

    if not confirmed:
        return 403, {
            "ok": False,
            "error": "permission_denied",
            "reason": "Explicit confirmation (confirmed=true) is required to switch models.",
            "requires_confirm": True,
        }

    if confirmation_store is None or not confirmation_store.consume_approval(
        tok, "model_switch", clean_model
    ):
        return 403, {
            "ok": False,
            "error": "invalid_approval_token",
            "reason": (
                "Approval token is invalid, expired, already used, or bound to a "
                "different action/target."
            ),
            "requires_confirm": True,
        }

    broker = make_scoped_approval_broker(base_dir, base_broker=permission_broker)
    decision = broker.authorize(
        "model_switch",
        "confirm",
        {"model": clean_model, "mode": mode},
        f"switch active local model to {clean_model}",
    )
    if not decision.allowed:
        return 403, {
            "ok": False,
            "error": "permission_denied",
            "reason": decision.reason,
            "requires_confirm": decision.requires_confirm,
        }

    with _scoped_sios_home(base_dir):
        result = switch_model(clean_model, force=True, run_canary=True)

    status = str(result.get("status") or "")
    ok = status in ("switched", "already_active")
    adaptive_transfer = (
        _export_and_verify_continuity_bundle(
            base_dir,
            source_model=str(result.get("previous_model") or ""),
            target_model=str(result.get("active_model") or clean_model),
        )
        if ok
        else None
    )
    http_code = 200 if ok else 409
    return http_code, {
        "ok": ok,
        "status": status,
        "active_model": result.get("active_model", clean_model),
        "previous_model": result.get("previous_model"),
        "model_family": result.get("model_family"),
        "knowledge_preserved": bool(result.get("knowledge_preserved", True)),
        "rewind_snapshot_id": result.get("rewind_snapshot_id", ""),
        "transfer_verification": result.get("transfer_verification"),
        "adaptive_memory_transfer": adaptive_transfer,
        "message": result.get("message", ""),
    }


def _global_htt_key_choices() -> list[dict[str, str]]:
    from sios.ui.global_hold_to_talk import global_htt_key_choices

    return global_htt_key_choices()


def _read_base_config(base_dir: Path) -> dict[str, Any]:
    path = Path(base_dir) / "config.json"
    data = deepcopy(CONFIG_DEFAULTS)
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            loaded = {}
        if isinstance(loaded, dict):
            data.update(loaded)
    return data


def _get_auto_app_install_permission(base_dir: Path) -> bool:
    from sios.security.priv_helper import is_app_install_permission_granted

    return is_app_install_permission_granted(base_dir)


def get_voice_settings_live(base_dir: Path) -> tuple[int, dict[str, Any]]:
    """Return live voice persona, engine/voice id, speaking speed, and hands-free wake toggle."""
    cfg = _read_base_config(base_dir)
    settings = VoiceSettings.from_dict(cfg.get("voice"))
    preset = settings.preset()
    avail = sorted(available_tts_engines())
    selected_engine = select_tts_engine(settings)
    from sios.voice.aec import load_voice_runtime_status

    rt_status = load_voice_runtime_status(base_dir)
    return 200, {
        "ok": True,
        "persona": settings.gender,
        "persona_label": preset.label,
        "engine": selected_engine,
        "configured_engine": settings.engine,
        "available_engines": avail,
        "voice_id": _format_voice_id(settings, selected_engine),
        "preset": {
            "gender": preset.gender,
            "label": preset.label,
            "supertonic_weights": dict(preset.supertonic_weights),
            "supertonic_speed": preset.supertonic_speed,
            "piper_voice": preset.piper_voice,
            "piper_length_scale": preset.piper_length_scale,
        },
        "presets": {
            key: {
                "gender": p.gender,
                "label": p.label,
                "supertonic_speed": p.supertonic_speed,
                "piper_voice": p.piper_voice,
            }
            for key, p in PRESETS.items()
        },
        "speed": round(float(settings.speed), 2),
        "effective_supertonic_speed": settings.effective_supertonic_speed(),
        "effective_piper_length_scale": settings.effective_piper_length_scale(),
        "hands_free": bool(settings.wake_word_enabled),
        "wake_word_phrase": settings.wake_word_phrase,
        "conversation_mode_enabled": bool(settings.conversation_mode_enabled),
        "conversation_silence_timeout_s": round(float(settings.conversation_silence_timeout_s), 2),
        "hold_to_talk_only": bool(settings.hold_to_talk_only),
        "mic_consent_granted": bool(settings.mic_consent_granted),
        "allow_auto_app_installs": _get_auto_app_install_permission(base_dir),
        "global_hold_to_talk_enabled": bool(settings.global_hold_to_talk_enabled),
        "global_hold_to_talk_key": settings.global_hold_to_talk_key,
        "global_hold_to_talk_keys": _global_htt_key_choices(),
        "echo_cancel_enabled": bool(settings.echo_cancel_enabled),
        "aec_fallback_mode": settings.aec_fallback_mode,
        "aec_status": {
            "enabled": bool(settings.echo_cancel_enabled),
            "active": bool(rt_status.get("aec_active", False)) and bool(settings.echo_cancel_enabled),
            "backend": str(rt_status.get("aec_backend", "software-half-duplex")) if settings.echo_cancel_enabled else "off",
            "label": (
                str(rt_status.get("aec_label", "Auto (checked when mic opens)"))
                if settings.echo_cancel_enabled
                else "Off"
            ),
        },
        "mic_status": {
            "chosen_mic": str(rt_status.get("chosen_mic", "")),
            "mic_name": str(rt_status.get("mic_name", "Auto-select on first use")),
            "level_status": str(rt_status.get("level_status", "unchecked")),
            "level_label": str(rt_status.get("level_label", "Not checked yet")),
            "last_rms": round(float(rt_status.get("last_rms", 0.0)), 5),
            "last_peak": round(float(rt_status.get("last_peak", 0.0)), 5),
            "noise_floor": round(float(rt_status.get("noise_floor", 0.0)), 5),
            "message": str(rt_status.get("message", "")),
        },
        "language": settings.language,
        "enabled": bool(settings.enabled),
    }


def update_voice_settings(
    base_dir: Path,
    payload: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    """Strictly validate voice settings bounds and persist atomically via sios.core.atomic."""
    if not isinstance(payload, dict):
        return 400, {"ok": False, "error": "invalid_payload", "reason": "Expected JSON object."}

    updatable = {
        "persona",
        "speed",
        "hands_free",
        "conversation_mode_enabled",
        "conversation_silence_timeout_s",
        "hold_to_talk_only",
        "mic_consent_granted",
        "allow_auto_app_installs",
        "global_hold_to_talk_enabled",
        "global_hold_to_talk_key",
        "echo_cancel_enabled",
        "aec_fallback_mode",
    }
    if not any(k in payload for k in updatable):
        return 400, {
            "ok": False,
            "error": "no_fields_to_update",
            "reason": "Provide at least one of: persona, speed, hands_free, global_hold_to_talk_enabled, global_hold_to_talk_key.",
        }

    cfg = _read_base_config(base_dir)
    current = VoiceSettings.from_dict(cfg.get("voice"))
    updated = current.to_dict()

    if "persona" in payload:
        raw_persona = payload.get("persona")
        if not isinstance(raw_persona, str) or raw_persona.strip().lower() not in SUPPORTED_VOICE_PERSONAS:
            return 400, {
                "ok": False,
                "error": "invalid_persona",
                "reason": "persona must be 'male' or 'female'.",
            }
        updated["gender"] = raw_persona.strip().lower()

    if "speed" in payload:
        raw_speed = payload.get("speed")
        if isinstance(raw_speed, bool) or not isinstance(raw_speed, (int, float)):
            return 400, {
                "ok": False,
                "error": "invalid_speed",
                "reason": f"speed must be a number between {MIN_VOICE_SPEED} and {MAX_VOICE_SPEED}.",
            }
        val = float(raw_speed)
        if not math.isfinite(val) or val < MIN_VOICE_SPEED or val > MAX_VOICE_SPEED:
            return 400, {
                "ok": False,
                "error": "invalid_speed",
                "reason": f"speed must be between {MIN_VOICE_SPEED} and {MAX_VOICE_SPEED}.",
            }
        updated["speed"] = round(val, 2)

    if "hands_free" in payload:
        raw_hf = payload.get("hands_free")
        if not isinstance(raw_hf, bool):
            return 400, {
                "ok": False,
                "error": "invalid_hands_free",
                "reason": "hands_free must be a boolean (true or false).",
            }
        updated["wake_word_enabled"] = raw_hf

    if "conversation_mode_enabled" in payload:
        raw_cm = payload.get("conversation_mode_enabled")
        if not isinstance(raw_cm, bool):
            return 400, {"ok": False, "error": "invalid_conversation_mode", "reason": "conversation_mode_enabled must be a boolean."}
        updated["conversation_mode_enabled"] = raw_cm

    if "conversation_silence_timeout_s" in payload:
        raw_to = payload.get("conversation_silence_timeout_s")
        if isinstance(raw_to, bool) or not isinstance(raw_to, (int, float)) or not math.isfinite(float(raw_to)) or float(raw_to) < 5.0 or float(raw_to) > 300.0:
            return 400, {"ok": False, "error": "invalid_timeout", "reason": "conversation_silence_timeout_s must be between 5 and 300."}
        updated["conversation_silence_timeout_s"] = round(float(raw_to), 2)

    if "hold_to_talk_only" in payload:
        raw_hto = payload.get("hold_to_talk_only")
        if not isinstance(raw_hto, bool):
            return 400, {"ok": False, "error": "invalid_hold_to_talk_only", "reason": "hold_to_talk_only must be a boolean."}
        updated["hold_to_talk_only"] = raw_hto

    if "mic_consent_granted" in payload:
        raw_mc = payload.get("mic_consent_granted")
        if not isinstance(raw_mc, bool):
            return 400, {"ok": False, "error": "invalid_mic_consent", "reason": "mic_consent_granted must be a boolean."}
        updated["mic_consent_asked"] = True
        updated["mic_consent_granted"] = raw_mc
        if raw_mc and "conversation_mode_enabled" not in payload:
            updated["conversation_mode_enabled"] = True

    if "echo_cancel_enabled" in payload:
        raw_aec = payload.get("echo_cancel_enabled")
        if not isinstance(raw_aec, bool):
            return 400, {"ok": False, "error": "invalid_echo_cancel", "reason": "echo_cancel_enabled must be a boolean."}
        updated["echo_cancel_enabled"] = raw_aec

    if "aec_fallback_mode" in payload:
        from sios.voice.config import AEC_FALLBACK_MODES
        raw_fb = payload.get("aec_fallback_mode")
        if not isinstance(raw_fb, str) or raw_fb.strip().lower() not in AEC_FALLBACK_MODES:
            return 400, {"ok": False, "error": "invalid_aec_fallback", "reason": "aec_fallback_mode must be auto, half_duplex, pause_capture, or off."}
        updated["aec_fallback_mode"] = raw_fb.strip().lower()

    if "allow_auto_app_installs" in payload:
        raw_ai = payload.get("allow_auto_app_installs")
        if not isinstance(raw_ai, bool):
            return 400, {"ok": False, "error": "invalid_allow_auto_app_installs", "reason": "allow_auto_app_installs must be a boolean."}
        from sios.security.priv_helper import set_app_install_permission

        set_app_install_permission(raw_ai, base_dir=base_dir)
        cfg["allow_auto_app_installs"] = raw_ai

    if "global_hold_to_talk_enabled" in payload:
        raw_htt = payload.get("global_hold_to_talk_enabled")
        if not isinstance(raw_htt, bool):
            return 400, {
                "ok": False,
                "error": "invalid_global_hold_to_talk_enabled",
                "reason": "global_hold_to_talk_enabled must be a boolean (true or false).",
            }
        updated["global_hold_to_talk_enabled"] = raw_htt

    if "global_hold_to_talk_key" in payload:
        from sios.ui.global_hold_to_talk import GLOBAL_HTT_KEYS, is_valid_global_htt_key

        raw_key = payload.get("global_hold_to_talk_key")
        if not is_valid_global_htt_key(raw_key):
            return 400, {
                "ok": False,
                "error": "invalid_global_hold_to_talk_key",
                "reason": "global_hold_to_talk_key must be one of: " + ", ".join(GLOBAL_HTT_KEYS.keys()),
            }
        updated["global_hold_to_talk_key"] = str(raw_key).strip()

    next_settings = VoiceSettings.from_dict(updated)
    cfg["voice"] = next_settings.to_dict()
    base_dir.mkdir(parents=True, exist_ok=True)
    write_atomic_json(base_dir / "config.json", cfg, keep_backup=True, sort_keys=True)

    code, live = get_voice_settings_live(base_dir)
    live["saved"] = True
    return code, live


MAX_SPEAK_CHARS = 1200
_SPEAK_LOCK = threading.Lock()


def _clean_speak_text(raw: Any) -> tuple[str | None, str]:
    """Validate spoken-reply text: a non-empty string of at most MAX_SPEAK_CHARS characters."""
    if not isinstance(raw, str):
        return None, "text must be a string"
    if len(raw) > MAX_SPEAK_CHARS:
        return None, f"text must be at most {MAX_SPEAK_CHARS} characters"
    # Drop control characters (keep newlines/tabs) so the text stays plain speech input.
    cleaned = "".join(ch for ch in raw if ch in "\n\t" or (ord(ch) >= 32 and ord(ch) != 127))
    cleaned = cleaned.strip()
    if not cleaned:
        return None, "text must be a non-empty string"
    return cleaned, ""


def _is_wav(data: bytes) -> bool:
    return len(data) > 44 and data[:4] == b"RIFF" and data[8:12] == b"WAVE"


def _speak_unavailable(reason: str) -> tuple[int, dict[str, Any] | bytes, dict[str, str]]:
    return 503, {
        "ok": False,
        "error": "tts_unavailable",
        "reason": reason,
        "offline": True,
        "cloud_used": False,
    }, {"Content-Type": "application/json; charset=utf-8"}


def _synthesize_local_wav(text: str, settings: VoiceSettings) -> tuple[bytes | None, str, str]:
    """Synthesize locally to a temporary WAV that is deleted immediately afterwards."""
    synth = VoiceSynthesizer(settings)
    engine = synth.chosen_engine()
    if engine == "off":
        return None, "off", "No local text-to-speech engine is installed or voice output is disabled."
    with tempfile.TemporaryDirectory(prefix="sios-speak-") as tmp_dir:
        out = Path(tmp_dir) / "reply.wav"
        try:
            with _SPEAK_LOCK:
                res = synth.synthesize_to_wav(text, out)
        except (OSError, RuntimeError, ValueError, ImportError, subprocess.SubprocessError) as exc:
            return None, engine, f"Local speech synthesis failed: {type(exc).__name__}"
        if not res.ok or not out.is_file():
            return None, engine, str(res.message or "Local speech synthesis failed.")
        data = out.read_bytes()
    if not _is_wav(data):
        return None, engine, "Local speech synthesis did not produce a valid WAV file."
    return data, str(res.engine or engine), str(res.voice_label or "")


def speak_text_local(
    base_dir: Path, payload: Any
) -> tuple[int, dict[str, Any] | bytes, dict[str, str]]:
    """POST /api/voice/speak — 100% offline spoken reply as real audio/wav bytes.

    Honors the saved Male/Female persona and speaking speed. Returns an honest
    JSON 503 when no local TTS engine is installed; audio is never faked.
    """
    if not isinstance(payload, dict):
        return 400, {"ok": False, "error": "invalid_body"}, {"Content-Type": "application/json; charset=utf-8"}
    text, err = _clean_speak_text(payload.get("text"))
    if text is None:
        return 400, {"ok": False, "error": "invalid_text", "reason": err}, {
            "Content-Type": "application/json; charset=utf-8"
        }
    base = Path(base_dir)
    cfg = _read_base_config(base)
    settings = VoiceSettings.from_dict(cfg.get("voice")).normalized()
    with _scoped_sios_home(base):
        data, engine, label = _synthesize_local_wav(text, settings)
    if data is None:
        return _speak_unavailable(label)
    return 200, data, {
        "Content-Type": "audio/wav",
        "Cache-Control": "no-store",
        "X-SiOS-TTS-Engine": engine,
        "X-SiOS-Voice-Persona": settings.gender,
        "X-SiOS-Voice-Speed": f"{float(settings.speed):.2f}",
        "X-SiOS-Voice-Label": label.encode("ascii", "replace").decode("ascii"),
    }
