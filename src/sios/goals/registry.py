"""Capability probes and Ants-shareable provider recipes for all Stage 6 goal packs."""

from __future__ import annotations

from pathlib import Path

import urllib.parse
from typing import Any

from sios.goals.games import GameInfo, assess_hardware_fit, find_matching_games, resolve_game
from sios.goals.capabilities import probe_generic_capability
from sios.goals.preferences import get_preference
from sios.goals.schema import (
    CapabilityRecipe,
    GoalIntent,
    PlanStep,
    PreferenceQuestion,
    ProbeResult,
    validate_goal_recipe,
)

BROWSER_PACKAGES: dict[str, list[str]] = {
    "Firefox": ["firefox-esr", "firefox"],
    "Chrome": ["google-chrome-stable"],
    "Brave": ["brave-browser"],
    "Chromium": ["chromium"],
}

ALL_BROWSER_PKGS = [p for pkgs in BROWSER_PACKAGES.values() for p in pkgs]

# Declarative, Ants-shareable provider recipes (data-only, validated by validate_goal_recipe)
BUILTIN_RECIPES: dict[str, CapabilityRecipe] = {
    r.id: r
    for r in [
        CapabilityRecipe(
            id="audio.load-firmware",
            capability="audio_firmware",
            title="Install and load audio firmware (SOF / Linux firmware)",
            working_text="Loading audio firmware…",
            action="audio_load_firmware",
            params={"packages": ["firmware-sof-signed", "linux-firmware"]},
        ),
        CapabilityRecipe(
            id="audio.start-pipewire",
            capability="audio_service",
            title="Start PipeWire audio service",
            working_text="Starting audio service…",
            action="audio_start_service",
            requires=["audio_firmware"],
        ),
        CapabilityRecipe(
            id="audio.connect-bluetooth",
            capability="audio_sink",
            title="Connect Bluetooth headset and switch audio output",
            working_text="Connecting Bluetooth headset…",
            action="bluetooth_connect",
            requires=["audio_service"],
            applies_when={"sink": "bluetooth-headset"},
        ),
        CapabilityRecipe(
            id="audio.select-sink",
            capability="audio_sink",
            title="Switch audio output to the right device",
            working_text="Selecting audio output…",
            action="audio_select_sink",
            requires=["audio_service"],
        ),
        CapabilityRecipe(
            id="audio.install-player",
            capability="audio_player",
            title="Install local audio player (sox)",
            working_text="Installing audio player…",
            action="apt_install",
            params={"packages": ["sox", "libsox-fmt-mp3"]},
        ),
        CapabilityRecipe(
            id="audio.unmute",
            capability="audio_unmuted",
            title="Unmute audio output and set comfortable volume",
            working_text="Unmuting audio output…",
            action="audio_unmute",
            params={"volume": 70},
            requires=["audio_sink"],
        ),
        CapabilityRecipe(
            id="browser.install-firefox",
            capability="browser",
            title="Install Firefox browser",
            working_text="Installing Firefox…",
            action="apt_install",
            params={"packages": ["firefox-esr"]},
            applies_when={"choice": "Firefox"},
        ),
        CapabilityRecipe(
            id="browser.install-chrome",
            capability="browser",
            title="Install Google Chrome browser",
            working_text="Installing Google Chrome…",
            action="apt_install",
            params={"packages": ["google-chrome-stable"]},
            applies_when={"choice": "Chrome"},
        ),
        CapabilityRecipe(
            id="browser.install-brave",
            capability="browser",
            title="Install Brave browser",
            working_text="Installing Brave…",
            action="apt_install",
            params={"packages": ["brave-browser"]},
            applies_when={"choice": "Brave"},
        ),
        CapabilityRecipe(
            id="browser.install-chromium",
            capability="browser",
            title="Install Chromium browser",
            working_text="Installing Chromium…",
            action="apt_install",
            params={"packages": ["chromium"]},
            applies_when={"choice": "Chromium"},
        ),
        CapabilityRecipe(
            id="apt.enable-i386",
            capability="apt_multiarch_i386",
            title="Enable 32-bit (i386) multiarch support",
            working_text="Enabling 32-bit library support…",
            action="apt_multiarch",
            params={"arch": "i386"},
        ),
        CapabilityRecipe(
            id="apt.enable-nonfree",
            capability="apt_nonfree",
            title="Enable contrib and non-free package repositories",
            working_text="Enabling package repositories…",
            action="apt_repo_component",
            params={"components": ["contrib", "non-free", "non-free-firmware"]},
        ),
        CapabilityRecipe(
            id="gpu.nvidia-proprietary",
            capability="gpu_driver",
            title="Install NVIDIA graphics driver (keeps safe fallback boot entry)",
            working_text="Installing NVIDIA graphics driver…",
            action="apt_install",
            params={"packages": ["nvidia-driver", "nvidia-vulkan-icd"]},
            requires=["apt_nonfree"],
            applies_when={"vendor": "nvidia"},
            risk_level="confirm",
            confirmation_reason="Installing the proprietary NVIDIA driver updates kernel graphics modules (a safe fallback boot entry is kept).",
            requires_reboot=True,
            download_size_gb=0.6,
        ),
        CapabilityRecipe(
            id="gpu.amd-mesa",
            capability="gpu_driver",
            title="Install AMD Mesa & Vulkan graphics drivers",
            working_text="Installing AMD Vulkan drivers…",
            action="apt_install",
            params={"packages": ["mesa-vulkan-drivers", "firmware-amd-graphics"]},
            requires=["apt_nonfree"],
            applies_when={"vendor": "amd"},
        ),
        CapabilityRecipe(
            id="gpu.intel-mesa",
            capability="gpu_driver",
            title="Install Intel Mesa & Vulkan graphics drivers",
            working_text="Installing Intel Vulkan drivers…",
            action="apt_install",
            params={"packages": ["mesa-vulkan-drivers", "intel-media-va-driver"]},
            applies_when={"vendor": "intel"},
        ),
        CapabilityRecipe(
            id="game.install-steam",
            capability="game_store",
            title="Install Steam",
            working_text="Installing Steam…",
            action="apt_install",
            params={"packages": ["steam-installer"]},
            requires=["apt_multiarch_i386", "apt_nonfree"],
            download_size_gb=0.4,
        ),
        CapabilityRecipe(
            id="game.install-heroic",
            capability="game_store",
            title="Install Heroic Games Launcher (for GOG & Epic)",
            working_text="Installing Heroic Games Launcher…",
            action="flatpak_install",
            params={"app": "com.heroicgameslauncher.hgl"},
            download_size_gb=0.35,
        ),
        CapabilityRecipe(
            id="game.install-lutris",
            capability="game_store",
            title="Install Lutris (for Battle.net, EA, Ubisoft & more)",
            working_text="Installing Lutris…",
            action="apt_install",
            params={"packages": ["lutris"]},
            requires=["apt_multiarch_i386"],
            download_size_gb=0.25,
        ),
        CapabilityRecipe(
            id="game.enable-proton",
            capability="proton_runtime",
            title="Enable Steam Play (Proton) automatically",
            working_text="Enabling Steam Play (Proton)…",
            action="steam_enable_proton",
            params={"proton_version": "Proton Experimental"},
            requires=["game_store"],
        ),
        CapabilityRecipe(
            id="game.enable-gamemode",
            capability="gamemode",
            title="Install GameMode for smoother frame pacing",
            working_text="Enabling GameMode…",
            action="gamemode_enable",
            params={"packages": ["gamemode"]},
        ),
        CapabilityRecipe(
            id="print.enable-cups",
            capability="cups_service",
            title="Install and start CUPS printing service",
            working_text="Starting printing service…",
            action="cups_enable",
            params={"packages": ["cups"]},
        ),
        CapabilityRecipe(
            id="print.discover-printer",
            capability="printer_ready",
            title="Discover available printer",
            working_text="Finding your printer…",
            action="cups_discover_printer",
            requires=["cups_service"],
        ),
    ]
}

_CUSTOM_RECIPES: dict[str, CapabilityRecipe] = {}


def register_recipe(recipe: CapabilityRecipe | dict[str, Any]) -> CapabilityRecipe:
    """Register an additional declarative capability recipe (e.g. from Ants)."""
    if isinstance(recipe, dict):
        recipe = CapabilityRecipe.from_dict(recipe)
    else:
        ok, err = validate_goal_recipe(recipe.to_dict())
        if not ok:
            raise ValueError(err)
    _CUSTOM_RECIPES[recipe.id] = recipe
    return recipe


def all_recipes() -> dict[str, CapabilityRecipe]:
    from sios.goals.composer import load_learned_recipes

    merged = dict(BUILTIN_RECIPES)
    merged.update(load_learned_recipes())
    merged.update(_CUSTOM_RECIPES)
    return merged


def export_recipe_for_ants(recipe_id: str) -> dict[str, Any]:
    """Return a clean data-only dict ready to wrap in a signed Ants packet."""
    rec = all_recipes()[recipe_id]
    data = rec.to_dict()
    ok, err = validate_goal_recipe(data)
    if not ok:
        raise ValueError(err)
    return {"type": "goal_recipe", "body": data}


def _pref(key: str, answers: dict[str, str]) -> str | None:
    if key in answers and answers[key].strip():
        return answers[key].strip()
    return get_preference(key)


def _probe_audio_and_web(
    capability: str,
    intent: GoalIntent,
    system: Any,
    answers: dict[str, str],
    ctx: dict[str, Any],
    hw: Any,
) -> tuple[ProbeResult, PlanStep | None, list[str], PreferenceQuestion | None] | None:
    # ---- Audio stack ----
    if capability == "audio_ready":
        st = system.audio_status()
        want_sink = intent.params.get("preferred_sink") or st["preferred_sink"]
        ok = (
            st["firmware_loaded"]
            and st["service_running"]
            and bool(st["sinks"])
            and (not want_sink or st["active_sink"] == want_sink)
            and not st["muted"]
            and st["volume"] > 0
        )
        return (
            ProbeResult("audio_ready", ok, "Audio is ready" if ok else "Audio needs setup", st),
            None,
            [] if ok else ["audio_firmware", "audio_service", "audio_sink", "audio_unmuted"],
            None,
        )

    if capability == "audio_firmware":
        st = system.audio_status()
        if st["firmware_loaded"]:
            return ProbeResult("audio_firmware", True, "Audio firmware loaded"), None, [], None
        rec = all_recipes()["audio.load-firmware"]
        return (
            ProbeResult("audio_firmware", False, "Missing audio firmware"),
            _step_from_recipe(rec),
            list(rec.requires),
            None,
        )

    if capability == "audio_service":
        st = system.audio_status()
        if st["service_running"]:
            return ProbeResult("audio_service", True, "PipeWire running"), None, [], None
        rec = all_recipes()["audio.start-pipewire"]
        return (
            ProbeResult("audio_service", False, "Audio service stopped"),
            _step_from_recipe(rec),
            list(rec.requires),
            None,
        )

    if capability == "audio_sink":
        st = system.audio_status()
        want_sink = intent.params.get("preferred_sink") or st["preferred_sink"] or "speakers"
        if st["active_sink"] == want_sink and want_sink in st["sinks"]:
            return ProbeResult("audio_sink", True, f"Active sink is {want_sink}"), None, [], None
        if want_sink == "bluetooth-headset" and st["bluetooth_paired"]:
            dev = st["bluetooth_paired"][0]
            rec = all_recipes()["audio.connect-bluetooth"]
            step = _step_from_recipe(rec, title=f"Connect {dev} and switch audio output", params={"device": dev})
            step.fallback_recipes = [
                {
                    "id": "audio.fallback-speakers",
                    "title": "Fall back to built-in speakers",
                    "working_text": "Switching to built-in speakers…",
                    "action": "audio_select_sink",
                    "params": {"sink": "speakers"},
                }
            ]
            return ProbeResult("audio_sink", False, f"Bluetooth headset {dev} disconnected"), step, list(rec.requires), None
        rec = all_recipes()["audio.select-sink"]
        step = _step_from_recipe(
            rec,
            title=f"Switch audio output from {st['active_sink'] or 'none'} to {want_sink}",
            working_text=f"Switching audio output to {want_sink}…",
            params={"sink": want_sink},
        )
        return ProbeResult("audio_sink", False, f"Active sink is {st['active_sink']}, expected {want_sink}"), step, list(rec.requires), None

    if capability == "audio_unmuted":
        st = system.audio_status()
        if not st["muted"] and st["volume"] > 0:
            return ProbeResult("audio_unmuted", True, f"Volume {st['volume']}%"), None, [], None
        rec = all_recipes()["audio.unmute"]
        return ProbeResult("audio_unmuted", False, "Audio is muted"), _step_from_recipe(rec), list(rec.requires), None

    # ---- Browser (with user preference question!) ----
    if capability == "browser":
        installed = system.has_any_package(ALL_BROWSER_PKGS)
        if installed:
            ctx["browser_pkg"] = installed
            return ProbeResult("browser", True, f"Browser installed ({installed})", {"package": installed}), None, [], None
        choice = _pref("browser", answers)
        if not choice:
            q = PreferenceQuestion(
                key="browser",
                question="Which browser do you want?",
                options=["Firefox", "Chrome", "Brave", "Chromium"],
                default="Firefox",
                reason="Needed to open web pages and streaming services.",
            )
            return ProbeResult("browser", False, "No browser installed"), None, [], q
        # Match recipe by choice
        rec_id = f"browser.install-{choice.lower()}"
        rec = all_recipes().get(rec_id, all_recipes()["browser.install-firefox"])
        ctx["browser_choice"] = choice
        step = _step_from_recipe(rec)
        step.fallback_recipes = [
            {
                "id": "browser.flatpak-fallback",
                "title": "Install Firefox via Flatpak (fallback)",
                "working_text": "Installing Firefox via Flatpak…",
                "action": "flatpak_install",
                "params": {"app": "org.mozilla.firefox"},
            },
            {
                "id": "browser.chromium-fallback",
                "title": "Install Chromium browser (fallback)",
                "working_text": "Installing Chromium…",
                "action": "apt_install",
                "params": {"packages": ["chromium"]},
            },
        ]
        return ProbeResult("browser", False, f"Installing {choice}"), step, list(rec.requires), None

    # ---- Music source & playback ----
    if capability == "music_source":
        if intent.params.get("is_local_file"):
            ctx["music_mode"] = "local"
            return ProbeResult("music_source", True, "Local audio file"), None, [], None
        service = _pref("music_service", answers)
        if not service:
            q = PreferenceQuestion(
                key="music_service",
                question="Spotify or YouTube Music?",
                options=["YouTube Music", "Spotify"],
                default="YouTube Music",
                reason="I'll remember your choice for future songs.",
            )
            return ProbeResult("music_source", False, "Choose a music service"), None, [], q
        ctx["music_mode"] = "streaming"
        ctx["music_service"] = service
        return ProbeResult("music_source", True, f"Using {service}", {"service": service}), None, ["browser"], None

    if capability == "audio_player":
        installed = system.has_any_package(["sox", "mpv", "paplay", "aplay", "mpg123", "vlc", "ffplay"])
        if installed:
            return ProbeResult("audio_player", True, f"Audio player available ({installed})"), None, [], None
        rec = all_recipes()["audio.install-player"]
        return ProbeResult("audio_player", False, "No audio player installed"), _step_from_recipe(rec), [], None

    if capability == "music_play":
        song = intent.target or "music"
        if intent.params.get("is_local_file"):
            step = PlanStep(
                id="music.play-local",
                capability="music_play",
                recipe_id="music.play-local",
                title=f"Play '{song}' locally",
                working_text=f"Opening {song}…",
                action="open_anything",
                params={"target": song},
                undoable=False,
            )
            sub_local = [] if getattr(system, "is_simulated", True) else ["audio_player"]
            return ProbeResult("music_play", False, "Ready to play local file"), step, sub_local, None
        service = ctx.get("music_service") or _pref("music_service", answers) or "YouTube Music"
        q_enc = urllib.parse.quote(song)
        uri = (
            f"https://open.spotify.com/search/{q_enc}"
            if "spotify" in service.lower()
            else f"https://music.youtube.com/search?q={q_enc}"
        )
        ctx["launch_uri"] = uri
        step = PlanStep(
            id="music.play-stream",
            capability="music_play",
            recipe_id="music.play-stream",
            title=f"Open {service} and play '{song}'",
            working_text=f"Opening '{song}' on {service}…",
            action="launch_uri",
            params={"uri": uri, "service": service, "song": song},
            undoable=False,
        )
        sub = ["browser", "audio_ready", "account_signed_in"] if "spotify" in service.lower() else ["browser", "audio_ready"]
        return ProbeResult("music_play", False, "Ready to stream"), step, sub, None

    # ---- Web launch ----
    if capability == "web_launch":
        url = str(intent.params.get("url") or intent.target)
        ctx["launch_uri"] = url
        step = PlanStep(
            id="web.launch",
            capability="web_launch",
            recipe_id="web.launch",
            title=f"Open {url}",
            working_text=f"Opening {url}…",
            action="launch_uri",
            params={"uri": url},
            undoable=False,
        )
        return ProbeResult("web_launch", False, "Ready to open URL"), step, ["browser"], None

    return None


def _probe_gaming_and_hw(
    capability: str,
    intent: GoalIntent,
    system: Any,
    answers: dict[str, str],
    ctx: dict[str, Any],
    hw: Any,
) -> tuple[ProbeResult, PlanStep | None, list[str], PreferenceQuestion | None] | None:
    # ---- Gaming autopilot capabilities ----
    if capability == "disk_space":
        game = _ensure_game_context(intent, system, ctx, answers)
        if game is not None and not game.linux_supported:
            alt_str = " Alternatives: " + "; ".join(game.cloud_alternatives) if game.cloud_alternatives else ""
            blocker = f"{game.anti_cheat_note}{alt_str}"
            ctx.setdefault("alternatives", []).extend(game.cloud_alternatives)
            return ProbeResult("disk_space", False, blocker, blocker=blocker), None, [], None
        need_gb = game.disk_gb if game else 20.0
        free_gb = system.free_disk_gb()
        if free_gb < need_gb:
            blocker = (
                f"Not enough free disk space for {game.name if game else intent.target}: "
                f"needs ~{need_gb:.0f} GB, only {free_gb:.1f} GB free."
            )
            return ProbeResult("disk_space", False, blocker, {"free_gb": free_gb, "need_gb": need_gb}, blocker=blocker), None, [], None
        return ProbeResult("disk_space", True, f"{free_gb:.1f} GB free (needs ~{need_gb:.0f} GB)"), None, [], None

    if capability == "apt_multiarch_i386":
        if system.has_multiarch("i386"):
            return ProbeResult("apt_multiarch_i386", True, "i386 enabled"), None, [], None
        rec = all_recipes()["apt.enable-i386"]
        return ProbeResult("apt_multiarch_i386", False, "i386 multiarch needed"), _step_from_recipe(rec), [], None

    if capability == "apt_nonfree":
        if system.has_apt_component("contrib") and system.has_apt_component("non-free"):
            return ProbeResult("apt_nonfree", True, "contrib/non-free enabled"), None, [], None
        rec = all_recipes()["apt.enable-nonfree"]
        return ProbeResult("apt_nonfree", False, "contrib/non-free needed"), _step_from_recipe(rec), [], None

    if capability == "gpu_driver":
        _ensure_game_context(intent, system, ctx)
        vendor = hw.gpus[0].vendor if hw.gpus else "none"
        if vendor == "nvidia":
            if system.has_package("nvidia-driver"):
                return ProbeResult("gpu_driver", True, "NVIDIA driver installed"), None, [], None
            rec = all_recipes()["gpu.nvidia-proprietary"]
            return ProbeResult("gpu_driver", False, "NVIDIA driver needed"), _step_from_recipe(rec), list(rec.requires), None
        if vendor == "amd":
            if system.has_package("mesa-vulkan-drivers"):
                return ProbeResult("gpu_driver", True, "AMD Mesa/Vulkan installed"), None, [], None
            rec = all_recipes()["gpu.amd-mesa"]
            return ProbeResult("gpu_driver", False, "AMD Mesa/Vulkan needed"), _step_from_recipe(rec), list(rec.requires), None
        if vendor == "intel":
            if system.has_package("mesa-vulkan-drivers"):
                return ProbeResult("gpu_driver", True, "Intel Mesa/Vulkan installed"), None, [], None
            rec = all_recipes()["gpu.intel-mesa"]
            return ProbeResult("gpu_driver", False, "Intel Mesa/Vulkan needed"), _step_from_recipe(rec), list(rec.requires), None
        # No GPU: advisory only, never refuse
        return ProbeResult("gpu_driver", True, "No dedicated GPU (software/low-spec fallback)"), None, [], None

    if capability == "game_store":
        game = _ensure_game_context(intent, system, ctx, answers)
        amb = ctx.get("ambiguous_stores")
        if amb:
            opts = [f"{g.store.upper()} (via Heroic)" if g.store in ("gog", "epic") else g.store.title() for g in amb]
            q = PreferenceQuestion(
                key="game_store",
                question=f"Which store do you own {amb[0].name} on?",
                options=opts,
                default=opts[0],
                reason="SiOS installs that store on demand only when needed.",
            )
            return ProbeResult("game_store", False, "Choose game store"), None, [], q
        if game is not None and not game.linux_supported:
            alt_str = " Alternatives: " + "; ".join(game.cloud_alternatives) if game.cloud_alternatives else ""
            blocker = f"{game.anti_cheat_note}{alt_str}"
            ctx.setdefault("alternatives", []).extend(game.cloud_alternatives)
            return ProbeResult("game_store", False, blocker, blocker=blocker), None, [], None
        store = game.store if game else "steam"
        if store in ("gog", "epic"):
            if system.has_package("com.heroicgameslauncher.hgl"):
                return ProbeResult("game_store", True, "Heroic Games Launcher installed"), None, [], None
            rec = all_recipes()["game.install-heroic"]
            return ProbeResult("game_store", False, "Heroic Games Launcher not installed"), _step_from_recipe(rec), list(rec.requires), None
        if store == "lutris":
            if system.has_package("lutris"):
                return ProbeResult("game_store", True, "Lutris installed"), None, [], None
            rec = all_recipes()["game.install-lutris"]
            return ProbeResult("game_store", False, "Lutris not installed"), _step_from_recipe(rec), list(rec.requires), None
        st = system.steam_status()
        if st["installed"]:
            return ProbeResult("game_store", True, "Steam installed"), None, [], None
        rec = all_recipes()["game.install-steam"]
        return ProbeResult("game_store", False, "Steam not installed"), _step_from_recipe(rec), list(rec.requires), None

    if capability == "proton_runtime":
        game = _ensure_game_context(intent, system, ctx, answers)
        if game and game.store in ("gog", "epic", "lutris"):
            return ProbeResult("proton_runtime", True, f"{game.store.title()} manages its own Wine/Proton runner"), None, [], None
        if game and game.native_linux:
            return ProbeResult("proton_runtime", True, f"{game.name} runs natively on Linux"), None, [], None
        st = system.steam_status()
        if st["proton_enabled"]:
            return ProbeResult("proton_runtime", True, f"Proton enabled ({st['proton_version']})"), None, [], None
        fit = ctx.get("hardware_fit")
        pver = fit.proton_version if fit else "Proton Experimental"
        rec = all_recipes()["game.enable-proton"]
        step = _step_from_recipe(
            rec,
            title=f"Enable Steam Play ({pver})",
            working_text=f"Enabling {pver}…",
            params={"proton_version": pver},
        )
        return ProbeResult("proton_runtime", False, "Steam Play / Proton needed"), step, list(rec.requires), None

    if capability == "gamemode":
        if system.has_package("gamemode"):
            return ProbeResult("gamemode", True, "GameMode installed"), None, [], None
        rec = all_recipes()["game.enable-gamemode"]
        return ProbeResult("gamemode", False, "GameMode recommended"), _step_from_recipe(rec), [], None

    if capability == "game_installed":
        game = _ensure_game_context(intent, system, ctx, answers)
        if game is None:
            blocker = f"I could not find '{intent.target}' on Steam, GOG, Epic, or Lutris."
            return ProbeResult("game_installed", False, blocker, blocker=blocker), None, [], None
        if not game.linux_supported:
            alt_str = " Alternatives: " + "; ".join(game.cloud_alternatives) if game.cloud_alternatives else ""
            blocker = f"{game.anti_cheat_note}{alt_str}"
            ctx.setdefault("alternatives", []).extend(game.cloud_alternatives)
            return ProbeResult("game_installed", False, blocker, blocker=blocker), None, [], None
        fit = ctx.get("hardware_fit")
        launch_opts = fit.launch_options if fit else "gamemoderun %command%"
        ctx["launch_uri"] = game.launch_uri()
        ctx["launch_options"] = launch_opts
        st = system.steam_status()
        if game.appid in st["installed_games"]:
            return ProbeResult("game_installed", True, f"{game.name} is installed"), None, [], None
        if game.store in ("gog", "epic"):
            step = PlanStep(
                id=f"game.install-{game.store}-{game.appid}",
                capability="game_installed",
                recipe_id=f"game.install-{game.store}-title",
                title=f"Install {game.name} via Heroic ({game.install_uri()})",
                working_text=f"Setting up {game.name} via Heroic…",
                action="heroic_install_game",
                params={"appid": game.appid, "store": game.store, "name": game.name, "uri": game.install_uri(), "launch_options": launch_opts},
                undoable=True,
                download_size_gb=game.disk_gb,
            )
            return ProbeResult("game_installed", False, f"{game.name} needs install"), step, ["game_store", "account_signed_in"], None
        if game.store == "lutris":
            step = PlanStep(
                id=f"game.install-lutris-{game.appid}",
                capability="game_installed",
                recipe_id="game.install-lutris-title",
                title=f"Install {game.name} via Lutris ({game.install_uri()})",
                working_text=f"Setting up {game.name} via Lutris…",
                action="lutris_install_game",
                params={"appid": game.appid, "slug": game.appid, "name": game.name, "uri": game.install_uri(), "launch_options": launch_opts},
                undoable=True,
                download_size_gb=game.disk_gb,
            )
            return ProbeResult("game_installed", False, f"{game.name} needs install"), step, ["game_store"], None
        step = PlanStep(
            id=f"game.install-{game.appid}",
            capability="game_installed",
            recipe_id="game.install-steam-title",
            title=f"Install {game.name} via Steam ({game.install_uri()})",
            working_text=f"Setting up {game.name}…",
            action="steam_install_game",
            params={"appid": game.appid, "name": game.name, "launch_options": launch_opts},
            undoable=True,
            download_size_gb=game.disk_gb,
        )
        return ProbeResult("game_installed", False, f"{game.name} needs install"), step, ["game_store", "account_signed_in", "proton_runtime"], None

    # ---- Hardware Autopilot (ADR 0038) ----
    if capability == "hw_wifi_ready":
        net = system.network_status() if hasattr(system, "network_status") else {"online": True}
        if net.get("online", True):
            return ProbeResult("hw_wifi_ready", True, "Wi-Fi is online and ready"), None, [], None
        step = PlanStep(
            id="hw.wifi.autopilot",
            capability="hw_wifi_ready",
            recipe_id="hw.wifi.autopilot",
            title="Unblock Wi-Fi, check missing firmware & reconnect saved network",
            working_text="Checking Wi-Fi radio, firmware, and saved networks…",
            action="hardware_advisory",
            params={"subsystem": "wifi", "message": "Wi-Fi autopilot ran rfkill unblock, firmware check, and reconnect."},
            undoable=True,
        )
        return ProbeResult("hw_wifi_ready", False, "Wi-Fi needs autopilot check"), step, [], None

    if capability == "hw_gpu_ready":
        vendor = hw.gpus[0].vendor if hw.gpus else "none"
        if vendor == "none":
            step = PlanStep(
                id="hw.gpu.vm-note",
                capability="hw_gpu_ready",
                recipe_id="hw.gpu.vm-note",
                title="No dedicated physical GPU detected (VM/integrated fallback)",
                working_text="Checking graphics capabilities…",
                action="hardware_advisory",
                params={"subsystem": "gpu", "message": "No dedicated physical GPU found; using standard Mesa software/integrated graphics."},
                undoable=False,
            )
            return ProbeResult("hw_gpu_ready", True, "No dedicated GPU (honest fallback)"), None, [], None
        return ProbeResult("hw_gpu_ready", True, f"{vendor.upper()} GPU ready for games"), None, [], None

    if capability == "hw_peripheral_ready":
        sub = str(intent.params.get("subsystem", "all"))
        step = PlanStep(
            id=f"hw.peripheral.{sub}",
            capability="hw_peripheral_ready",
            recipe_id="hw.peripheral.autopilot",
            title=f"Scan and configure {sub} drivers/firmware via Hardware Autopilot",
            working_text=f"Checking {sub} hardware and firmware…",
            action="hardware_advisory",
            params={"subsystem": sub, "message": f"Hardware Autopilot scanned {sub} devices and applied safe fixes."},
            undoable=True,
        )
        return ProbeResult("hw_peripheral_ready", False, f"{sub} autopilot check"), step, [], None

    return None


def _probe_peripherals_and_comms(
    capability: str,
    intent: GoalIntent,
    system: Any,
    answers: dict[str, str],
    ctx: dict[str, Any],
    hw: Any,
) -> tuple[ProbeResult, PlanStep | None, list[str], PreferenceQuestion | None] | None:
    # ---- Printing ----
    if capability == "cups_service":
        st = system.printer_status()
        if st["cups_installed"] and st["cups_running"]:
            return ProbeResult("cups_service", True, "CUPS running"), None, [], None
        rec = all_recipes()["print.enable-cups"]
        return ProbeResult("cups_service", False, "CUPS not running"), _step_from_recipe(rec), [], None

    if capability == "printer_ready":
        st = system.printer_status()
        if st["printers"]:
            ctx["printer"] = st["printers"][0]
            return ProbeResult("printer_ready", True, f"Printer {st['printers'][0]} ready"), None, [], None
        rec = all_recipes()["print.discover-printer"]
        return ProbeResult("printer_ready", False, "Discovering printer"), _step_from_recipe(rec), list(rec.requires), None

    if capability == "print_job":
        doc = str(intent.params.get("document") or intent.target)
        printer = ctx.get("printer") or "Default_Printer"
        step = PlanStep(
            id="print.send-job",
            capability="print_job",
            recipe_id="print.send-job",
            title=f"Print '{doc}' on {printer}",
            working_text=f"Sending {doc} to {printer}…",
            action="cups_print",
            params={"path": doc, "printer": printer},
            undoable=False,
        )
        return ProbeResult("print_job", False, "Ready to print"), step, ["cups_service", "printer_ready"], None

    # ---- Video call ----
    if capability == "camera_ready":
        st = system.media_device_status()
        if st["has_camera"]:
            return ProbeResult("camera_ready", True, "Camera detected"), None, [], None
        ctx.setdefault("warnings", []).append("No camera detected — you can still join audio-only.")
        return ProbeResult("camera_ready", True, "No camera (audio-only warning)"), None, [], None

    if capability == "mic_ready":
        st = system.media_device_status()
        if not st["has_mic"]:
            return ProbeResult("mic_ready", False, "No microphone detected", blocker="No microphone detected on this PC."), None, [], None
        if not st["mic_muted"]:
            return ProbeResult("mic_ready", True, "Microphone active"), None, [], None
        step = PlanStep(
            id="media.unmute-mic",
            capability="mic_ready",
            recipe_id="media.unmute-mic",
            title="Unmute microphone",
            working_text="Unmuting microphone…",
            action="check_media_device",
            params={"unmute_mic": True},
            undoable=True,
        )
        return ProbeResult("mic_ready", False, "Microphone muted"), step, [], None

    if capability == "video_call_launch":
        app_choice = _pref("video_call_app", answers)
        if not app_choice:
            q = PreferenceQuestion(
                key="video_call_app",
                question="Which app do you want for video calls?",
                options=["Google Meet", "Jitsi Meet", "Zoom"],
                default="Google Meet",
                reason="I'll remember this for future calls.",
            )
            return ProbeResult("video_call_launch", False, "Choose video call app"), None, [], q
        uris = {
            "Google Meet": "https://meet.google.com/new",
            "Jitsi Meet": "https://meet.jit.si/SiOSCall",
            "Zoom": "https://zoom.us/start/videomeeting",
        }
        uri = uris.get(app_choice, "https://meet.google.com/new")
        ctx["launch_uri"] = uri
        step = PlanStep(
            id="call.launch",
            capability="video_call_launch",
            recipe_id="call.launch",
            title=f"Start video call with {intent.target} via {app_choice}",
            working_text=f"Opening {app_choice}…",
            action="launch_uri",
            params={"uri": uri, "suppress_helper": "call"},
            undoable=False,
        )
        return ProbeResult("video_call_launch", False, "Ready to start call"), step, ["browser", "audio_ready", "mic_ready"], None

    # ---- Account sign-in handoff (Steam / Spotify — never stores passwords) ----
    if capability == "account_signed_in":
        game = ctx.get("game")
        if intent.goal_id == "play_game":
            store = game.store if game else "steam"
            account = f"heroic_{store}" if store in ("gog", "epic") else ("steam" if store == "steam" else "")
        else:
            account = "spotify" if "spotify" in str(ctx.get("music_service") or "").lower() else ""
        if not account or system.is_account_signed_in(account):
            return ProbeResult("account_signed_in", True, f"{account or 'Account'} signed in"), None, [], None
        uri = {
            "steam": "steam://open/main",
            "heroic_gog": "heroic://login/gog",
            "heroic_epic": "heroic://login/epic",
            "spotify": "https://accounts.spotify.com/",
        }.get(account, "steam://open/main")
        step = PlanStep(
            id=f"account.signin-{account}",
            capability="account_signed_in",
            recipe_id=f"account.signin-{account}",
            title=f"Sign in to {account.title()} (official window — SiOS never stores passwords)",
            working_text=f"Waiting for {account.title()} sign-in…",
            action="account_signin",
            params={"account": account, "uri": uri},
            undoable=False,
        )
        return ProbeResult("account_signed_in", False, f"{account.title()} sign-in needed"), step, [], None

    # ---- Impossible / unsupported goal (honest alternative, never a dead end) ----
    if capability == "impossible_check":
        reason = str(intent.params.get("reason") or "This goal cannot be completed on this PC.")
        alts = list(intent.params.get("alternatives") or [])
        ctx["alternatives"] = alts
        return ProbeResult("impossible_check", False, reason, blocker=reason), None, [], None

    return None


def _probe_docs_and_sios_features(
    capability: str,
    intent: GoalIntent,
    system: Any,
    answers: dict[str, str],
    ctx: dict[str, Any],
    hw: Any,
) -> tuple[ProbeResult, PlanStep | None, list[str], PreferenceQuestion | None] | None:
    # ---- DOCX document viewer & opener ----
    if capability == "docx_viewer":
        found = system.has_any_package(["docx2txt", "pandoc", "libreoffice-writer"])
        if found:
            return ProbeResult("docx_viewer", True, f"Document tool '{found}' installed"), None, [], None
        step = PlanStep(
            id="doc.install-docx2txt",
            capability="docx_viewer",
            recipe_id="doc.install-docx2txt",
            title="Install document viewer (docx2txt)",
            working_text="Installing document support…",
            action="apt_install",
            params={"packages": ["docx2txt"]},
            undoable=True,
            download_size_gb=0.001,
        )
        return ProbeResult("docx_viewer", False, "No .docx viewer installed"), step, [], None

    if capability == "docx_open":
        target = str(intent.params.get("file") or intent.target)
        step = PlanStep(
            id="doc.open-docx",
            capability="docx_open",
            recipe_id="doc.open-docx",
            title=f"Open document '{target}'",
            working_text=f"Opening {Path(target).name}…",
            action="open_docx",
            params={"file": target},
            undoable=False,
        )
        return ProbeResult("docx_open", False, "Ready to open document"), step, [], None

    # ---- PDF viewer & opener ----
    if capability == "pdf_viewer":
        found = system.has_any_package(["poppler-utils", "evince", "mupdf"])
        if found:
            return ProbeResult("pdf_viewer", True, f"PDF tool '{found}' installed"), None, [], None
        step = PlanStep(
            id="pdf.install-poppler",
            capability="pdf_viewer",
            recipe_id="pdf.install-poppler",
            title="Install PDF viewer tools (poppler-utils)",
            working_text="Installing PDF support…",
            action="apt_install",
            params={"packages": ["poppler-utils"]},
            undoable=True,
            download_size_gb=0.005,
        )
        return ProbeResult("pdf_viewer", False, "No PDF viewer installed"), step, [], None

    if capability == "pdf_open":
        target = str(intent.params.get("file") or intent.target)
        step = PlanStep(
            id="pdf.open-pdf",
            capability="pdf_open",
            recipe_id="pdf.open-pdf",
            title=f"Open PDF '{target}'",
            working_text=f"Opening {Path(target).name}…",
            action="open_pdf",
            params={"file": target},
            undoable=False,
        )
        return ProbeResult("pdf_open", False, "Ready to open PDF"), step, [], None

    # ---- Video converter (ffmpeg) ----
    if capability == "video_converter":
        if system.has_package("ffmpeg"):
            return ProbeResult("video_converter", True, "ffmpeg installed"), None, [], None
        step = PlanStep(
            id="media.install-ffmpeg",
            capability="video_converter",
            recipe_id="media.install-ffmpeg",
            title="Install video converter (ffmpeg)",
            working_text="Installing ffmpeg…",
            action="apt_install",
            params={"packages": ["ffmpeg"]},
            undoable=True,
            download_size_gb=0.05,
        )
        return ProbeResult("video_converter", False, "ffmpeg not installed"), step, [], None

    if capability == "personal_me_ready":
        mode = str(intent.params.get("mode") or "show")
        phrase = str(intent.params.get("phrase") or intent.raw_text)
        title = f"Personal learning ({mode})"
        step = PlanStep(
            id="personal.me",
            capability="personal_me_ready",
            recipe_id="personal.me",
            title=title,
            working_text="Checking your local personal model…",
            action="personal_me_execute",
            params={"mode": mode, "phrase": phrase},
            undoable=True,
        )
        return ProbeResult("personal_me_ready", False, title), step, [], None
    if capability == "privacy_receipt_ready":
        mode = str(intent.params.get("mode") or "receipt")
        title = f"Weekly Privacy Receipt ({mode})"
        step = PlanStep(
            id="privacy.receipt",
            capability="privacy_receipt_ready",
            recipe_id="privacy.receipt",
            title=title,
            working_text="Verifying PrivacyLedger hash chain and generating receipt…",
            action="privacy_receipt_execute",
            params={"mode": mode},
            undoable=True,
        )
        return ProbeResult("privacy_receipt_ready", False, title), step, [], None
    if capability == "offline_catchup_ready":
        mode = str(intent.params.get("mode") or "prepare")
        days = int(intent.params.get("days", 42))
        budget_mb = float(intent.params.get("budget_mb", 2048.0))
        title = f"Offline & smart catch-up ({mode})"
        step = PlanStep(
            id="offline.manage",
            capability="offline_catchup_ready",
            recipe_id="offline.manage",
            title=title,
            working_text="Preparing offline caches / catch-up plan…",
            action="offline_catchup_execute",
            params={"mode": mode, "days": days, "budget_mb": budget_mb},
            undoable=True,
        )
        return ProbeResult("offline_catchup_ready", False, title), step, [], None
    if capability == "resume_session_ready":
        mode = str(intent.params.get("mode") or "restore")
        query = str(intent.params.get("query") or intent.raw_text)
        title = f"Pick up where you left off ({mode})"
        step = PlanStep(
            id="resume.session",
            capability="resume_session_ready",
            recipe_id="resume.session",
            title=title,
            working_text="Checking saved local session context…",
            action="resume_session_execute",
            params={"mode": mode, "query": query},
            undoable=True,
        )
        return ProbeResult("resume_session_ready", False, title), step, [], None
    if capability == "power_sharing_ready":
        mode = str(intent.params.get("mode") or "borrow")
        enable = bool(intent.params.get("enable", True))
        night_only = bool(intent.params.get("night_only", False))
        title = f"Configure Ants power sharing ({mode}={'on' if enable else 'off'})"
        step = PlanStep(
            id="power.configure",
            capability="power_sharing_ready",
            recipe_id="power.configure",
            title=title,
            working_text="Updating encrypted Ants power sharing settings…",
            action="power_sharing_execute",
            params={"mode": mode, "enable": enable, "night_only": night_only},
            undoable=True,
        )
        return ProbeResult("power_sharing_ready", False, title), step, [], None
    if capability == "app_maker_ready":
        prompt = str(intent.params.get("prompt") or intent.raw_text)
        tmpl = str(intent.params.get("template") or "tracker")
        rec_custom = bool(intent.params.get("recommend_custom", True))
        proven = list(intent.params.get("proven_apps") or [])
        if rec_custom:
            title = f"Build & sandbox-test custom '{tmpl}' mini-app"
            working = f"Building and testing your '{tmpl}' mini-app in sandbox…"
        else:
            top = proven[0]["name"] if proven else "recommended app"
            title = f"Propose proven app ({top}) or build custom mini-app"
            working = f"Checking proven apps for '{prompt[:40]}'…"
        step = PlanStep(
            id="apps.make-or-find",
            capability="app_maker_ready",
            recipe_id="apps.make-or-find",
            title=title,
            working_text=working,
            action="app_maker_execute",
            params={
                "prompt": prompt,
                "recommend_custom": rec_custom,
                "proven_apps": proven,
            },
            undoable=True,
        )
        return ProbeResult("app_maker_ready", False, title), step, [], None

    if capability == "rewind_state":
        raw_req = str(intent.params.get("raw_request") or intent.raw_text)
        scope = str(intent.params.get("scope") or "whole_system")
        scope_target = str(intent.params.get("scope_target") or "")
        keep_newer = bool(intent.params.get("keep_newer_files", True))
        undo_rw = bool(intent.params.get("undo_rewind", False))
        when_lbl = str(intent.params.get("human_when") or "previous snapshot")
        big = (not undo_rw) and (scope in ("whole_system", "home", "app") or not keep_newer)
        preview_note = ""
        try:
            from sios.rewind.engine import RewindEngine
            eng = RewindEngine()
            if eng.store.load_index() and not undo_rw:
                pv = eng.preview(raw_req, scope=scope, scope_target=scope_target, keep_newer_files=keep_newer)
                preview_note = pv.summary
                big = pv.requires_confirmation
        except (ImportError, OSError, ValueError):
            pass
        step_title = (
            "Undo the last rewind"
            if undo_rw
            else f"Rewind {scope.replace('_', ' ')} to {when_lbl}"
        )
        step = PlanStep(
            id="rewind.execute",
            capability="rewind_state",
            recipe_id="rewind.execute",
            title=step_title,
            working_text="Rewinding safely (saving a pre-rewind snapshot first)…",
            action="rewind_execute",
            params={
                "raw_request": raw_req,
                "scope": scope,
                "scope_target": scope_target,
                "keep_newer_files": keep_newer,
                "undo_rewind": undo_rw,
            },
            requires_confirmation=big,
            confirmation_reason=preview_note or f"Preview before rewinding {scope} to {when_lbl} (newer personal files kept by default; rewind is itself undoable).",
            undoable=True,
        )
        return ProbeResult("rewind_state", False, preview_note or f"Ready to rewind {scope}"), step, [], None

    return None


def _probe_media_archive_and_fallback(
    capability: str,
    intent: GoalIntent,
    system: Any,
    answers: dict[str, str],
    ctx: dict[str, Any],
    hw: Any,
) -> tuple[ProbeResult, PlanStep | None, list[str], PreferenceQuestion | None] | None:
    if capability == "video_convert":
        src = str(intent.params.get("source") or intent.target)
        dst = str(intent.params.get("output") or str(Path(src).with_suffix(".mp4")))
        step = PlanStep(
            id="media.convert-video",
            capability="video_convert",
            recipe_id="media.convert-video",
            title=f"Convert '{Path(src).name}' to '{Path(dst).name}'",
            working_text=f"Converting {Path(src).name}…",
            action="convert_video",
            params={"source": src, "output": dst},
            undoable=True,
        )
        return ProbeResult("video_convert", False, "Ready to convert video"), step, [], None

    # ---- Archive extractor (7zip / rar) ----
    if capability == "archive_extractor":
        found = system.has_any_package(["7zip", "p7zip-full", "unrar-free"])
        if found:
            return ProbeResult("archive_extractor", True, f"Archive tool '{found}' installed"), None, [], None
        step = PlanStep(
            id="archive.install-7zip",
            capability="archive_extractor",
            recipe_id="archive.install-7zip",
            title="Install archive tool (7zip)",
            working_text="Installing 7zip…",
            action="apt_install",
            params={"packages": ["7zip"]},
            undoable=True,
            download_size_gb=0.003,
        )
        return ProbeResult("archive_extractor", False, "No .7z/.rar extractor installed"), step, [], None

    if capability == "archive_unpack":
        arc = str(intent.params.get("archive") or intent.target)
        out_dir = str(intent.params.get("output_dir") or (str(Path(arc).with_suffix("")) + "_extracted"))
        step = PlanStep(
            id="archive.unpack",
            capability="archive_unpack",
            recipe_id="archive.unpack",
            title=f"Unpack '{Path(arc).name}'",
            working_text=f"Unpacking {Path(arc).name}…",
            action="unpack_archive",
            params={"archive": arc, "output_dir": out_dir},
            undoable=True,
        )
        return ProbeResult("archive_unpack", False, "Ready to unpack archive"), step, [], None

    # ---- Generic composable tool graph, safety refusal & clarification ----
    generic_probe = probe_generic_capability(capability, intent, system, answers, ctx)
    if generic_probe is not None:
        return generic_probe

    # ---- Open any file (reuses open-anything ladder!) ----
    if capability == "file_opener":
        target = str(intent.params.get("file") or intent.target)
        step = PlanStep(
            id="file.open-anything",
            capability="file_opener",
            recipe_id="file.open-anything",
            title=f"Open '{target}' using SiOS open-anything",
            working_text=f"Opening {target}…",
            action="open_anything",
            params={"target": target},
            undoable=False,
        )
        return ProbeResult("file_opener", False, "Delegating to open-anything ladder"), step, [], None

    if hasattr(system, "has_custom_capability") and system.has_custom_capability(capability):
        return ProbeResult(capability, True, f"{capability} satisfied"), None, [], None
    # Check learned/custom recipes for unknown capability
    for rec in all_recipes().values():
        if rec.capability == capability:
            return ProbeResult(capability, False, f"Using learned recipe {rec.id}"), _step_from_recipe(rec), list(rec.requires), None
    return ProbeResult(capability, False, f"No built-in recipe for capability '{capability}'"), None, [], None


def probe_and_select(
    capability: str,
    intent: GoalIntent,
    system: Any,
    answers: dict[str, str],
    ctx: dict[str, Any],
) -> tuple[ProbeResult, PlanStep | None, list[str], PreferenceQuestion | None]:
    """Probe one capability across domain probers."""
    hw = system.hardware_profile()
    for prober in (
        _probe_audio_and_web,
        _probe_gaming_and_hw,
        _probe_peripherals_and_comms,
        _probe_docs_and_sios_features,
    ):
        hit = prober(capability, intent, system, answers, ctx, hw)
        if hit is not None:
            return hit
    res = _probe_media_archive_and_fallback(capability, intent, system, answers, ctx, hw)
    assert res is not None
    return res


def _step_from_recipe(
    rec: CapabilityRecipe,
    *,
    title: str | None = None,
    working_text: str | None = None,
    params: dict[str, Any] | None = None,
) -> PlanStep:
    return PlanStep(
        id=rec.id,
        capability=rec.capability,
        recipe_id=rec.id,
        title=title or rec.title,
        working_text=working_text or rec.working_text,
        action=rec.action,
        params=dict(params) if params is not None else dict(rec.params),
        requires_confirmation=(rec.risk_level == "confirm"),
        confirmation_reason=rec.confirmation_reason,
        undoable=True,
        requires_reboot=rec.requires_reboot,
        download_size_gb=rec.download_size_gb,
    )


def _ensure_game_context(
    intent: GoalIntent,
    system: Any,
    ctx: dict[str, Any],
    answers: dict[str, str] | None = None,
) -> GameInfo | None:
    if "game_resolved" in ctx:
        return ctx.get("game")
    query = str(intent.params.get("game_query") or intent.target)
    online = system.is_online()
    preferred = str(intent.params.get("preferred_store") or (answers or {}).get("game_store") or "").strip()
    if preferred:
        game = resolve_game(query, preferred_store=preferred, online=online)
    else:
        matches = find_matching_games(query, online=online)
        steam_match = next((g for g in matches if g.store == "steam"), None)
        if steam_match is not None:
            game = steam_match
        elif len(matches) > 1:
            ctx["ambiguous_stores"] = matches
            return None
        else:
            game = matches[0] if matches else None
    ctx["game_resolved"] = True
    ctx["game"] = game
    if not online:
        ctx.setdefault("warnings", []).append("Offline mode: using cached game catalog (skipped live Steam/ProtonDB lookup).")
    if game is not None:
        hw = system.hardware_profile()
        fit = assess_hardware_fit(game, hw)
        ctx["hardware_fit"] = fit
        if fit.tier in ("low", "struggle"):
            ctx.setdefault("warnings", []).append(fit.message)
    return game
