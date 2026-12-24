"""Brain Manager: orchestrates Model Scout discovery, tryout, safe swap, rollback, pinning, and GC.

Persistent state lives in $SIOS_HOME/brain_state.json.
"""

from __future__ import annotations

import json
import os
import shutil
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from sios import journal
from sios.brain.ants import ModelFitReport, pull_peer_fit_scores, share_model_fit_score
from sios.brain.catalog import (
    ModelCandidate,
    discover_candidates,
    load_fallback_catalog,
)
from sios.brain.fit import (
    HardwareFitEstimate,
    estimate_hardware_fit,
    hardware_class_and_bucket,
    rank_candidates_for_hardware,
)
from sios.brain.knowledge import (
    DisabledLoRAHook,
    reindex_memory_background,
    revalidate_learned_recipes,
)
from sios.brain.tryout import (
    SwitchDecision,
    TryoutMetrics,
    evaluate_model,
    should_switch,
)
from sios.config import load_config, update_config
from sios.hardware import HardwareProfile, detect_hardware
from sios.paths import ensure_home, sios_home

DEFAULT_FALLBACK_MODEL = "qwen2.5:0.5b"
DEFAULT_RETENTION_DAYS = 7
DEFAULT_MIN_MARGIN = 5.0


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
        "fallback_model": DEFAULT_FALLBACK_MODEL,
        "pinned_model": None,
        "auto_switch_policy": "ask",  # "ask" | "never_auto"
        "retention_days": DEFAULT_RETENTION_DAYS,
        "min_margin": DEFAULT_MIN_MARGIN,
        "embedding_model": "sios-local-trigram-v1",
        "lora_enabled": False,
        "last_scout_at": None,
        "pending_offer": None,
        "installed_models": {
            DEFAULT_FALLBACK_MODEL: {
                "id": DEFAULT_FALLBACK_MODEL,
                "path": "",
                "fallback": True,
                "installed_at": datetime.now().isoformat(timespec="seconds"),
            }
        },
        "last_candidates": [],
    }


def load_brain_state() -> dict[str, Any]:
    path = brain_state_path()
    state = _default_state()
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                state.update(loaded)
        except (OSError, json.JSONDecodeError):
            pass
    return state


def save_brain_state(state: dict[str, Any]) -> Path:
    path = brain_state_path()
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return path


def brain_status(hw: HardwareProfile | None = None) -> dict[str, Any]:
    hw = hw or detect_hardware()
    state = load_brain_state()
    hw_class, hw_bucket = hardware_class_and_bucket(hw)
    lora = DisabledLoRAHook()
    lora_ok, lora_msg = lora.is_eligible(hw)
    return {
        "active_model": state["active_model"],
        "activated_at": state.get("activated_at"),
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


def scout_models(
    *,
    hw: HardwareProfile | None = None,
    scheduled: bool = False,
    http_get: Callable[[str], Any] | None = None,
    comfort_allows: Callable[[], bool] | None = None,
    ants_log_dir: Path | None = None,
    bypass_ants_gate: bool = False,
) -> dict[str, Any]:
    """Discover and rank candidate models for this PC's hardware and Ants peer scores."""
    hw = hw or detect_hardware()
    state = load_brain_state()
    hw_class, hw_bucket = hardware_class_and_bucket(hw)

    disc = discover_candidates(
        scheduled=scheduled,
        http_get=http_get,
        comfort_allows=comfort_allows,
    )
    peer_scores = pull_peer_fit_scores(
        hw_bucket,
        hw_class=hw_class,
        log_dir=ants_log_dir,
        bypass_gate=bypass_ants_gate,
    )
    ranked = rank_candidates_for_hardware(disc.candidates, hw, ants_scores=peer_scores)

    state["last_scout_at"] = datetime.now().isoformat(timespec="seconds")
    state["last_candidates"] = [
        {"candidate": c.to_dict(), "fit": f.to_dict()} for c, f in ranked[:12]
    ]
    save_brain_state(state)

    return {
        "status": "deferred_comfort" if disc.deferred_comfort else "ok",
        "network_used": disc.network_used,
        "sources_queried": disc.sources_queried,
        "rejected_count": disc.rejected_count,
        "hardware_class": hw_class,
        "hardware_bucket": hw_bucket,
        "peer_scores_used": len(peer_scores),
        "pinned_model": state.get("pinned_model"),
        "notes": disc.notes,
        "ranked": [{"candidate": c.to_dict(), "fit": f.to_dict()} for c, f in ranked],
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

    # Optional download step (uses resumable + SHA-verified models.py fetcher when no custom download_fn)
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

    cand_metrics = evaluate_model(cand.id, backend, candidate=cand, hw=hw)
    cur_raw = state.get("active_metrics")
    cur_metrics = TryoutMetrics(**cur_raw) if isinstance(cur_raw, dict) else None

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


def switch_model(
    model_id: str,
    *,
    metrics: dict[str, Any] | None = None,
    embedding_model: str | None = None,
    force: bool = False,
    comfort_allows: Callable[[], bool] | None = None,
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

    now_iso = datetime.now().isoformat(timespec="seconds")
    state["previous_model"] = old_model
    state["previous_activated_at"] = state.get("activated_at")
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

    # Knowledge transfer: re-index semantic memory if embedding model changed
    reindex_res = None
    if embedding_model and embedding_model != state.get("embedding_model"):
        reindex_res = reindex_memory_background(embedding_model, comfort_allows=comfort_allows).to_dict()
        if reindex_res["status"] == "completed":
            state["embedding_model"] = embedding_model

    # Knowledge transfer: re-validate learned recipes in sandbox dry-run
    recipe_report = revalidate_learned_recipes().to_dict()

    save_brain_state(state)
    update_config(llm_model=model_id)

    try:
        journal.record(
            "config_change",
            f"Switched SiOS brain from {old_model} to {model_id}",
            {"kind": "brain_switch", "old_model": old_model, "new_model": model_id},
        )
    except Exception:
        pass

    return {
        "status": "switched",
        "previous_model": old_model,
        "active_model": model_id,
        "knowledge_preserved": True,
        "reindex": reindex_res,
        "recipe_revalidation": recipe_report,
        "message": f"Switched brain to {model_id}. Previous brain ({old_model}) kept for instant rollback.",
    }


def rollback_model() -> dict[str, Any]:
    """One-command / chat rollback to the previous brain (or bundled tiny fallback)."""
    state = load_brain_state()
    current = str(state["active_model"])
    target = state.get("previous_model") or state.get("fallback_model") or DEFAULT_FALLBACK_MODEL
    if target == current:
        return {"status": "nothing_to_rollback", "active_model": current, "message": f"Already on {current}."}

    state["active_model"] = target
    state["previous_model"] = current
    state["activated_at"] = datetime.now().isoformat(timespec="seconds")
    state["pending_offer"] = None
    save_brain_state(state)
    update_config(llm_model=target)

    try:
        journal.record(
            "config_change",
            f"Rolled back SiOS brain from {current} to {target}",
            {"kind": "brain_rollback", "old_model": current, "new_model": target},
        )
    except Exception:
        pass

    return {
        "status": "rolled_back",
        "previous_model": current,
        "active_model": target,
        "message": f"Rolled back to your previous brain ({target}). All your memory and recipes are intact.",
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
