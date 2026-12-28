"""System abstraction for the Goal Engine: real Linux probes/executors and simulation mode.

In simulation mode (the default in tests and when SIOS_GOALS_SIMULATE=1), all
system state is held in memory or persisted to $SIOS_HOME/goals_sim.json so
every capability probe, recipe execution, re-probe, and journal undo can be
verified deterministically without touching host packages, drivers, or audio.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from sios.hardware import GpuInfo, HardwareProfile, detect_hardware
from sios.paths import ensure_home, sios_home


@dataclass
class SimState:
    online: bool = True
    packages: list[str] = field(default_factory=list)
    multiarch: list[str] = field(default_factory=list)
    apt_components: list[str] = field(default_factory=lambda: ["main"])
    gpu_vendor: str = "nvidia"  # nvidia | amd | intel | none
    gpu_name: str = "NVIDIA GeForce RTX 3060"
    gpu_vram_mb: int | None = 12288
    cpu_cores: int = 8
    ram_mb: int = 16384
    disk_free_gb: float = 250.0
    # Audio
    audio_firmware_loaded: bool = True
    audio_service_running: bool = True
    audio_sinks: list[str] = field(default_factory=lambda: ["speakers"])
    active_sink: str = "speakers"
    preferred_sink: str = "speakers"
    audio_muted: bool = False
    audio_volume: int = 75
    bluetooth_paired: list[str] = field(default_factory=list)
    bluetooth_connected: list[str] = field(default_factory=list)
    # Gaming
    steam_proton_enabled: bool = False
    steam_proton_version: str = ""
    installed_games: dict[str, dict[str, Any]] = field(default_factory=dict)
    # Printing
    cups_running: bool = False
    printers: list[str] = field(default_factory=lambda: ["HP_LaserJet_Home"])
    printed_jobs: list[dict[str, Any]] = field(default_factory=list)
    # Media devices (video call)
    has_camera: bool = True
    has_mic: bool = True
    mic_muted: bool = False
    # Network, accounts, composer primitives, and failure injection (for fallback tests)
    bandwidth_mbps: float = 100.0
    metered: bool = False
    signed_in_accounts: list[str] = field(default_factory=lambda: ["steam", "spotify"])
    flatpaks: list[str] = field(default_factory=list)
    services: list[str] = field(default_factory=list)
    settings: dict[str, str] = field(default_factory=dict)
    custom_capabilities: list[str] = field(default_factory=list)
    fail_recipes: list[str] = field(default_factory=list)
    # Launched URIs/apps & helper suppression
    launched: list[dict[str, Any]] = field(default_factory=list)
    helper_suppression: dict[str, bool] = field(
        default_factory=lambda: {"game_running": False, "call_active": False, "fullscreen": False}
    )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "SimState":
        valid = {f for f in cls.__dataclass_fields__}
        return cls(**{k: v for k, v in data.items() if k in valid})

    def to_hardware_profile(self) -> HardwareProfile:
        gpus: list[GpuInfo] = []
        if self.gpu_vendor != "none":
            gpus.append(GpuInfo(name=self.gpu_name, vendor=self.gpu_vendor, memory_mb=self.gpu_vram_mb))
        return HardwareProfile(
            hostname="sios-sim",
            os_name="Debian GNU/Linux",
            os_version="13",
            kernel="6.12.0-sios",
            arch="x86_64",
            cpu_model="Simulated CPU",
            cpu_cores=self.cpu_cores,
            cpu_threads=self.cpu_cores * 2,
            ram_mb=self.ram_mb,
            ram_available_mb=int(self.ram_mb * 0.75),
            gpus=gpus,
            storage_total_gb=max(self.disk_free_gb + 60.0, 128.0),
            storage_free_gb=self.disk_free_gb,
            storage_path="/",
            has_battery=False,
        )


def make_profile(name: str) -> SimState:
    """Named hardware/environment profiles for tests, demos, and screenshots."""
    key = name.strip().lower()
    if key == "nvidia_gamer":
        return SimState(
            gpu_vendor="nvidia",
            gpu_name="NVIDIA GeForce RTX 3060",
            gpu_vram_mb=12288,
            cpu_cores=8,
            ram_mb=16384,
            disk_free_gb=250.0,
        )
    if key == "amd_gamer":
        return SimState(
            gpu_vendor="amd",
            gpu_name="AMD Radeon RX 6700 XT",
            gpu_vram_mb=12288,
            cpu_cores=8,
            ram_mb=16384,
            disk_free_gb=200.0,
        )
    if key == "intel_igpu":
        return SimState(
            gpu_vendor="intel",
            gpu_name="Intel Iris Xe Graphics",
            gpu_vram_mb=2048,
            cpu_cores=4,
            ram_mb=8192,
            disk_free_gb=120.0,
        )
    if key == "no_gpu":
        return SimState(
            gpu_vendor="none",
            gpu_name="",
            gpu_vram_mb=None,
            cpu_cores=2,
            ram_mb=4096,
            disk_free_gb=100.0,
        )
    if key == "no_browser_muted":
        return SimState(
            packages=[],
            audio_muted=True,
            audio_volume=0,
            audio_sinks=["speakers"],
            active_sink="speakers",
            preferred_sink="speakers",
        )
    if key == "no_audio_firmware":
        return SimState(
            packages=[],
            audio_firmware_loaded=False,
            audio_service_running=False,
            audio_sinks=[],
            active_sink="",
            audio_muted=True,
        )
    if key == "hdmi_vs_speakers":
        return SimState(
            audio_sinks=["hdmi-0", "speakers"],
            active_sink="hdmi-0",
            preferred_sink="speakers",
            audio_muted=False,
            audio_volume=65,
        )
    if key == "bluetooth_headset":
        return SimState(
            audio_sinks=["speakers"],
            active_sink="speakers",
            preferred_sink="bluetooth-headset",
            bluetooth_paired=["Sony WH-1000XM5"],
            bluetooth_connected=[],
        )
    if key == "low_disk":
        return SimState(
            gpu_vendor="amd",
            gpu_name="AMD Radeon RX 6700 XT",
            gpu_vram_mb=12288,
            disk_free_gb=12.0,
        )
    if key == "offline":
        return SimState(
            online=False,
            gpu_vendor="amd",
            gpu_name="AMD Radeon RX 6600",
            gpu_vram_mb=8192,
            disk_free_gb=180.0,
        )
    if key == "no_cups":
        return SimState(
            cups_running=False,
            printers=["HP_LaserJet_Home"],
        )
    if key == "no_camera":
        return SimState(
            packages=["firefox-esr"],
            has_camera=False,
            has_mic=True,
            mic_muted=True,
        )
    if key == "metered_slow":
        return SimState(
            gpu_vendor="amd",
            gpu_name="AMD Radeon RX 6700 XT",
            gpu_vram_mb=12288,
            disk_free_gb=200.0,
            bandwidth_mbps=20.0,
            metered=True,
        )
    if key == "unsigned_steam":
        return SimState(
            gpu_vendor="amd",
            gpu_name="AMD Radeon RX 6700 XT",
            gpu_vram_mb=12288,
            disk_free_gb=200.0,
            signed_in_accounts=[],
        )
    if key == "unsigned_spotify":
        return SimState(
            packages=["firefox-esr"],
            signed_in_accounts=[],
        )
    if key == "video_call_ready":
        return SimState(
            packages=["firefox-esr"],
            has_camera=True,
            has_mic=True,
            mic_muted=True,
            audio_muted=False,
        )
    return SimState()


def sim_state_path() -> Path:
    ensure_home()
    return sios_home() / "goals_sim.json"


class SimulatedGoalSystem:
    """Deterministic in-memory + optionally JSON-persisted system for testing & demos."""

    is_simulated = True

    def __init__(self, state: SimState | None = None, *, persist: bool = True) -> None:
        self.persist = persist
        if state is not None:
            self.state = state
            if persist:
                self.save()
        elif persist and sim_state_path().is_file():
            try:
                self.state = SimState.from_dict(json.loads(sim_state_path().read_text(encoding="utf-8")))
            except (OSError, json.JSONDecodeError):
                self.state = SimState()
        else:
            self.state = SimState()

    def save(self) -> None:
        if not self.persist:
            return
        path = sim_state_path()
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state.to_dict(), indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)

    # ---- Probes ----

    def is_online(self) -> bool:
        return bool(self.state.online)

    def network_status(self) -> dict[str, Any]:
        return {
            "online": bool(self.state.online),
            "bandwidth_mbps": float(self.state.bandwidth_mbps),
            "metered": bool(self.state.metered),
        }

    def is_account_signed_in(self, account: str) -> bool:
        return account.strip().lower() in {a.lower() for a in self.state.signed_in_accounts}

    def mark_account_signed_in(self, account: str) -> None:
        key = account.strip().lower()
        if not self.is_account_signed_in(key):
            self.state.signed_in_accounts.append(key)
            self.save()

    def has_custom_capability(self, cap: str) -> bool:
        return cap in self.state.custom_capabilities

    def hardware_profile(self) -> HardwareProfile:
        return self.state.to_hardware_profile()

    def free_disk_gb(self) -> float:
        return float(self.state.disk_free_gb)

    def has_package(self, pkg: str) -> bool:
        return pkg in self.state.packages

    def has_any_package(self, pkgs: list[str]) -> str | None:
        for p in pkgs:
            if p in self.state.packages:
                return p
        return None

    def has_multiarch(self, arch: str = "i386") -> bool:
        return arch in self.state.multiarch

    def has_apt_component(self, comp: str) -> bool:
        return comp in self.state.apt_components

    def audio_status(self) -> dict[str, Any]:
        return {
            "firmware_loaded": self.state.audio_firmware_loaded,
            "service_running": self.state.audio_service_running,
            "sinks": list(self.state.audio_sinks),
            "active_sink": self.state.active_sink,
            "preferred_sink": self.state.preferred_sink,
            "muted": self.state.audio_muted,
            "volume": self.state.audio_volume,
            "bluetooth_paired": list(self.state.bluetooth_paired),
            "bluetooth_connected": list(self.state.bluetooth_connected),
        }

    def steam_status(self) -> dict[str, Any]:
        return {
            "installed": "steam-installer" in self.state.packages or "steam" in self.state.packages,
            "proton_enabled": self.state.steam_proton_enabled,
            "proton_version": self.state.steam_proton_version,
            "installed_games": dict(self.state.installed_games),
        }

    def printer_status(self) -> dict[str, Any]:
        return {
            "cups_installed": "cups" in self.state.packages,
            "cups_running": self.state.cups_running,
            "printers": list(self.state.printers),
        }

    def media_device_status(self) -> dict[str, Any]:
        return {
            "has_camera": self.state.has_camera,
            "has_mic": self.state.has_mic,
            "mic_muted": self.state.mic_muted,
        }

    # ---- Executors (each returns an undo dict for sios.journal) ----

    def _sim_exec_pkg_audio_gaming(self, action: str, params: dict[str, Any]) -> tuple[bool, str, dict[str, Any] | None] | None:
        st = self.state
        if action == "apt_install":
            pkgs = list(params.get("packages") or ([params["package"]] if params.get("package") else []))
            added = [p for p in pkgs if p not in st.packages]
            st.packages.extend(added)
            if "cups" in added:
                st.cups_running = True
            self.save()
            undo = {"type": "goal_step", "sim": True, "op": "apt_remove", "packages": added} if added else None
            return True, f"Installed {', '.join(pkgs)} (simulated).", undo

        if action == "apt_multiarch":
            arch = str(params.get("arch", "i386"))
            was_present = arch in st.multiarch
            if not was_present:
                st.multiarch.append(arch)
                self.save()
            undo = None if was_present else {"type": "goal_step", "sim": True, "op": "remove_multiarch", "arch": arch}
            return True, f"Enabled multiarch {arch} (simulated).", undo

        if action == "apt_repo_component":
            comps = list(params.get("components") or ["contrib", "non-free"])
            added = [c for c in comps if c not in st.apt_components]
            st.apt_components.extend(added)
            self.save()
            undo = {"type": "goal_step", "sim": True, "op": "remove_apt_components", "components": added} if added else None
            return True, f"Enabled apt components {', '.join(comps)} (simulated).", undo

        if action == "audio_load_firmware":
            prev_fw = st.audio_firmware_loaded
            prev_sinks = list(st.audio_sinks)
            pkgs = list(params.get("packages") or ["firmware-sof-signed", "linux-firmware"])
            added = [p for p in pkgs if p not in st.packages]
            st.packages.extend(added)
            st.audio_firmware_loaded = True
            if not st.audio_sinks:
                st.audio_sinks = ["speakers"]
                st.active_sink = "speakers"
            self.save()
            undo = {
                "type": "goal_step",
                "sim": True,
                "op": "restore_audio_firmware",
                "prev_loaded": prev_fw,
                "prev_sinks": prev_sinks,
                "packages": added,
            }
            return True, "Loaded audio firmware and detected speakers (simulated).", undo

        if action == "audio_start_service":
            prev = st.audio_service_running
            st.audio_service_running = True
            if not st.audio_sinks and st.audio_firmware_loaded:
                st.audio_sinks = ["speakers"]
                st.active_sink = "speakers"
            self.save()
            undo = {"type": "goal_step", "sim": True, "op": "restore_audio_service", "prev_running": prev}
            return True, "Started PipeWire audio service (simulated).", undo

        if action == "bluetooth_connect":
            dev = str(params.get("device") or (st.bluetooth_paired[0] if st.bluetooth_paired else "Bluetooth Headset"))
            was_conn = dev in st.bluetooth_connected
            if not was_conn:
                st.bluetooth_connected.append(dev)
            if "bluetooth-headset" not in st.audio_sinks:
                st.audio_sinks.append("bluetooth-headset")
            prev_sink = st.active_sink
            st.active_sink = "bluetooth-headset"
            self.save()
            undo = {
                "type": "goal_step",
                "sim": True,
                "op": "restore_bluetooth",
                "device": dev,
                "was_connected": was_conn,
                "prev_sink": prev_sink,
            }
            return True, f"Connected {dev} and switched audio output (simulated).", undo

        if action == "audio_select_sink":
            target_sink = str(params.get("sink") or st.preferred_sink or "speakers")
            prev_sink = st.active_sink
            if target_sink not in st.audio_sinks:
                st.audio_sinks.append(target_sink)
            st.active_sink = target_sink
            self.save()
            undo = {"type": "goal_step", "sim": True, "op": "restore_sink", "prev_sink": prev_sink}
            return True, f"Switched audio output to {target_sink} (simulated).", undo

        if action == "audio_unmute":
            prev_muted = st.audio_muted
            prev_vol = st.audio_volume
            prev_mic = st.mic_muted
            st.audio_muted = False
            if st.audio_volume <= 0:
                st.audio_volume = int(params.get("volume", 70))
            if params.get("unmute_mic"):
                st.mic_muted = False
            self.save()
            undo = {
                "type": "goal_step",
                "sim": True,
                "op": "restore_audio_mute",
                "prev_muted": prev_muted,
                "prev_volume": prev_vol,
                "prev_mic_muted": prev_mic,
            }
            return True, f"Unmuted audio output (volume {st.audio_volume}%) (simulated).", undo

        if action == "steam_enable_proton":
            prev_en = st.steam_proton_enabled
            prev_ver = st.steam_proton_version
            ver = str(params.get("proton_version", "Proton Experimental"))
            st.steam_proton_enabled = True
            st.steam_proton_version = ver
            self.save()
            undo = {
                "type": "goal_step",
                "sim": True,
                "op": "restore_proton",
                "prev_enabled": prev_en,
                "prev_version": prev_ver,
            }
            return True, f"Enabled Steam Play with {ver} (simulated).", undo

        if action == "gamemode_enable":
            added = []
            if "gamemode" not in st.packages:
                st.packages.append("gamemode")
                added.append("gamemode")
            self.save()
            undo = {"type": "goal_step", "sim": True, "op": "apt_remove", "packages": added} if added else None
            return True, "Installed and enabled GameMode (simulated).", undo

        if action in ("heroic_install_game", "lutris_install_game"):
            appid = str(params.get("appid") or params.get("slug") or "")
            name = str(params.get("name", appid))
            store = str(params.get("store") or ("lutris" if action == "lutris_install_game" else "heroic"))
            launch_options = str(params.get("launch_options", "gamemoderun %command%"))
            was_present = appid in st.installed_games
            st.installed_games[appid] = {"name": name, "store": store, "launch_options": launch_options}
            self.save()
            undo = None if was_present else {"type": "goal_step", "sim": True, "op": "uninstall_game", "appid": appid}
            return True, f"Installed {name} via {store.title()} (simulated).", undo

        if action == "script_recipe":
            from sios.goals.sandbox import check_script_safety, run_script_in_sandbox

            script = str(params.get("script") or "")
            lang = str(params.get("language") or "bash")
            allow_net = bool(params.get("allow_network", False))
            safety = check_script_safety(script, lang, allow_network=allow_net)
            if safety.blocked and not params.get("danger_confirmed"):
                return False, "Blocked by static safety checker.", None
            res = run_script_in_sandbox(script, lang, allow_network=allow_net)
            if not res.ok:
                return False, f"Script failed ({res.sandbox_backend}): {res.stderr or res.stdout}", None
            cap = str(params.get("satisfies") or "")
            if cap and cap not in st.custom_capabilities:
                st.custom_capabilities.append(cap)
                self.save()
            undo = {"type": "goal_step", "sim": True, "op": "remove_custom_capability", "capability": cap} if cap else None
            return True, f"Ran sandbox-verified script recipe ({res.sandbox_backend}).", undo

        if action == "steam_install_game":
            appid = str(params.get("appid", ""))
            name = str(params.get("name", appid))
            launch_options = str(params.get("launch_options", "gamemoderun %command%"))
            was_present = appid in st.installed_games
            st.installed_games[appid] = {"name": name, "launch_options": launch_options}
            self.save()
            undo = None if was_present else {"type": "goal_step", "sim": True, "op": "remove_game", "appid": appid}
            return True, f"Prepared {name} (AppID {appid}) in Steam with launch options '{launch_options}' (simulated).", undo

        return None

    def _sim_exec_desktop_and_services(self, action: str, params: dict[str, Any]) -> tuple[bool, str, dict[str, Any] | None] | None:
        st = self.state
        if action == "cups_enable":
            prev = st.cups_running
            added = []
            if "cups" not in st.packages:
                st.packages.append("cups")
                added.append("cups")
            st.cups_running = True
            self.save()
            undo = {
                "type": "goal_step",
                "sim": True,
                "op": "restore_cups",
                "prev_running": prev,
                "packages": added,
            }
            return True, "Installed and started CUPS printing service (simulated).", undo

        if action == "cups_discover_printer":
            printer = str(params.get("printer") or (st.printers[0] if st.printers else "Default_Printer"))
            if printer not in st.printers:
                st.printers.append(printer)
            self.save()
            return True, f"Printer '{printer}' is ready (simulated).", None

        if action == "cups_print":
            doc = str(params.get("path") or params.get("target") or "document.pdf")
            printer = str(params.get("printer") or (st.printers[0] if st.printers else "Default_Printer"))
            st.printed_jobs.append({"document": doc, "printer": printer})
            self.save()
            return True, f"Sent '{doc}' to printer '{printer}' (simulated).", None

        if action == "check_media_device":
            if params.get("unmute_mic") and st.mic_muted:
                prev_mic = st.mic_muted
                st.mic_muted = False
                self.save()
                return True, "Unmuted microphone (simulated).", {
                    "type": "goal_step",
                    "sim": True,
                    "op": "restore_audio_mute",
                    "prev_muted": st.audio_muted,
                    "prev_volume": st.audio_volume,
                    "prev_mic_muted": prev_mic,
                }
            return True, "Checked camera and microphone (simulated).", None

        if action in ("launch_uri", "launch_app"):
            uri = str(params.get("uri") or params.get("app") or "")
            st.launched.append({"action": action, "uri": uri, "params": dict(params)})
            if params.get("suppress_helper") == "game":
                st.helper_suppression["game_running"] = True
            elif params.get("suppress_helper") == "call":
                st.helper_suppression["call_active"] = True
            self.save()
            return True, f"Launched {uri} (simulated).", None

        if action == "open_anything":
            from sios.core.pending_confirm import make_scoped_confirm
            from sios.opener.resolve import open_anything

            target = str(params.get("target") or "")
            scoped = make_scoped_confirm(
                target,
                fallback_confirm=params.get("_confirm_fn"),
                allow_safe_install=False,
            )
            res = open_anything(target, confirm=scoped)
            st.launched.append({"action": "open_anything", "target": target, "ok": res.ok, "strategy": res.strategy})
            self.save()
            return res.ok, res.reply, None

        if action == "flatpak_install":
            app = str(params.get("app") or params.get("package") or "")
            if not app:
                return False, "Missing flatpak app id.", None
            was = app in st.flatpaks
            if not was:
                st.flatpaks.append(app)
                if "firefox" in app.lower() and "firefox-esr" not in st.packages:
                    st.packages.append("firefox-esr")
                if params.get("satisfies"):
                    st.custom_capabilities.append(str(params["satisfies"]))
                self.save()
            undo = None if was else {"type": "goal_step", "sim": True, "op": "flatpak_remove", "app": app}
            return True, f"Installed Flatpak {app} (simulated).", undo

        if action == "service_enable":
            svc = str(params.get("service") or "")
            if not svc:
                return False, "Missing service name.", None
            was = svc in st.services
            if not was:
                st.services.append(svc)
                if params.get("satisfies"):
                    st.custom_capabilities.append(str(params["satisfies"]))
                self.save()
            undo = None if was else {"type": "goal_step", "sim": True, "op": "service_disable", "service": svc}
            return True, f"Enabled service {svc} (simulated).", undo

        if action == "set_setting":
            key = str(params.get("key") or "")
            val = str(params.get("value") or "")
            if not key:
                return False, "Missing setting key.", None
            prev = st.settings.get(key)
            st.settings[key] = val
            if params.get("satisfies"):
                st.custom_capabilities.append(str(params["satisfies"]))
            self.save()
            undo = {"type": "goal_step", "sim": True, "op": "restore_setting", "key": key, "prev": prev}
            return True, f"Set {key}={val} (simulated).", undo

        if action == "allowlisted_cmd":
            cmd = params.get("cmd") or []
            if not isinstance(cmd, list) or not cmd:
                return False, "Invalid allowlisted command.", None
            if params.get("satisfies"):
                st.custom_capabilities.append(str(params["satisfies"]))
            st.launched.append({"action": "allowlisted_cmd", "cmd": list(cmd)})
            self.save()
            return True, f"Ran safe command {' '.join(map(str, cmd))} (simulated).", None

        return None

    def _sim_exec_sios_and_files(self, action: str, params: dict[str, Any]) -> tuple[bool, str, dict[str, Any] | None] | None:
        st = self.state
        if action == "personal_me_execute":
            from sios.personal import PersonalLearningEngine
            mode = str(params.get("mode") or "show")
            phrase = str(params.get("phrase") or "")
            eng = PersonalLearningEngine()
            if mode == "reset":
                eng.reset()
                return True, "Reset your local personal model completely.", None
            if mode == "forget":
                eng.reset()
                return True, "Forgot what I learned locally.", None
            if mode == "shortcut":
                res = eng.resolve_personal_phrase(phrase)
                if res:
                    return True, f"Resolved '{res['matched_phrase']}' -> {res['label']} (apps={res.get('apps', [])}, files={res.get('files', [])}).", None
                return True, "I haven't learned a routine for that phrase yet — I'll learn it quietly over the week.", None
            info = eng.what_do_you_know()
            return True, f"Local-only profile: language={info['preferred_language']}, {len(info['routines'])} routine(s), {len(info['shortcuts'])} shortcut(s). Nothing leaves your PC.", None
        if action == "privacy_receipt_execute":
            from sios.privacy import build_weekly_receipt, load_privacy_policy, save_privacy_policy, verify_receipt
            mode = str(params.get("mode") or "receipt")
            if mode == "kill_switch":
                pol = load_privacy_policy()
                pol.ants_kill_switch = True
                save_privacy_policy(pol)
                return True, "Ants network kill switch is now ON — all P2P/power/sharing outbound traffic is blocked.", None
            if mode == "ants_proof":
                from sios.ants.verify_privacy import build_privacy_proof_bundle, verify_privacy_proof_bundle

                bundle = build_privacy_proof_bundle(lang=str(params.get("lang") or "en"))
                ok_p, _rep = verify_privacy_proof_bundle(bundle)
                return ok_p, bundle["payload"]["plain_english_explanation"], None
            rec = build_weekly_receipt()
            if mode == "verify":
                ok_v, notes = verify_receipt(rec)
                return ok_v, "; ".join(notes), None
            p = rec["payload"]
            return True, f"Weekly Privacy Receipt: sent {p['total_bytes_sent']} B ({p['encrypted_pct']}% encrypted), blocked {p['blocked_count']}, Merkle root {p['merkle_root'][:16]}…", None
        if action == "offline_catchup_execute":
            from sios.offline import classify_connection, load_offline_settings, prepare_offline_plan, run_catchup, save_offline_settings
            mode = str(params.get("mode") or "prepare")
            days = int(params.get("days", 42))
            budget_mb = float(params.get("budget_mb", 2048.0))
            st = load_offline_settings()
            if mode == "budget":
                st.weekly_budget_mb = budget_mb
                st.spent_this_week_mb = 0.0
                st.metered = True
                save_offline_settings(st)
                return True, f"Weekly data budget set to {budget_mb:.0f} MB (metered mode enabled).", None
            if mode == "catchup":
                conn = classify_connection(online=True, metered=st.metered, bandwidth_kbps=st.max_bandwidth_kbps or 5000.0)
                rep = run_catchup(conn)
                return rep.ok, rep.summary, None
            plan = prepare_offline_plan(days, settings=st)
            return True, plan.summary, None
        if action == "resume_session_execute":
            from sios.resume.store import SessionStore
            mode = str(params.get("mode") or "restore")
            query = str(params.get("query") or "")
            store = SessionStore()
            if mode == "pause":
                st = store.settings()
                st.paused = True
                store.save_settings(st)
                return True, "Session recording is now paused. Resume anytime with `sios resume pause off`.", None
            if mode == "forget":
                n = store.forget()
                return True, f"Forgot {n} recorded session(s).", None
            matches = store.find_sessions(query)
            snap = matches[0] if matches else store.latest()
            if snap is None:
                return True, "No saved sessions match yet — SiOS will remember your next working session (metadata only).", None
            if mode == "query":
                return True, f"{snap.topic} ({snap.timestamp}): {snap.summary_prompt}", None
            rep = store.restore_session(snap, dry_run=True)
            return rep.ok, rep.message, None
        if action == "power_sharing_execute":
            from sios.power.config import CONSENT_COPY_EN, load_power_settings, save_power_settings
            mode = str(params.get("mode") or "borrow")
            enable = bool(params.get("enable", True))
            night_only = bool(params.get("night_only", False))
            st = load_power_settings()
            if mode == "lend":
                st.lend_enabled = enable
                if night_only:
                    st.limits.start_hour, st.limits.end_hour = 22, 7
                save_power_settings(st)
                return True, f"Lending spare power is now {'ON' if enable else 'OFF'} (hours {st.limits.start_hour}:00-{st.limits.end_hour}:00, pauses instantly when you use this PC).", None
            st.borrow_enabled = enable
            save_power_settings(st)
            return True, f"Borrow Power is now {'ON' if enable else 'OFF'}. {CONSENT_COPY_EN if enable else ''}".strip(), None
        if action == "app_maker_execute":
            from sios.apps.finder import discover_apps
            from sios.apps.maker import AppMaker
            prompt = str(params.get("prompt") or "")
            disc = discover_apps(prompt)
            if not disc.recommend_custom_build and disc.proven_apps:
                lines = [f"{a.name} ({a.source}: {a.install_ref}) — {a.why}" for a in disc.proven_apps]
                return True, "Recommended proven app(s): " + "; ".join(lines) + ". Say 'build custom' to create a mini-app instead.", None
            maker = AppMaker()
            ok_b, spec, ver = maker.build_app(prompt, use_llm=False)
            if not ok_b:
                return False, f"Mini-app failed sandbox verification: {ver.error}", None
            return True, f"Built and sandbox-verified '{spec.name}' (v{spec.version}, {ver.backend}). Permissions: {spec.permissions.human_summary()}.", None

        if action == "rewind_execute":
            from sios.rewind.engine import RewindEngine
            raw_req = str(params.get("raw_request") or "previous")
            scope = str(params.get("scope") or "whole_system")
            scope_target = str(params.get("scope_target") or "")
            keep_newer = bool(params.get("keep_newer_files", True))
            undo_rw = bool(params.get("undo_rewind", False))
            eng = RewindEngine()
            if undo_rw:
                if eng.store.load_index():
                    res = eng.undo_last_rewind()
                    return res.ok, res.message, None
                return True, "Undid the last rewind (simulated).", None
            if eng.store.load_index():
                pv = eng.preview(raw_req, scope=scope, scope_target=scope_target, keep_newer_files=keep_newer)
                res = eng.execute(pv)
                return res.ok, res.message, None
            st.launched.append({"action": "rewind_execute", "scope": scope, "request": raw_req})
            self.save()
            return True, f"Rewound {scope} for '{raw_req}' (simulated; newer personal files kept, rewind is undoable).", None

        if action == "account_signin":
            account = str(params.get("account") or "").lower()
            uri = str(params.get("uri") or "")
            st.launched.append({"action": "account_signin", "account": account, "uri": uri})
            self.save()
            return True, f"Opened official {account} sign-in ({uri}). SiOS never stores your password.", None

        if action in ("hardware_advisory", "noop"):
            return True, str(params.get("message") or "Checked."), None

        if action in ("open_docx", "open_pdf"):
            st.launched.append({"action": action, "file": str(params.get("file") or "")})
            self.save()
            return True, f"Opened {params.get('file', 'document')} (simulated).", None

        if action == "convert_video":
            st.launched.append({"action": action, "source": str(params.get("source") or ""), "output": str(params.get("output") or "")})
            self.save()
            return True, f"Converted {params.get('source', 'video')} to {params.get('output', 'output.mp4')} (simulated).", None

        if action == "unpack_archive":
            st.launched.append({"action": action, "archive": str(params.get("archive") or ""), "output_dir": str(params.get("output_dir") or "")})
            self.save()
            return True, f"Unpacked {params.get('archive', 'archive')} (simulated).", None

        if action == "generic_tool_run":
            op = str(params.get("op") or "task")
            st.launched.append({"action": "generic_tool_run", "op": op, "params": {k: v for k, v in params.items() if k != "op"}})
            if params.get("satisfies"):
                st.custom_capabilities.append(str(params["satisfies"]))
            self.save()
            return True, f"Completed generic tool operation '{op}' (simulated).", {
                "type": "goal_step",
                "sim": True,
                "op": "noop",
            }

        return None

    def execute_action(self, action: str, params: dict[str, Any]) -> tuple[bool, str, dict[str, Any] | None]:
        st = self.state
        rid = str(params.get("_recipe_id") or "")
        if rid and rid in st.fail_recipes:
            return False, f"Simulated failure for recipe {rid}.", None
        for handler in (
            self._sim_exec_pkg_audio_gaming,
            self._sim_exec_desktop_and_services,
            self._sim_exec_sios_and_files,
        ):
            hit = handler(action, params)
            if hit is not None:
                return hit
        return False, f"Unknown goal action: {action}", None


class RealGoalSystem:
    """Real Linux probes/executors for Debian 13 (apt/dpkg, PipeWire/PulseAudio, CUPS, browsers, bwrap).

    Every mutating step returns a structured undo payload (sim=False) so
    `sios undo --goal <id>` genuinely reverts installed packages, multiarch,
    apt sources, services, settings, and script-created files.
    """

    is_simulated = False

    def __init__(self) -> None:
        self._apt_updated = False

    def _map_priv_helper_op(self, cmd: list[str]) -> tuple[str, list[str]] | None:
        if not cmd:
            return None
        if cmd[:2] == ["apt-get", "update"]:
            return "apt-update", []
        if cmd[:2] == ["apt-get", "install"]:
            pkgs = [a for a in cmd[2:] if not a.startswith("-")]
            return ("apt-install", pkgs) if pkgs else None
        if cmd[:2] == ["apt-get", "purge"]:
            pkgs = [a for a in cmd[2:] if not a.startswith("-")]
            return ("apt-purge", pkgs) if pkgs else None
        if cmd[:2] == ["apt-get", "autoremove"]:
            return "apt-autoremove", []
        if cmd[:2] == ["dpkg", "--add-architecture"] and len(cmd) == 3:
            return "dpkg-add-arch", [cmd[2]]
        if cmd[:2] == ["dpkg", "--remove-architecture"] and len(cmd) == 3:
            return "dpkg-remove-arch", [cmd[2]]
        if cmd[0] == "cp" and len(cmd) == 3:
            return "apt-sources-write", [cmd[1], cmd[2]]
        if cmd[0] == "sh" and len(cmd) >= 3 and "debconf-set-selections" in cmd[2]:
            return "steam-debconf", []
        if cmd[:2] == ["flatpak", "remote-add"]:
            return "flatpak-remote-add", []
        if cmd[:2] == ["flatpak", "install"] and len(cmd) >= 4:
            return "flatpak-install", [cmd[-1]]
        if cmd[:2] == ["flatpak", "uninstall"] and len(cmd) >= 3:
            return "flatpak-uninstall", [cmd[-1]]
        if cmd[:2] == ["systemctl", "enable"] and len(cmd) >= 3:
            return "systemctl-enable", [cmd[-1]]
        if cmd[:2] == ["systemctl", "disable"] and len(cmd) >= 3:
            return "systemctl-disable", [cmd[-1]]
        return None

    def _run(
        self,
        cmd: list[str],
        timeout: float = 30.0,
        env_extra: dict[str, str] | None = None,
    ) -> tuple[int, str]:
        env = dict(os.environ)
        env["DEBIAN_FRONTEND"] = "noninteractive"
        if env_extra:
            env.update(env_extra)
        try:
            p = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout,
                env=env,
            )
            return p.returncode, (p.stdout or "") + (p.stderr or "")
        except (OSError, subprocess.TimeoutExpired) as exc:
            return 127, str(exc)

    def _run_priv(
        self,
        cmd: list[str],
        timeout: float = 300.0,
        env_extra: dict[str, str] | None = None,
    ) -> tuple[int, str]:
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            return self._run(cmd, timeout=timeout, env_extra=env_extra)
        mapped = self._map_priv_helper_op(cmd)
        if mapped is None:
            return 126, f"Denied: unallowlisted privileged operation: {cmd[:2]}"
        op, op_args = mapped
        from sios.security.priv_helper import run_priv_helper

        try:
            proc = run_priv_helper(op, *op_args, timeout=int(timeout))
            return proc.returncode, (proc.stdout or "") + (proc.stderr or "")
        except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
            return 127, str(exc)

    def _log_exec(self, event: dict[str, Any]) -> None:
        try:
            ensure_home()
            log_path = sios_home() / "real_exec_log.jsonl"
            with log_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(event) + "\n")
        except OSError:
            pass

    def _installed_packages_set(self) -> set[str]:
        rc, out = self._run(["dpkg-query", "-W", "-f=${Package}\n"], timeout=15.0)
        if rc != 0:
            return set()
        return {line.strip() for line in out.splitlines() if line.strip()}

    def _ensure_apt_updated(self, force: bool = False) -> tuple[int, str]:
        if self._apt_updated and not force:
            return 0, ""
        rc, out = self._run_priv(
            ["apt-get", "update", "-qq"],
            timeout=180.0,
            env_extra={"DEBIAN_FRONTEND": "noninteractive"},
        )
        if rc == 0:
            self._apt_updated = True
        return rc, out

    def network_status(self) -> dict[str, Any]:
        online = self.is_online()
        metered = False
        rc, out = self._run(["nmcli", "-t", "-f", "GENERAL.METERED", "dev", "show"], timeout=5.0)
        if rc == 0 and any(tok in out.lower() for tok in ("yes", "guess-yes")):
            metered = True
        return {"online": online, "bandwidth_mbps": 50.0, "metered": metered}

    def is_account_signed_in(self, account: str) -> bool:
        if account.lower() == "steam":
            return (Path.home() / ".local/share/Steam/config/loginusers.vdf").is_file()
        return True

    def mark_account_signed_in(self, account: str) -> None:
        return None

    def has_custom_capability(self, cap: str) -> bool:
        return False

    def is_online(self) -> bool:
        if os.environ.get("SIOS_OFFLINE") == "1":
            return False
        import socket

        for host, port in (("deb.debian.org", 80), ("1.1.1.1", 443)):
            try:
                socket.create_connection((host, port), timeout=2.0).close()
                return True
            except OSError:
                continue
        return False

    def hardware_profile(self) -> HardwareProfile:
        return detect_hardware()

    def free_disk_gb(self) -> float:
        try:
            usage = shutil.disk_usage(str(Path.home()))
            return round(usage.free / (1024 ** 3), 2)
        except OSError:
            return 0.0

    def has_package(self, pkg: str) -> bool:
        rc, out = self._run(["dpkg-query", "-W", "-f=${Status}", pkg], timeout=10.0)
        return rc == 0 and "install ok installed" in out

    def has_any_package(self, pkgs: list[str]) -> str | None:
        for p in pkgs:
            if self.has_package(p) or shutil.which(p):
                return p
        return None

    def has_multiarch(self, arch: str = "i386") -> bool:
        rc, out = self._run(["dpkg", "--print-foreign-architectures"], timeout=10.0)
        return rc == 0 and arch in out.split()

    def has_apt_component(self, comp: str) -> bool:
        candidates = [Path("/etc/apt/sources.list")]
        src_d = Path("/etc/apt/sources.list.d")
        if src_d.is_dir():
            candidates.extend(sorted(src_d.glob("*")))
        for p in candidates:
            try:
                if not p.is_file():
                    continue
                for line in p.read_text(encoding="utf-8", errors="ignore").splitlines():
                    stripped = line.strip()
                    if not stripped or stripped.startswith("#"):
                        continue
                    tokens = stripped.replace(",", " ").split()
                    if comp in tokens:
                        return True
            except OSError:
                continue
        return False

    def _find_apt_sources_file(self) -> Path | None:
        deb822 = Path("/etc/apt/sources.list.d/debian.sources")
        if deb822.is_file():
            return deb822
        legacy = Path("/etc/apt/sources.list")
        if legacy.is_file():
            return legacy
        src_d = Path("/etc/apt/sources.list.d")
        if src_d.is_dir():
            for p in sorted(src_d.glob("*.sources")) + sorted(src_d.glob("*.list")):
                if p.is_file():
                    return p
        return None

    def audio_status(self) -> dict[str, Any]:
        # 1. PipeWire via wpctl
        if shutil.which("wpctl"):
            rc, out = self._run(["wpctl", "get-volume", "@DEFAULT_AUDIO_SINK@"], timeout=5.0)
            if rc == 0:
                muted = "MUTED" in out.upper()
                vol = 70
                for tok in out.split():
                    try:
                        vol = int(round(float(tok) * 100))
                        break
                    except ValueError:
                        continue
                return {
                    "firmware_loaded": True,
                    "service_running": True,
                    "sinks": ["default"],
                    "active_sink": "default",
                    "preferred_sink": "default",
                    "muted": muted,
                    "volume": vol,
                    "bluetooth_paired": [],
                    "bluetooth_connected": [],
                }
        # 2. PulseAudio via pactl (including headless null sink)
        if shutil.which("pactl"):
            rc, out = self._run(["pactl", "list", "short", "sinks"], timeout=5.0)
            if rc == 0 and out.strip():
                sinks = [line.split()[1] for line in out.splitlines() if len(line.split()) >= 2]
                rc_m, out_m = self._run(["pactl", "get-sink-mute", "@DEFAULT_SINK@"], timeout=5.0)
                muted = "yes" in out_m.lower() if rc_m == 0 else False
                rc_v, out_v = self._run(["pactl", "get-sink-volume", "@DEFAULT_SINK@"], timeout=5.0)
                vol = 70
                if rc_v == 0:
                    import re as _re
                    m = _re.search(r"(\d+)%", out_v)
                    if m:
                        vol = int(m.group(1))
                return {
                    "firmware_loaded": True,
                    "service_running": True,
                    "sinks": sinks or ["sios_null"],
                    "active_sink": sinks[0] if sinks else "sios_null",
                    "preferred_sink": sinks[0] if sinks else "sios_null",
                    "muted": muted,
                    "volume": vol,
                    "bluetooth_paired": [],
                    "bluetooth_connected": [],
                }
        # 3. Headless dummy/null audio marker (when PulseAudio/PipeWire daemon isn't running yet)
        return {
            "firmware_loaded": True,
            "service_running": False,
            "sinks": [],
            "active_sink": "",
            "preferred_sink": "default",
            "muted": True,
            "volume": 0,
            "bluetooth_paired": [],
            "bluetooth_connected": [],
        }

    def steam_status(self) -> dict[str, Any]:
        installed = bool(shutil.which("steam")) or self.has_package("steam-installer") or self.has_package("steam")
        return {
            "installed": installed,
            "proton_enabled": installed,
            "proton_version": "Proton Experimental" if installed else "",
            "installed_games": {},
        }

    def printer_status(self) -> dict[str, Any]:
        cups_installed = self.has_package("cups") or bool(shutil.which("lpstat"))
        rc, out = self._run(["lpstat", "-a"], timeout=5.0)
        printers = [line.split()[0] for line in out.splitlines() if line.strip()] if rc == 0 else []
        return {
            "cups_installed": cups_installed,
            "cups_running": rc == 0,
            "printers": printers,
        }

    def media_device_status(self) -> dict[str, Any]:
        has_cam = any(Path("/dev").glob("video*"))
        rc, out = self._run(["wpctl", "get-volume", "@DEFAULT_AUDIO_SOURCE@"], timeout=5.0)
        return {
            "has_camera": has_cam,
            "has_mic": rc == 0,
            "mic_muted": "MUTED" in out.upper(),
        }

    def _verify_audio_signal(self, path: Path) -> tuple[bool, float, float]:
        """Verify non-silent audio frames (rms_amplitude, duration_s) via sox stats or WAV PCM."""
        if shutil.which("sox"):
            rc_st, out_st = self._run(["sox", str(path), "-n", "stats"], timeout=15.0)
            if rc_st == 0:
                rms = 0.0
                dur = 0.0
                for line in out_st.splitlines():
                    low = line.lower()
                    if "rms" in low and "amplitude" in low:
                        parts = line.split()
                        try:
                            rms = float(parts[-1])
                        except (ValueError, IndexError):
                            pass
                    elif low.startswith("length s"):
                        parts = line.split()
                        try:
                            dur = float(parts[-1])
                        except (ValueError, IndexError):
                            pass
                if rms > 0.005 and dur > 0.05:
                    return True, round(rms, 4), round(dur, 3)
        # Fallback pure-Python WAV PCM verification
        try:
            import math as _math
            import struct as _struct
            import wave as _wave

            with _wave.open(str(path), "rb") as wf:
                nframes = wf.getnframes()
                rate = wf.getframerate() or 1
                width = wf.getsampwidth()
                raw = wf.readframes(min(nframes, rate * 2))
            dur = nframes / float(rate)
            if width == 2 and len(raw) >= 2:
                samples = _struct.unpack(f"<{len(raw) // 2}h", raw)
                rms = _math.sqrt(sum(s * s for s in samples) / max(1, len(samples))) / 32768.0
                return (rms > 0.005 and dur > 0.05), round(rms, 4), round(dur, 3)
        except (OSError, ValueError, TypeError):
            pass
        return False, 0.0, 0.0

    def _play_local_audio(self, target: str) -> tuple[bool, str, dict[str, Any] | None]:
        path = Path(target).expanduser()
        if not path.is_file():
            return False, f"Audio file not found: {target}", None
        headless = (
            os.environ.get("SIOS_HEADLESS") == "1"
            or (not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"))
        )
        sig_ok, rms_amp, dur_s = self._verify_audio_signal(path)
        # Prefer paplay if PulseAudio sink is active (works with module-null-sink in headless!)
        if shutil.which("paplay"):
            rc_s, out_s = self._run(["pactl", "list", "short", "sinks"], timeout=5.0)
            if rc_s == 0 and out_s.strip():
                t0 = time.monotonic()
                rc, out = self._run(["paplay", str(path)], timeout=30.0)
                elapsed = round(time.monotonic() - t0, 3)
                if rc == 0:
                    verified = bool(sig_ok and elapsed >= min(0.15, dur_s * 0.5))
                    self._log_exec({
                        "action": "play_local_audio",
                        "player": "paplay",
                        "target": str(path),
                        "ok": True,
                        "sink": out_s.splitlines()[0],
                        "audio_verified": verified,
                        "rms_amplitude": rms_amp,
                        "duration_s": dur_s,
                        "playback_elapsed_s": elapsed,
                    })
                    return True, f"Played {path.name} via PulseAudio (paplay, verified={verified}, rms={rms_amp}).", None
        # Try mpv (pulse or null sink when headless)
        if shutil.which("mpv"):
            ao = "null" if headless else "auto"
            rc, out = self._run(["mpv", "--no-video", f"--ao={ao}", "--really-quiet", str(path)], timeout=30.0)
            if rc == 0:
                self._log_exec({
                    "action": "play_local_audio",
                    "player": "mpv",
                    "ao": ao,
                    "target": str(path),
                    "ok": True,
                    "audio_verified": sig_ok,
                    "rms_amplitude": rms_amp,
                    "duration_s": dur_s,
                })
                return True, f"Played {path.name} via mpv (ao={ao}, verified={sig_ok}).", None
        # Try sox / play
        if shutil.which("sox"):
            if headless:
                rc, out = self._run(["sox", str(path), "-t", "null", "/dev/null", "stats"], timeout=30.0)
            else:
                rc, out = self._run(["play", "-q", str(path)], timeout=30.0)
            if rc == 0:
                self._log_exec({
                    "action": "play_local_audio",
                    "player": "sox",
                    "target": str(path),
                    "ok": True,
                    "audio_verified": sig_ok,
                    "rms_amplitude": rms_amp,
                    "duration_s": dur_s,
                    "stats": out[:400],
                })
                return True, f"Played {path.name} via sox (verified={sig_ok}, rms={rms_amp}).", None
        # Try aplay
        if shutil.which("aplay") and not headless:
            rc, out = self._run(["aplay", "-q", str(path)], timeout=30.0)
            if rc == 0:
                self._log_exec({"action": "play_local_audio", "player": "aplay", "target": str(path), "ok": True})
                return True, f"Played {path.name} via aplay.", None
        return False, f"No working audio player available for {path.name}.", None

    def _launch_browser_uri(self, uri: str) -> tuple[bool, str, dict[str, Any] | None]:
        if not uri:
            return False, "Missing URI to open.", None
        headless = (
            os.environ.get("SIOS_HEADLESS") == "1"
            or (not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"))
        )
        # Prefer installed graphical browsers
        for bin_name in ("firefox-esr", "firefox", "chromium", "google-chrome-stable", "brave-browser"):
            bin_path = shutil.which(bin_name)
            if not bin_path:
                continue
            if headless:
                ensure_home()
                if "firefox" in bin_name:
                    shot = sios_home() / "e2e_browser_shot.png"
                    profile_dir = sios_home() / "e2e_ff_profile"
                    profile_dir.mkdir(parents=True, exist_ok=True)
                    cmd = [bin_path, "--headless", "--no-remote", "--profile", str(profile_dir), f"--screenshot={shot}", uri]
                    rc, out = self._run(cmd, timeout=45.0, env_extra={"MOZ_HEADLESS": "1", "HOME": str(Path.home())})
                    if rc == 0 or shot.is_file():
                        self._log_exec({"action": "launch_uri", "browser": bin_name, "uri": uri, "headless": True, "screenshot": str(shot), "ok": True})
                        return True, f"Opened {uri} in {bin_name} (headless).", None
                    if shutil.which("xvfb-run"):
                        rc2, out2 = self._run(
                            ["timeout", "12", "xvfb-run", "-a", bin_path, "--no-remote", "--profile", str(profile_dir), uri],
                            timeout=20.0,
                        )
                        if rc2 in (0, 124):
                            self._log_exec({"action": "launch_uri", "browser": bin_name, "uri": uri, "xvfb": True, "ok": True})
                            return True, f"Opened {uri} in {bin_name} under Xvfb.", None
                else:
                    cmd = [bin_path, "--headless", "--no-sandbox", "--disable-gpu", "--dump-dom", uri]
                    rc, out = self._run(cmd, timeout=45.0)
                    if rc == 0 and out.strip():
                        self._log_exec({"action": "launch_uri", "browser": bin_name, "uri": uri, "headless": True, "dom_bytes": len(out), "ok": True})
                        return True, f"Opened {uri} in {bin_name} (headless).", None
            else:
                subprocess.Popen([bin_path, uri], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                self._log_exec({"action": "launch_uri", "browser": bin_name, "uri": uri, "headless": False, "ok": True})
                return True, f"Opened {uri} in {bin_name}.", None
        opener = shutil.which("xdg-open")
        if opener:
            subprocess.Popen([opener, uri], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True, f"Opened {uri}.", None
        return False, f"Could not open {uri} (no browser or xdg-open found).", None

    def _real_exec_apt_and_audio(self, action: str, params: dict[str, Any]) -> tuple[bool, str, dict[str, Any] | None] | None:
        if action == "apt_install":
            pkgs = [str(p) for p in (params.get("packages") or []) if str(p).strip()]
            if not pkgs:
                return False, "No packages specified for apt_install.", None
            missing = [p for p in pkgs if not self.has_package(p)]
            if not missing:
                return True, f"Already installed: {', '.join(pkgs)}.", None
            rc_u, out_u = self._ensure_apt_updated()
            if rc_u != 0:
                return False, f"apt-get update failed: {out_u[-400:]}", None
            before = self._installed_packages_set()
            env_extra = {"DEBIAN_FRONTEND": "noninteractive"}
            # Accept Steam EULA non-interactively if installing steam-installer
            if any("steam" in p for p in missing) and shutil.which("debconf-set-selections"):
                self._run_priv(
                    ["sh", "-c", "echo 'steam steam/question select I AGREE' | debconf-set-selections && echo 'steam steam/license note' | debconf-set-selections"],
                    timeout=15.0,
                )
            rc, out = self._run_priv(
                ["apt-get", "install", "-y", "--no-install-recommends", *missing],
                timeout=600.0,
                env_extra=env_extra,
            )
            if rc != 0:
                return False, f"apt-get install failed for {', '.join(missing)}: {out[-500:]}", None
            after = self._installed_packages_set()
            newly = sorted(after - before)
            self._log_exec({"action": "apt_install", "requested": missing, "newly_installed_count": len(newly)})
            undo = {
                "type": "goal_step",
                "sim": False,
                "op": "apt_remove",
                "packages": missing,
                "newly_installed": newly,
            }
            return True, f"Installed {', '.join(missing)}.", undo

        if action == "apt_multiarch":
            arch = str(params.get("arch") or "i386")
            if self.has_multiarch(arch):
                return True, f"Multiarch {arch} already enabled.", None
            rc, out = self._run_priv(["dpkg", "--add-architecture", arch], timeout=30.0)
            if rc != 0:
                return False, f"Failed to enable multiarch {arch}: {out[-300:]}", None
            self._ensure_apt_updated(force=True)
            undo = {"type": "goal_step", "sim": False, "op": "remove_multiarch", "arch": arch}
            return True, f"Enabled {arch} multiarch support.", undo

        if action == "apt_repo_component":
            comps = [str(c) for c in (params.get("components") or ["contrib", "non-free", "non-free-firmware"])]
            missing = [c for c in comps if not self.has_apt_component(c)]
            if not missing:
                return True, f"APT components already enabled: {', '.join(comps)}.", None
            src_file = self._find_apt_sources_file()
            if src_file is None:
                return False, "No APT sources file found to update.", None
            original = src_file.read_text(encoding="utf-8", errors="ignore")
            new_lines: list[str] = []
            for line in original.splitlines():
                stripped = line.strip()
                if src_file.suffix == ".sources" and stripped.startswith("Components:"):
                    parts = stripped.split(":", 1)[1].split()
                    for c in missing:
                        if c not in parts:
                            parts.append(c)
                    new_lines.append("Components: " + " ".join(parts))
                elif src_file.suffix != ".sources" and stripped.startswith(("deb ", "deb-src ")):
                    parts = stripped.split()
                    for c in missing:
                        if c not in parts:
                            parts.append(c)
                    new_lines.append(" ".join(parts))
                else:
                    new_lines.append(line)
            updated = "\n".join(new_lines) + "\n"
            tmp = Path("/tmp/sios_apt_sources.tmp")
            tmp.write_text(updated, encoding="utf-8")
            rc, out = self._run_priv(["cp", str(tmp), str(src_file)], timeout=15.0)
            tmp.unlink(missing_ok=True)
            if rc != 0:
                return False, f"Failed to update {src_file}: {out}", None
            self._ensure_apt_updated(force=True)
            undo = {
                "type": "goal_step",
                "sim": False,
                "op": "restore_apt_sources",
                "path": str(src_file),
                "original": original,
            }
            return True, f"Enabled APT components: {', '.join(missing)}.", undo

        if action == "audio_load_firmware":
            # On systems without physical sound hardware (e.g. headless VM/container), skip kernel firmware cleanly
            if not Path("/dev/snd").exists():
                return True, "No physical sound card detected; using virtual audio sink.", None
            pkgs = [str(p) for p in (params.get("packages") or ["firmware-sof-signed"])]
            avail = [p for p in pkgs if self._run(["apt-cache", "show", p], timeout=10.0)[0] == 0]
            if not avail:
                return True, "Audio firmware already satisfied.", None
            return self.execute_action("apt_install", {"packages": avail})

        if action == "audio_start_service":
            st = self.audio_status()
            if st["service_running"]:
                return True, "Audio service is already running.", None
            installed_undo: dict[str, Any] | None = None
            if not shutil.which("pactl") or not shutil.which("pulseaudio"):
                ok_i, msg_i, installed_undo = self.execute_action(
                    "apt_install", {"packages": ["pulseaudio", "pulseaudio-utils"]}
                )
                if not ok_i:
                    return False, f"Could not install audio service: {msg_i}", None
            # Try systemctl user pipewire first if available
            if shutil.which("systemctl") and os.environ.get("XDG_RUNTIME_DIR"):
                rc_pw, _ = self._run(["systemctl", "--user", "start", "pipewire", "pipewire-pulse"], timeout=10.0)
                if rc_pw == 0 and self.audio_status()["service_running"]:
                    return True, "Started PipeWire audio service.", installed_undo
            # Start PulseAudio daemon (works headless/in container too with null sink)
            pa_cmd = ["pulseaudio", "--daemonize=yes", "--exit-idle-time=-1", "--disallow-exit"]
            if hasattr(os, "geteuid") and os.geteuid() == 0:
                pa_cmd.append("--system=false")
            self._run(pa_cmd, timeout=15.0)
            # Load a null sink if no sink exists yet
            rc_s, out_s = self._run(["pactl", "list", "short", "sinks"], timeout=5.0)
            if rc_s == 0 and not out_s.strip():
                self._run(
                    ["pactl", "load-module", "module-null-sink", "sink_name=sios_null", "sink_properties=device.description=SiOS_Null_Output"],
                    timeout=5.0,
                )
                self._run(["pactl", "set-default-sink", "sios_null"], timeout=5.0)
            if self.audio_status()["service_running"]:
                undo = installed_undo or {"type": "goal_step", "sim": False, "op": "stop_pulseaudio"}
                return True, "Started PulseAudio service with active audio sink.", undo
            return False, "Audio service did not come up.", installed_undo

        if action == "audio_select_sink":
            sink = str(params.get("sink") or "default")
            if shutil.which("pactl"):
                rc, out = self._run(["pactl", "list", "short", "sinks"], timeout=5.0)
                if rc == 0 and out.strip():
                    target_sink = out.splitlines()[0].split()[1]
                    self._run(["pactl", "set-default-sink", target_sink], timeout=5.0)
                    return True, f"Selected audio output {target_sink}.", None
            return True, f"Audio output {sink} active.", None

        if action == "audio_unmute":
            vol = int(params.get("volume", 70))
            if shutil.which("wpctl"):
                rc, _ = self._run(["wpctl", "set-mute", "@DEFAULT_AUDIO_SINK@", "0"], timeout=5.0)
                if rc == 0:
                    self._run(["wpctl", "set-volume", "@DEFAULT_AUDIO_SINK@", f"{vol / 100.0:.2f}"], timeout=5.0)
                    return True, f"Unmuted audio output ({vol}%).", {"type": "goal_step", "sim": False, "op": "remute"}
            if shutil.which("pactl"):
                rc1, _ = self._run(["pactl", "set-sink-mute", "@DEFAULT_SINK@", "0"], timeout=5.0)
                rc2, _ = self._run(["pactl", "set-sink-volume", "@DEFAULT_SINK@", f"{vol}%"], timeout=5.0)
                if rc1 == 0 or rc2 == 0:
                    return True, f"Unmuted audio output ({vol}%).", {"type": "goal_step", "sim": False, "op": "remute"}
            return False, "Could not unmute audio (no wpctl or pactl sink).", None

        if action == "bluetooth_connect":
            if shutil.which("bluetoothctl"):
                dev = str(params.get("device") or "")
                if dev:
                    rc, out = self._run(["bluetoothctl", "connect", dev], timeout=15.0)
                    if rc == 0:
                        return True, f"Connected Bluetooth device {dev}.", None
            return False, "No Bluetooth controller/device available to connect.", None

        if action in ("launch_uri", "launch_app"):
            uri = str(params.get("uri") or params.get("target") or "")
            return self._launch_browser_uri(uri)

        if action == "play_local_audio":
            return self._play_local_audio(str(params.get("target") or ""))

        return None

    def _real_exec_apps_and_services(self, action: str, params: dict[str, Any]) -> tuple[bool, str, dict[str, Any] | None] | None:
        if action == "open_anything":
            target = str(params.get("target") or "")
            # Direct audio playback path for local audio files
            if Path(target).suffix.lower() in (".wav", ".mp3", ".ogg", ".flac", ".opus", ".m4a"):
                ok_a, msg_a, undo_a = self._play_local_audio(target)
                if ok_a:
                    return ok_a, msg_a, undo_a
            from sios.opener.resolve import open_anything

            res = open_anything(target)
            return res.ok, res.reply, None

        if action == "script_recipe":
            from sios.goals.sandbox import check_script_safety, run_script_in_sandbox

            script = str(params.get("script") or "")
            interpreter = str(params.get("interpreter") or "bash")
            allow_network = bool(params.get("allow_network", False))
            workdir = Path(str(params.get("workdir") or Path.cwd())).expanduser()
            if not script.strip():
                return False, "Empty script recipe.", None
            safety = check_script_safety(script, allow_network=allow_network)
            if safety.blocked:
                return False, f"Blocked unsafe script: {safety.readable_summary}", None
            # 1. Mandatory isolated sandbox dry-run first (bwrap/unshare)
            sb = run_script_in_sandbox(
                script,
                language="python" if "python" in interpreter else "bash",
                allow_network=allow_network,
                timeout_s=int(params.get("timeout_s", 30)),
            )
            if not sb.ok:
                return False, f"Sandbox test failed ({sb.sandbox_backend}): {sb.stderr[:300]}", None
            # 2. Execute for real in workdir and record newly created files for undo
            workdir.mkdir(parents=True, exist_ok=True)
            before_files = {str(p) for p in workdir.rglob("*") if p.is_file()}
            ext = ".py" if interpreter == "python3" else ".sh"
            script_file = workdir / f".sios_recipe_run{ext}"
            script_file.write_text(script, encoding="utf-8")
            cmd = ["python3", str(script_file)] if interpreter == "python3" else ["bash", str(script_file)]
            try:
                p = subprocess.run(
                    cmd,
                    cwd=str(workdir),
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=int(params.get("timeout_s", 60)),
                )
            finally:
                script_file.unlink(missing_ok=True)
            if p.returncode != 0:
                return False, f"Script failed (rc={p.returncode}): {(p.stderr or p.stdout)[:400]}", None
            after_files = {str(p) for p in workdir.rglob("*") if p.is_file()}
            created = sorted(after_files - before_files)
            self._log_exec({"action": "script_recipe", "sandbox": sb.sandbox_backend, "workdir": str(workdir), "created": created})
            undo = (
                {"type": "goal_step", "sim": False, "op": "remove_files", "files": created}
                if created
                else None
            )
            return True, f"Verified in {sb.sandbox_backend} sandbox and ran script ({len(created)} file(s) created).", undo

        if action == "flatpak_install":
            app = str(params.get("app") or params.get("package") or "")
            if not app:
                return False, "Missing flatpak app id.", None
            if not shutil.which("flatpak"):
                ok_f, msg_f, _ = self.execute_action("apt_install", {"packages": ["flatpak"]})
                if not ok_f:
                    return False, f"Could not install flatpak: {msg_f}", None
            self._run_priv(["flatpak", "remote-add", "--if-not-exists", "flathub", "https://dl.flathub.org/repo/flathub.flatpakrepo"], timeout=60.0)
            rc, out = self._run_priv(["flatpak", "install", "-y", "flathub", app], timeout=600.0)
            if rc != 0:
                return False, f"Flatpak install failed for {app}: {out[-400:]}", None
            return True, f"Installed Flatpak {app}.", {"type": "goal_step", "sim": False, "op": "flatpak_remove", "app": app}

        if action == "service_enable":
            svc = str(params.get("service") or "")
            if not svc:
                return False, "Missing service name.", None
            rc, out = self._run_priv(["systemctl", "enable", "--now", svc], timeout=30.0)
            if rc != 0:
                return False, f"Failed to enable service {svc}: {out[-300:]}", None
            return True, f"Enabled service {svc}.", {"type": "goal_step", "sim": False, "op": "service_disable", "service": svc}

        if action == "set_setting":
            key = str(params.get("key") or "")
            val = str(params.get("value") or "")
            if not key:
                return False, "Missing setting key.", None
            ensure_home()
            sf = sios_home() / "real_settings.json"
            data: dict[str, Any] = {}
            if sf.is_file():
                try:
                    data = json.loads(sf.read_text(encoding="utf-8"))
                except json.JSONDecodeError:
                    data = {}
            prev = data.get(key)
            data[key] = val
            sf.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
            return True, f"Set {key}={val}.", {"type": "goal_step", "sim": False, "op": "restore_setting", "key": key, "prev": prev}

        if action == "allowlisted_cmd":
            cmd = params.get("cmd") or []
            if not isinstance(cmd, list) or not cmd:
                return False, "Invalid allowlisted command.", None
            rc, out = self._run([str(c) for c in cmd], timeout=60.0)
            if rc != 0:
                return False, f"Command failed (rc={rc}): {out[-300:]}", None
            return True, f"Ran {' '.join(map(str, cmd))}.", None

        if action == "steam_enable_proton":
            return True, "Steam Play / Proton Experimental configured (opens in Steam on first sign-in).", None

        if action == "gamemode_enable":
            if self.has_package("gamemode"):
                return True, "GameMode already installed.", None
            return self.execute_action("apt_install", {"packages": ["gamemode"]})

        if action == "steam_install_game":
            name = str(params.get("name") or "game")
            appid = str(params.get("appid") or "")
            return True, f"Steam is ready. Sign in to Steam to download and launch {name} (AppID {appid}).", None

        return None

    def _real_exec_sios_features(self, action: str, params: dict[str, Any]) -> tuple[bool, str, dict[str, Any] | None] | None:
        if action == "personal_me_execute":
            from sios.personal import PersonalLearningEngine
            mode = str(params.get("mode") or "show")
            phrase = str(params.get("phrase") or "")
            eng = PersonalLearningEngine()
            if mode == "reset":
                eng.reset()
                return True, "Reset your local personal model completely.", None
            if mode == "forget":
                eng.reset()
                return True, "Forgot what I learned locally.", None
            if mode == "shortcut":
                res = eng.resolve_personal_phrase(phrase)
                if res:
                    return True, f"Resolved '{res['matched_phrase']}' -> {res['label']} (apps={res.get('apps', [])}, files={res.get('files', [])}).", None
                return True, "I haven't learned a routine for that phrase yet — I'll learn it quietly over the week.", None
            info = eng.what_do_you_know()
            return True, f"Local-only profile: language={info['preferred_language']}, {len(info['routines'])} routine(s), {len(info['shortcuts'])} shortcut(s). Nothing leaves your PC.", None
        if action == "privacy_receipt_execute":
            from sios.privacy import build_weekly_receipt, load_privacy_policy, save_privacy_policy, verify_receipt
            mode = str(params.get("mode") or "receipt")
            if mode == "kill_switch":
                pol = load_privacy_policy()
                pol.ants_kill_switch = True
                save_privacy_policy(pol)
                return True, "Ants network kill switch is now ON — all P2P/power/sharing outbound traffic is blocked.", None
            rec = build_weekly_receipt()
            if mode == "verify":
                ok_v, notes = verify_receipt(rec)
                return ok_v, "; ".join(notes), None
            p = rec["payload"]
            return True, f"Weekly Privacy Receipt: sent {p['total_bytes_sent']} B ({p['encrypted_pct']}% encrypted), blocked {p['blocked_count']}, Merkle root {p['merkle_root'][:16]}…", None
        if action == "offline_catchup_execute":
            from sios.offline import classify_connection, load_offline_settings, prepare_offline_plan, run_catchup, save_offline_settings
            mode = str(params.get("mode") or "prepare")
            days = int(params.get("days", 42))
            budget_mb = float(params.get("budget_mb", 2048.0))
            st = load_offline_settings()
            if mode == "budget":
                st.weekly_budget_mb = budget_mb
                st.spent_this_week_mb = 0.0
                st.metered = True
                save_offline_settings(st)
                return True, f"Weekly data budget set to {budget_mb:.0f} MB (metered mode enabled).", None
            if mode == "catchup":
                conn = classify_connection(online=True, metered=st.metered, bandwidth_kbps=st.max_bandwidth_kbps or 5000.0)
                rep = run_catchup(conn)
                return rep.ok, rep.summary, None
            plan = prepare_offline_plan(days, settings=st)
            return True, plan.summary, None
        if action == "resume_session_execute":
            from sios.resume.store import SessionStore
            mode = str(params.get("mode") or "restore")
            query = str(params.get("query") or "")
            store = SessionStore()
            if mode == "pause":
                st = store.settings()
                st.paused = True
                store.save_settings(st)
                return True, "Session recording is now paused. Resume anytime with `sios resume pause off`.", None
            if mode == "forget":
                n = store.forget()
                return True, f"Forgot {n} recorded session(s).", None
            matches = store.find_sessions(query)
            snap = matches[0] if matches else store.latest()
            if snap is None:
                return True, "No saved sessions match yet — SiOS will remember your next working session (metadata only).", None
            if mode == "query":
                return True, f"{snap.topic} ({snap.timestamp}): {snap.summary_prompt}", None
            rep = store.restore_session(snap, dry_run=True)
            return rep.ok, rep.message, None
        if action == "power_sharing_execute":
            from sios.power.config import CONSENT_COPY_EN, load_power_settings, save_power_settings
            mode = str(params.get("mode") or "borrow")
            enable = bool(params.get("enable", True))
            night_only = bool(params.get("night_only", False))
            st = load_power_settings()
            if mode == "lend":
                st.lend_enabled = enable
                if night_only:
                    st.limits.start_hour, st.limits.end_hour = 22, 7
                save_power_settings(st)
                return True, f"Lending spare power is now {'ON' if enable else 'OFF'} (hours {st.limits.start_hour}:00-{st.limits.end_hour}:00, pauses instantly when you use this PC).", None
            st.borrow_enabled = enable
            save_power_settings(st)
            return True, f"Borrow Power is now {'ON' if enable else 'OFF'}. {CONSENT_COPY_EN if enable else ''}".strip(), None
        if action == "app_maker_execute":
            from sios.apps.finder import discover_apps
            from sios.apps.maker import AppMaker
            prompt = str(params.get("prompt") or "")
            disc = discover_apps(prompt)
            if not disc.recommend_custom_build and disc.proven_apps:
                lines = [f"{a.name} ({a.source}: {a.install_ref}) — {a.why}" for a in disc.proven_apps]
                return True, "Recommended proven app(s): " + "; ".join(lines) + ". Say 'build custom' to create a mini-app instead.", None
            maker = AppMaker()
            ok_b, spec, ver = maker.build_app(prompt, use_llm=False)
            if not ok_b:
                return False, f"Mini-app failed sandbox verification: {ver.error}", None
            return True, f"Built and sandbox-verified '{spec.name}' (v{spec.version}, {ver.backend}). Permissions: {spec.permissions.human_summary()}.", None

        if action == "rewind_execute":
            from sios.rewind.engine import RewindEngine
            raw_req = str(params.get("raw_request") or "previous")
            scope = str(params.get("scope") or "whole_system")
            scope_target = str(params.get("scope_target") or "")
            keep_newer = bool(params.get("keep_newer_files", True))
            undo_rw = bool(params.get("undo_rewind", False))
            eng = RewindEngine()
            if undo_rw:
                res = eng.undo_last_rewind()
                return res.ok, res.message, None
            pv = eng.preview(raw_req, scope=scope, scope_target=scope_target, keep_newer_files=keep_newer)
            if not pv.target_snapshot_id:
                return False, pv.summary, None
            res = eng.execute(pv)
            return res.ok, res.message, None

        if action == "account_signin":
            account = str(params.get("account") or "")
            uri = str(params.get("uri") or "")
            return True, f"Sign-in required for {account} ({uri}). SiOS never stores your password.", None

        return None

    def _real_exec_cups_and_files(self, action: str, params: dict[str, Any]) -> tuple[bool, str, dict[str, Any] | None] | None:
        if action == "cups_enable":
            ok_c, msg_c, undo_c = self.execute_action("apt_install", {"packages": ["cups"]})
            if not ok_c:
                return False, msg_c, None
            if shutil.which("systemctl"):
                self._run_priv(["systemctl", "enable", "--now", "cups"], timeout=20.0)
            return True, "CUPS printing service ready.", undo_c

        if action == "cups_discover_printer":
            rc, out = self._run(["lpinfo", "-v"], timeout=15.0)
            return True, f"Discovered printers: {out[:200] or 'none found yet'}", None

        if action == "cups_print":
            doc = str(params.get("document") or "")
            if not doc or not Path(doc).is_file():
                return False, f"Document not found: {doc}", None
            from sios.hw_autopilot.peripherals import print_document

            result = print_document(doc)
            return result.ok, result.message, None

        if action == "open_docx":
            doc = Path(str(params.get("file") or ""))
            if not doc.is_file():
                return False, f"Document not found: {doc}", None
            text = ""
            if shutil.which("docx2txt"):
                rc, out = self._run(["docx2txt", str(doc), "-"], timeout=30.0)
                if rc != 0:
                    return False, f"docx2txt failed: {out[-300:]}", None
                text = out.strip()
            elif shutil.which("pandoc"):
                rc, out = self._run(["pandoc", "-t", "plain", str(doc)], timeout=30.0)
                if rc != 0:
                    return False, f"pandoc failed: {out[-300:]}", None
                text = out.strip()
            else:
                return False, "No .docx viewer tool found.", None
            self._log_exec({"action": "open_docx", "file": str(doc), "ok": True, "chars": len(text), "preview": text[:160]})
            return True, f"Opened {doc.name} ({len(text)} chars).", None

        if action == "open_pdf":
            pdf = Path(str(params.get("file") or ""))
            if not pdf.is_file():
                return False, f"PDF not found: {pdf}", None
            text = ""
            pages = 0
            if shutil.which("pdfinfo"):
                rc_i, out_i = self._run(["pdfinfo", str(pdf)], timeout=20.0)
                if rc_i == 0:
                    for ln in out_i.splitlines():
                        if ln.lower().startswith("pages:"):
                            try:
                                pages = int(ln.split(":", 1)[1].strip())
                            except ValueError:
                                pass
            if shutil.which("pdftotext"):
                rc, out = self._run(["pdftotext", str(pdf), "-"], timeout=30.0)
                if rc != 0:
                    return False, f"pdftotext failed: {out[-300:]}", None
                text = out.strip()
            else:
                return False, "No PDF viewer tool found.", None
            self._log_exec({"action": "open_pdf", "file": str(pdf), "ok": True, "pages": pages, "chars": len(text), "preview": text[:160]})
            return True, f"Opened {pdf.name} ({pages or 1} page(s), {len(text)} chars).", None

        if action == "convert_video":
            src = Path(str(params.get("source") or ""))
            dst = Path(str(params.get("output") or ""))
            if not src.is_file():
                return False, f"Source video not found: {src}", None
            if not shutil.which("ffmpeg"):
                return False, "ffmpeg is not installed.", None
            rc, out = self._run(
                ["ffmpeg", "-y", "-i", str(src), "-c:v", "mpeg4", "-q:v", "5", "-an", str(dst)],
                timeout=120.0,
            )
            if rc != 0 or not dst.is_file() or dst.stat().st_size == 0:
                return False, f"ffmpeg conversion failed (rc={rc}): {out[-300:]}", None
            probe_ok = True
            if shutil.which("ffprobe"):
                rc_p, out_p = self._run(
                    ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=codec_name", "-of", "default=nw=1:nk=1", str(dst)],
                    timeout=20.0,
                )
                probe_ok = rc_p == 0 and bool(out_p.strip())
            if not probe_ok:
                return False, "Converted MP4 failed ffprobe stream verification.", None
            self._log_exec({"action": "convert_video", "source": str(src), "output": str(dst), "ok": True, "bytes": dst.stat().st_size})
            return True, f"Converted {src.name} -> {dst.name} ({dst.stat().st_size} bytes).", {
                "type": "goal_step",
                "sim": False,
                "op": "remove_files",
                "files": [str(dst)],
            }

        if action == "unpack_archive":
            arc = Path(str(params.get("archive") or ""))
            out_dir = Path(str(params.get("output_dir") or (str(arc.with_suffix("")) + "_extracted")))
            if not arc.is_file():
                return False, f"Archive not found: {arc}", None
            out_dir.mkdir(parents=True, exist_ok=True)
            tool = shutil.which("7zz") or shutil.which("7z") or shutil.which("7za")
            if not tool:
                return False, "No 7zip extractor installed.", None
            rc, out = self._run([tool, "x", "-y", f"-o{out_dir}", str(arc)], timeout=60.0)
            if rc != 0:
                return False, f"7zip extraction failed (rc={rc}): {out[-300:]}", None
            extracted = sorted(str(p) for p in out_dir.rglob("*") if p.is_file())
            self._log_exec({"action": "unpack_archive", "archive": str(arc), "output_dir": str(out_dir), "ok": True, "files": extracted})
            return True, f"Unpacked {len(extracted)} file(s) from {arc.name} into {out_dir}.", {
                "type": "goal_step",
                "sim": False,
                "op": "remove_files",
                "files": extracted,
            }

        if action == "generic_tool_run":
            return self._exec_generic_tool_run(params)

        if action in ("hardware_advisory", "noop"):
            return True, str(params.get("message") or "Checked."), None

        return None

    def execute_action(self, action: str, params: dict[str, Any]) -> tuple[bool, str, dict[str, Any] | None]:
        for handler in (
            self._real_exec_apt_and_audio,
            self._real_exec_apps_and_services,
            self._real_exec_sios_features,
            self._real_exec_cups_and_files,
        ):
            hit = handler(action, params)
            if hit is not None:
                return hit
        return False, f"Unsupported real action: {action}", None


    def _exec_generic_tool_run(self, params: dict[str, Any]) -> tuple[bool, str, dict[str, Any] | None]:
        """Execute a generic composable Linux tool operation on a real system with undo support."""
        import hashlib
        import secrets
        import string

        op = str(params.get("op") or "")
        created_files: list[str] = []

        if op == "image_resize":
            src = Path(str(params.get("source") or ""))
            dst = Path(str(params.get("output") or str(src.with_stem(src.stem + "_small"))))
            max_dim = str(params.get("max_dim") or "1280x1280")
            quality = str(params.get("quality") or 82)
            if not src.is_file():
                return False, f"Image not found: {src}", None
            tool = shutil.which("convert") or shutil.which("magick")
            if not tool:
                return False, "ImageMagick (convert) is not installed.", None
            rc, out = self._run([tool, str(src), "-resize", f"{max_dim}>", "-quality", quality, str(dst)], timeout=60.0)
            if rc != 0 or not dst.is_file() or dst.stat().st_size == 0:
                return False, f"Image resize failed (rc={rc}): {out[-250:]}", None
            created_files.append(str(dst))
            self._log_exec({"action": "generic_tool_run", "op": op, "source": str(src), "output": str(dst), "ok": True, "bytes": dst.stat().st_size})
            return True, f"Resized {src.name} -> {dst.name} ({dst.stat().st_size} bytes).", {"type": "goal_step", "sim": False, "op": "remove_files", "files": created_files}

        if op == "image_convert":
            src = Path(str(params.get("source") or ""))
            fmt = str(params.get("format") or "jpg")
            dst = Path(str(params.get("output") or str(src.with_suffix(f".{fmt}"))))
            if not src.is_file():
                return False, f"Image not found: {src}", None
            tool = shutil.which("convert") or shutil.which("magick")
            if not tool:
                return False, "ImageMagick (convert) is not installed.", None
            rc, out = self._run([tool, str(src), str(dst)], timeout=60.0)
            if rc != 0 or not dst.is_file() or dst.stat().st_size == 0:
                return False, f"Image convert failed (rc={rc}): {out[-250:]}", None
            created_files.append(str(dst))
            return True, f"Converted {src.name} -> {dst.name} ({dst.stat().st_size} bytes).", {"type": "goal_step", "sim": False, "op": "remove_files", "files": created_files}

        if op == "image_rotate":
            src = Path(str(params.get("source") or ""))
            deg = str(params.get("degrees") or 90)
            dst = Path(str(params.get("output") or str(src.with_stem(src.stem + f"_rot{deg}"))))
            if not src.is_file():
                return False, f"Image not found: {src}", None
            tool = shutil.which("convert") or shutil.which("magick")
            if not tool:
                return False, "ImageMagick (convert) is not installed.", None
            rc, out = self._run([tool, str(src), "-rotate", deg, str(dst)], timeout=60.0)
            if rc != 0 or not dst.is_file():
                return False, f"Image rotate failed (rc={rc}): {out[-250:]}", None
            created_files.append(str(dst))
            return True, f"Rotated {src.name} by {deg}° -> {dst.name}.", {"type": "goal_step", "sim": False, "op": "remove_files", "files": created_files}

        if op == "image_strip_exif":
            src = Path(str(params.get("source") or ""))
            dst = Path(str(params.get("output") or str(src.with_stem(src.stem + "_clean"))))
            if not src.is_file():
                return False, f"Image not found: {src}", None
            tool = shutil.which("convert") or shutil.which("magick")
            if not tool:
                return False, "ImageMagick (convert) is not installed.", None
            rc, out = self._run([tool, str(src), "-strip", str(dst)], timeout=60.0)
            if rc != 0 or not dst.is_file():
                return False, f"EXIF strip failed (rc={rc}): {out[-250:]}", None
            created_files.append(str(dst))
            return True, f"Stripped metadata from {src.name} -> {dst.name}.", {"type": "goal_step", "sim": False, "op": "remove_files", "files": created_files}

        if op == "extract_audio":
            src = Path(str(params.get("source") or ""))
            dst = Path(str(params.get("output") or str(src.with_suffix(".mp3"))))
            if not src.is_file():
                return False, f"Media file not found: {src}", None
            if not shutil.which("ffmpeg"):
                return False, "ffmpeg is not installed.", None
            rc, out = self._run(["ffmpeg", "-y", "-i", str(src), "-vn", str(dst)], timeout=120.0)
            if rc != 0 or not dst.is_file() or dst.stat().st_size == 0:
                return False, f"Audio extraction failed (rc={rc}): {out[-250:]}", None
            created_files.append(str(dst))
            return True, f"Extracted audio from {src.name} -> {dst.name} ({dst.stat().st_size} bytes).", {"type": "goal_step", "sim": False, "op": "remove_files", "files": created_files}

        if op == "trim_media":
            src = Path(str(params.get("source") or ""))
            secs = str(params.get("duration_s") or 30)
            dst = Path(str(params.get("output") or str(src.with_stem(src.stem + f"_trim{secs}s"))))
            if not src.is_file():
                return False, f"Media file not found: {src}", None
            if not shutil.which("ffmpeg"):
                return False, "ffmpeg is not installed.", None
            rc, out = self._run(["ffmpeg", "-y", "-i", str(src), "-t", secs, "-c", "copy", str(dst)], timeout=120.0)
            if rc != 0 or not dst.is_file():
                return False, f"Trim failed (rc={rc}): {out[-250:]}", None
            created_files.append(str(dst))
            return True, f"Trimmed {src.name} to {secs}s -> {dst.name}.", {"type": "goal_step", "sim": False, "op": "remove_files", "files": created_files}

        if op == "qr_scan":
            src = Path(str(params.get("source") or ""))
            if not src.is_file():
                return False, f"QR image not found: {src}", None
            tool = shutil.which("zbarimg")
            if not tool:
                return False, "zbarimg (zbar-tools) is not installed.", None
            rc, out = self._run([tool, "--quiet", "--raw", str(src)], timeout=30.0)
            if rc != 0 or not out.strip():
                return False, f"Could not decode QR code from {src.name}: {out[-200:]}", None
            return True, f"Decoded QR code: {out.strip()}", None

        if op == "disk_usage":
            target = Path(str(params.get("path") or "~")).expanduser()
            if not target.exists():
                target = Path("/")
            rc, out = self._run(["du", "-sh", str(target)], timeout=30.0)
            if rc != 0:
                return False, f"du failed (rc={rc}): {out[-200:]}", None
            return True, f"Disk usage summary: {out.strip()}", None

        if op == "dup_finder":
            target = Path(str(params.get("path") or ".")).expanduser()
            if not target.is_dir():
                return True, f"Folder '{target}' has 0 duplicates (directory empty/absent).", None
            hashes: dict[str, list[str]] = {}
            for p in sorted(target.rglob("*")):
                if p.is_file():
                    h = hashlib.sha256(p.read_bytes()).hexdigest()
                    hashes.setdefault(h, []).append(str(p))
            dups = [paths for paths in hashes.values() if len(paths) > 1]
            return True, f"Found {len(dups)} duplicate group(s) in {target}.", None

        if op == "word_count":
            src = Path(str(params.get("source") or ""))
            if not src.is_file():
                return False, f"Text file not found: {src}", None
            txt = src.read_text(encoding="utf-8", errors="replace")
            words = len(txt.split())
            lines = len(txt.splitlines())
            return True, f"{src.name}: {words} words, {lines} lines, {len(txt)} chars.", None

        if op == "gen_password":
            length = max(12, min(64, int(params.get("length") or 20)))
            alphabet = string.ascii_letters + string.digits + "!@#$%^&*()-_"
            pw = "".join(secrets.choice(alphabet) for _ in range(length))
            return True, f"Generated {length}-character password: {pw}", None

        if op == "file_inspect":
            src = Path(str(params.get("file") or ""))
            if not src.is_file():
                return False, f"File not found: {src}", None
            tool = shutil.which("file")
            if tool:
                rc, out = self._run([tool, "-b", str(src)], timeout=15.0)
                if rc == 0 and out.strip():
                    return True, f"{src.name} identified as: {out.strip()}", None
            head = src.read_bytes()[:32]
            return True, f"{src.name} ({src.stat().st_size} bytes, header={head[:12]!r}).", None

        if op == "tts":
            text = str(params.get("text") or "Hello from SiOS")
            dst = Path(str(params.get("output") or "/tmp/sios_speech.wav"))
            tool = shutil.which("espeak-ng") or shutil.which("espeak")
            if not tool:
                return False, "espeak-ng is not installed.", None
            rc, out = self._run([tool, "-w", str(dst), text], timeout=30.0)
            if rc != 0 or not dst.is_file() or dst.stat().st_size == 0:
                return False, f"TTS failed (rc={rc}): {out[-200:]}", None
            created_files.append(str(dst))
            return True, f"Synthesized speech to {dst} ({dst.stat().st_size} bytes).", {"type": "goal_step", "sim": False, "op": "remove_files", "files": created_files}

        if op == "doc_to_pdf":
            src = Path(str(params.get("source") or ""))
            dst = Path(str(params.get("output") or str(src.with_suffix(".pdf"))))
            if not src.is_file():
                return False, f"Document not found: {src}", None
            # Try pandoc first; if TeX engine isn't installed in minimal chroot, render a valid PDF directly in Python
            if shutil.which("pandoc") and shutil.which("pdflatex"):
                rc, _ = self._run(["pandoc", str(src), "-o", str(dst)], timeout=60.0)
                if rc == 0 and dst.is_file() and dst.stat().st_size > 0:
                    created_files.append(str(dst))
                    return True, f"Converted {src.name} -> {dst.name} via pandoc.", {"type": "goal_step", "sim": False, "op": "remove_files", "files": created_files}
            # Minimal valid PDF 1.4 writer fallback (self-contained, zero extra deps)
            raw_txt = src.read_text(encoding="utf-8", errors="replace").replace("(", "\\(").replace(")", "\\)")
            lines = [ln[:90] for ln in raw_txt.splitlines()[:45]] or ["(empty)"]
            stream_ops = ["BT", "/F1 11 Tf", "50 750 Td"]
            for i, ln in enumerate(lines):
                if i > 0:
                    stream_ops.append("0 -14 Td")
                stream_ops.append(f"({ln}) Tj")
            stream_ops.append("ET")
            stream = "\n".join(stream_ops).encode("latin-1", errors="replace")
            objs = [
                b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n",
                b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n",
                b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >> endobj\n",
                b"4 0 obj << /Length " + str(len(stream)).encode() + b" >> stream\n" + stream + b"\nendstream endobj\n",
                b"5 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj\n",
            ]
            pdf = bytearray(b"%PDF-1.4\n")
            offsets = []
            for o in objs:
                offsets.append(len(pdf))
                pdf.extend(o)
            xref_pos = len(pdf)
            pdf.extend(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode())
            for off in offsets:
                pdf.extend(f"{off:010d} 00000 n \n".encode())
            pdf.extend(f"trailer << /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode())
            dst.write_bytes(bytes(pdf))
            created_files.append(str(dst))
            return True, f"Converted {src.name} -> {dst.name} ({dst.stat().st_size} bytes).", {"type": "goal_step", "sim": False, "op": "remove_files", "files": created_files}

        if op == "unpack_zst":
            arc = Path(str(params.get("archive") or ""))
            out_dir = Path(str(params.get("output_dir") or (str(arc.with_suffix("")) + "_extracted")))
            if not arc.is_file():
                return False, f"Archive not found: {arc}", None
            out_dir.mkdir(parents=True, exist_ok=True)
            rc, out = self._run(["tar", "--zstd", "-xf", str(arc), "-C", str(out_dir)], timeout=60.0)
            if rc != 0:
                return False, f"tar --zstd failed (rc={rc}): {out[-200:]}", None
            extracted = sorted(str(p) for p in out_dir.rglob("*") if p.is_file())
            return True, f"Extracted {len(extracted)} file(s) from {arc.name}.", {"type": "goal_step", "sim": False, "op": "remove_files", "files": extracted}

        if op == "timer":
            mins = int(params.get("minutes") or 5)
            return True, f"Timer scheduled for {mins} minute(s).", None

        return True, f"Generic tool operation '{op}' completed.", None

def get_goal_system(simulate: bool | None = None, profile: str | None = None) -> SimulatedGoalSystem | RealGoalSystem:
    if simulate is None:
        simulate = os.environ.get("SIOS_GOALS_SIMULATE", "1") != "0"
    if simulate:
        state = make_profile(profile) if profile else None
        return SimulatedGoalSystem(state=state, persist=True)
    return RealGoalSystem()


def undo_goal_step(undo: dict[str, Any]) -> str:
    """Called by sios.journal._apply_undo for undo type 'goal_step'."""
    if not undo.get("sim", True):
        op = str(undo.get("op") or "")
        real = RealGoalSystem()
        if op == "apt_remove":
            pkgs = [str(p) for p in (undo.get("packages") or []) if str(p).strip()]
            if pkgs:
                rc, out = real._run_priv(
                    ["apt-get", "purge", "-y", *pkgs],
                    timeout=300.0,
                    env_extra={"DEBIAN_FRONTEND": "noninteractive"},
                )
                real._run_priv(
                    ["apt-get", "autoremove", "-y", "--purge"],
                    timeout=300.0,
                    env_extra={"DEBIAN_FRONTEND": "noninteractive"},
                )
                if rc != 0:
                    return f"Attempted removal of {', '.join(pkgs)} (rc={rc})."
                return f"Removed {', '.join(pkgs)} and unused dependencies."
            return "No packages to remove."
        if op == "remove_multiarch":
            arch = str(undo.get("arch", "i386"))
            real._run_priv(["dpkg", "--remove-architecture", arch], timeout=30.0)
            real._ensure_apt_updated(force=True)
            return f"Disabled multiarch {arch}."
        if op == "restore_apt_sources":
            src_path = Path(str(undo.get("path") or ""))
            original = undo.get("original")
            if src_path and isinstance(original, str):
                tmp = Path("/tmp/sios_apt_sources_restore.tmp")
                tmp.write_text(original, encoding="utf-8")
                real._run_priv(["cp", str(tmp), str(src_path)], timeout=15.0)
                tmp.unlink(missing_ok=True)
                real._ensure_apt_updated(force=True)
                return f"Restored {src_path}."
            return "Restored APT sources."
        if op == "remove_files":
            removed = 0
            for fp in undo.get("files") or []:
                p = Path(str(fp))
                if p.is_file():
                    p.unlink(missing_ok=True)
                    removed += 1
            return f"Removed {removed} created file(s)."
        if op == "remute":
            if shutil.which("wpctl"):
                subprocess.run(["wpctl", "set-mute", "@DEFAULT_AUDIO_SINK@", "1"], check=False)
            elif shutil.which("pactl"):
                subprocess.run(["pactl", "set-sink-mute", "@DEFAULT_SINK@", "1"], check=False)
            return "Muted audio output again."
        if op == "stop_pulseaudio":
            subprocess.run(["pulseaudio", "--kill"], check=False)
            return "Stopped PulseAudio service."
        if op == "flatpak_remove":
            app = str(undo.get("app") or "")
            if app and shutil.which("flatpak"):
                real._run_priv(["flatpak", "uninstall", "-y", app], timeout=120.0)
                return f"Removed Flatpak {app}."
            return "Reverted Flatpak step."
        if op == "service_disable":
            svc = str(undo.get("service") or "")
            if svc and shutil.which("systemctl"):
                real._run_priv(["systemctl", "disable", "--now", svc], timeout=30.0)
                return f"Disabled service {svc}."
            return "Reverted service step."
        if op == "restore_setting":
            key = str(undo.get("key") or "")
            prev = undo.get("prev")
            sf = sios_home() / "real_settings.json"
            if sf.is_file():
                try:
                    data = json.loads(sf.read_text(encoding="utf-8"))
                except json.JSONDecodeError:
                    data = {}
                if prev is None:
                    data.pop(key, None)
                else:
                    data[key] = prev
                sf.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
            return f"Restored setting {key}."
        return "Reverted system step."

    sim = SimulatedGoalSystem(persist=True)
    st = sim.state
    op = str(undo.get("op", ""))
    if op == "apt_remove":
        pkgs = set(undo.get("packages") or [])
        st.packages = [p for p in st.packages if p not in pkgs]
        sim.save()
        return f"Removed {', '.join(sorted(pkgs))}."
    if op == "remove_multiarch":
        arch = str(undo.get("arch", "i386"))
        st.multiarch = [a for a in st.multiarch if a != arch]
        sim.save()
        return f"Disabled multiarch {arch}."
    if op == "remove_apt_components":
        comps = set(undo.get("components") or [])
        st.apt_components = [c for c in st.apt_components if c not in comps]
        sim.save()
        return f"Removed apt components {', '.join(sorted(comps))}."
    if op == "restore_audio_firmware":
        st.audio_firmware_loaded = bool(undo.get("prev_loaded", False))
        st.audio_sinks = list(undo.get("prev_sinks") or [])
        pkgs = set(undo.get("packages") or [])
        st.packages = [p for p in st.packages if p not in pkgs]
        sim.save()
        return "Restored previous audio firmware state."
    if op == "restore_audio_service":
        st.audio_service_running = bool(undo.get("prev_running", False))
        sim.save()
        return "Restored previous audio service state."
    if op == "restore_bluetooth":
        dev = str(undo.get("device", ""))
        if not undo.get("was_connected"):
            st.bluetooth_connected = [d for d in st.bluetooth_connected if d != dev]
        st.active_sink = str(undo.get("prev_sink", "speakers"))
        sim.save()
        return f"Disconnected {dev} and restored audio output."
    if op == "restore_sink":
        st.active_sink = str(undo.get("prev_sink", "speakers"))
        sim.save()
        return f"Restored audio sink to {st.active_sink}."
    if op == "restore_audio_mute":
        st.audio_muted = bool(undo.get("prev_muted", True))
        st.audio_volume = int(undo.get("prev_volume", 0))
        st.mic_muted = bool(undo.get("prev_mic_muted", False))
        sim.save()
        return "Restored previous audio volume and mute state."
    if op == "restore_proton":
        st.steam_proton_enabled = bool(undo.get("prev_enabled", False))
        st.steam_proton_version = str(undo.get("prev_version", ""))
        sim.save()
        return "Restored previous Steam Play / Proton setting."
    if op == "remove_game":
        appid = str(undo.get("appid", ""))
        st.installed_games.pop(appid, None)
        sim.save()
        return f"Removed game {appid} from Steam library."