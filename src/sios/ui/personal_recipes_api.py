"""Authenticated HTTP API helpers for Personal Plain-English Recipes (ADR 0127)."""

from __future__ import annotations

from pathlib import Path
from typing import Any


def get_recipes_api(base_dir: Path) -> tuple[int, dict[str, Any]]:
    from sios.core.personal_recipes import list_recipes

    return 200, list_recipes(sios_home=base_dir)


def post_recipes_save_api(
    base_dir: Path,
    data: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    from sios.core.personal_recipes import save_recipe

    name = str(data.get("name") or "")
    prompt = str(data.get("prompt") or "")
    description = str(data.get("description") or "")
    res = save_recipe(name, prompt, description=description, sios_home=base_dir)
    return (200 if res.get("ok") else 400), res


def post_recipes_delete_api(
    base_dir: Path,
    data: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    from sios.core.personal_recipes import delete_recipe

    recipe_id = str(data.get("id") or data.get("recipe_id") or data.get("name") or "")
    res = delete_recipe(recipe_id, sios_home=base_dir)
    return (200 if res.get("ok") else 400), res


def post_recipes_run_api(
    base_dir: Path,
    data: dict[str, Any],
    *,
    home_dir: Path | None = None,
) -> tuple[int, dict[str, Any]]:
    from sios.core.personal_recipes import preview_recipe, run_recipe

    recipe_id = str(data.get("id") or data.get("recipe_id") or data.get("name") or "")
    preview_only = bool(data.get("preview"))
    if preview_only:
        res = preview_recipe(recipe_id, sios_home=base_dir, home_dir=home_dir)
        return (200 if res.get("ok") else 400), res
    confirm_token = data.get("confirm_token")
    res = run_recipe(
        recipe_id,
        confirm_token=str(confirm_token) if confirm_token else None,
        sios_home=base_dir,
        home_dir=home_dir,
    )
    return (200 if res.get("ok") else 400), res
