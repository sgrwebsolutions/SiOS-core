"""Local opener recipes, and the declarative Hive recipe schema.

A recipe says: for this kind of target, this strategy with these settings
worked, verified on this hardware class. Recipes are data only: a fixed set
of fields, allowed strategy names, package names, and Wine settings from an
allowlist. Nothing in a recipe is ever executed as code or as a command.
"""

from __future__ import annotations

import json
import os
import re
from datetime import date
from pathlib import Path
from typing import Any

from sios.opener.system import opener_dir

STRATEGIES = ("recipe", "installed", "native_package", "equivalent", "wine", "flatpak", "alternative")
WINE_SETTINGS: dict[str, tuple[str, ...]] = {
    "arch": ("win32", "win64"),
    "windows_version": ("win7", "win10", "win11"),
}
TARGET_KINDS = (
    "windows_exe", "windows_msi", "macos_dmg", "macos_pkg", "macos_app", "appimage", "deb", "rpm",
    "flatpakref", "linux_elf", "shell_script", "pdf", "text", "office", "image", "audio", "video",
    "archive", "folder", "web_link", "unknown", "app",
)
RECIPE_FIELDS = {"target", "target_kind", "strategy", "package", "wine", "alternative", "verified_tier", "title"}
_KEY = re.compile(r"^(app|[a-z_]+):[a-z0-9+#. _-]{0,64}$")
_PKG = re.compile(r"^[a-z0-9][a-z0-9.+_-]{0,80}$")


def validate_recipe(body: Any, check_repo: bool = True) -> tuple[bool, str]:
    if not isinstance(body, dict):
        return False, "recipe is not an object"
    extra = set(body) - RECIPE_FIELDS
    if extra:
        return False, "unexpected recipe fields: " + ", ".join(sorted(extra))
    target = body.get("target")
    if not isinstance(target, str) or not _KEY.match(target):
        return False, "recipe target is not a valid key"
    if body.get("target_kind") not in TARGET_KINDS:
        return False, "unknown target kind"
    strategy = body.get("strategy")
    if strategy not in STRATEGIES or strategy == "recipe":
        return False, "strategy is not allowed"
    package = body.get("package", "")
    if package:
        if not isinstance(package, str) or not _PKG.match(package):
            return False, "package name is not valid"
        if check_repo and not package_in_repo(package):
            return False, f"package {package} is not in the official repository"
    wine = body.get("wine", {})
    if not isinstance(wine, dict):
        return False, "wine settings must be an object"
    for key, value in wine.items():
        if key not in WINE_SETTINGS or value not in WINE_SETTINGS[key]:
            return False, f"wine setting {key}={value!r} is not allowed"
    if strategy == "wine" and body.get("target_kind") not in {"windows_exe", "windows_msi", "app"}:
        return False, "wine recipes are only for Windows programs"
    alt = body.get("alternative", "")
    if not isinstance(alt, str) or len(alt) > 120 or any(c in alt for c in ";|&$`\n"):
        return False, "alternative text is not allowed"
    if body.get("verified_tier", "mid") not in {"weak", "mid", "strong"}:
        return False, "unknown hardware class"
    if not isinstance(body.get("title", ""), str) or len(body.get("title", "")) > 120:
        return False, "title is not allowed"
    return True, ""


def package_in_repo(pkg: str) -> bool:
    from sios.opener.system import get_system

    return get_system().package_available(pkg)


# ---------------------------------------------------------------- local store


def recipes_path() -> Path:
    return opener_dir() / "recipes.json"


def load_recipes() -> dict[str, dict[str, Any]]:
    path = recipes_path()
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except json.JSONDecodeError:
        return {}


def save_recipe(recipe: dict[str, Any]) -> None:
    data = load_recipes()
    data[recipe["target"]] = {**recipe, "saved": date.today().isoformat()}
    tmp = recipes_path().with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, recipes_path())


def forget_recipe(key: str) -> None:
    data = load_recipes()
    if key in data:
        del data[key]
        recipes_path().write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def hardware_class() -> str:
    from sios.ants import TIER_FOR_PROFILE
    from sios.config import load_config

    tier = (load_config().get("adaptive") or {}).get("tier")
    if not tier:
        try:
            from sios.hardware import classify_tier, detect_hardware

            tier = classify_tier(detect_hardware())
        except Exception:
            tier = "standard"
    return TIER_FOR_PROFILE.get(str(tier), "mid")
