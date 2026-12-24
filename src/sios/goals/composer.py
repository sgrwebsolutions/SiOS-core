"""LLM Composer hook: compose a safe declarative recipe when no builtin provider exists.

Safety invariants:
1. Composed recipes may ONLY use COMPOSER_ALLOWED_ACTIONS (whitelisted safe primitives).
2. Every composed recipe is validated with validate_goal_recipe().
3. Every composed recipe is dry-run in an isolated sandbox (SimulatedGoalSystem) first.
4. Every composed recipe requires explicit user confirmation (risk_level='confirm').
5. A composed recipe is saved to learned_goal_recipes.json ONLY after the end-state probe passes.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from sios.goals.schema import (
    COMPOSER_ALLOWED_ACTIONS,
    CapabilityRecipe,
    validate_goal_recipe,
)
from sios.goals.system import SimulatedGoalSystem
from sios.paths import ensure_home, sios_home


def learned_recipes_path() -> Path:
    ensure_home()
    return sios_home() / "learned_goal_recipes.json"


def load_learned_recipes() -> dict[str, CapabilityRecipe]:
    path = learned_recipes_path()
    if not path.is_file():
        return {}
    out: dict[str, CapabilityRecipe] = {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        for item in (raw if isinstance(raw, list) else []):
            ok, _ = validate_goal_recipe(item)
            if ok:
                rec = CapabilityRecipe.from_dict(item)
                out[rec.id] = rec
    except (OSError, json.JSONDecodeError, ValueError):
        pass
    return out


def save_learned_recipe(recipe: CapabilityRecipe) -> Path:
    ok, err = validate_goal_recipe(recipe.to_dict())
    if not ok:
        raise ValueError(f"Refusing to save invalid learned recipe: {err}")
    existing = load_learned_recipes()
    existing[recipe.id] = recipe
    path = learned_recipes_path()
    tmp = path.with_suffix(".tmp")
    tmp.write_text(
        json.dumps([r.to_dict() for r in existing.values()], indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    os.replace(tmp, path)
    return path


def _extract_json_object(text: str) -> dict[str, Any] | None:
    text = (text or "").strip()
    try:
        obj = json.loads(text)
        return obj if isinstance(obj, dict) else None
    except json.JSONDecodeError:
        pass
    m = re.search(r"\{[\s\S]*\}", text)
    if not m:
        return None
    try:
        obj = json.loads(m.group(0))
        return obj if isinstance(obj, dict) else None
    except json.JSONDecodeError:
        return None


def sandbox_dry_run_recipe(recipe: CapabilityRecipe) -> tuple[bool, str]:
    """Dry-run a composed recipe in a throwaway SimulatedGoalSystem sandbox."""
    sandbox = SimulatedGoalSystem(persist=False)
    ok, detail, _ = sandbox.execute_action(recipe.action, recipe.params)
    return ok, detail


def compose_recipe(
    capability: str,
    goal_text: str,
    *,
    llm_backend: Any | None = None,
) -> tuple[CapabilityRecipe | None, str]:
    """Ask the local LLM to compose a safe declarative recipe from whitelisted primitives."""
    if llm_backend is None:
        from sios.llm import select_backend

        llm_backend = select_backend()

    prompt = (
        "Compose ONE JSON recipe object for SiOS Goal Engine.\n"
        f"Missing capability: {capability}\n"
        f"User goal: {goal_text}\n"
        f"Allowed actions ONLY: {', '.join(COMPOSER_ALLOWED_ACTIONS)}\n"
        "Required keys: id, capability, title, working_text, action, params.\n"
        "Return ONLY valid JSON."
    )
    try:
        resp = llm_backend.complete([{"role": "user", "content": prompt}], [])
        raw_text = getattr(resp, "text", "") or ""
    except Exception as exc:
        return None, f"Local composer unavailable ({exc})."

    data = _extract_json_object(raw_text)
    if data is None:
        return None, "Could not parse a structured recipe from the local model."

    data.setdefault("capability", capability)
    data["risk_level"] = "confirm"
    data.setdefault("confirmation_reason", "This step was composed by SiOS for your request and sandbox-tested.")

    if data.get("action") not in COMPOSER_ALLOWED_ACTIONS:
        return None, f"Composed action {data.get('action')!r} is not in the safe primitive whitelist."

    ok, err = validate_goal_recipe(data)
    if not ok:
        return None, f"Composed recipe failed schema validation: {err}"

    recipe = CapabilityRecipe.from_dict(data)
    sb_ok, sb_detail = sandbox_dry_run_recipe(recipe)
    if not sb_ok:
        return None, f"Composed recipe failed sandbox dry-run: {sb_detail}"

    return recipe, "Composed and verified in sandbox."
