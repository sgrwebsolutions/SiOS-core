"""SiOS Model Scout & Evolving Brain (ADR 0021)."""

from sios.brain.ants import ModelFitReport, pull_peer_fit_scores, share_model_fit_score
from sios.brain.catalog import (
    TRUSTED_PUBLISHERS,
    DiscoveryResult,
    ModelCandidate,
    classify_license,
    discover_candidates,
    load_fallback_catalog,
    verify_fallback_catalog,
)
from sios.brain.fit import (
    HardwareFitEstimate,
    estimate_hardware_fit,
    hardware_class_and_bucket,
    rank_candidates_for_hardware,
)
from sios.brain.knowledge import (
    DisabledLoRAHook,
    LoRAAdapterHook,
    reindex_memory_background,
    revalidate_learned_recipes,
)
from sios.brain.manager import (
    brain_status,
    garbage_collect_models,
    pin_model,
    rollback_model,
    scout_models,
    set_auto_switch_policy,
    switch_model,
    tryout_candidate,
    unpin_model,
)
from sios.brain.tryout import (
    SwitchDecision,
    TryoutMetrics,
    build_private_eval_set,
    evaluate_model,
    should_switch,
)

__all__ = [
    "TRUSTED_PUBLISHERS",
    "DiscoveryResult",
    "ModelCandidate",
    "classify_license",
    "discover_candidates",
    "load_fallback_catalog",
    "verify_fallback_catalog",
    "HardwareFitEstimate",
    "estimate_hardware_fit",
    "hardware_class_and_bucket",
    "rank_candidates_for_hardware",
    "TryoutMetrics",
    "SwitchDecision",
    "build_private_eval_set",
    "evaluate_model",
    "should_switch",
    "DisabledLoRAHook",
    "LoRAAdapterHook",
    "reindex_memory_background",
    "revalidate_learned_recipes",
    "ModelFitReport",
    "share_model_fit_score",
    "pull_peer_fit_scores",
    "brain_status",
    "scout_models",
    "tryout_candidate",
    "switch_model",
    "rollback_model",
    "pin_model",
    "unpin_model",
    "set_auto_switch_policy",
    "garbage_collect_models",
]
