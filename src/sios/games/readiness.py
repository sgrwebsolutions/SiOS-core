"""Game readiness flow (drivers, disk, controller, store choice), .exe routing, and Privacy Receipt (ADR 0065)."""

from __future__ import annotations

import json
import os
import re
import shutil
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

from sios.games.compat import (
    AntiCheatReport,
    CompatLayerChoice,
    GameCompatEntry,
    check_anti_cheat,
    lookup_game_compat,
    select_compat_layer,
)
from sios.games.recipes import load_game_fix_recipe
from sios.hardware import HardwareProfile, detect_hardware
from sios.paths import sios_home

STORE_PACKAGES: dict[str, dict[str, Any]] = {
    "steam": {"display": "Steam", "preinstalled": False, "install_method": "on_demand_apt_or_flatpak"},
    "gog": {"display": "Heroic Games Launcher (GOG)", "preinstalled": False, "install_method": "on_demand_flatpak"},
    "epic": {"display": "Heroic Games Launcher (Epic)", "preinstalled": False, "install_method": "on_demand_flatpak"},
    "lutris": {"display": "Lutris", "preinstalled": False, "install_method": "on_demand_apt_or_flatpak"},
}

READY_PROMPTS: dict[str, str] = {
    "en": "Everything is ready. You wanna play now?",
    "fr": "Tout est prêt. Tu veux jouer maintenant ?",
    "ru": "Всё готово. Хочешь поиграть сейчас?",
}


@dataclass
class ReadinessReport:
    ok: bool
    game_name: str
    store: str
    needs_store_choice: bool
    available_stores: list[str]
    store_question: str
    anti_cheat: dict[str, Any]
    drivers: dict[str, Any]
    disk: dict[str, Any]
    controller: dict[str, Any]
    compat_layer: dict[str, Any] | None
    recipe_applied: bool
    ready_prompt: str
    weak_pc_warning: str = ""
    network_used: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _default_driver_probe(hw: HardwareProfile) -> dict[str, Any]:
    gpu = hw.gpus[0] if hw.gpus else None
    vendor = (gpu.vendor if gpu else "none").lower()
    icd_dir = Path("/usr/share/vulkan/icd.d")
    icds = sorted(p.name for p in icd_dir.glob("*.json")) if icd_dir.is_dir() else []
    has_lavapipe = any("lvp" in n.lower() for n in icds)
    if vendor == "nvidia":
        driver = "nvidia-vulkan"
    elif vendor in ("amd", "intel"):
        driver = "mesa-vulkan"
    else:
        driver = "lavapipe" if has_lavapipe else "software-wined3d"
    return {
        "ok": True,
        "gpu_vendor": vendor,
        "gpu_name": gpu.name if gpu else "none",
        "driver": driver,
        "vulkan_icds": icds,
        "has_hardware_vulkan": vendor in ("nvidia", "amd", "intel"),
    }


def _default_controller_probe() -> dict[str, Any]:
    found: list[str] = []
    dev_input = Path("/dev/input")
    if dev_input.is_dir():
        for p in sorted(dev_input.glob("js*")):
            found.append(p.name)
    return {
        "detected": bool(found),
        "devices": found,
        "note": f"Controller ready ({', '.join(found)})" if found else "No gamepad plugged in (keyboard & mouse ready).",
    }


def _record_games_state(entry: GameCompatEntry, store: str, network_used: bool) -> None:
    try:
        st_path = sios_home() / "games" / "state.json"
        st_path.parent.mkdir(parents=True, exist_ok=True)
        data: dict[str, Any] = {"stores_requested": [], "online_lookups": 0, "games_checked": []}
        if st_path.is_file():
            loaded = json.loads(st_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data.update(loaded)
        if store and store not in data["stores_requested"]:
            data["stores_requested"].append(store)
        if network_used:
            data["online_lookups"] = int(data.get("online_lookups", 0)) + 1
        if entry.slug not in data["games_checked"]:
            data["games_checked"].append(entry.slug)
        st_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    except Exception:
        pass


def check_game_readiness(
    game_query: str,
    hw: HardwareProfile | None = None,
    *,
    store: str | None = None,
    free_disk_gb: float | None = None,
    controller_probe: Callable[[], dict[str, Any]] | None = None,
    driver_probe: Callable[[HardwareProfile], dict[str, Any]] | None = None,
    online_protondb: bool = False,
    http_get: Callable[[str], Any] | None = None,
    lang: str = "en",
) -> ReadinessReport:
    """Full readiness check: anti-cheat -> store choice -> drivers -> disk -> controller -> compat layer."""
    hw = hw or detect_hardware()
    entry, meta = lookup_game_compat(game_query, online=online_protondb, http_get=http_get)
    if entry is None:
        return ReadinessReport(
            ok=False,
            game_name=game_query,
            store="",
            needs_store_choice=False,
            available_stores=[],
            store_question="",
            anti_cheat={"blocked": False},
            drivers={},
            disk={"ok": False},
            controller={},
            compat_layer=None,
            recipe_applied=False,
            ready_prompt=f"I couldn't find '{game_query}' in the game catalog yet.",
        )

    ac: AntiCheatReport = check_anti_cheat(entry, lang=lang)
    if ac.blocked:
        return ReadinessReport(
            ok=False,
            game_name=entry.name,
            store="",
            needs_store_choice=False,
            available_stores=list(entry.stores),
            store_question="",
            anti_cheat=ac.to_dict(),
            drivers={},
            disk={"ok": True, "needed_gb": entry.disk_gb},
            controller={},
            compat_layer=None,
            recipe_applied=False,
            ready_prompt=ac.message,
            network_used=bool(meta.get("network_used")),
        )

    # Ambiguous store check: ask user which store instead of guessing or preinstalling
    chosen_store = (store or "").strip().lower()
    if not chosen_store and len(entry.stores) > 1:
        names = [STORE_PACKAGES.get(s, {}).get("display", s) for s in entry.stores]
        if lang == "fr":
            q = f"{entry.name} est disponible sur plusieurs boutiques ({', '.join(names)}). Laquelle préfères-tu ?"
        elif lang == "ru":
            q = f"{entry.name} доступна в нескольких магазинах ({', '.join(names)}). Какой выбрать?"
        else:
            q = f"{entry.name} is available on multiple stores ({', '.join(names)}). Which store do you want to use?"
        return ReadinessReport(
            ok=False,
            game_name=entry.name,
            store="",
            needs_store_choice=True,
            available_stores=list(entry.stores),
            store_question=q,
            anti_cheat=ac.to_dict(),
            drivers={},
            disk={"ok": True, "needed_gb": entry.disk_gb},
            controller={},
            compat_layer=None,
            recipe_applied=False,
            ready_prompt=q,
            network_used=bool(meta.get("network_used")),
        )
    chosen_store = chosen_store or (entry.stores[0] if entry.stores else "steam")

    drivers = (driver_probe or _default_driver_probe)(hw)
    controller = (controller_probe or _default_controller_probe)()

    if free_disk_gb is None:
        try:
            free_disk_gb = round(shutil.disk_usage(sios_home()).free / (1024 ** 3), 1)
        except OSError:
            free_disk_gb = float(hw.storage_free_gb or 0.0)
    needed_gb = round(entry.disk_gb + 5.0, 1)
    disk_ok = free_disk_gb >= needed_gb
    disk_info = {"ok": disk_ok, "free_gb": round(free_disk_gb, 1), "needed_gb": needed_gb}

    compat: CompatLayerChoice = select_compat_layer(entry, hw, lang=lang)
    saved_recipe = load_game_fix_recipe(entry.slug)
    if saved_recipe is not None:
        compat.launch_options = saved_recipe.launch_options
        compat.env_vars.update(saved_recipe.env_vars)

    _record_games_state(entry, chosen_store, bool(meta.get("network_used")))

    prompt = READY_PROMPTS.get(lang, READY_PROMPTS["en"])
    if not disk_ok:
        prompt = f"Need {needed_gb:.1f} GB free disk for {entry.name} (only {free_disk_gb:.1f} GB free)."

    return ReadinessReport(
        ok=disk_ok and bool(drivers.get("ok", True)),
        game_name=entry.name,
        store=chosen_store,
        needs_store_choice=False,
        available_stores=list(entry.stores),
        store_question="",
        anti_cheat=ac.to_dict(),
        drivers=drivers,
        disk=disk_info,
        controller=controller,
        compat_layer=compat.to_dict(),
        recipe_applied=saved_recipe is not None,
        ready_prompt=prompt,
        weak_pc_warning=compat.weak_pc_warning,
        network_used=bool(meta.get("network_used")),
    )


def route_game_exe_installer(
    exe_path: str | Path,
    hw: HardwareProfile | None = None,
    *,
    lang: str = "en",
) -> dict[str, Any]:
    """Route a double-clicked Windows .exe game installer through the Proton/games compatibility path."""
    p = Path(exe_path)
    stem = re.sub(r"(?i)[-_ ]*(setup|installer|install|win64|x64|gog|offline)+", " ", p.stem).strip()
    stem = re.sub(r"[_-]+", " ", stem).strip()
    # Match known game or generic Windows game installer
    entry, _ = lookup_game_compat(stem, online=False)
    if entry is None:
        entry = GameCompatEntry(
            slug=re.sub(r"[^a-z0-9]+", "_", stem.lower()).strip("_") or "windows_game",
            name=stem or p.name,
            stores=["local_exe"],
            native_linux=False,
            protondb_tier="unknown",
            directx_api="dx11",
            preferred_proton="GE-Proton9-22",
            anti_cheat="none",
        )
    ac = check_anti_cheat(entry, lang=lang)
    if ac.blocked:
        return {
            "routed_to_games": True,
            "blocked_by_anticheat": True,
            "game_name": entry.name,
            "message": ac.message,
            "anti_cheat": ac.to_dict(),
        }
    compat = select_compat_layer(entry, hw, lang=lang)
    return {
        "routed_to_games": True,
        "blocked_by_anticheat": False,
        "exe_path": str(p),
        "game_name": entry.name,
        "slug": entry.slug,
        "proton_version": compat.proton_version,
        "translator": compat.translator,
        "performance_tier": compat.performance_tier,
        "shader_cache_dir": compat.shader_cache_dir,
        "env_vars": compat.env_vars,
        "launch_options": compat.launch_options,
        "weak_pc_warning": compat.weak_pc_warning,
        "ready_prompt": READY_PROMPTS.get(lang, READY_PROMPTS["en"]),
    }


def games_privacy_receipt_section(base_dir: Path | None = None) -> dict[str, Any]:
    """Summarize gaming compatibility activity for the Weekly Privacy Receipt (zero private data)."""
    home = Path(base_dir) if base_dir is not None else sios_home()
    st_path = home / "games" / "state.json"
    data: dict[str, Any] = {}
    if st_path.is_file():
        try:
            loaded = json.loads(st_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded
        except (OSError, json.JSONDecodeError):
            pass
    recipes_dir = home / "recipes" / "learned"
    game_recipes = len(list(recipes_dir.glob("game_*.json"))) if recipes_dir.is_dir() else 0
    return {
        "stores_preinstalled": False,
        "stores_requested_on_demand": list(data.get("stores_requested") or []),
        "games_checked_count": len(data.get("games_checked") or []),
        "per_game_fix_recipes": game_recipes,
        "online_protondb_lookups": int(data.get("online_lookups") or 0),
        "telemetry_shared": False,
    }
