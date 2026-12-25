"""SiOS Games End-to-End Flow (ADR 0043)."""

from sios.games.catalog import GAME_CATALOG, FitVerdict, GameEntry, HardwareSnapshot, LaunchRecipe, assess_hardware_fit, resolve_game
from sios.games.pipeline import GameFlowResult, GameLibraryEntry, GameManager, PerformanceProfile, READY_PROMPTS
from sios.games.stores import PREINSTALLED_STORES_DEFAULT, STORE_CLIENTS, load_store_prefs, remember_store_choice, verify_no_stores_preinstalled
