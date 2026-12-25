"""Multilingual fuzzy game resolution, bundled ProtonDB/anti-cheat snapshot, and hardware fit (ADR 0043)."""

from __future__ import annotations

import difflib
import re
from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass
class LaunchRecipe:
    name: str
    proton_version: str  # e.g. "Proton-GE-9-20", "Proton-Experimental", "native"
    dxvk: bool = True
    vkd3d: bool = False
    launch_options: str = ""
    disable_overlay: bool = False


@dataclass
class GameEntry:
    slug: str
    title: str
    aliases: list[str]
    stores: list[str]  # steam | gog | epic | battlenet | ea | ubisoft | native_linux | free_open_source
    appids: dict[str, str]
    buy_urls: dict[str, str]
    protondb_tier: str  # native | platinum | gold | silver | bronze | borked
    anti_cheat_status: str = "ok"  # ok | blocked_kernel_ac
    anti_cheat_engine: str = ""
    alternatives: list[str] = field(default_factory=list)
    disk_gb: float = 20.0
    min_ram_gb: int = 8
    rec_ram_gb: int = 16
    min_vram_gb: int = 4
    rec_vram_gb: int = 8
    min_cores: int = 4
    free: bool = False
    native_linux: bool = False
    recipes: list[LaunchRecipe] = field(default_factory=list)
    cloud_options: list[str] = field(default_factory=lambda: ["GeForce NOW", "Xbox Cloud Gaming"])

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class HardwareSnapshot:
    cpu_cores: int = 8
    ram_gb: float = 16.0
    gpu_vendor: str = "nvidia"  # nvidia | amd | intel | none
    gpu_name: str = "RTX 3070"
    vram_gb: float = 8.0
    vulkan_ok: bool = True
    free_disk_gb: float = 200.0
    extra_drives: list[dict[str, Any]] = field(default_factory=list)  # [{"mount": "/mnt/games", "free_gb": 500}]
    controllers: list[str] = field(default_factory=list)  # e.g. ["Xbox Wireless Controller"]


@dataclass
class FitVerdict:
    tier: str  # "great" | "playable" | "low" | "too_weak"
    disk_ok: bool
    preset: str  # "high" | "medium" | "low" | "cloud"
    upscaler: str  # "DLSS" | "FSR" | "none"
    reasons: list[str] = field(default_factory=list)
    suggested_drive: str = ""
    cloud_options: list[str] = field(default_factory=list)


# Bundled offline ProtonDB & multi-store snapshot (online fetch optional when Internet allowed)
GAME_CATALOG: list[GameEntry] = [
    GameEntry(
        slug="cyberpunk-2077",
        title="Cyberpunk 2077",
        aliases=["cyberpunk", "cp2077", "cp 2077", "cyberpunk 2077", "киберпанк", "киберпанк 2077"],
        stores=["steam", "gog", "epic"],
        appids={"steam": "1091500", "gog": "1423049311", "epic": "cyberpunk2077"},
        buy_urls={
            "steam": "https://store.steampowered.com/app/1091500",
            "gog": "https://www.gog.com/game/cyberpunk_2077",
            "epic": "https://store.epicgames.com/p/cyberpunk-2077",
        },
        protondb_tier="gold",
        disk_gb=70.0,
        min_ram_gb=12,
        rec_ram_gb=16,
        min_vram_gb=6,
        rec_vram_gb=8,
        min_cores=4,
        recipes=[
            LaunchRecipe("proton-ge-dx12", "Proton-GE-9-20", dxvk=True, vkd3d=True, launch_options="gamemoderun %command% --launcher-skip"),
            LaunchRecipe("proton-exp-no-overlay", "Proton-Experimental", dxvk=True, vkd3d=True, launch_options="gamemoderun %command% --launcher-skip", disable_overlay=True),
            LaunchRecipe("proton-9-safe", "Proton-9.0", dxvk=True, vkd3d=True, launch_options="PROTON_NO_ESYNC=1 %command% --launcher-skip", disable_overlay=True),
        ],
    ),
    GameEntry(
        slug="the-witcher-3",
        title="The Witcher 3: Wild Hunt",
        aliases=["witcher 3", "le witcher 3", "the witcher 3", "wild hunt", "ведьмак 3", "ведьмак"],
        stores=["gog", "steam", "epic"],
        appids={"gog": "1207664643", "steam": "292030", "epic": "witcher3"},
        buy_urls={
            "gog": "https://www.gog.com/game/the_witcher_3_wild_hunt",
            "steam": "https://store.steampowered.com/app/292030",
        },
        protondb_tier="platinum",
        disk_gb=50.0,
        min_ram_gb=8,
        rec_ram_gb=16,
        min_vram_gb=4,
        rec_vram_gb=8,
        min_cores=4,
        recipes=[
            LaunchRecipe("proton-ge-dx11", "Proton-GE-9-20", dxvk=True, vkd3d=False, launch_options="gamemoderun %command% --launcher-skip"),
            LaunchRecipe("proton-exp-dx12", "Proton-Experimental", dxvk=True, vkd3d=True, launch_options="%command% --launcher-skip", disable_overlay=True),
        ],
    ),
    GameEntry(
        slug="gta-v",
        title="Grand Theft Auto V",
        aliases=["gta 5", "gta v", "gtav", "grand theft auto 5", "гта 5"],
        stores=["steam", "epic"],
        appids={"steam": "271590", "epic": "9d2d0eb64d5c44529cece33fe2a46482"},
        buy_urls={"steam": "https://store.steampowered.com/app/271590"},
        protondb_tier="gold",
        disk_gb=110.0,
        min_ram_gb=8,
        rec_ram_gb=16,
        min_vram_gb=4,
        rec_vram_gb=6,
        min_cores=4,
        recipes=[
            LaunchRecipe("proton-ge", "Proton-GE-9-20", dxvk=True, launch_options="gamemoderun %command%"),
            LaunchRecipe("proton-exp", "Proton-Experimental", dxvk=True, disable_overlay=True),
        ],
    ),
    GameEntry(
        slug="counter-strike-2",
        title="Counter-Strike 2",
        aliases=["cs2", "cs 2", "counter strike 2", "counter-strike 2", "кс2", "кс 2"],
        stores=["steam"],
        appids={"steam": "730"},
        buy_urls={"steam": "https://store.steampowered.com/app/730"},
        protondb_tier="native",
        disk_gb=35.0,
        min_ram_gb=8,
        rec_ram_gb=16,
        min_vram_gb=2,
        rec_vram_gb=4,
        min_cores=4,
        free=True,
        native_linux=True,
        recipes=[LaunchRecipe("native-vulkan", "native", dxvk=False, launch_options="gamemoderun %command%")],
    ),
    GameEntry(
        slug="0-ad",
        title="0 A.D.",
        aliases=["0 ad", "0 a.d.", "0ad", "zero ad"],
        stores=["free_open_source", "native_linux"],
        appids={"free_open_source": "0ad", "native_linux": "0ad"},
        buy_urls={},
        protondb_tier="native",
        disk_gb=3.5,
        min_ram_gb=4,
        rec_ram_gb=8,
        min_vram_gb=1,
        rec_vram_gb=2,
        min_cores=2,
        free=True,
        native_linux=True,
        recipes=[LaunchRecipe("native-apt", "native", dxvk=False)],
    ),
    GameEntry(
        slug="supertuxkart",
        title="SuperTuxKart",
        aliases=["supertuxkart", "super tux kart", "stk"],
        stores=["free_open_source", "native_linux"],
        appids={"free_open_source": "supertuxkart", "native_linux": "supertuxkart"},
        buy_urls={},
        protondb_tier="native",
        disk_gb=0.8,
        min_ram_gb=2,
        rec_ram_gb=4,
        min_vram_gb=0,
        rec_vram_gb=1,
        min_cores=2,
        free=True,
        native_linux=True,
        recipes=[LaunchRecipe("native-apt", "native", dxvk=False)],
    ),
    GameEntry(
        slug="valorant",
        title="VALORANT",
        aliases=["valorant", "валорант", "valo"],
        stores=["lutris"],
        appids={"lutris": "valorant"},
        buy_urls={},
        protondb_tier="borked",
        anti_cheat_status="blocked_kernel_ac",
        anti_cheat_engine="Riot Vanguard (Windows kernel anti-cheat)",
        alternatives=["Counter-Strike 2 (native Linux, free)", "Team Fortress 2 (native Linux, free)", "The Finals (Proton Gold)"],
        disk_gb=30.0,
        free=True,
        recipes=[],
    ),
    GameEntry(
        slug="diablo-4",
        title="Diablo IV",
        aliases=["diablo 4", "diablo iv", "d4", "диабло 4"],
        stores=["battlenet", "steam"],
        appids={"battlenet": "diablo-iv", "steam": "2344520"},
        buy_urls={"steam": "https://store.steampowered.com/app/2344520"},
        protondb_tier="gold",
        disk_gb=90.0,
        min_ram_gb=8,
        rec_ram_gb=16,
        min_vram_gb=4,
        rec_vram_gb=8,
        min_cores=4,
        recipes=[
            LaunchRecipe("proton-ge", "Proton-GE-9-20", dxvk=True, vkd3d=True),
            LaunchRecipe("proton-exp", "Proton-Experimental", dxvk=True, vkd3d=True, disable_overlay=True),
        ],
    ),
]


_CLEAN_PREFIX = re.compile(
    r"^(?:i\s+(?:wanna|want\s+to|would\s+like\s+to)\s+(?:run|play|install|launch)|"
    r"(?:play|run|install|launch|open)|"
    r"je\s+veux\s+(?:jouer\s+[àa]|lancer|installer)|"
    r"lance|jouer\s+[àa]|"
    r"я\s+хочу\s+(?:поиграть\s+в|запустить|установить)|"
    r"запусти|поиграть\s+в)\s+",
    re.I,
)


def _norm(text: str) -> str:
    t = _CLEAN_PREFIX.sub("", (text or "").strip())
    t = re.sub(r"^(?:le|la|les|the)\s+", "", t, flags=re.I)
    t = re.sub(r"[?!.,'\"]+", "", t).strip().lower()
    return re.sub(r"\s+", " ", t)


def resolve_game(query: str) -> GameEntry | None:
    """Fuzzy multilingual resolver handling EN/FR/RU voice text, typos, and nicknames."""
    cleaned = _norm(query)
    if not cleaned:
        return None
    alias_map: dict[str, GameEntry] = {}
    for g in GAME_CATALOG:
        alias_map[g.title.lower()] = g
        alias_map[g.slug] = g
        for a in g.aliases:
            alias_map[a.lower()] = g

    if cleaned in alias_map:
        return alias_map[cleaned]
    for a, g in alias_map.items():
        if a in cleaned or cleaned in a:
            return g
    matches = difflib.get_close_matches(cleaned, list(alias_map.keys()), n=1, cutoff=0.62)
    if matches:
        return alias_map[matches[0]]
    return None


def assess_hardware_fit(game: GameEntry, hw: HardwareSnapshot) -> FitVerdict:
    """Compare game requirements against actual PC CPU/GPU/VRAM/RAM/disk."""
    reasons: list[str] = []
    disk_ok = hw.free_disk_gb >= game.disk_gb
    suggested_drive = ""
    if not disk_ok:
        reasons.append(f"Need {game.disk_gb:.0f} GB free, only {hw.free_disk_gb:.0f} GB available on main drive.")
        for drv in hw.extra_drives:
            if float(drv.get("free_gb", 0)) >= game.disk_gb:
                suggested_drive = str(drv.get("mount", ""))
                break

    upscaler = "DLSS" if hw.gpu_vendor == "nvidia" else ("FSR" if hw.gpu_vendor in ("amd", "intel") else "none")

    if hw.ram_gb < game.min_ram_gb or hw.vram_gb < game.min_vram_gb or hw.cpu_cores < game.min_cores or (game.min_vram_gb > 0 and hw.gpu_vendor == "none"):
        if hw.ram_gb < game.min_ram_gb:
            reasons.append(f"RAM {hw.ram_gb:.0f} GB < minimum {game.min_ram_gb} GB.")
        if hw.vram_gb < game.min_vram_gb:
            reasons.append(f"GPU VRAM {hw.vram_gb:.0f} GB < minimum {game.min_vram_gb} GB.")
        if hw.cpu_cores < game.min_cores:
            reasons.append(f"CPU {hw.cpu_cores} cores < minimum {game.min_cores}.")
        if game.min_vram_gb > 0 and hw.gpu_vendor == "none":
            reasons.append("No hardware GPU detected (software renderer only).")
        return FitVerdict(
            tier="too_weak",
            disk_ok=disk_ok,
            preset="cloud" if hw.vram_gb < max(1, game.min_vram_gb // 2) else "low",
            upscaler=upscaler,
            reasons=reasons,
            suggested_drive=suggested_drive,
            cloud_options=list(game.cloud_options),
        )

    if hw.ram_gb >= game.rec_ram_gb and hw.vram_gb >= game.rec_vram_gb and hw.vulkan_ok:
        return FitVerdict("great", disk_ok, "high", upscaler, reasons, suggested_drive)
    return FitVerdict("playable", disk_ok, "medium", upscaler, reasons, suggested_drive)
