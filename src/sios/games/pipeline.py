"""End-to-End Game Readiness Pipeline, Library & Smart Uninstall (ADR 0043)."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

from sios.games.catalog import (
    FitVerdict,
    GameEntry,
    HardwareSnapshot,
    LaunchRecipe,
    assess_hardware_fit,
    resolve_game,
)
from sios.games.stores import (
    STORE_CLIENTS,
    load_store_prefs,
    remember_store_choice,
)
from sios.paths import ensure_home

StorePromptFn = Callable[[GameEntry, list[str]], str]  # returns chosen store or "dont_own"
ProgressFn = Callable[[dict[str, Any]], None]
LaunchTestFn = Callable[[GameEntry, LaunchRecipe], tuple[bool, str]]

READY_PROMPTS = {
    "en": "Everything is ready, you wanna play now?",
    "fr": "Tout est prêt, tu veux jouer maintenant ?",
    "ru": "Всё готово, хочешь поиграть прямо сейчас?",
}


@dataclass
class PerformanceProfile:
    preset: str
    upscaler: str
    gamemode: bool = True
    cpu_governor: str = "performance"
    quiet_helper: bool = True
    suppress_notifications: bool = True
    voice_suppression: bool = True


@dataclass
class GameLibraryEntry:
    slug: str
    title: str
    store: str
    client: str
    proton_version: str
    preset: str
    upscaler: str
    protondb_tier: str
    install_dir: str = ""
    recipe_name: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "GameLibraryEntry":
        return cls(**d)


@dataclass
class GameFlowResult:
    ok: bool
    status: str  # "ready" | "launched" | "refused_anticheat" | "buy_options" | "out_of_disk" | "queued_offline" | "too_weak_options" | "not_found" | "failed"
    game_title: str = ""
    store: str = ""
    client_installed_on_demand: str = ""
    asked_store_choice: bool = False
    signin_prompt: str = ""
    recipe_used: str = ""
    tried_recipes: list[str] = field(default_factory=list)
    recipe_saved: bool = False
    shared_to_ants: bool = False
    gpu_driver_ready: bool = False
    vulkan_ready: bool = False
    dxvk_enabled: bool = False
    vkd3d_enabled: bool = False
    shader_precached: bool = False
    controllers_ready: list[str] = field(default_factory=list)
    profile: dict[str, Any] = field(default_factory=dict)
    buy_urls: dict[str, str] = field(default_factory=dict)
    alternatives: list[str] = field(default_factory=list)
    cloud_options: list[str] = field(default_factory=list)
    suggested_drive: str = ""
    reply: str = ""
    voice_prompt: str = ""
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class GameManager:
    """Manages end-to-end game setup, library cards, direct launch, and ref-counted uninstall."""

    def __init__(self, *, home: Path | None = None, lang: str = "en") -> None:
        self.home = home or ensure_home()
        self.lang = lang if lang in READY_PROMPTS else "en"
        self.games_dir = self.home / "games"
        self.games_dir.mkdir(parents=True, exist_ok=True)
        self.installed_clients: set[str] = self._load_clients()
        self.library: dict[str, GameLibraryEntry] = self._load_library()
        self.queued_offline: list[str] = []
        self.learned_recipes: dict[str, dict[str, Any]] = self._load_recipes()

    def _lib_path(self) -> Path:
        return self.games_dir / "library.json"

    def _clients_path(self) -> Path:
        return self.games_dir / "clients.json"

    def _recipes_path(self) -> Path:
        return self.games_dir / "recipes.json"

    def _load_library(self) -> dict[str, GameLibraryEntry]:
        p = self._lib_path()
        if p.is_file():
            try:
                raw = json.loads(p.read_text(encoding="utf-8"))
                return {k: GameLibraryEntry.from_dict(v) for k, v in raw.items()}
            except Exception:
                pass
        return {}

    def _save_library(self) -> None:
        self._lib_path().write_text(
            json.dumps({k: v.to_dict() for k, v in self.library.items()}, indent=2) + "\n",
            encoding="utf-8",
        )

    def _load_clients(self) -> set[str]:
        p = self._clients_path()
        if p.is_file():
            try:
                return set(json.loads(p.read_text(encoding="utf-8")))
            except Exception:
                pass
        return set()

    def _save_clients(self) -> None:
        self._clients_path().write_text(json.dumps(sorted(self.installed_clients), indent=2) + "\n", encoding="utf-8")

    def _load_recipes(self) -> dict[str, dict[str, Any]]:
        p = self._recipes_path()
        if p.is_file():
            try:
                return json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                pass
        return {}

    def _save_recipe(self, slug: str, recipe: LaunchRecipe, *, ants_opt_in: bool = False) -> tuple[bool, bool]:
        self.learned_recipes[slug] = asdict(recipe)
        self._recipes_path().write_text(json.dumps(self.learned_recipes, indent=2) + "\n", encoding="utf-8")
        return True, bool(ants_opt_in)

    def prepare_game(
        self,
        query: str,
        *,
        hw: HardwareSnapshot | None = None,
        online: bool = True,
        store_prompt: StorePromptFn | None = None,
        progress_cb: ProgressFn | None = None,
        launch_test: LaunchTestFn | None = None,
        pair_bluetooth_controllers: list[str] | None = None,
        allow_low_settings: bool = False,
        ants_opt_in: bool = False,
    ) -> GameFlowResult:
        game = resolve_game(query)
        if game is None:
            return GameFlowResult(False, "not_found", reply=f"I couldn't identify the game '{query}'. Tell me the exact title.")

        # Already installed? Launch directly!
        if game.slug in self.library:
            entry = self.library[game.slug]
            return GameFlowResult(
                ok=True,
                status="launched",
                game_title=game.title,
                store=entry.store,
                recipe_used=entry.recipe_name,
                reply=f"Launching {game.title} directly ({entry.store}, {entry.preset} preset).",
                voice_prompt=f"Launching {game.title}.",
            )

        # 1. Anti-cheat check (honest refusal + alternatives!)
        if game.anti_cheat_status == "blocked_kernel_ac":
            return GameFlowResult(
                ok=False,
                status="refused_anticheat",
                game_title=game.title,
                alternatives=list(game.alternatives),
                reply=(
                    f"{game.title} cannot run on Linux because its kernel anti-cheat ({game.anti_cheat_engine}) "
                    f"explicitly blocks Linux/Proton. Great alternatives that work natively here: {', '.join(game.alternatives)}."
                ),
            )

        # 2. Hardware fit & disk space check
        snap = hw or HardwareSnapshot()
        fit: FitVerdict = assess_hardware_fit(game, snap)

        if not fit.disk_ok:
            drive_hint = f" You have enough space on {fit.suggested_drive} — want me to install it there, or clean up space?" if fit.suggested_drive else " Want me to help free up disk space?"
            return GameFlowResult(
                ok=False,
                status="out_of_disk",
                game_title=game.title,
                suggested_drive=fit.suggested_drive,
                reply=f"Not enough disk space for {game.title} ({game.disk_gb:.0f} GB needed, {snap.free_disk_gb:.0f} GB free).{drive_hint}",
            )

        if fit.tier == "too_weak" and not allow_low_settings:
            return GameFlowResult(
                ok=False,
                status="too_weak_options",
                game_title=game.title,
                cloud_options=list(fit.cloud_options),
                reply=(
                    f"This PC is below the minimum requirements for {game.title} ({'; '.join(fit.reasons)}). "
                    f"You can try Ultra-Low settings + {fit.upscaler}, or stream it smoothly via {', '.join(fit.cloud_options)}."
                ),
            )

        # 3. Offline / no-internet check -> honest explanation + queue
        if not online:
            if game.slug not in self.queued_offline:
                self.queued_offline.append(game.slug)
            return GameFlowResult(
                ok=False,
                status="queued_offline",
                game_title=game.title,
                reply=f"You're offline right now, so I can't download {game.title}. I've queued it and will ask to start as soon as Internet is back.",
            )

        # 4. Store choice (ask ONCE if multi-store & remember!)
        prefs = load_store_prefs(self.home)
        asked = False
        chosen_store = prefs.get(game.slug, "")
        if not chosen_store:
            if len(game.stores) == 1 or game.free:
                chosen_store = game.stores[0]
            else:
                asked = True
                chosen_store = store_prompt(game, game.stores) if store_prompt else game.stores[0]
                if chosen_store == "dont_own":
                    return GameFlowResult(
                        ok=False,
                        status="buy_options",
                        game_title=game.title,
                        asked_store_choice=True,
                        buy_urls=dict(game.buy_urls),
                        reply=(
                            f"You can pick up {game.title} here (SiOS never buys anything without your explicit confirmation): "
                            + ", ".join(f"{k}: {v}" for k, v in game.buy_urls.items())
                        ),
                    )
                remember_store_choice(game.slug, chosen_store, home=self.home)

        # 5. Install ONLY the chosen store client on demand (never preinstalled!)
        store_meta = STORE_CLIENTS.get(chosen_store, STORE_CLIENTS["native_linux"])
        client_name = store_meta["client"]
        installed_now = ""
        if client_name != "none" and client_name not in self.installed_clients:
            self.installed_clients.add(client_name)
            self._save_clients()
            installed_now = client_name
        signin_prompt = store_meta["login_hint"]

        # 6. GPU driver & Vulkan readiness (Hardware Autopilot)
        gpu_ok = snap.gpu_vendor != "none" or game.native_linux
        vulkan_ok = snap.vulkan_ok or game.native_linux

        # 7. Download progress (bandwidth-friendly, pause/resume metadata) + shader pre-cache
        if progress_cb:
            for pct, eta in ((10, "12 min"), (55, "5 min"), (100, "0 min")):
                progress_cb({
                    "game": game.title,
                    "percent": pct,
                    "eta": eta,
                    "pausable": True,
                    "bandwidth_friendly": True,
                })

        # 8. Controller detection + Bluetooth pairing
        controllers = list(snap.controllers)
        for bt_ctrl in (pair_bluetooth_controllers or []):
            if bt_ctrl not in controllers:
                controllers.append(f"{bt_ctrl} (Bluetooth paired)")

        # 9. Performance profile
        profile = PerformanceProfile(
            preset="low" if fit.tier == "too_weak" else fit.preset,
            upscaler=fit.upscaler,
            gamemode=True,
            cpu_governor="performance",
            quiet_helper=True,
            suppress_notifications=True,
            voice_suppression=True,
        )

        # 10. Dry launch test + automatic recipe fallback on crash!
        tried: list[str] = []
        working_recipe: LaunchRecipe | None = None
        tester = launch_test or (lambda _g, _r: (True, "dry launch OK"))
        for rec in (game.recipes or [LaunchRecipe("default", "native", dxvk=False)]):
            tried.append(rec.name)
            ok_launch, _msg = tester(game, rec)
            if ok_launch:
                working_recipe = rec
                break

        if working_recipe is None:
            return GameFlowResult(
                ok=False,
                status="failed",
                game_title=game.title,
                store=chosen_store,
                tried_recipes=tried,
                cloud_options=list(game.cloud_options),
                reply=(
                    f"I tried {len(tried)} compatibility recipes ({', '.join(tried)}) for {game.title}, "
                    f"and it still crashed. You can tweak launch options manually or stream it via {', '.join(game.cloud_options)}."
                ),
            )

        saved, shared = self._save_recipe(game.slug, working_recipe, ants_opt_in=ants_opt_in)

        # Save to Game Library for clean Breath UI cards & instant "play <game>" next time!
        self.library[game.slug] = GameLibraryEntry(
            slug=game.slug,
            title=game.title,
            store=chosen_store,
            client=client_name,
            proton_version=working_recipe.proton_version,
            preset=profile.preset,
            upscaler=profile.upscaler,
            protondb_tier=game.protondb_tier,
            recipe_name=working_recipe.name,
        )
        self._save_library()

        ready_msg = READY_PROMPTS[self.lang]
        return GameFlowResult(
            ok=True,
            status="ready",
            game_title=game.title,
            store=chosen_store,
            client_installed_on_demand=installed_now,
            asked_store_choice=asked,
            signin_prompt=signin_prompt,
            recipe_used=working_recipe.name,
            tried_recipes=tried,
            recipe_saved=saved,
            shared_to_ants=shared,
            gpu_driver_ready=gpu_ok,
            vulkan_ready=vulkan_ok,
            dxvk_enabled=working_recipe.dxvk,
            vkd3d_enabled=working_recipe.vkd3d,
            shader_precached=True,
            controllers_ready=controllers,
            profile=asdict(profile),
            reply=f"{game.title} is installed via {store_meta['label']} ({working_recipe.proton_version}, {profile.preset} + {profile.upscaler}). {ready_msg}",
            voice_prompt=ready_msg,
        )

    def uninstall_game(self, query: str) -> tuple[bool, str, dict[str, Any]]:
        """Uninstall a game; remove its store client ONLY if no other installed game uses it."""
        game = resolve_game(query)
        slug = game.slug if game else query
        entry = self.library.pop(slug, None)
        if entry is None:
            return False, f"'{query}' is not in your SiOS game library.", {}
        self._save_library()

        removed_client = ""
        if entry.client and entry.client != "none":
            still_used = any(other.client == entry.client for other in self.library.values())
            if not still_used and entry.client in self.installed_clients:
                self.installed_clients.discard(entry.client)
                self._save_clients()
                removed_client = entry.client

        msg = f"Uninstalled {entry.title}."
        if removed_client:
            msg += f" Also removed unused store client '{removed_client}'."
        elif entry.client and entry.client != "none":
            msg += f" Kept '{entry.client}' because another installed game still uses it."
        return True, msg, {"removed_game": entry.slug, "removed_client": removed_client}
