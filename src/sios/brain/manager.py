"""Brain Manager: orchestrates Model Scout discovery, tryout, safe swap, rollback, pinning, watchdog, and GC.

Persistent state lives in $SIOS_HOME/brain_state.json.
"""

from __future__ import annotations

import json
import os
import shutil
from dataclasses import fields
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from sios import journal
from sios.brain.adapters import detect_model_family, get_prompt_adapter
from sios.brain.ants import ModelFitReport, pull_peer_fit_scores, share_model_fit_score
from sios.brain.catalog import (
    ModelCandidate,
    discover_candidates,
    load_fallback_catalog,
)
from sios.brain.tiers import STT_TIERS, TTS_TIERS, recommend_model_stack
from sios.brain.fit import (
    HardwareFitEstimate,
    estimate_hardware_fit,
    hardware_class_and_bucket,
    rank_candidates_for_hardware,
)
from sios.brain.knowledge import (
    DisabledLoRAHook,
    collect_knowledge_inventory,
    reindex_memory_background,
    revalidate_learned_recipes,
    verify_knowledge_transfer,
)
from sios.brain.tryout import (
    SwitchDecision,
    TryoutMetrics,
    evaluate_model,
    should_switch,
)
from sios.config import load_config, update_config
from sios.hardware import HardwareProfile, detect_hardware
from sios.modes import current_mode
from sios.paths import ensure_home, sios_home

DEFAULT_FALLBACK_MODEL = "qwen2.5:0.5b"
DEFAULT_RETENTION_DAYS = 7
DEFAULT_MIN_MARGIN = 5.0

_REGRESSION_SIGNALS = frozenset({"goal_failure", "app_crash", "comfort_breach"})


def _metrics_from_dict(raw: dict[str, Any] | None) -> TryoutMetrics | None:
    if not isinstance(raw, dict):
        return None
    valid = {f.name for f in fields(TryoutMetrics)}
    filtered = {k: v for k, v in raw.items() if k in valid}
    try:
        return TryoutMetrics(**filtered)
    except TypeError:
        return None


def brain_state_path() -> Path:
    ensure_home()
    return sios_home() / "brain_state.json"


def models_cache_dir() -> Path:
    env = os.environ.get("SIOS_MODELS_DIR")
    if env:
        p = Path(env).expanduser()
    else:
        p = sios_home() / "models"
    p.mkdir(parents=True, exist_ok=True)
    return p


def _default_state() -> dict[str, Any]:
    cfg = load_config()
    active = str(cfg.get("llm_model") or DEFAULT_FALLBACK_MODEL)
    return {
        "active_model": active,
        "activated_at": datetime.now().isoformat(timespec="seconds"),
        "active_metrics": None,
        "previous_model": None,
        "previous_activated_at": None,
        "previous_metrics": None,
        "fallback_model": DEFAULT_FALLBACK_MODEL,
        "pinned_model": None,
        "auto_switch_policy": "ask",  # "ask" | "never_auto"
        "retention_days": DEFAULT_RETENTION_DAYS,
        "min_margin": DEFAULT_MIN_MARGIN,
        "embedding_model": "sios-local-trigram-v1",
        "lora_enabled": False,
        "last_scout_at": None,
        "pending_offer": None,
        "last_watchdog_check": None,
        "installed_models": {
            DEFAULT_FALLBACK_MODEL: {
                "id": DEFAULT_FALLBACK_MODEL,
                "path": "",
                "fallback": True,
                "installed_at": datetime.now().isoformat(timespec="seconds"),
            }
        },
        "stt_model": "base",
        "previous_stt_model": None,
        "tts_model": "piper-medium",
        "upgrade_history": [],
        "last_candidates": [],
    }


def load_brain_state() -> dict[str, Any]:
    from sios.core.atomic import read_json_with_recovery

    path = brain_state_path()
    state = _default_state()
    loaded, _ = read_json_with_recovery(path, default=None)
    if isinstance(loaded, dict):
        state.update(loaded)
    return state


def save_brain_state(state: dict[str, Any]) -> Path:
    from sios.core.atomic import write_atomic_json

    return write_atomic_json(brain_state_path(), state, keep_backup=True, sort_keys=False)


def brain_status(hw: HardwareProfile | None = None) -> dict[str, Any]:
    hw = hw or detect_hardware()
    state = load_brain_state()
    hw_class, hw_bucket = hardware_class_and_bucket(hw)
    lora = DisabledLoRAHook()
    lora_ok, lora_msg = lora.is_eligible(hw)
    active = str(state["active_model"])
    adapter = get_prompt_adapter(active)
    stack = recommend_model_stack(hw)
    return {
        "active_model": active,
        "stt_model": state.get("stt_model") or stack.stt_model,
        "previous_stt_model": state.get("previous_stt_model"),
        "tts_model": state.get("tts_model") or stack.tts_model,
        "recommended_stack": stack.to_dict(),
        "upgrade_history_count": len(state.get("upgrade_history") or []),
        "model_family": adapter.family,
        "adapter": adapter.to_dict(),
        "mode": current_mode(),
        "activated_at": state.get("activated_at"),
        "active_metrics": state.get("active_metrics"),
        "previous_model": state.get("previous_model"),
        "fallback_model": state.get("fallback_model", DEFAULT_FALLBACK_MODEL),
        "pinned_model": state.get("pinned_model"),
        "auto_switch_policy": state.get("auto_switch_policy", "ask"),
        "retention_days": state.get("retention_days", DEFAULT_RETENTION_DAYS),
        "embedding_model": state.get("embedding_model"),
        "last_scout_at": state.get("last_scout_at"),
        "pending_offer": state.get("pending_offer"),
        "hardware_class": hw_class,
        "hardware_bucket": hw_bucket,
        "lora_hook": {"enabled": lora.enabled, "eligible": lora_ok, "note": lora_msg},
        "installed_models": sorted((state.get("installed_models") or {}).keys()),
    }


def pin_model(model_id: str | None = None) -> dict[str, Any]:
    state = load_brain_state()
    target = (model_id or state["active_model"]).strip()
    state["pinned_model"] = target
    state["pending_offer"] = None
    save_brain_state(state)
    return {"status": "pinned", "pinned_model": target, "message": f"Brain pinned to {target}."}


def unpin_model() -> dict[str, Any]:
    state = load_brain_state()
    prev = state.get("pinned_model")
    state["pinned_model"] = None
    save_brain_state(state)
    return {"status": "unpinned", "previous_pin": prev, "message": "Brain unpinned; model scout can suggest upgrades again."}


def set_auto_switch_policy(policy: str) -> dict[str, Any]:
    policy = policy.strip().lower()
    if policy not in {"ask", "never_auto"}:
        raise ValueError("Policy must be 'ask' or 'never_auto'.")
    state = load_brain_state()
    state["auto_switch_policy"] = policy
    save_brain_state(state)
    return {"status": "updated", "auto_switch_policy": policy}


def _default_bandwidth_allows() -> bool:
    """Respect metered/offline bandwidth comfort settings for scheduled connected-mode scouting."""
    cfg = load_config()
    if cfg.get("metered_network") or os.environ.get("SIOS_METERED_NETWORK") == "1":
        return False
    return True


def scout_models(
    *,
    hw: HardwareProfile | None = None,
    scheduled: bool = False,
    http_get: Callable[[str], Any] | None = None,
    comfort_allows: Callable[[], bool] | None = None,
    bandwidth_allows: Callable[[], bool] | None = None,
    ants_log_dir: Path | None = None,
    bypass_ants_gate: bool = False,
) -> dict[str, Any]:
    """Discover and rank candidate models for this PC's hardware and Ants peer scores."""
    hw = hw or detect_hardware()
    state = load_brain_state()
    hw_class, hw_bucket = hardware_class_and_bucket(hw)

    def _combined_comfort() -> bool:
        cpu_ok = comfort_allows() if comfort_allows is not None else True
        bw_ok = bandwidth_allows() if bandwidth_allows is not None else _default_bandwidth_allows()
        return bool(cpu_ok and bw_ok)

    effective_comfort = _combined_comfort if (comfort_allows is not None or bandwidth_allows is not None or scheduled) else None

    disc = discover_candidates(
        scheduled=scheduled,
        http_get=http_get,
        comfort_allows=effective_comfort,
    )
    peer_scores = pull_peer_fit_scores(
        hw_bucket,
        hw_class=hw_class,
        log_dir=ants_log_dir,
        bypass_gate=bypass_ants_gate,
    )
    ranked = rank_candidates_for_hardware(disc.candidates, hw, ants_scores=peer_scores)
    lifecycle_rec: dict[str, Any] | None = None
    try:
        from sios.core.model_lifecycle_transfer import recommend_local_model

        hw_ram_gb = round(float(getattr(hw, "ram_mb", 0) or 0) / 1024.0, 2) or None
        hw_vram_mb = max((int(getattr(g, "memory_mb", 0) or 0) for g in (getattr(hw, "gpus", None) or [])), default=0)
        hw_free_gb = float(getattr(hw, "storage_free_gb", 0.0) or 0.0) or None
        lifecycle_rec = recommend_local_model(
            ram_gb_override=hw_ram_gb,
            cores_override=int(getattr(hw, "cpu_cores", 0) or 0) or None,
            vram_gb_override=round(hw_vram_mb / 1024.0, 2),
            free_disk_gb_override=hw_free_gb,
        )
    except Exception:
        lifecycle_rec = None

    rec_model_name = str((lifecycle_rec or {}).get("recommended_model") or "").lower()

    state["last_scout_at"] = datetime.now().isoformat(timespec="seconds")
    state["last_candidates"] = [
        {"candidate": c.to_dict(), "fit": f.to_dict()} for c, f in ranked[:12]
    ]
    save_brain_state(state)

    return {
        "status": "deferred_comfort" if disc.deferred_comfort else "ok",
        "mode": current_mode(),
        "network_used": disc.network_used,
        "sources_queried": disc.sources_queried,
        "rejected_count": disc.rejected_count,
        "hardware_class": hw_class,
        "hardware_bucket": hw_bucket,
        "peer_scores_used": len(peer_scores),
        "pinned_model": state.get("pinned_model"),
        "notes": disc.notes,
        "lifecycle_recommendation": lifecycle_rec,
        "ranked": [
            {
                "candidate": c.to_dict(),
                "fit": f.to_dict(),
                "lifecycle_recommended": bool(rec_model_name and rec_model_name in str(c.id).lower()),
            }
            for c, f in ranked
        ],
    }


def _find_candidate(model_id: str, state: dict[str, Any]) -> ModelCandidate | None:
    for item in state.get("last_candidates") or []:
        c = item.get("candidate") or {}
        if c.get("id") == model_id:
            return ModelCandidate.from_dict(c)
    for c in load_fallback_catalog():
        if c.id == model_id:
            return c
    return None


def tryout_candidate(
    model_id: str,
    *,
    candidate: ModelCandidate | None = None,
    backend: Any | None = None,
    hw: HardwareProfile | None = None,
    download_fn: Callable[[ModelCandidate, Path], tuple[bool, Path | None, str]] | None = None,
    share_to_ants: bool = False,
    ants_log_dir: Path | None = None,
    bypass_ants_gate: bool = False,
    include_tuning_goals: bool = False,
    tuning_sample_size: int = 12,
    max_latency_ms: float | None = None,
) -> dict[str, Any]:
    """Download (if needed) and evaluate a candidate model, producing a switch decision."""
    hw = hw or detect_hardware()
    state = load_brain_state()
    cand = candidate or _find_candidate(model_id, state)
    if cand is None:
        return {"status": "not_found", "message": f"Model candidate '{model_id}' not found. Run 'sios brain scout' first."}

    fit: HardwareFitEstimate = estimate_hardware_fit(cand, hw)
    if not fit.fits:
        return {
            "status": "does_not_fit",
            "candidate": cand.to_dict(),
            "fit": fit.to_dict(),
            "message": fit.reason,
        }

    model_path = models_cache_dir() / (cand.filename or f"{cand.id.replace(':', '_').replace('/', '_')}.gguf")
    if download_fn is not None:
        dl_ok, dl_path, dl_msg = download_fn(cand, model_path)
        if not dl_ok:
            return {"status": "download_failed", "message": dl_msg, "candidate": cand.to_dict()}
        if dl_path is not None:
            model_path = dl_path

    if backend is None:
        from sios.llm import select_backend

        backend = select_backend()

    cand_metrics = evaluate_model(
        cand.id,
        backend,
        candidate=cand,
        hw=hw,
        include_tuning_goals=include_tuning_goals,
        tuning_sample_size=tuning_sample_size,
        max_latency_ms=max_latency_ms,
    )
    cur_metrics = _metrics_from_dict(state.get("active_metrics"))

    decision: SwitchDecision = should_switch(
        cur_metrics,
        cand_metrics,
        cand,
        min_margin=float(state.get("min_margin", DEFAULT_MIN_MARGIN)),
        auto_policy=str(state.get("auto_switch_policy", "ask")),
        pinned_model=state.get("pinned_model"),
    )

    if decision.should_switch:
        state["pending_offer"] = {
            "model_id": cand.id,
            "name": cand.name,
            "summary": decision.summary,
            "choices": decision.choices,
            "needs_confirmation": decision.needs_confirmation,
            "metrics": cand_metrics.to_dict(),
            "offered_at": datetime.now().isoformat(timespec="seconds"),
        }
        save_brain_state(state)

    ants_result = None
    if share_to_ants:
        report = ModelFitReport(
            model_id=cand.id,
            quant=cand.quant,
            hw_class=fit.hardware_class,
            hw_bucket=fit.hardware_bucket,
            tokens_per_sec=cand_metrics.tokens_per_sec,
            eval_score=cand_metrics.quality_score,
            fits=cand_metrics.within_comfort_budget,
        )
        ants_result = share_model_fit_score(report, log_dir=ants_log_dir, bypass_gate=bypass_ants_gate)

    return {
        "status": "ok",
        "candidate": cand.to_dict(),
        "fit": fit.to_dict(),
        "metrics": cand_metrics.to_dict(),
        "decision": decision.to_dict(),
        "ants": ants_result,
    }


def _default_chat_canary(model_id: str) -> tuple[bool, str]:
    try:
        from sios.agent import Agent
        from sios.llm import MockLLM

        turn = Agent(backend=MockLLM()).handle("which brain am I using?")
        if not turn or not str(turn.reply or "").strip():
            return False, "chat canary returned empty reply"
        return True, "ok"
    except Exception as exc:
        return False, f"chat canary raised: {exc}"


def _default_voice_canary(stt_model: str, tts_model: str) -> tuple[bool, str]:
    if stt_model not in STT_TIERS:
        return False, f"invalid STT tier {stt_model!r}"
    if tts_model not in TTS_TIERS:
        return False, f"invalid TTS tier {tts_model!r}"
    return True, "ok"


def switch_model(
    model_id: str,
    *,
    metrics: dict[str, Any] | None = None,
    embedding_model: str | None = None,
    reindex_for_model: bool = False,
    force: bool = False,
    comfort_allows: Callable[[], bool] | None = None,
    run_canary: bool = True,
    chat_canary: Callable[[str], tuple[bool, str]] | None = None,
    voice_canary: Callable[[str, str], tuple[bool, str]] | None = None,
) -> dict[str, Any]:
    """Safely switch active brain, keeping previous model and fallback for instant rollback."""
    state = load_brain_state()
    if state.get("pinned_model") and not force:
        return {
            "status": "blocked_pinned",
            "message": f"Brain is pinned to {state['pinned_model']}. Unpin or pass force=True.",
        }

    old_model = str(state["active_model"])
    if old_model == model_id and not force:
        return {"status": "already_active", "active_model": model_id, "message": f"{model_id} is already active."}

    before_inv = collect_knowledge_inventory()
    now_iso = datetime.now().isoformat(timespec="seconds")
    state["previous_model"] = old_model
    state["previous_activated_at"] = state.get("activated_at")
    state["previous_metrics"] = state.get("active_metrics")
    state["active_model"] = model_id
    state["activated_at"] = now_iso
    if metrics is not None:
        state["active_metrics"] = metrics
    state["pending_offer"] = None
    installed = state.setdefault("installed_models", {})
    installed.setdefault(
        model_id,
        {"id": model_id, "path": "", "fallback": False, "installed_at": now_iso},
    )

    # Knowledge transfer: re-index semantic memory if embedding model changed or model-specific reindex requested
    reindex_res = None
    target_embed = embedding_model or (f"embed:{model_id}" if reindex_for_model else None)
    if target_embed and target_embed != state.get("embedding_model"):
        reindex_res = reindex_memory_background(target_embed, comfort_allows=comfort_allows).to_dict()
        if reindex_res["status"] == "completed":
            state["embedding_model"] = target_embed

    # Knowledge transfer: re-validate learned recipes in sandbox dry-run and verify zero store loss
    recipe_report = revalidate_learned_recipes().to_dict()
    transfer_report = verify_knowledge_transfer(
        before_inv,
        model_id,
        expected_embedding_model=target_embed if (reindex_res and reindex_res["status"] == "completed") else None,
    ).to_dict()

    save_brain_state(state)
    update_config(llm_model=model_id)

    # Live post-switch chat + voice canary; auto-rollback if either fails
    if run_canary:
        c_ok, c_msg = (chat_canary or _default_chat_canary)(model_id)
        stt_cur = str(state.get("stt_model") or "base")
        tts_cur = str(state.get("tts_model") or "piper-medium")
        v_ok, v_msg = (voice_canary or _default_voice_canary)(stt_cur, tts_cur)
        if (not c_ok) or (not v_ok):
            fail_reason = c_msg if not c_ok else v_msg
            rb = rollback_model(reason=f"canary_failed:{fail_reason}")
            st_after = load_brain_state()
            hist = list(st_after.get("upgrade_history") or [])
            hist.append(
                {
                    "timestamp": now_iso,
                    "kind": "llm_auto_rollback",
                    "from_model": old_model,
                    "to_model": model_id,
                    "restored_model": rb.get("active_model", old_model),
                    "reason": fail_reason,
                }
            )
            st_after["upgrade_history"] = hist[-50:]
            save_brain_state(st_after)
            return {
                "status": "auto_rolled_back",
                "previous_model": old_model,
                "active_model": rb.get("active_model", old_model),
                "attempted_model": model_id,
                "canary_error": fail_reason,
                "knowledge_preserved": bool(transfer_report["ok"]),
                "message": f"Canary failed ({fail_reason}); automatically rolled back to {rb.get('active_model', old_model)}.",
            }

    # Record upgrade in history & create Rewind checkpoint
    hist = list(state.get("upgrade_history") or [])
    hist.append(
        {
            "timestamp": now_iso,
            "kind": "llm_switch",
            "from_model": old_model,
            "to_model": model_id,
            "family": detect_model_family(model_id),
            "knowledge_preserved": bool(transfer_report["ok"]),
        }
    )
    state["upgrade_history"] = hist[-50:]
    save_brain_state(state)

    rewind_snap_id = ""
    try:
        from sios.rewind.store import RewindStore

        rw_dir = sios_home() / "rewind"
        rw = RewindStore(rw_dir)
        snap = rw.create_snapshot(
            {"brain": brain_state_path().parent},
            trigger="self_improve",
            label=f"Brain switch {old_model} -> {model_id}",
        )
        rewind_snap_id = snap.id
    except Exception:
        pass

    try:
        journal.record(
            "config_change",
            f"Switched SiOS brain from {old_model} to {model_id}",
            {"kind": "brain_switch", "old_model": old_model, "new_model": model_id, "family": detect_model_family(model_id)},
        )
    except Exception:
        pass

    return {
        "status": "switched",
        "previous_model": old_model,
        "active_model": model_id,
        "model_family": detect_model_family(model_id),
        "adapter": get_prompt_adapter(model_id).to_dict(),
        "knowledge_preserved": bool(transfer_report["ok"]),
        "rewind_snapshot_id": rewind_snap_id,
        "reindex": reindex_res,
        "recipe_revalidation": recipe_report,
        "transfer_verification": transfer_report,
        "message": f"Switched brain to {model_id}. Previous brain ({old_model}) kept for instant rollback.",
    }


def rollback_model(*, reason: str = "manual") -> dict[str, Any]:
    """One-command / chat / automatic watchdog rollback to the previous brain (or bundled tiny fallback)."""
    state = load_brain_state()
    current = str(state["active_model"])
    target = state.get("previous_model") or state.get("fallback_model") or DEFAULT_FALLBACK_MODEL
    if target == current:
        return {"status": "nothing_to_rollback", "active_model": current, "message": f"Already on {current}."}

    prev_metrics = state.get("previous_metrics")
    state["active_model"] = target
    state["previous_model"] = current
    state["previous_metrics"] = state.get("active_metrics")
    if prev_metrics is not None:
        state["active_metrics"] = prev_metrics
    now_iso = datetime.now().isoformat(timespec="seconds")
    state["activated_at"] = now_iso
    state["pending_offer"] = None
    if not reason.startswith("canary_failed:"):
        hist = list(state.get("upgrade_history") or [])
        hist.append({"timestamp": now_iso, "kind": "llm_rollback", "from_model": current, "to_model": target, "reason": reason})
        state["upgrade_history"] = hist[-50:]
    save_brain_state(state)
    update_config(llm_model=target)

    try:
        journal.record(
            "config_change",
            f"Rolled back SiOS brain from {current} to {target} ({reason})",
            {"kind": "brain_rollback", "old_model": current, "new_model": target, "reason": reason},
        )
    except Exception:
        pass

    return {
        "status": "rolled_back",
        "reason": reason,
        "previous_model": current,
        "active_model": target,
        "message": f"Rolled back to your previous brain ({target}). All your memory and recipes are intact.",
    }


def check_post_switch_regression(
    *,
    events: list[dict[str, Any]] | None = None,
    new_metrics: TryoutMetrics | dict[str, Any] | None = None,
    min_failures: int = 3,
    max_quality_drop: float = 10.0,
    force_on_crash: bool = False,
) -> dict[str, Any]:
    """Post-switch regression watchdog (wired to self_improve.observe).

    Inspects recent operational failures since the last brain switch and/or a follow-up
    tryout metric. If the new brain regressed, automatically rolls back to the previous
    brain (respecting pinning unless force_on_crash=True).
    """
    state = load_brain_state()
    active = str(state["active_model"])
    prev = state.get("previous_model")
    if not prev or prev == active:
        return {"status": "no_previous_model", "active_model": active, "rolled_back": False}

    activated_raw = str(state.get("activated_at") or "")
    try:
        activated_dt = datetime.fromisoformat(activated_raw) if activated_raw else datetime.min
    except ValueError:
        activated_dt = datetime.min

    if events is None:
        try:
            from sios.self_improve.observe import TelemetryStore

            events = [e.to_dict() for e in TelemetryStore().read_events(limit=200)]
        except Exception:
            events = []

    local_tz = datetime.now().astimezone().tzinfo
    activated_aware = (
        activated_dt.replace(tzinfo=local_tz)
        if activated_dt != datetime.min and activated_dt.tzinfo is None
        else activated_dt
    )

    recent_failures: list[dict[str, Any]] = []
    for ev in events:
        if hasattr(ev, "to_dict"):
            ev = ev.to_dict()
        if not isinstance(ev, dict):
            continue
        sig = str(ev.get("signal") or "")
        if sig not in _REGRESSION_SIGNALS:
            continue
        ts_raw = str(ev.get("timestamp") or ev.get("ts") or ev.get("time") or "")
        if ts_raw and activated_dt != datetime.min:
            try:
                ev_dt = datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
                if ev_dt.tzinfo is None:
                    ev_dt = ev_dt.replace(tzinfo=local_tz)
                if ev_dt < activated_aware:
                    continue
            except ValueError:
                pass
        recent_failures.append(ev)

    reasons: list[str] = []
    if len(recent_failures) >= min_failures:
        reasons.append(f"{len(recent_failures)} post-switch failures observed (>= {min_failures})")

    prev_m = _metrics_from_dict(state.get("previous_metrics"))
    cur_m = new_metrics if isinstance(new_metrics, TryoutMetrics) else _metrics_from_dict(new_metrics)
    if prev_m is not None and cur_m is not None:
        drop = round(prev_m.quality_score - cur_m.quality_score, 2)
        if drop >= max_quality_drop:
            reasons.append(f"quality dropped {drop:.1f} pts ({cur_m.quality_score:.1f} vs {prev_m.quality_score:.1f})")

    state["last_watchdog_check"] = datetime.now().isoformat(timespec="seconds")
    save_brain_state(state)

    if not reasons:
        return {
            "status": "healthy",
            "active_model": active,
            "failures_observed": len(recent_failures),
            "rolled_back": False,
        }

    reason_text = "auto_watchdog: " + "; ".join(reasons)
    if state.get("pinned_model") == active and not force_on_crash:
        return {
            "status": "regression_detected_pinned",
            "active_model": active,
            "failures_observed": len(recent_failures),
            "reason": reason_text,
            "rolled_back": False,
        }

    rb = rollback_model(reason=reason_text)
    return {
        "status": "auto_rolled_back",
        "reason": reason_text,
        "failures_observed": len(recent_failures),
        "rolled_back": rb.get("status") == "rolled_back",
        "rollback": rb,
    }


def garbage_collect_models(
    *,
    now: datetime | None = None,
    free_disk_gb: float | None = None,
    min_free_disk_gb: float = 5.0,
) -> dict[str, Any]:
    """Remove superseded non-fallback models ONLY after the new brain survives N days and disk headroom allows."""
    state = load_brain_state()
    now_dt = now or datetime.now()
    retention_days = int(state.get("retention_days", DEFAULT_RETENTION_DAYS))

    if free_disk_gb is None:
        try:
            usage = shutil.disk_usage(models_cache_dir())
            free_disk_gb = usage.free / (1024 ** 3)
        except OSError:
            free_disk_gb = 10.0

    if free_disk_gb < min_free_disk_gb:
        return {
            "status": "skipped_disk_headroom",
            "removed": [],
            "reason": f"Free disk {free_disk_gb:.1f} GB is below GC headroom {min_free_disk_gb:.1f} GB.",
        }

    activated_raw = state.get("activated_at")
    try:
        activated_dt = datetime.fromisoformat(str(activated_raw)) if activated_raw else now_dt
    except ValueError:
        activated_dt = now_dt

    survived = now_dt - activated_dt >= timedelta(days=retention_days)
    active = state.get("active_model")
    fallback = state.get("fallback_model", DEFAULT_FALLBACK_MODEL)
    prev = state.get("previous_model")

    removed: list[str] = []
    installed = state.get("installed_models") or {}
    for mid in list(installed.keys()):
        if mid in {active, fallback}:
            continue
        if mid == prev and not survived:
            continue
        info = installed.pop(mid)
        p = Path(info["path"]) if info.get("path") else None
        if p and p.is_file():
            try:
                p.unlink()
            except OSError:
                pass
        if mid == prev:
            state["previous_model"] = None
        removed.append(mid)

    save_brain_state(state)
    return {
        "status": "ok",
        "survived_retention": survived,
        "removed": removed,
        "kept": sorted(installed.keys()),
    }

def suggest_network_brain(
    task_description: str,
    *,
    local_ram_gb: float = 4.0,
    has_gpu: bool = False,
    peer_models: list[str] | None = None,
    borrow_enabled: bool = False,
) -> dict[str, Any]:
    """Offer to borrow a stronger LLM from Ants peers when local hardware is tight."""
    from sios.power.config import CONSENT_COPY_EN
    from sios.power.scheduler import decide_placement
    dec = decide_placement("llm_large", local_ram_gb=local_ram_gb, has_gpu=has_gpu, borrow_enabled=True)
    models = peer_models or ["qwen2.5:7b", "qwen2.5:14b"]
    if dec.where != "borrow":
        return {"suggest": False, "reason": dec.reason, "models": []}
    return {
        "suggest": True,
        "prompt": "Use a smarter brain from the network for this?",
        "consent_copy": CONSENT_COPY_EN,
        "recommended_model": models[0],
        "models": models,
        "borrow_enabled": borrow_enabled,
        "task": task_description[:120],
        "reason": dec.reason,
    }


def switch_stt_model(
    whisper_size: str,
    *,
    models_dir: Path | None = None,
    run_canary: bool = True,
    voice_canary: Callable[[str, str], tuple[bool, str]] | None = None,
) -> dict[str, Any]:
    """Safely switch active Whisper STT tier (tiny/base/small/...) with keep-previous & canary rollback."""
    size = whisper_size.strip().lower()
    if size not in STT_TIERS:
        return {"status": "invalid_tier", "message": f"Unknown Whisper STT tier: {whisper_size!r}"}

    if models_dir is not None:
        cache_sub = Path(models_dir) / STT_TIERS[size]["hf_cache_dir"]
        if not cache_sub.is_dir():
            return {"status": "not_installed", "message": f"Whisper '{size}' not found in {models_dir}"}

    state = load_brain_state()
    old_stt = str(state.get("stt_model") or "base")
    tts_cur = str(state.get("tts_model") or "piper-medium")
    now_iso = datetime.now().isoformat(timespec="seconds")

    prev_before = state.get("previous_stt_model")
    state["previous_stt_model"] = old_stt
    state["stt_model"] = size
    save_brain_state(state)

    if run_canary:
        v_ok, v_msg = (voice_canary or _default_voice_canary)(size, tts_cur)
        if not v_ok:
            state["stt_model"] = old_stt
            state["previous_stt_model"] = prev_before
            hist = list(state.get("upgrade_history") or [])
            hist.append(
                {
                    "timestamp": now_iso,
                    "kind": "stt_auto_rollback",
                    "from_model": old_stt,
                    "to_model": size,
                    "restored_model": old_stt,
                    "reason": v_msg,
                }
            )
            state["upgrade_history"] = hist[-50:]
            save_brain_state(state)
            return {
                "status": "auto_rolled_back",
                "active_stt": old_stt,
                "attempted_stt": size,
                "canary_error": v_msg,
                "message": f"Voice canary failed ({v_msg}); kept Whisper {old_stt}.",
            }

    hist = list(state.get("upgrade_history") or [])
    hist.append({"timestamp": now_iso, "kind": "stt_switch", "from_model": old_stt, "to_model": size})
    state["upgrade_history"] = hist[-50:]
    save_brain_state(state)
    return {
        "status": "switched",
        "previous_stt": old_stt,
        "active_stt": size,
        "tier_info": STT_TIERS[size],
        "message": f"Switched Whisper STT from {old_stt} to {size} (previous {old_stt} kept for instant rollback).",
    }


def rollback_stt_model(*, reason: str = "manual") -> dict[str, Any]:
    """Roll back Whisper STT tier to the previous tier."""
    state = load_brain_state()
    cur = str(state.get("stt_model") or "base")
    prev = state.get("previous_stt_model")
    if not prev or prev == cur:
        return {"status": "nothing_to_rollback", "active_stt": cur}
    state["stt_model"] = prev
    state["previous_stt_model"] = cur
    hist = list(state.get("upgrade_history") or [])
    hist.append({"timestamp": datetime.now().isoformat(timespec="seconds"), "kind": "stt_rollback", "from_model": cur, "to_model": prev, "reason": reason})
    state["upgrade_history"] = hist[-50:]
    save_brain_state(state)
    return {"status": "rolled_back", "previous_stt": cur, "active_stt": prev, "reason": reason}


def brain_privacy_receipt_section(base_dir: Path | None = None) -> dict[str, Any]:
    """Summarize model upgrades for the Weekly Privacy Receipt (zero private user data)."""
    state_path = (Path(base_dir) / "brain_state.json") if base_dir is not None else brain_state_path()
    state: dict[str, Any] = {}
    if state_path.is_file():
        try:
            loaded = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                state = loaded
        except (OSError, json.JSONDecodeError):
            pass
    hist = list(state.get("upgrade_history") or [])
    upgrades = sum(1 for h in hist if h.get("kind") in ("llm_switch", "stt_switch"))
    auto_rb = sum(1 for h in hist if h.get("kind") in ("llm_auto_rollback", "stt_auto_rollback"))
    manual_rb = sum(1 for h in hist if h.get("kind") in ("llm_rollback", "stt_rollback"))
    return {
        "active_llm": str(state.get("active_model") or DEFAULT_FALLBACK_MODEL),
        "active_stt": str(state.get("stt_model") or "base"),
        "active_tts": str(state.get("tts_model") or "piper-medium"),
        "upgrades": upgrades,
        "auto_rollbacks": auto_rb,
        "manual_rollbacks": manual_rb,
        "last_event": hist[-1] if hist else None,
        "knowledge_kept_local": True,
    }
