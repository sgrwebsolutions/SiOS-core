"""Propose stage: generate rate-limited, idle-gated improvement candidates from signals."""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from sios.ants.comfort_gate import ComfortGate
from sios.config import load_config
from sios.goals.sandbox import check_script_safety
from sios.paths import ensure_home, sios_home
from sios.self_improve.guard import SAFE_TUNING_KEYS
from sios.self_improve.journal import load_improve_settings
from sios.self_improve.observe import PainPoint

CANDIDATE_KINDS = frozenset({
    "recipe",
    "alt_path",
    "config_tweak",
    "lab_patch",
    "skill_patch",
    "model_switch",
    "ants_fix",
})


@dataclass
class ImprovementCandidate:
    id: str
    kind: str
    title: str
    why: str
    fingerprint: str
    source: str = "local"
    files: dict[str, str] = field(default_factory=dict)
    tuning_patch: dict[str, Any] = field(default_factory=dict)
    script_recipe: dict[str, Any] | None = None
    model_target: str | None = None
    ants_packet: dict[str, Any] | None = None
    ants_peer_key: str = ""
    metric_name: str = "score"
    higher_is_better: bool = True
    min_abs_delta: float = 0.05
    min_rel_delta: float = 0.15
    baseline_probe: Callable[[Path], float] | None = field(default=None, repr=False)
    candidate_probe: Callable[[Path], float] | None = field(default=None, repr=False)
    secondary_baseline_probe: Callable[[Path], float] | None = field(default=None, repr=False)
    secondary_candidate_probe: Callable[[Path], float] | None = field(default=None, repr=False)
    secondary_higher_is_better: bool = True
    post_apply_probe: Callable[[], tuple[bool, str]] | None = field(default=None, repr=False)

    def to_serializable(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "title": self.title,
            "why": self.why,
            "fingerprint": self.fingerprint,
            "source": self.source,
            "files": dict(self.files),
            "tuning_patch": dict(self.tuning_patch),
            "script_recipe": self.script_recipe,
            "model_target": self.model_target,
            "metric_name": self.metric_name,
            "higher_is_better": self.higher_is_better,
            "min_abs_delta": self.min_abs_delta,
            "min_rel_delta": self.min_rel_delta,
        }


def _state_path() -> Path:
    ensure_home()
    d = sios_home() / "improve"
    d.mkdir(parents=True, exist_ok=True)
    return d / "state.json"


def _load_state() -> dict[str, Any]:
    p = _state_path()
    if not p.is_file():
        return {"cycle_timestamps": [], "cooldowns": {}}
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(d, dict):
            d.setdefault("cycle_timestamps", [])
            d.setdefault("cooldowns", {})
            return d
    except (OSError, json.JSONDecodeError):
        pass
    return {"cycle_timestamps": [], "cooldowns": {}}


def _save_state(state: dict[str, Any]) -> None:
    p = _state_path()
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, p)


def check_rate_limit(*, now: float | None = None, max_per_hour: int | None = None) -> tuple[bool, str]:
    now = now if now is not None else time.time()
    settings = load_improve_settings()
    limit = max_per_hour if max_per_hour is not None else settings.max_cycles_per_hour
    state = _load_state()
    recent = [ts for ts in state.get("cycle_timestamps", []) if now - float(ts) < 3600.0]
    if len(recent) >= limit:
        return False, f"rate limit reached ({len(recent)}/{limit} improvement cycles in the last hour)"
    return True, ""


def record_cycle_timestamp(*, now: float | None = None) -> None:
    now = now if now is not None else time.time()
    state = _load_state()
    recent = [float(ts) for ts in state.get("cycle_timestamps", []) if now - float(ts) < 3600.0]
    recent.append(now)
    state["cycle_timestamps"] = recent
    _save_state(state)


def is_on_cooldown(fingerprint: str, *, now: float | None = None) -> bool:
    now = now if now is not None else time.time()
    state = _load_state()
    until = float(state.get("cooldowns", {}).get(fingerprint, 0.0))
    return now < until


def set_cooldown(fingerprint: str, *, minutes: int | None = None, now: float | None = None) -> None:
    now = now if now is not None else time.time()
    mins = minutes if minutes is not None else load_improve_settings().cooldown_minutes
    state = _load_state()
    state.setdefault("cooldowns", {})[fingerprint] = now + mins * 60.0
    _save_state(state)


def check_idle_gate(gate: ComfortGate | None = None, *, force: bool = False) -> tuple[bool, str]:
    """Only run background self-improvement when the PC is idle (ComfortGate)."""
    if force:
        return True, "forced by user"
    g = gate or ComfortGate()
    ok = g.can_run_background()
    if not ok:
        return False, "deferred by ComfortGate (PC is busy or comfort budget is tight)"
    return True, "PC is idle and within comfort budget"


def _new_id(prefix: str) -> str:
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{prefix}-{ts}"


def _learned_recipe_path(slug: str) -> str:
    ensure_home()
    safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in slug)[:48] or "recipe"
    return str((sios_home() / "recipes" / "learned" / f"{safe}.json").resolve())


def propose_from_pain_points(
    pain_points: list[PainPoint],
    *,
    incoming_ants_packets: list[tuple[dict[str, Any], str]] | None = None,
    allow_remote: bool | None = None,
    now: float | None = None,
) -> list[ImprovementCandidate]:
    """Generate prioritized ImprovementCandidates from observed pain points.

    Respects local vs connected mode: in local mode, remote/Ants candidates
    are never generated automatically.
    """
    cfg = load_config()
    mode = str(cfg.get("mode", "local"))
    remote_ok = (mode == "connected") if allow_remote is None else allow_remote

    candidates: list[ImprovementCandidate] = []
    for pp in pain_points:
        if is_on_cooldown(pp.fingerprint, now=now):
            continue

        if pp.signal in {"goal_failure", "app_crash"}:
            slug = pp.component.replace(":", "_").replace("/", "_")
            recipe_script = str(pp.meta.get("suggested_script") or "")
            if recipe_script:
                safety = check_script_safety(recipe_script, allow_network=False)
                if not safety.blocked:
                    rec_path = _learned_recipe_path(slug)
                    rec_obj = {
                        "id": f"learned.{slug}",
                        "component": pp.component,
                        "action": "script_recipe",
                        "interpreter": str(pp.meta.get("interpreter") or "python3"),
                        "allow_network": False,
                        "script": recipe_script,
                    }
                    candidates.append(
                        ImprovementCandidate(
                            id=_new_id(f"recipe-{slug[:16]}"),
                            kind="recipe",
                            title=f"Learned sandboxed fix for {pp.component}",
                            why=f"{pp.component} failed {pp.count} times ({pp.sample_error or 'recurring failure'}).",
                            fingerprint=pp.fingerprint,
                            source="local-composer",
                            files={rec_path: json.dumps(rec_obj, indent=2) + "\n"},
                            script_recipe=rec_obj,
                            metric_name="success_rate",
                            higher_is_better=True,
                            min_abs_delta=0.2,
                        )
                    )
                    continue

            alt_strategy = str(pp.meta.get("alt_strategy") or "flatpak_or_portable")
            rec_path = _learned_recipe_path(f"alt_{slug}")
            rec_obj = {
                "id": f"alt.{slug}",
                "component": pp.component,
                "action": "alt_path",
                "preferred_strategy": alt_strategy,
                "fallback_from_error": pp.sample_error,
            }
            candidates.append(
                ImprovementCandidate(
                    id=_new_id(f"alt-{slug[:16]}"),
                    kind="alt_path",
                    title=f"Switch {pp.component} to alternate path ({alt_strategy})",
                    why=f"{pp.component} failed {pp.count} times ({pp.sample_error or 'default path failed'}).",
                    fingerprint=pp.fingerprint,
                    source="local-alt-path",
                    files={rec_path: json.dumps(rec_obj, indent=2) + "\n"},
                    metric_name="success_rate",
                    higher_is_better=True,
                    min_abs_delta=0.2,
                )
            )

        elif pp.signal in {"slow_step", "launch_time", "comfort_breach", "goal_retry"}:
            if pp.component in {"brain", "llm", "local_brain"}:
                candidates.append(
                    ImprovementCandidate(
                        id=_new_id("brain-scout"),
                        kind="model_switch",
                        title="Scout a faster local AI model for this PC",
                        why=f"Local brain had {pp.count} {pp.signal} events (avg {pp.avg_duration_ms or 0:.0f} ms).",
                        fingerprint=pp.fingerprint,
                        source="brain-scout",
                        metric_name="tryout_score",
                        higher_is_better=True,
                        min_abs_delta=0.05,
                    )
                )
            else:
                if pp.signal == "comfort_breach":
                    patch = {"comfort_poll_interval_s": 2.0, "parallel_probes": 1}
                    title = f"Reduce background concurrency for {pp.component}"
                elif pp.signal == "goal_retry":
                    patch = {"goal_retry_backoff_ms": 500, "goal_step_timeout_s": 45}
                    title = f"Tune retry backoff and timeout for {pp.component}"
                else:
                    patch = {"cache_ttl_s": 300, "opener_timeout_s": 15}
                    title = f"Enable caching and faster timeout for {pp.component}"
                patch = {k: v for k, v in patch.items() if k in SAFE_TUNING_KEYS}
                candidates.append(
                    ImprovementCandidate(
                        id=_new_id("tune"),
                        kind="config_tweak",
                        title=title,
                        why=f"{pp.component} triggered {pp.count} {pp.signal} events (avg {pp.avg_duration_ms or 0:.0f} ms).",
                        fingerprint=pp.fingerprint,
                        source="local-tuner",
                        tuning_patch=patch,
                        metric_name="latency_ms",
                        higher_is_better=False,
                        min_abs_delta=50.0,
                        min_rel_delta=0.15,
                    )
                )

    if remote_ok and incoming_ants_packets:
        try:
            from sios.hive import settings as ants_settings

            ants_enabled = ants_settings.get_level() in {"receive", "full"}
        except Exception:
            ants_enabled = False
        if ants_enabled:
            for pkt, peer_key in incoming_ants_packets:
                pid = str(pkt.get("id") or "ants")[:12]
                fp = f"ants:{pid}"
                if is_on_cooldown(fp, now=now):
                    continue
                body = pkt.get("body") or {}
                candidates.append(
                    ImprovementCandidate(
                        id=_new_id(f"ants-{pid}"),
                        kind="ants_fix",
                        title=str(body.get("title") or f"Ants peer improvement {pid}"),
                        why="Received verified improvement from Ants peer network.",
                        fingerprint=fp,
                        source="ants",
                        files=dict(body.get("files") or {}),
                        ants_packet=pkt,
                        ants_peer_key=peer_key,
                        metric_name="score",
                        higher_is_better=True,
                        min_abs_delta=0.05,
                    )
                )

    return candidates
