"""Game resolution, store plugins (Steam, GOG/Heroic, Epic/Heroic, Lutris), ProtonDB lookup, and hardware fit.

Note: No game store (Steam, Heroic, Lutris) is pre-installed in SiOS.
Each store is installed on demand by the Goal Engine only when the user asks for a game on that store.
"""

from __future__ import annotations

import difflib
import json
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass, field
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
    source: str = "offline_catalog"  # "steam_api" | "lutris_api" | "offline_catalog"
    linux_supported: bool = True
    anti_cheat_note: str = ""
    cloud_alternatives: list[str] = field(default_factory=list)

    def install_uri(self) -> str:
        if self.store == "steam":
            return f"steam://install/{self.appid}"
        if self.store in {"gog", "epic"}:
            return f"heroic://install/{self.store}/{self.appid}"
        if self.store == "lutris":
            return f"lutris://install/{self.appid}"
        return f"{self.store}://install/{self.appid}"

    def launch_uri(self) -> str:
        if self.store == "steam":
            return f"steam://rungameid/{self.appid}"
        if self.store in {"gog", "epic"}:
            return f"heroic://launch/{self.store}/{self.appid}"
        if self.store == "lutris":
            return f"lutris:rungame/{self.appid}"
        return f"{self.store}://launch/{self.appid}"

    def cli_install_cmd(self) -> list[str]:
        """Optional bundled CLI command (legendary/gogdl inside Heroic, or lutris CLI)."""
        if self.store == "epic":
            return ["flatpak", "run", "--command=legendary", "com.heroicgameslauncher.hgl", "install", self.appid]
        if self.store == "gog":
            return ["flatpak", "run", "--command=gogdl", "com.heroicgameslauncher.hgl", "download", self.appid]
        if self.store == "lutris":
            return ["lutris", f"lutris://install/{self.appid}"]
        return ["steam", self.install_uri()]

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

OFFLINE_GOG_CATALOG: dict[str, GameInfo] = {
    "cyberpunk 2077": GameInfo("Cyberpunk 2077", "gog", "1423049311", False, "gold", 70.0, 12, 16, 6, 8, 4),
    "the witcher 3": GameInfo("The Witcher 3: Wild Hunt", "gog", "1207664643", False, "platinum", 50.0, 8, 16, 2, 6, 4),
    "baldur's gate 3": GameInfo("Baldur's Gate 3", "gog", "1456460669", False, "gold", 150.0, 8, 16, 4, 8, 4),
    "control": GameInfo("Control Ultimate Edition", "gog", "1639923500", False, "gold", 42.0, 8, 16, 4, 6, 4),
    "disco elysium": GameInfo("Disco Elysium - The Final Cut", "gog", "1771589310", False, "platinum", 20.0, 4, 8, 1, 2, 2),
    "heroes of might and magic 3": GameInfo("Heroes of Might and Magic 3: Complete", "gog", "1207658787", False, "platinum", 1.5, 2, 4, 0, 1, 1),
}

OFFLINE_EPIC_CATALOG: dict[str, GameInfo] = {
    "fortnite": GameInfo(
        "Fortnite",
        "epic",
        "Fortnite",
        False,
        "borked",
        60.0,
        8,
        16,
        2,
        4,
        4,
        linux_supported=False,
        anti_cheat_note=(
            "Fortnite is not supported natively on Linux because Epic Games blocks Linux/Proton "
            "in Easy Anti-Cheat / BattlEye."
        ),
        cloud_alternatives=[
            "Play Fortnite in your browser via NVIDIA GeForce NOW (https://play.geforcenow.com)",
            "Play Fortnite via Xbox Cloud Gaming in your browser (https://www.xbox.com/play)",
        ],
    ),
    "rocket league": GameInfo("Rocket League", "epic", "Sugar", False, "platinum", 25.0, 4, 8, 2, 4, 2),
    "alan wake 2": GameInfo("Alan Wake 2", "epic", "dc9d2e595d0e4650b35d659f90d41059", False, "gold", 90.0, 16, 16, 6, 8, 6),
    "control": GameInfo("Control", "epic", "Calluna", False, "gold", 42.0, 8, 16, 4, 6, 4),
    "fall guys": GameInfo("Fall Guys", "epic", "0a2d9f6403244d12969e11da6713137b", False, "gold", 8.0, 8, 8, 2, 4, 4),
}

OFFLINE_LUTRIS_CATALOG: dict[str, GameInfo] = {
    "diablo iv": GameInfo("Diablo IV", "lutris", "diablo-iv", False, "gold", 90.0, 8, 16, 4, 8, 4),
    "diablo 4": GameInfo("Diablo IV", "lutris", "diablo-iv", False, "gold", 90.0, 8, 16, 4, 8, 4),
    "world of warcraft": GameInfo("World of Warcraft", "lutris", "world-of-warcraft", False, "platinum", 120.0, 8, 16, 3, 8, 4),
    "wow": GameInfo("World of Warcraft", "lutris", "world-of-warcraft", False, "platinum", 120.0, 8, 16, 3, 8, 4),
    "overwatch 2": GameInfo("Overwatch 2", "lutris", "overwatch-2", False, "gold", 50.0, 6, 8, 2, 4, 4),
    "assassin's creed mirage": GameInfo("Assassin's Creed Mirage", "lutris", "assassins-creed-mirage", False, "gold", 40.0, 8, 16, 4, 8, 4),
    "battle.net": GameInfo("Battle.net", "lutris", "battlenet", False, "platinum", 2.0, 4, 8, 1, 2, 2),
    "league of legends": GameInfo(
        "League of Legends",
        "lutris",
        "league-of-legends",
        False,
        "borked",
        25.0,
        4,
        8,
        1,
        2,
        2,
        linux_supported=False,
        anti_cheat_note="League of Legends requires Riot Vanguard kernel anti-cheat, which does not run on Linux.",
        cloud_alternatives=[
            "Play Dota 2 natively on Linux via Steam",
            "Use Windows dual-boot if you specifically need Vanguard games",
        ],
    ),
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
    "фортнайт": "fortnite",
    "диабло": "diablo iv",
    "диабло 4": "diablo iv",
    "diablo": "diablo iv",
    "homm3": "heroes of might and magic 3",
    "lol": "league of legends",
}


def _lookup_in_catalog(query: str, catalog: dict[str, GameInfo]) -> GameInfo | None:
    q = query.strip().lower()
    if q in GAME_ALIASES:
        q = GAME_ALIASES[q]
    if q in catalog:
        return catalog[q]
    for key, info in catalog.items():
        if len(q) >= 4 and (q in key or key in q):
            return info
    candidates = list(catalog.keys()) + [k for k, v in GAME_ALIASES.items() if v in catalog]
    matches = difflib.get_close_matches(q, candidates, n=1, cutoff=0.68)
    if matches:
        key = GAME_ALIASES.get(matches[0], matches[0])
        return catalog.get(key)
    return None


class GameStorePlugin:
    """Clean plugin interface for game stores (Steam, GOG/Heroic, Epic/Heroic, Lutris)."""

    store_id: str = "base"
    display_name: str = "Base Store"
    implemented: bool = False

    def _http_json(self, url: str, timeout: float = 3.5) -> dict[str, Any] | None:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "SiOS-GoalEngine/0.7"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8", errors="replace"))
        except (OSError, urllib.error.URLError, json.JSONDecodeError, ValueError):
            return None

    def resolve(self, query: str, *, online: bool = False) -> GameInfo | None:
        return None


class SteamStorePlugin(GameStorePlugin):
    store_id = "steam"
    display_name = "Steam"
    implemented = True

    def _lookup_offline(self, query: str) -> GameInfo | None:
        return _lookup_in_catalog(query, OFFLINE_STEAM_CATALOG)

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
    implemented = True

    def resolve(self, query: str, *, online: bool = False) -> GameInfo | None:
        return _lookup_in_catalog(query, OFFLINE_GOG_CATALOG)


class EpicStorePlugin(GameStorePlugin):
    store_id = "epic"
    display_name = "Epic Games (via Heroic)"
    implemented = True

    def resolve(self, query: str, *, online: bool = False) -> GameInfo | None:
        return _lookup_in_catalog(query, OFFLINE_EPIC_CATALOG)


class LutrisStorePlugin(GameStorePlugin):
    store_id = "lutris"
    display_name = "Lutris"
    implemented = True

    def resolve(self, query: str, *, online: bool = False) -> GameInfo | None:
        offline = _lookup_in_catalog(query, OFFLINE_LUTRIS_CATALOG)
        if not online:
            return offline
        encoded = urllib.parse.quote(query.strip())
        data = self._http_json(f"https://lutris.net/api/games?search={encoded}")
        results = (data or {}).get("results") or []
        if not results:
            return offline
        top = results[0]
        slug = str(top.get("slug") or "")
        name = str(top.get("name") or query)
        if not slug:
            return offline
        return GameInfo(
            name=name,
            store="lutris",
            appid=slug,
            native_linux=False,
            protondb_tier="gold",
            disk_gb=offline.disk_gb if offline else 40.0,
            source="lutris_api",
        )


STORE_PLUGINS: list[GameStorePlugin] = [
    SteamStorePlugin(),
    GogStorePlugin(),
    EpicStorePlugin(),
    LutrisStorePlugin(),
]

_PLUGINS_BY_ID: dict[str, GameStorePlugin] = {p.store_id: p for p in STORE_PLUGINS}


def find_matching_games(query: str, *, online: bool = False) -> list[GameInfo]:
    """Return all store matches for a game query across implemented store plugins."""
    found: list[GameInfo] = []
    for plugin in STORE_PLUGINS:
        if plugin.implemented:
            info = plugin.resolve(query, online=online)
            if info is not None:
                found.append(info)
    return found


def resolve_game(
    query: str,
    *,
    preferred_store: str | None = None,
    online: bool = False,
) -> GameInfo | None:
    if preferred_store:
        pref = preferred_store.strip().lower()
        for key in ("steam", "gog", "epic", "lutris"):
            if key in pref:
                plugin = _PLUGINS_BY_ID.get(key)
                if plugin and plugin.implemented:
                    found = plugin.resolve(query, online=online)
                    if found is not None:
                        return found
                break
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
    all_keys = (
        set(OFFLINE_STEAM_CATALOG)
        | set(OFFLINE_GOG_CATALOG)
        | set(OFFLINE_EPIC_CATALOG)
        | set(OFFLINE_LUTRIS_CATALOG)
    )
    if q in GAME_ALIASES or q in all_keys:
        return True
    if any(q in k or k in q for k in all_keys if len(q) >= 4):
        return True
    candidates = list(all_keys) + list(GAME_ALIASES.keys())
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
