"""Per-game fix recipes (launch options, env vars, winetricks) via the Self-Improvement Loop (ADR 0065)."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

from sios.paths import sios_home
from sios.self_improve.apply import rollback_last_improvement
from sios.self_improve.loop import SelfImprovementLoop
from sios.self_improve.propose import ImprovementCandidate


@dataclass
class GameFixRecipe:
    game_slug: str
    game_name: str
    proton_version: str
    translator: str
    launch_options: str
    env_vars: dict[str, str] = field(default_factory=dict)
    winetricks: list[str] = field(default_factory=list)
    shader_cache_dir: str = ""
    version: int = 1
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "GameFixRecipe":
        return cls(**data)


import re as _re

_SAFE_SLUG_RE = _re.compile(r"^[a-z0-9_-]{1,64}$")
_DANGEROUS_LAUNCH_RE = _re.compile(r"[;&|\x60$\n\r]")
_FORBIDDEN_ENV_KEYS = frozenset({"LD_PRELOAD", "LD_LIBRARY_PATH", "LD_AUDIT", "PATH", "BASH_ENV", "ENV", "PYTHONSTARTUP"})


def sanitize_game_slug(game_slug: str) -> str:
    slug = _re.sub(r"[^a-z0-9_-]+", "_", (game_slug or "").strip().lower()).strip("_")[:64]
    if not slug or not _SAFE_SLUG_RE.match(slug):
        raise ValueError(f"Invalid game slug: {game_slug!r}")
    return slug


def validate_game_recipe_security(recipe: "GameFixRecipe") -> tuple[bool, str]:
    sanitize_game_slug(recipe.game_slug)
    if _DANGEROUS_LAUNCH_RE.search(recipe.launch_options or ""):
        return False, "Unsafe shell metacharacter in launch_options"
    for k, v in (recipe.env_vars or {}).items():
        if str(k).upper() in _FORBIDDEN_ENV_KEYS:
            return False, f"Forbidden env var in game recipe: {k}"
        if _DANGEROUS_LAUNCH_RE.search(str(v)):
            return False, f"Unsafe value in env var {k}"
    return True, "ok"


def game_recipe_path(game_slug: str, home: Path | None = None) -> Path:
    base = Path(home) if home is not None else sios_home()
    safe = sanitize_game_slug(game_slug)
    return base / "recipes" / "learned" / f"game_{safe}.json"


def load_game_fix_recipe(game_slug: str, home: Path | None = None) -> GameFixRecipe | None:
    p = game_recipe_path(game_slug, home=home)
    if not p.is_file():
        return None
    try:
        return GameFixRecipe.from_dict(json.loads(p.read_text(encoding="utf-8")))
    except Exception:
        return None


def apply_game_fix_recipe(
    recipe: GameFixRecipe,
    *,
    home: Path | None = None,
    baseline_probe: Callable[[Path], float] | None = None,
    candidate_probe: Callable[[Path], float] | None = None,
    extra_health_check: Callable[[], tuple[bool, str]] | None = None,
    trials: int = 3,
) -> dict[str, Any]:
    """Test a per-game fix recipe in isolation, measure it, apply via SelfImprovementLoop, or reject/rollback."""
    target = game_recipe_path(recipe.game_slug, home=home)
    loop = SelfImprovementLoop(home=home, trials=trials)

    def _default_base(_d: Path) -> float:
        return 0.0

    def _default_cand(_d: Path) -> float:
        # Validate recipe JSON structure and non-empty launch options / translator
        return 1.0 if (recipe.launch_options and recipe.proton_version and recipe.translator) else 0.0

    cand = ImprovementCandidate(
        id=f"game-fix-{recipe.game_slug}-v{recipe.version}",
        kind="recipe_add",
        title=f"Per-game fix for {recipe.game_name} ({recipe.proton_version} / {recipe.translator})",
        why=recipe.notes or f"Optimize launch options, env vars, and winetricks for {recipe.game_name}.",
        fingerprint=f"game_fix:{recipe.game_slug}:v{recipe.version}",
        files={str(target): json.dumps(recipe.to_dict(), indent=2) + "\n"},
        metric_name="game_launch_readiness",
        higher_is_better=True,
        baseline_probe=baseline_probe or _default_base,
        candidate_probe=candidate_probe or _default_cand,
    )
    res = loop.evaluate_and_apply(cand, extra_health_check=extra_health_check)
    return {
        "ok": res.status == "applied",
        "status": res.status,
        "reason": res.reason,
        "recipe_path": str(target),
        "snapshot_id": res.apply.snapshot_id if res.apply else None,
        "rewind_snapshot_id": (res.apply.details or {}).get("rewind_snapshot_id", "") if res.apply else "",
    }


def rollback_game_fix_recipe() -> tuple[bool, str]:
    """Roll back the last applied per-game fix recipe."""
    return rollback_last_improvement()
