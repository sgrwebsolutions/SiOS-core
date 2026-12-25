"""Proton & Games compatibility layer: signed ProtonDB dataset, Proton/GE-Proton, DXVK/VKD3D, and anti-cheat (ADR 0065)."""

from __future__ import annotations

import hashlib
import json
import shutil
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

from sios.goals.games import GAME_ALIASES, GameInfo, find_matching_games, resolve_game
from sios.hardware import HardwareProfile, detect_hardware
from sios.modes import current_mode


@dataclass
class GameCompatEntry:
    slug: str
    name: str
    steam_appid: str = ""
    stores: list[str] = field(default_factory=lambda: ["steam"])
    native_linux: bool = False
    protondb_tier: str = "gold"  # native | platinum | gold | silver | bronze | borked
    directx_api: str = "dx11"  # dx12 | dx11 | dx9 | vulkan | opengl
    preferred_proton: str = "Proton Experimental"  # Proton Experimental | GE-Proton9-22 | Proton 9.0 | Native Linux
    anti_cheat: str = "none"  # none | vanguard | eac_kernel | battleye_kernel | ricochet | eac_linux_ok
    anti_cheat_name: str = ""
    linux_supported: bool = True
    winetricks: list[str] = field(default_factory=list)
    env_vars: dict[str, str] = field(default_factory=dict)
    launch_args: str = ""
    disk_gb: float = 20.0
    min_ram_gb: int = 8
    rec_ram_gb: int = 16
    min_vram_gb: int = 4
    rec_vram_gb: int = 8
    alternatives: list[str] = field(default_factory=list)
    source: str = "signed_cached_dataset"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# Built-in cached ProtonDB-style compatibility dataset (integrity-checked via SHA-256 or Ed25519 envelope)
COMPAT_DATASET: dict[str, GameCompatEntry] = {
    "cyberpunk 2077": GameCompatEntry(
        slug="cyberpunk_2077",
        name="Cyberpunk 2077",
        steam_appid="1091500",
        stores=["steam", "gog"],
        native_linux=False,
        protondb_tier="gold",
        directx_api="dx12",
        preferred_proton="Proton Experimental",
        anti_cheat="none",
        winetricks=["vcrun2022"],
        env_vars={"VKD3D_CONFIG": "dxr11", "PROTON_ENABLE_NVAPI": "1"},
        launch_args="--launcher-skip",
        disk_gb=70.0,
        min_ram_gb=12,
        rec_ram_gb=16,
        min_vram_gb=6,
        rec_vram_gb=8,
    ),
    "elden ring": GameCompatEntry(
        slug="elden_ring",
        name="ELDEN RING",
        steam_appid="1245620",
        stores=["steam"],
        native_linux=False,
        protondb_tier="gold",
        directx_api="dx12",
        preferred_proton="Proton Experimental",
        anti_cheat="eac_linux_ok",
        anti_cheat_name="Easy Anti-Cheat (Linux runtime enabled)",
        winetricks=[],
        env_vars={"PROTON_EAC_RUNTIME": "1"},
        disk_gb=60.0,
        min_ram_gb=12,
        rec_ram_gb=16,
        min_vram_gb=4,
        rec_vram_gb=8,
    ),
    "the witcher 3": GameCompatEntry(
        slug="the_witcher_3",
        name="The Witcher 3: Wild Hunt",
        steam_appid="292030",
        stores=["steam", "gog"],
        native_linux=False,
        protondb_tier="platinum",
        directx_api="dx11",
        preferred_proton="Proton 9.0",
        anti_cheat="none",
        winetricks=["vcrun2019"],
        launch_args="--launcher-skip",
        disk_gb=50.0,
        min_ram_gb=8,
        rec_ram_gb=16,
        min_vram_gb=2,
        rec_vram_gb=6,
    ),
    "baldur's gate 3": GameCompatEntry(
        slug="baldurs_gate_3",
        name="Baldur's Gate 3",
        steam_appid="1086940",
        stores=["steam", "gog"],
        native_linux=False,
        protondb_tier="gold",
        directx_api="vulkan",
        preferred_proton="GE-Proton9-22",
        anti_cheat="none",
        launch_args="--skip-launcher",
        disk_gb=150.0,
        min_ram_gb=8,
        rec_ram_gb=16,
        min_vram_gb=4,
        rec_vram_gb=8,
    ),
    "counter-strike 2": GameCompatEntry(
        slug="counter_strike_2",
        name="Counter-Strike 2",
        steam_appid="730",
        stores=["steam"],
        native_linux=True,
        protondb_tier="native",
        directx_api="vulkan",
        preferred_proton="Native Linux",
        anti_cheat="none",
        disk_gb=40.0,
        min_ram_gb=8,
        rec_ram_gb=16,
        min_vram_gb=2,
        rec_vram_gb=4,
    ),
    "hades": GameCompatEntry(
        slug="hades",
        name="Hades",
        steam_appid="1145360",
        stores=["steam", "epic"],
        native_linux=False,
        protondb_tier="platinum",
        directx_api="dx11",
        preferred_proton="Proton 9.0",
        anti_cheat="none",
        disk_gb=15.0,
        min_ram_gb=4,
        rec_ram_gb=8,
        min_vram_gb=1,
        rec_vram_gb=2,
    ),
    "stardew valley": GameCompatEntry(
        slug="stardew_valley",
        name="Stardew Valley",
        steam_appid="413150",
        stores=["steam", "gog"],
        native_linux=True,
        protondb_tier="native",
        directx_api="opengl",
        preferred_proton="Native Linux",
        anti_cheat="none",
        disk_gb=1.0,
        min_ram_gb=2,
        rec_ram_gb=4,
        min_vram_gb=0,
        rec_vram_gb=1,
    ),
    "valorant": GameCompatEntry(
        slug="valorant",
        name="VALORANT",
        steam_appid="",
        stores=["lutris"],
        native_linux=False,
        protondb_tier="borked",
        directx_api="dx11",
        preferred_proton="none",
        anti_cheat="vanguard",
        anti_cheat_name="Riot Vanguard (kernel-mode)",
        linux_supported=False,
        disk_gb=35.0,
        alternatives=["Counter-Strike 2 (native Linux on Steam)", "Windows dual-boot for Vanguard titles"],
    ),
    "league of legends": GameCompatEntry(
        slug="league_of_legends",
        name="League of Legends",
        steam_appid="",
        stores=["lutris"],
        native_linux=False,
        protondb_tier="borked",
        directx_api="dx11",
        preferred_proton="none",
        anti_cheat="vanguard",
        anti_cheat_name="Riot Vanguard (kernel-mode)",
        linux_supported=False,
        disk_gb=25.0,
        alternatives=["Dota 2 (native Linux on Steam)", "Windows dual-boot for Vanguard titles"],
    ),
    "fortnite": GameCompatEntry(
        slug="fortnite",
        name="Fortnite",
        steam_appid="",
        stores=["epic"],
        native_linux=False,
        protondb_tier="borked",
        directx_api="dx12",
        preferred_proton="none",
        anti_cheat="eac_kernel",
        anti_cheat_name="Easy Anti-Cheat (Linux disabled by publisher)",
        linux_supported=False,
        disk_gb=65.0,
        alternatives=["Xbox Cloud Gaming / GeForce NOW in browser", "Apex-like Linux-supported titles"],
    ),
    "call of duty": GameCompatEntry(
        slug="call_of_duty",
        name="Call of Duty",
        steam_appid="1938090",
        stores=["steam"],
        native_linux=False,
        protondb_tier="borked",
        directx_api="dx12",
        preferred_proton="none",
        anti_cheat="ricochet",
        anti_cheat_name="RICOCHET (kernel-mode)",
        linux_supported=False,
        disk_gb=120.0,
        alternatives=["Counter-Strike 2 (native Linux)", "Cloud gaming (GeForce NOW)"],
    ),
}

KERNEL_ANTICHEAT_BLOCKED = frozenset({"vanguard", "eac_kernel", "battleye_kernel", "ricochet"})


def export_compat_dataset() -> dict[str, Any]:
    """Return canonical dict representation of the cached ProtonDB-style dataset."""
    entries = {k: v.to_dict() for k, v in sorted(COMPAT_DATASET.items())}
    body = json.dumps(entries, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return {
        "schema_version": 1,
        "sha256": hashlib.sha256(body).hexdigest(),
        "entries": entries,
    }


def sign_compat_dataset(dataset: dict[str, Any], signer: Any) -> dict[str, Any]:
    """Sign a ProtonDB compatibility dataset with Ed25519."""
    body = json.dumps(dataset, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return {
        "dataset": dataset,
        "signature": {
            "alg": getattr(signer, "alg", "ed25519"),
            "keyid": getattr(signer, "node_id", ""),
            "public": getattr(signer, "public", ""),
            "sig": signer.sign(body),
        },
    }


def verify_compat_dataset(envelope: dict[str, Any], trusted_public_keys: dict[str, str]) -> tuple[bool, str]:
    """Verify an Ed25519-signed ProtonDB compatibility dataset."""
    if not isinstance(envelope, dict) or "dataset" not in envelope or "signature" not in envelope:
        return False, "missing dataset or signature"
    sig_info = envelope.get("signature") or {}
    keyid = str(sig_info.get("keyid") or "")
    pub = trusted_public_keys.get(keyid)
    if not pub:
        return False, f"untrusted signer {keyid!r}"
    from sios.ants.signing import verify_signature

    body = json.dumps(envelope["dataset"], sort_keys=True, separators=(",", ":")).encode("utf-8")
    if not verify_signature(pub, body, str(sig_info.get("sig") or ""), str(sig_info.get("alg") or "ed25519")):
        return False, "invalid signature (tampered dataset)"
    return True, "ok"


def _normalize_query(query: str) -> str:
    q = (query or "").strip().lower()
    return GAME_ALIASES.get(q, q)


def lookup_game_compat(
    query: str,
    *,
    online: bool = False,
    http_get: Callable[[str], Any] | None = None,
) -> tuple[GameCompatEntry | None, dict[str, Any]]:
    """Look up compatibility info from signed cached dataset + optional Connected-mode ProtonDB lookup."""
    q = _normalize_query(query)
    entry = COMPAT_DATASET.get(q)
    if entry is None:
        for k, v in COMPAT_DATASET.items():
            if len(q) >= 4 and (q in k or k in q):
                entry = v
                break
    if entry is None:
        # Fallback to sios.goals.games catalog
        g: GameInfo | None = resolve_game(query, online=False)
        if g is not None:
            stores = sorted({m.store for m in find_matching_games(query, online=False)} or {g.store})
            entry = GameCompatEntry(
                slug=g.name.lower().replace(" ", "_").replace(":", ""),
                name=g.name,
                steam_appid=g.appid if g.store == "steam" else "",
                stores=stores,
                native_linux=g.native_linux,
                protondb_tier=g.protondb_tier,
                directx_api="vulkan" if g.native_linux else "dx11",
                preferred_proton="Native Linux" if g.native_linux else "Proton Experimental",
                anti_cheat="vanguard" if (not g.linux_supported and "vanguard" in g.anti_cheat_note.lower()) else ("eac_kernel" if not g.linux_supported else "none"),
                anti_cheat_name=g.anti_cheat_note,
                linux_supported=g.linux_supported,
                disk_gb=g.disk_gb,
                min_ram_gb=g.min_ram_gb,
                rec_ram_gb=g.rec_ram_gb,
                min_vram_gb=g.min_vram_gb,
                rec_vram_gb=g.rec_vram_gb,
                alternatives=list(g.cloud_alternatives),
            )

    meta: dict[str, Any] = {"network_used": False, "source": "signed_cached_dataset"}
    if entry is None:
        return None, meta

    # Optional online ProtonDB lookup — strictly Connected mode only
    if online and entry.steam_appid:
        if current_mode() != "connected":
            meta["note"] = "Local mode active: skipped online ProtonDB lookup; using signed cached dataset."
        else:
            url = f"https://www.protondb.com/api/v1/reports/summaries/{entry.steam_appid}.json"
            try:
                if http_get is not None:
                    data = http_get(url)
                else:
                    import urllib.request

                    req = urllib.request.Request(url, headers={"User-Agent": "SiOS-Games/1.0"})
                    with urllib.request.urlopen(req, timeout=3.5) as resp:
                        data = json.loads(resp.read().decode("utf-8", errors="replace"))
                if isinstance(data, dict):
                    tier = str(data.get("tier") or "").strip().lower()
                    if tier in {"platinum", "gold", "silver", "bronze", "borked"}:
                        entry = GameCompatEntry(**{**entry.to_dict(), "protondb_tier": tier, "source": "protondb_online"})
                        meta["network_used"] = True
                        meta["source"] = "protondb_online"
            except Exception as exc:
                meta["note"] = f"Online ProtonDB lookup failed ({exc}); fell back to cached dataset."
    return entry, meta


@dataclass
class AntiCheatReport:
    game_name: str
    blocked: bool
    anti_cheat: str
    anti_cheat_name: str
    message: str
    alternatives: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def check_anti_cheat(query_or_entry: str | GameCompatEntry, *, lang: str = "en") -> AntiCheatReport:
    """Detect kernel anti-cheat and return an honest up-front verdict in EN/FR/RU."""
    if isinstance(query_or_entry, GameCompatEntry):
        entry = query_or_entry
    else:
        entry, _ = lookup_game_compat(query_or_entry, online=False)
        if entry is None:
            return AntiCheatReport(game_name=str(query_or_entry), blocked=False, anti_cheat="none", anti_cheat_name="", message="No blocking kernel anti-cheat detected.")

    blocked = (not entry.linux_supported) or (entry.anti_cheat in KERNEL_ANTICHEAT_BLOCKED)
    if not blocked:
        return AntiCheatReport(
            game_name=entry.name,
            blocked=False,
            anti_cheat=entry.anti_cheat,
            anti_cheat_name=entry.anti_cheat_name,
            message="Anti-cheat check passed (Linux supported)." if entry.anti_cheat != "none" else "No kernel anti-cheat blocker.",
        )

    ac_label = entry.anti_cheat_name or entry.anti_cheat
    if lang == "fr":
        msg = f"Honnêtement, {entry.name} ne peut pas tourner sur Linux pour le moment : il exige l'anti-triche noyau {ac_label}."
    elif lang == "ru":
        msg = f"Честно: {entry.name} сейчас не запустится на Linux — игра требует античит уровня ядра ({ac_label})."
    else:
        msg = f"Honestly, {entry.name} cannot run on Linux right now because it requires {ac_label} kernel anti-cheat."
    return AntiCheatReport(
        game_name=entry.name,
        blocked=True,
        anti_cheat=entry.anti_cheat,
        anti_cheat_name=ac_label,
        message=msg,
        alternatives=list(entry.alternatives),
    )


@dataclass
class CompatLayerChoice:
    proton_version: str  # Proton Experimental | GE-Proton9-22 | Proton 9.0 | Native Linux
    translator: str  # vkd3d-proton | dxvk | wined3d_lavapipe | native
    performance_tier: str  # great | playable | low | struggle
    use_fsr: bool
    use_gamescope: bool
    use_gamemode: bool
    shader_cache_dir: str
    env_vars: dict[str, str]
    launch_options: str
    weak_pc_warning: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def select_compat_layer(
    entry: GameCompatEntry,
    hw: HardwareProfile | None = None,
    *,
    shader_cache_root: Path | None = None,
    lang: str = "en",
) -> CompatLayerChoice:
    """Pick Proton/GE-Proton, DXVK/VKD3D/WineD3D, FSR/gamescope/gamemode, and shader cache by GPU tier."""
    hw = hw or detect_hardware()
    ram_gb = hw.ram_mb / 1024.0
    gpu = hw.gpus[0] if hw.gpus else None
    vram_gb = (gpu.memory_mb / 1024.0) if (gpu and gpu.memory_mb) else 0.0
    vendor = (gpu.vendor if gpu else "none").lower()

    if shader_cache_root is None:
        from sios.paths import sios_home

        shader_cache_root = sios_home() / "games" / "shader_cache"
    cache_dir = shader_cache_root / entry.slug
    cache_dir.mkdir(parents=True, exist_ok=True)

    # 1. Proton & graphics translation layer
    if entry.native_linux:
        proton_ver = "Native Linux"
        translator = "native"
    else:
        proton_ver = entry.preferred_proton or "Proton Experimental"
        if vendor == "none" or vram_gb < 1.5:
            translator = "wined3d_lavapipe"
        elif entry.directx_api == "dx12":
            translator = "vkd3d-proton"
        elif entry.directx_api in ("dx11", "dx9"):
            translator = "dxvk"
        else:
            translator = "dxvk"

    # 2. Performance tier + FSR / gamescope / gamemode
    weak_warn = ""
    if vendor == "none" or (ram_gb < entry.min_ram_gb and vram_gb < entry.min_vram_gb):
        perf_tier = "struggle"
        use_fsr = True
        use_gamescope = False
        if lang == "fr":
            weak_warn = f"Attention : sans GPU dédié suffisant ({ram_gb:.0f} Go RAM), {entry.name} tournera mal sur ce PC."
        elif lang == "ru":
            weak_warn = f"Предупреждение: без подходящей видеокарты ({ram_gb:.0f} ГБ ОЗУ) {entry.name} будет работать плохо на этом ПК."
        else:
            weak_warn = f"Heads up: this PC has no dedicated GPU meeting requirements ({ram_gb:.0f} GB RAM) — {entry.name} will run poorly."
    elif ram_gb >= entry.rec_ram_gb and vram_gb >= entry.rec_vram_gb and hw.cpu_cores >= 4:
        perf_tier = "great"
        use_fsr = False
        use_gamescope = True
    elif ram_gb >= entry.min_ram_gb and vram_gb >= entry.min_vram_gb:
        perf_tier = "playable"
        use_fsr = False
        use_gamescope = True
    else:
        perf_tier = "low"
        use_fsr = True
        use_gamescope = False

    use_gamemode = True
    env: dict[str, str] = dict(entry.env_vars)
    env["DXVK_STATE_CACHE_PATH"] = str(cache_dir)
    env["VKD3D_SHADER_CACHE_PATH"] = str(cache_dir)
    env["__GL_SHADER_DISK_CACHE_PATH"] = str(cache_dir)
    if translator == "wined3d_lavapipe":
        env["PROTON_USE_WINED3D"] = "1"
    if use_fsr and not entry.native_linux:
        env["WINE_FULLSCREEN_FSR"] = "1"
        env["WINE_FULLSCREEN_FSR_STRENGTH"] = "2"

    parts: list[str] = []
    if use_gamemode:
        parts.append("gamemoderun")
    if use_gamescope and (shutil.which("gamescope") is not None or perf_tier in ("great", "playable")):
        parts.append("gamescope -f --")
    for k, v in sorted(env.items()):
        parts.append(f"{k}={v}")
    parts.append("%command%")
    if entry.launch_args:
        parts.append(entry.launch_args)

    return CompatLayerChoice(
        proton_version=proton_ver,
        translator=translator,
        performance_tier=perf_tier,
        use_fsr=use_fsr,
        use_gamescope=use_gamescope,
        use_gamemode=use_gamemode,
        shader_cache_dir=str(cache_dir),
        env_vars=env,
        launch_options=" ".join(parts),
        weak_pc_warning=weak_warn,
    )
