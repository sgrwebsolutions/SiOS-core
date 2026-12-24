"""Game resolution, store plugin interface, ProtonDB lookup, and hardware fit."""

from __future__ import annotations

import difflib
import json
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass
from typing import Any

from sios.hardware import HardwareProfile


@dataclass
class GameInfo:
    name: str
    store: str  # "steam" | "gog" | "epic" | "lutris"
    appid: str
    native_linux: bool = False
    protondb_tier: str = "gold"  # native | platinum | gold | silver | bronze | borked | unknown
    disk_gb: float = 20.0
    min_ram_gb: int = 8
    rec_ram_gb: int = 16
    min_vram_gb: int = 4
    rec_vram_gb: int = 8
    min_cores: int = 4
    source: str = "offline_catalog"  # "steam_api" | "offline_catalog"

    def install_uri(self) -> str:
        if self.store == "steam":
            return f"steam://install/{self.appid}"
        return f"{self.store}://install/{self.appid}"

    def launch_uri(self) -> str:
        if self.store == "steam":
            return f"steam://rungameid/{self.appid}"
        return f"{self.store}://launch/{self.appid}"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class HardwareFit:
    tier: str  # "great" | "playable" | "low" | "struggle"
    message: str
    launch_options: str
    suggest_fsr: bool = False
    proton_version: str = "Proton Experimental"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


OFFLINE_STEAM_CATALOG: dict[str, GameInfo] = {
    "cyberpunk 2077": GameInfo("Cyberpunk 2077", "steam", "1091500", False, "gold", 70.0, 12, 16, 6, 8, 4),
    "elden ring": GameInfo("ELDEN RING", "steam", "1245620", False, "gold", 60.0, 12, 16, 4, 8, 4),
    "counter-strike 2": GameInfo("Counter-Strike 2", "steam", "730", True, "native", 40.0, 8, 16, 2, 4, 4),
    "cs2": GameInfo("Counter-Strike 2", "steam", "730", True, "native", 40.0, 8, 16, 2, 4, 4),
    "dota 2": GameInfo("Dota 2", "steam", "570", True, "native", 35.0, 4, 8, 1, 4, 2),
    "baldur's gate 3": GameInfo("Baldur's Gate 3", "steam", "1086940", False, "gold", 150.0, 8, 16, 4, 8, 4),
    "the witcher 3": GameInfo("The Witcher 3: Wild Hunt", "steam", "292030", False, "platinum", 50.0, 8, 16, 2, 6, 4),
    "gta v": GameInfo("Grand Theft Auto V", "steam", "271590", False, "gold", 110.0, 8, 16, 2, 4, 4),
    "red dead redemption 2": GameInfo("Red Dead Redemption 2", "steam", "1174180", False, "gold", 150.0, 8, 12, 4, 6, 4),
    "stardew valley": GameInfo("Stardew Valley", "steam", "413150", True, "native", 1.0, 2, 4, 0, 1, 1),
    "hades": GameInfo("Hades", "steam", "1145360", False, "platinum", 15.0, 4, 8, 1, 2, 2),
    "hollow knight": GameInfo("Hollow Knight", "steam", "367520", True, "native", 9.0, 4, 8, 1, 2, 2),
    "portal 2": GameInfo("Portal 2", "steam", "620", True, "native", 8.0, 2, 4, 1, 2, 2),
    "half-life 2": GameInfo("Half-Life 2", "steam", "220", True, "native", 7.0, 2, 4, 1, 2, 2),
    "factorio": GameInfo("Factorio", "steam", "427520", True, "native", 5.0, 4, 8, 1, 2, 2),
    "terraria": GameInfo("Terraria", "steam", "105600", True, "native", 1.0, 2, 4, 0, 1, 1),
    "valheim": GameInfo("Valheim", "steam", "892970", True, "native", 2.0, 8, 16, 2, 4, 4),
    "helldivers 2": GameInfo("HELLDIVERS 2", "steam", "553850", False, "gold", 100.0, 8, 16, 4, 8, 4),
    "palworld": GameInfo("Palworld", "steam", "1623730", False, "gold", 40.0, 16, 32, 4, 8, 4),
    "skyrim": GameInfo("The Elder Scrolls V: Skyrim Special Edition", "steam", "489830", False, "gold", 12.0, 8, 16, 2, 4, 4),
    "doom eternal": GameInfo("DOOM Eternal", "steam", "782330", False, "platinum", 80.0, 8, 16, 4, 8, 4),
    "subnautica": GameInfo("Subnautica", "steam", "264710", False, "platinum", 20.0, 8, 16, 2, 4, 4),
    "civilization vi": GameInfo("Sid Meier's Civilization VI", "steam", "289070", True, "native", 17.0, 4, 8, 1, 2, 2),
    "lethal company": GameInfo("Lethal Company", "steam", "1966720", False, "platinum", 2.0, 4, 8, 1, 2, 2),
}

GAME_ALIASES: dict[str, str] = {
    "cyberpunk": "cyberpunk 2077",
    "киберпанк": "cyberpunk 2077",
    "киберпанк 2077": "cyberpunk 2077",
    "bg3": "baldur's gate 3",
    "witcher": "the witcher 3",
    "witcher 3": "the witcher 3",
    "ведьмак": "the witcher 3",
    "ведьмак 3": "the witcher 3",
    "rdr2": "red dead redemption 2",
    "gta 5": "gta v",
    "gta": "gta v",
    "cs": "counter-strike 2",
    "dota": "dota 2",
    "дота": "dota 2",
    "civ 6": "civilization vi",
}


class GameStorePlugin:
    """Clean plugin interface for game stores (Steam now; GOG, Epic/Heroic, Lutris later)."""

    store_id: str = "base"
    display_name: str = "Base Store"
    implemented: bool = False

    def resolve(self, query: str, *, online: bool = False) -> GameInfo | None:
        return None


class SteamStorePlugin(GameStorePlugin):
    store_id = "steam"
    display_name = "Steam"
    implemented = True

    def _http_json(self, url: str, timeout: float = 3.5) -> dict[str, Any] | None:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "SiOS-GoalEngine/0.6"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8", errors="replace"))
        except (OSError, urllib.error.URLError, json.JSONDecodeError, ValueError):
            return None

    def _lookup_offline(self, query: str) -> GameInfo | None:
        q = query.strip().lower()
        if q in GAME_ALIASES:
            q = GAME_ALIASES[q]
        if q in OFFLINE_STEAM_CATALOG:
            return OFFLINE_STEAM_CATALOG[q]
        for key, info in OFFLINE_STEAM_CATALOG.items():
            if q in key or key in q:
                return info
        candidates = list(OFFLINE_STEAM_CATALOG.keys()) + list(GAME_ALIASES.keys())
        matches = difflib.get_close_matches(q, candidates, n=1, cutoff=0.65)
        if matches:
            key = GAME_ALIASES.get(matches[0], matches[0])
            return OFFLINE_STEAM_CATALOG[key]
        return None

    def _fetch_protondb_tier(self, appid: str) -> str | None:
        data = self._http_json(f"https://www.protondb.com/api/v1/reports/summaries/{appid}.json")
        if isinstance(data, dict):
            tier = str(data.get("tier") or "").strip().lower()
            if tier in {"platinum", "gold", "silver", "bronze", "borked"}:
                return tier
        return None

    def resolve(self, query: str, *, online: bool = False) -> GameInfo | None:
        offline = self._lookup_offline(query)
        if not online:
            return offline

        encoded = urllib.parse.quote(query.strip())
        search = self._http_json(
            f"https://store.steampowered.com/api/storesearch/?term={encoded}&l=english&cc=US"
        )
        items = (search or {}).get("items") or []
        if not items:
            return offline

        top = items[0]
        appid = str(top.get("id") or "")
        name = str(top.get("name") or query)
        if not appid:
            return offline

        native_linux = offline.native_linux if offline and offline.appid == appid else False
        details = self._http_json(f"https://store.steampowered.com/api/appdetails?appids={appid}")
        entry = (details or {}).get(appid, {}).get("data") if isinstance(details, dict) else None
        if isinstance(entry, dict):
            platforms = entry.get("platforms") or {}
            native_linux = bool(platforms.get("linux"))

        tier = "native" if native_linux else (self._fetch_protondb_tier(appid) or (offline.protondb_tier if offline else "gold"))
        return GameInfo(
            name=name,
            store="steam",
            appid=appid,
            native_linux=native_linux,
            protondb_tier=tier,
            disk_gb=offline.disk_gb if offline and offline.appid == appid else 30.0,
            min_ram_gb=offline.min_ram_gb if offline and offline.appid == appid else 8,
            rec_ram_gb=offline.rec_ram_gb if offline and offline.appid == appid else 16,
            min_vram_gb=offline.min_vram_gb if offline and offline.appid == appid else 4,
            rec_vram_gb=offline.rec_vram_gb if offline and offline.appid == appid else 8,
            min_cores=offline.min_cores if offline and offline.appid == appid else 4,
            source="steam_api",
        )


class GogStorePlugin(GameStorePlugin):
    store_id = "gog"
    display_name = "GOG (via Heroic)"
    implemented = False


class EpicStorePlugin(GameStorePlugin):
    store_id = "epic"
    display_name = "Epic Games (via Heroic)"
    implemented = False


class LutrisStorePlugin(GameStorePlugin):
    store_id = "lutris"
    display_name = "Lutris"
    implemented = False


STORE_PLUGINS: list[GameStorePlugin] = [
    SteamStorePlugin(),
    GogStorePlugin(),
    EpicStorePlugin(),
    LutrisStorePlugin(),
]


def resolve_game(query: str, *, online: bool = False) -> GameInfo | None:
    for plugin in STORE_PLUGINS:
        if plugin.implemented:
            found = plugin.resolve(query, online=online)
            if found is not None:
                return found
    return None


def looks_like_known_game(query: str) -> bool:
    q = query.strip().lower()
    if not q:
        return False
    if q in GAME_ALIASES or q in OFFLINE_STEAM_CATALOG:
        return True
    if any(q in k or k in q for k in OFFLINE_STEAM_CATALOG if len(q) >= 4):
        return True
    candidates = list(OFFLINE_STEAM_CATALOG.keys()) + list(GAME_ALIASES.keys())
    return bool(difflib.get_close_matches(q, candidates, n=1, cutoff=0.72))


def assess_hardware_fit(game: GameInfo, hw: HardwareProfile) -> HardwareFit:
    """Compare detected CPU/RAM/GPU/VRAM with the game's requirements. Never refuse; warn honestly."""
    ram_gb = hw.ram_mb / 1024.0
    primary_gpu = hw.gpus[0] if hw.gpus else None
    vram_gb = (primary_gpu.memory_mb / 1024.0) if (primary_gpu and primary_gpu.memory_mb) else 0.0
    vendor = primary_gpu.vendor if primary_gpu else "none"

    proton_version = "Native Linux" if game.native_linux else (
        "Proton Experimental" if game.protondb_tier in {"gold", "silver", "bronze", "unknown"} else "Proton 9.0"
    )

    if vendor == "none":
        return HardwareFit(
            tier="struggle",
            message=(
                f"No dedicated GPU detected (RAM {ram_gb:.0f} GB). {game.name} will likely struggle "
                "or run very slowly — I'll still set it up with low-spec launch options."
            ),
            launch_options="gamemoderun PROTON_USE_WINED3D=1 %command%" if not game.native_linux else "gamemoderun %command%",
            suggest_fsr=True,
            proton_version=proton_version,
        )

    if ram_gb >= game.rec_ram_gb and vram_gb >= game.rec_vram_gb and hw.cpu_cores >= game.min_cores:
        return HardwareFit(
            tier="great",
            message=f"{game.name} should run smoothly on high settings ({primary_gpu.name}, {ram_gb:.0f} GB RAM).",
            launch_options="gamemoderun %command%",
            suggest_fsr=False,
            proton_version=proton_version,
        )

    if ram_gb >= game.min_ram_gb and vram_gb >= game.min_vram_gb:
        return HardwareFit(
            tier="playable",
            message=f"{game.name} will run well on medium settings ({primary_gpu.name}, {ram_gb:.0f} GB RAM).",
            launch_options="gamemoderun %command%",
            suggest_fsr=False,
            proton_version=proton_version,
        )

    return HardwareFit(
        tier="low",
        message=(
            f"{game.name} will run on low settings ({primary_gpu.name}, {vram_gb:.0f} GB VRAM, "
            f"{ram_gb:.0f} GB RAM). FSR upscaling is enabled to boost frame rate."
        ),
        launch_options="gamemoderun WINE_FULLSCREEN_FSR=1 WINE_FULLSCREEN_FSR_STRENGTH=2 %command%"
        if not game.native_linux
        else "gamemoderun %command%",
        suggest_fsr=True,
        proton_version=proton_version,
    )
