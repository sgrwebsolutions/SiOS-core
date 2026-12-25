"""SiOS Proton & Games Compatibility (ADR 0065)."""

from sios.games.compat import (
    COMPAT_DATASET,
    AntiCheatReport,
    CompatLayerChoice,
    GameCompatEntry,
    check_anti_cheat,
    export_compat_dataset,
    lookup_game_compat,
    select_compat_layer,
    sign_compat_dataset,
    verify_compat_dataset,
)
from sios.games.readiness import (
    READY_PROMPTS,
    STORE_PACKAGES,
    ReadinessReport,
    check_game_readiness,
    games_privacy_receipt_section,
    route_game_exe_installer,
)
from sios.games.recipes import (
    GameFixRecipe,
    apply_game_fix_recipe,
    game_recipe_path,
    load_game_fix_recipe,
    rollback_game_fix_recipe,
)

__all__ = [
    "COMPAT_DATASET",
    "GameCompatEntry",
    "AntiCheatReport",
    "CompatLayerChoice",
    "export_compat_dataset",
    "sign_compat_dataset",
    "verify_compat_dataset",
    "lookup_game_compat",
    "check_anti_cheat",
    "select_compat_layer",
    "GameFixRecipe",
    "game_recipe_path",
    "load_game_fix_recipe",
    "apply_game_fix_recipe",
    "rollback_game_fix_recipe",
    "STORE_PACKAGES",
    "READY_PROMPTS",
    "ReadinessReport",
    "check_game_readiness",
    "route_game_exe_installer",
    "games_privacy_receipt_section",
]
