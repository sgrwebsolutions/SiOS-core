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

    def execute_action(self, action: str, params: dict[str, Any]) -> tuple[bool, str, dict[str, Any] | None]:
        st = self.state
        rid = str(params.get("_recipe_id") or "")
        if rid and rid in st.fail_recipes:
            return False, f"Simulated failure for recipe {rid}.", None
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
            from sios.opener.resolve import open_anything

            target = str(params.get("target") or "")
            res = open_anything(target, confirm=lambda _q: True)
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

        if action == "account_signin":
            account = str(params.get("account") or "").lower()
            uri = str(params.get("uri") or "")
            st.launched.append({"action": "account_signin", "account": account, "uri": uri})
            self.save()
            return True, f"Opened official {account} sign-in ({uri}). SiOS never stores your password.", None

        if action in ("hardware_advisory", "noop"):
            return True, str(params.get("message") or "Checked."), None

        return False, f"Unknown goal action: {action}", None


class RealGoalSystem:
    """Real Linux probes/executors (PipeWire/wpctl, dpkg/apt, CUPS, /dev/video*, xdg-open)."""

    is_simulated = False

    def _run(self, cmd: list[str], timeout: float = 5.0) -> tuple[int, str]:
        try:
            p = subprocess.run(cmd, check=False, capture_output=True, text=True, timeout=timeout)
            return p.returncode, (p.stdout or "") + (p.stderr or "")
        except (OSError, subprocess.TimeoutExpired):
            return 127, ""

    def network_status(self) -> dict[str, Any]:
        online = self.is_online()
        metered = False
        rc, out = self._run(["nmcli", "-t", "-f", "GENERAL.METERED", "dev", "show"])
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

        try:
            socket.create_connection(("1.1.1.1", 443), timeout=1.5).close()
            return True
        except OSError:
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
        rc, out = self._run(["dpkg-query", "-W", "-f=${Status}", pkg])
        return rc == 0 and "install ok installed" in out

    def has_any_package(self, pkgs: list[str]) -> str | None:
        for p in pkgs:
            if self.has_package(p) or shutil.which(p):
                return p
        return None

    def has_multiarch(self, arch: str = "i386") -> bool:
        rc, out = self._run(["dpkg", "--print-foreign-architectures"])
        return rc == 0 and arch in out.split()

    def has_apt_component(self, comp: str) -> bool:
        for p in [Path("/etc/apt/sources.list"), *Path("/etc/apt/sources.list.d").glob("*")]:
            try:
                if p.is_file() and comp in p.read_text(encoding="utf-8", errors="ignore"):
                    return True
            except OSError:
                continue
        return False

    def audio_status(self) -> dict[str, Any]:
        rc, out = self._run(["wpctl", "get-volume", "@DEFAULT_AUDIO_SINK@"])
        muted = "MUTED" in out.upper()
        vol = 70
        if rc == 0:
            for tok in out.split():
                try:
                    val = float(tok)
                    vol = int(round(val * 100))
                    break
                except ValueError:
                    continue
        return {
            "firmware_loaded": True,
            "service_running": rc == 0,
            "sinks": ["default"] if rc == 0 else [],
            "active_sink": "default" if rc == 0 else "",
            "preferred_sink": "default",
            "muted": muted,
            "volume": vol,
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
        rc, out = self._run(["lpstat", "-a"])
        printers = [line.split()[0] for line in out.splitlines() if line.strip()] if rc == 0 else []
        return {
            "cups_installed": cups_installed,
            "cups_running": rc == 0,
            "printers": printers,
        }

    def media_device_status(self) -> dict[str, Any]:
        has_cam = any(Path("/dev").glob("video*"))
        rc, out = self._run(["wpctl", "get-volume", "@DEFAULT_AUDIO_SOURCE@"])
        return {
            "has_camera": has_cam,
            "has_mic": rc == 0,
            "mic_muted": "MUTED" in out.upper(),
        }

    def execute_action(self, action: str, params: dict[str, Any]) -> tuple[bool, str, dict[str, Any] | None]:
        if action == "audio_unmute":
            rc, _ = self._run(["wpctl", "set-mute", "@DEFAULT_AUDIO_SINK@", "0"])
            return rc == 0, "Unmuted audio output.", {"type": "goal_step", "sim": False, "op": "remute"}
        if action == "launch_uri":
            uri = str(params.get("uri") or "")
            opener = shutil.which("xdg-open")
            if opener and uri:
                subprocess.Popen([opener, uri], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                return True, f"Opened {uri}.", None
            return False, f"Could not open {uri} (no xdg-open).", None
        if action == "open_anything":
            from sios.opener.resolve import open_anything

            res = open_anything(str(params.get("target") or ""))
            return res.ok, res.reply, None
        if action in ("hardware_advisory", "noop"):
            return True, str(params.get("message") or "Checked."), None
        return False, f"Real execution of '{action}' requires elevated system privileges on a live SiOS install.", None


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
        op = undo.get("op")
        if op == "remute":
            subprocess.run(["wpctl", "set-mute", "@DEFAULT_AUDIO_SINK@", "1"], check=False)
            return "Muted audio output again."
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
    if op == "flatpak_remove":
        app = str(undo.get("app", ""))
        st.flatpaks = [a for a in st.flatpaks if a != app]
        sim.save()
        return f"Removed Flatpak {app}."
    if op == "service_disable":
        svc = str(undo.get("service", ""))
        st.services = [s for s in st.services if s != svc]
        sim.save()
        return f"Disabled service {svc}."
    if op == "restore_setting":
        key = str(undo.get("key", ""))
        prev = undo.get("prev")
        if prev is None:
            st.settings.pop(key, None)
        else:
            st.settings[key] = str(prev)
        sim.save()
        return f"Restored setting {key}."
    if op == "restore_cups":
        st.cups_running = bool(undo.get("prev_running", False))
        pkgs = set(undo.get("packages") or [])
        st.packages = [p for p in st.packages if p not in pkgs]
        sim.save()
        return "Restored previous printing service state."
    return "Reverted goal step."
